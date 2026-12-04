"""The triggers: webhooks received by the sync process itself, each waking the loop to fetch one source.

    POST /webhooks/activities   Authorization: Bearer <SYNC_WEBHOOK_SECRET>   (any body, or none: it's ignored)
    POST /webhooks/weight       (the same)

Post to one whenever new data for its source is likely to be in Garmin Connect (from another service's webhook, say:
a new activity, a new weigh-in). It answers 202 and the loop (schedule.py) fetches that source straight away. A bad
token is 401. The listener runs on its own port (--webhook-port), apart from the dashboard's, and only with a secret
set.
"""

import hmac
import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BYTES = 64 * 1024  # a larger body is refused rather than read
SOURCES = ("activities", "weight")  # each has a webhook at /webhooks/<source>


class Inbox:
    """The latest trigger for each source, for the loop: post() stores one and wakes wait()."""

    def __init__(self):
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._latest = {}

    def post(self, source):
        """Store a trigger for `source` as {"requested": time (unique per trigger)}, and wake the loop."""
        webhook = {"requested": datetime.now(timezone.utc).isoformat()}  # to the microsecond
        with self._lock:
            self._latest[source] = webhook
        self._event.set()
        return webhook

    def latest(self):
        """{source: its latest trigger}, for the sources that have had one."""
        with self._lock:
            return dict(self._latest)

    def wait(self, timeout):
        """Sleep up to `timeout` seconds, returning early when a trigger arrives."""
        self._event.wait(timeout)
        self._event.clear()


def make_handler(inbox, secret, log):
    expected = f"Bearer {secret}".encode()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def _json(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if 0 <= length <= MAX_BYTES and "Transfer-Encoding" not in self.headers:
                self.rfile.read(length)  # discarded, so the connection can be reused
            else:
                self.close_connection = True  # the body isn't read, so the connection can't be reused
                if length > MAX_BYTES:
                    return self._json(413, {"error": "body too large"})
            source = self.path.removeprefix("/webhooks/")
            if self.path == source or source not in SOURCES:
                return self._json(404, {"error": "not found"})
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
                return self._json(401, {"error": "bad or missing Authorization"})
            webhook = inbox.post(source)
            log(f"webhook: fetching {source}")
            return self._json(202, {"queued": True, "requested": webhook["requested"]})

        def do_GET(self):
            self._json(404, {"error": "not found"})

        def log_message(self, fmt, *args):
            pass

    return Handler


def serve(inbox, secret, port, host="0.0.0.0", log=print):
    """Start the listener in a background thread; returns the server (server_address has the port)."""
    server = ThreadingHTTPServer((host, port), make_handler(inbox, secret, log))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
