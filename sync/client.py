"""Garmin Connect Personal API client: auth plus one method per data source."""

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from .times import stamp

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"

REQUEST_DELAY = 2.0  # seconds between the starts of two requests, so a long backfill doesn't trip rate limiting
MAX_ATTEMPTS = 6  # per request: the first try plus up to 5 retries
BACKOFF_BASE = 10.0  # seconds before the first retry; doubles each time (10, 20, 40, 80, 160)
BACKOFF_MAX = 300.0  # cap on one wait, including a server's Retry-After
TOKEN_LIFETIME = 24 * 3600.0  # seconds; Garmin's stated lifetime, used if the token's own expiry can't be read
TOKEN_MARGIN = 300.0  # get a new token this long before the current one expires, so none expires mid-sync
KEY_REJECTED = (400, 401, 403)  # token exchange answers that mean the key itself was refused


class GarminError(Exception):
    """A failed request. status is the HTTP status, or None if the request never got a response."""

    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after  # seconds, from a Retry-After header

    @property
    def transient(self):
        """Worth retrying: rate limited (429), a server error (5xx) or a network failure."""
        return self.status is None or self.status == 429 or self.status >= 500


def _retry_after(headers):
    try:
        return float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None  # absent, or an HTTP date (rare; the backoff covers it)


