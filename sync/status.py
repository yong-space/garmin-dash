"""The sync status file: what the sync last did, kept on the data volume so a problem can be diagnosed after the fact
(the pod's logs go with it on every deploy). The API serves it at /api/health.

sync_status.json, in the cache file's directory (api/server.py finds it the same way):

    {"last_check": time,                             (the loop's latest sign of life: a sync, or its idle heartbeat)
     "last_tick": time, "last_ok": time,             (the last sync attempted, and the last that succeeded)
     "failures_in_a_row": n, "failing_since": time,  (0 and null while it's working)
     "last_error": {"at": time, "message": "..."},   (kept after it recovers, so the latest failure stays visible)
     "sources": {source: {"fetched": time, "changed": time}},  (last fetched, and last fetched with new data)
     "token": {"issued": time, "expires": time, "rejected": time},  (rejected: the last 401, if any)
     "webhooks": {source: {"requested": time, "synced": time, "new_data": bool}}}  (the last one acted on, per source)

Times are ISO, local with their offset (times.py). Every sync updates it, the loop's ticks and one-off runs alike,
under the cache lock and atomically (temp file + rename), like the cache.
"""

import json
import os

from .cache import locked, save_cache
from .times import stamp

ERROR_CHARS = 1000  # the most of an error message kept (a traceback's last line, with Garmin's reply)


def status_path(cache_path):
    return os.path.join(os.path.dirname(os.path.abspath(cache_path)), "sync_status.json")


def load_status(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def _token(status, api):
    token = status.setdefault("token", {})
    for key, attr in (("issued", "token_issued"), ("expires", "token_expires"), ("rejected", "token_rejected")):
        when = getattr(api, attr, None)
        if when is not None:
            token[key] = stamp(when)


def _update(cache_path, change):
    """Apply change(status) to the status file, under the cache lock, and write it atomically. Returns the status."""
    path = status_path(cache_path)
    with locked(cache_path):
        status = load_status(path)
        change(status)
        save_cache(path, status)  # the same atomic write
    return status


def heartbeat(cache_path, now):
    """Note that the loop is alive and idle at `now` (epoch seconds)."""
    return _update(cache_path, lambda status: status.update(last_check=stamp(now)))


def record(cache_path, api, now, fetched=None, error=None, webhooks=None):
    """Note one sync in the status file: a success, with {source: changed} as sync() returns it (and the webhooks it
    answered, {source: webhook}, if any), or a failure, with its message. `now` is epoch seconds. Returns the
    status."""
    def change(status):
        at = stamp(now)
        status["last_check"] = status["last_tick"] = at
        if error is None:
            status.update(last_ok=at, failures_in_a_row=0, failing_since=None)
            sources = status.setdefault("sources", {})
            for source, changed in (fetched or {}).items():
                entry = sources.setdefault(source, {})
                entry["fetched"] = at
                if changed:
                    entry["changed"] = at
            status.pop("webhook", None)  # the format before there was more than one webhook
            for source, webhook in (webhooks or {}).items():
                status.setdefault("webhooks", {})[source] = {**webhook, "synced": at,
                                                             "new_data": bool((fetched or {}).get(source))}
        else:
            status["failures_in_a_row"] = status.get("failures_in_a_row", 0) + 1
            status["failing_since"] = status.get("failing_since") or at
            status["last_error"] = {"at": at, "message": error[-ERROR_CHARS:]}
        _token(status, api)
    return _update(cache_path, change)