def _open(req, what, timeout):
    """The response body of `req`, or GarminError (with the status) on any failure."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise GarminError(f"{what} failed: {e.code} {e.read().decode(errors='replace')[:200]}",
                          e.code, _retry_after(e.headers)) from e
    except OSError as e:  # URLError, timeouts, connection resets
        raise GarminError(f"{what} failed: {e}") from e


def with_retries(fn, what, log=print, sleep=time.sleep,
                 attempts=MAX_ATTEMPTS, base=BACKOFF_BASE, cap=BACKOFF_MAX):
    """fn(), retrying transient GarminErrors with exponential backoff; anything else, or the last failure, raises."""
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except GarminError as e:
            if not e.transient or attempt == attempts:
                raise
            wait = min(cap, max(base * 2 ** (attempt - 1), e.retry_after or 0))
            log(f"{what}: {e}; retry {attempt}/{attempts - 1} in {wait:g}s")
            sleep(wait)


class Throttle:
    """Spaces calls to wait() at least `interval` seconds apart."""

    def __init__(self, interval, sleep=time.sleep, clock=time.monotonic):
        self.interval, self.sleep, self.clock = interval, sleep, clock
        self.last = None

    def wait(self):
        if self.last is not None:
            remaining = self.last + self.interval - self.clock()
            if remaining > 0:
                self.sleep(remaining)
        self.last = self.clock()


def read_api_key():
    """GARMIN_PERSONAL_API_KEY if set, else the `garmin-key` k8s secret via kubectl."""
    if os.environ.get("GARMIN_PERSONAL_API_KEY"):
        return os.environ["GARMIN_PERSONAL_API_KEY"].strip()
    raw = subprocess.check_output(
        ["kubectl", "get", "secret", "garmin-key", "-o", "jsonpath={.data.GARMIN_KEY}"]
    )
    return base64.b64decode(raw).decode().strip()


def token_expiry(token, now):
    """When `token` expires (epoch seconds): its JWT exp claim, else TOKEN_LIFETIME from `now`. Nothing is verified;
    the expiry only says when to get a new token, and Garmin rejects a bad one anyway (see Garmin.get)."""
    try:
        payload = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
    except (IndexError, ValueError, KeyError, TypeError):
        return now + TOKEN_LIFETIME


class Garmin:
    """Every request is paced (REQUEST_DELAY apart) and retried with backoff when the failure is transient.

    The bearer token from the key exchange is fetched on the first request, kept in memory (never written anywhere)
    and reused until shortly before it expires (24 hours); a new one is fetched then, or straight away if Garmin
    rejects the current one (401). token_issued, token_expires (epoch seconds) and token_rejected (the last 401, or
    None) describe it, for the sync status (see status.py).
    """

    def __init__(self, api_key, log=print, sleep=time.sleep, clock=time.time):
        self._log, self._pause, self._clock = log, sleep, clock  # not self.sleep: that's the sleep-data method below
        self._api_key = api_key
        self._throttle = Throttle(REQUEST_DELAY, sleep)
        self.token = None
        self.token_issued = self.token_expires = self.token_rejected = None

    def _new_token(self):
        req = urllib.request.Request(
            BASE_URL + TOKEN_PATH,
            method="POST",
            headers={"Accept": "*/*", "Authorization": f"ApiKey {self._api_key}"},
        )
        try:
            body = self._request(req, "token exchange", timeout=30)
        except GarminError as e:
            if e.status in KEY_REJECTED:
                raise GarminError(
                    f"{e} -- Garmin refused the Personal API key: it may have expired or been revoked. Create a new "
                    "key in Garmin Connect and update the garmin-key secret (see the README).", e.status) from e
            raise
        self.token = body.decode().strip()
        self.token_issued = self._clock()
        self.token_expires = token_expiry(self.token, self.token_issued)
        self._log(f"new token, valid until {stamp(self.token_expires)}")

    def _request(self, req, what, timeout):
        def attempt():
            self._throttle.wait()
            return _open(req, what, timeout)
        return with_retries(attempt, what, self._log, self._pause)

    def get(self, path, params=None):
        url = BASE_URL + path + ("?" + urllib.parse.urlencode(params) if params else "")
        if self.token is None or self._clock() >= self.token_expires - TOKEN_MARGIN:
            self._new_token()

        def fetch():
            req = urllib.request.Request(
                url, headers={"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
            )
            return self._request(req, f"GET {path}", timeout=60)

        try:
            body = fetch()
        except GarminError as e:
            if e.status != 401:
                raise
            self._log(f"GET {path}: token rejected (401) although valid until {stamp(self.token_expires)}; "
                      "getting a new one")
            self.token_rejected = self._clock()
            self._new_token()
            body = fetch()  # a second 401 means the key itself is bad: raise it
        return json.loads(body) if body else None

    def profile_settings(self):
        return self.get("/userprofile-service/userprofile/settings") or {}

    def activities(self, start, end):
        out, offset = [], 0
        while True:
            page = self.get(
                "/activitylist-service/activities/search/activities",
                {"start": offset, "limit": 100, "startDate": start.isoformat(), "endDate": end.isoformat()},
            ) or []
            out += page
            if len(page) < 100:
                return out
            offset += 100

    def sleep(self, start, end):
        return self.get(
            "/sleep-service/sleep/dailySleepSummariesByDate",
            {"startDate": start.isoformat(), "endDate": end.isoformat()},
        ) or []

    def hrv(self, start, end):
        data = self.get(f"/hrv-service/hrv/daily/{start.isoformat()}/{end.isoformat()}") or {}
        return data.get("hrvSummaries") or []

    def daily_summaries(self, start, end):
        data = self.get(
            "/usersummary-service/v2/dailysummaries",
            {"startDate": start.isoformat(), "endDate": end.isoformat()},
        ) or {}
        return data.get("data") or []

    def vo2max(self, start, end):
        """One {calendarDate, vo2MaxPreciseValue, vo2MaxValue, ...} per day the running VO2 max estimate was updated.

        Days without an update are left out. sport=RUNNING keeps only updates from runs (Garmin puts them under
        "generic", which also holds walking ones without the filter; cycling has its own estimate, not fetched).
        """
        data = self.get(f"/metrics-service/metrics/maxmet/daily/{start.isoformat()}/{end.isoformat()}",
                        {"sport": "RUNNING"}) or []
        return [entry["generic"] for entry in data if entry.get("generic")]

    def weight(self, start, end):
        """One {calendarDate, weight (grams), bodyFat (%)} per reading, each day's oldest first (backfill.store_weight
        picks the one to keep)."""
        data = self.get(
            f"/weight-service/weight/range/{start.isoformat()}/{end.isoformat()}", {"includeAll": "true"}
        ) or {}
        out = []
        for day in data.get("dailyWeightSummaries") or []:
            readings = day.get("allWeightMetrics") or [day.get("latestWeight") or {}]
            for reading in sorted(readings, key=lambda m: m.get("timestampGMT") or 0):
                out.append({"calendarDate": day["summaryDate"], "weight": reading.get("weight"),
                            "bodyFat": reading.get("bodyFat")})
        return out
