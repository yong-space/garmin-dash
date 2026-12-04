import base64
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

from api.metrics import daily_metrics
from sync.backfill import (chunks, history_start, missing_ranges, refresh, store_activities, store_daily,
                           store_weight, sync,
                           sync_today, tidy)
from sync.cache import load_cache, locked, save_cache, slim
from tests.test_api import CACHE, run
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from sync import client
from sync.client import Garmin, GarminError, Throttle, token_expiry, with_retries
from datetime import time as clock

from sync.schedule import Scheduler, describe, describe_plan, latest_slot, read_plan, run_forever
from sync.status import load_status, record, status_path
from sync.times import stamp
from sync.webhook import Inbox, serve


class FakeGarmin:
    """Records requested ranges; returns one item per day for the per-day sources."""

    def __init__(self):
        self.calls = []
        self.profiles = 0  # profile_settings calls

    def profile_settings(self):
        self.profiles += 1
        return {"measurementSystem": "metric"}

    def _daily(self, name, start, end, item):
        self.calls.append((name, start, end))
        return [dict(item, calendarDate=d.isoformat()) for d in _days(start, end)]

    def activities(self, start, end):
        """A 5 km run every morning: the same whichever range asks for it."""
        self.calls.append(("activities", start, end))
        return [{"activityId": 1, "startTimeLocal": f"{d.isoformat()} 07:00:00", "distance": 5000,
                 "activityType": {"typeKey": "running"}} for d in _days(start, end)]

    def sleep(self, start, end):
        return self._daily("sleep", start, end, {"sleepTimeSeconds": 25000})

    def hrv(self, start, end):
        return self._daily("hrv", start, end, {"lastNightAvg": 45})

    def daily_summaries(self, start, end):
        return self._daily("summaries", start, end, {"heartRate": {"restingValue": 52}})

    def weight(self, start, end):
        return self._daily("weight", start, end, {"weight": 72000, "bodyFat": 18.0})

    def vo2max(self, start, end):
        return self._daily("vo2max", start, end, {"vo2MaxPreciseValue": 53.6})


def _days(start, end):
    d = start
    while d <= end:
        yield d
        d = date.fromordinal(d.toordinal() + 1)


class BackfillTest(unittest.TestCase):
    def test_missing_ranges_skips_cached_days_but_refreshes_recent_ones(self):
        cached = {"2026-01-02": None, "2026-01-03": None, "2026-01-05": None}
        ranges = missing_ranges(cached, date(2026, 1, 1), date(2026, 1, 5), refresh_from=date(2026, 1, 5))
        self.assertEqual(ranges, [[date(2026, 1, 1), date(2026, 1, 1)], [date(2026, 1, 4), date(2026, 1, 5)]])

    def test_history_start_is_the_monday_before_a_five_year_window(self):
        self.assertEqual(history_start(date(2026, 11, 8)), date(2021, 11, 8))  # window starts Tue Nov 9; its Monday
        self.assertEqual(history_start(date(2024, 2, 29)), date(2019, 2, 25))  # Feb 28 clamped, +1 = Fri Mar 1; its Monday
        self.assertEqual(history_start(date(2026, 2, 9)).weekday(), 0)
        self.assertEqual(history_start(date(2026, 11, 8), months=12), date(2025, 11, 3))

    def test_chunks_run_newest_first_and_cover_the_range(self):
        self.assertEqual(list(chunks(date(2026, 1, 1), date(2026, 3, 1), 30)),
                         [(date(2026, 1, 31), date(2026, 3, 1)), (date(2026, 1, 1), date(2026, 1, 30))])
        self.assertEqual(list(chunks(date(2026, 1, 1), date(2026, 1, 1), 30)), [(date(2026, 1, 1), date(2026, 1, 1))])

    def test_sync_fills_cache_and_second_run_only_refetches_recent_days(self):
        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        start, end = date(2026, 1, 1), date(2026, 3, 1)
        sync(api, cache, start, end, log=lambda m: None)
        self.assertEqual(len(cache["sleep"]), 60)
        self.assertEqual(cache["activities"]["2026-01-01"][0]["activityId"], 1)
        # sleep is chunked to 30 days per request, newest first
        sleep_calls = [c for c in api.calls if c[0] == "sleep"]
        self.assertEqual([c[1:] for c in sleep_calls],
                         [(date(2026, 1, 31), date(2026, 3, 1)), (date(2026, 1, 1), date(2026, 1, 30))])

        api.calls.clear()
        sync(api, cache, start, end, log=lambda m: None)
        self.assertTrue(all(c[1] == date(2026, 2, 28) for c in api.calls), api.calls)  # just the last two days

    def test_chunks_are_fetched_newest_first_across_sources(self):
        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        sync(api, cache, date(2025, 1, 1), date(2026, 3, 1), log=lambda m: None)
        ends = [c[2] for c in api.calls]
        self.assertEqual(ends, sorted(ends, reverse=True))
        self.assertEqual({c[0] for c in api.calls[:6]}, {"activities", "sleep", "hrv", "summaries", "weight", "vo2max"})

    def test_refetch_activities_drops_and_refetches_just_that_range(self):
        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        start, end = date(2026, 1, 1), date(2026, 3, 1)
        sync(api, cache, start, end, log=lambda m: None)
        cache["activities"]["2026-01-10"] = [{"activityId": 9, "eventType": {"typeKey": "uncategorized"}}]
        cache["sleep"]["2026-01-10"] = {"sleepTimeSeconds": 1}

        api.calls.clear()
        sync(api, cache, start, end, log=lambda m: None, refetch={"activities": (date(2026, 1, 10), date(2026, 1, 11))})
        self.assertIn(("activities", date(2026, 1, 10), date(2026, 1, 11)), api.calls)
        self.assertFalse([c for c in api.calls if c[0] != "activities" and c[1] < date(2026, 2, 28)])  # only activities
        self.assertEqual([a["activityId"] for a in cache["activities"]["2026-01-10"]], [1])  # the stale entry is gone
        self.assertEqual(cache["sleep"]["2026-01-10"], {"sleepTimeSeconds": 1})  # other sources untouched

    def test_refetch_weight_replaces_and_clears_weigh_ins_in_that_range(self):
        class Deleted(FakeGarmin):
            def weight(self, start, end):  # the 2026-01-11 weigh-in was deleted in Garmin Connect
                return [w for w in super().weight(start, end) if w["calendarDate"] != "2026-01-11"]

        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        start, end = date(2026, 1, 1), date(2026, 3, 1)
        sync(api, cache, start, end, log=lambda m: None)
        for d in ("2026-01-10", "2026-01-11", "2026-01-12"):
            cache["weight"][d] = {"weight": 99000}
        cache["activities"]["2026-01-10"] = [{"activityId": 9}]

        api = Deleted()
        sync(api, cache, start, end, log=lambda m: None, refetch={"weight": (date(2026, 1, 10), date(2026, 1, 11))})
        self.assertIn(("weight", date(2026, 1, 10), date(2026, 1, 11)), api.calls)
        self.assertEqual(cache["weight"]["2026-01-10"], {"weight": 72000, "bodyFat": 18.0})
        self.assertIsNone(cache["weight"]["2026-01-11"])
        self.assertEqual(cache["weight"]["2026-01-12"], {"weight": 99000})  # outside the range
        self.assertEqual(cache["activities"]["2026-01-10"], [{"activityId": 9}])  # other sources untouched

        sync(api, cache, start, end, log=lambda m: None,
             refetch={"weight": (date(2026, 1, 12), date(2026, 1, 12)),
                      "activities": (date(2026, 1, 10), date(2026, 1, 10))})
        self.assertEqual(cache["weight"]["2026-01-12"], {"weight": 72000, "bodyFat": 18.0})
        self.assertEqual(cache["activities"]["2026-01-10"][0]["activityId"], 1)

    def test_saves_after_every_chunk(self):
        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        saves = []
        sync(api, cache, date(2026, 1, 1), date(2026, 3, 1), log=lambda m: None, save=lambda: saves.append(1))
        self.assertEqual(len(saves), len(api.calls))

    def test_a_failed_chunk_leaves_its_days_unfetched(self):
        class Broken(FakeGarmin):
            def sleep(self, start, end):
                if start < date(2026, 1, 31):
                    raise GarminError("GET sleep failed: 500", 500)
                return super().sleep(start, end)

        cache = load_cache("/nonexistent/cache.json")
        with self.assertRaises(GarminError):
            sync(Broken(), cache, date(2026, 1, 1), date(2026, 3, 1), log=lambda m: None)
        self.assertEqual(min(cache["sleep"]), "2026-01-31")  # the newer chunk is kept, the failed one not marked

    def test_saves_leave_no_temp_files_and_concurrent_writers_cannot_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.json")
            caches = [{"sleep": {f"2026-01-{d:02d}": {"sleepTimeSeconds": i} for d in range(1, 29)}} for i in range(8)]
            threads = [threading.Thread(target=save_cache, args=(path, c)) for c in caches for _ in range(5)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertIn(load_cache(path)["sleep"], [c["sleep"] for c in caches])  # one whole writer's file
            self.assertEqual(os.listdir(tmp), ["cache.json"])
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o644")

    def test_cache_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.json")
            save_cache(path, {"sleep": {"2026-01-01": None}})
            cache = load_cache(path)
            self.assertEqual(cache["sleep"], {"2026-01-01": None})
            self.assertEqual(cache["hrv"], {})


class RefreshTest(unittest.TestCase):
    def test_refresh_writes_the_history_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.json")
            refresh(path, FakeGarmin(), date(2026, 3, 1), log=lambda m: None)
            hrv = load_cache(path)["hrv"]
            self.assertEqual(min(hrv), "2021-03-01")  # Monday of the week containing 2021-03-02
            self.assertEqual(max(hrv), "2026-03-01")

    def test_refresh_refetches_activities_in_the_given_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.json")
            refresh(path, FakeGarmin(), date(2026, 3, 1), log=lambda m: None)
            cache = load_cache(path)
            cache["activities"]["2025-06-01"] = [{"activityId": 9}]
            save_cache(path, cache)

            api = FakeGarmin()
            refresh(path, api, date(2026, 3, 1), log=lambda m: None,
                    refetch={"activities": (date(2025, 6, 1), date(2025, 6, 1))})
            self.assertIn(("activities", date(2025, 6, 1), date(2025, 6, 1)), api.calls)
            self.assertEqual(load_cache(path)["activities"]["2025-06-01"][0]["activityId"], 1)

    def test_failed_refresh_keeps_completed_chunks_and_the_next_run_resumes(self):
        class Broken(FakeGarmin):
            def sleep(self, start, end):
                if start < date(2025, 1, 1):
                    raise GarminError("GET sleep failed: 429", 429)
                return super().sleep(start, end)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.json")
            with self.assertRaises(GarminError):
                refresh(path, Broken(), date(2026, 3, 1), log=lambda m: None)
            saved = load_cache(path)
            self.assertEqual(max(saved["sleep"]), "2026-03-01")
            self.assertGreater(min(saved["sleep"]), "2024-12-01")  # stopped at the first failing chunk
            self.assertIn("2025-01-01", saved["activities"])  # newer chunks of other sources were saved too

            api = FakeGarmin()
            refresh(path, api, date(2026, 3, 1), log=lambda m: None)
            self.assertEqual(min(load_cache(path)["sleep"]), "2021-03-01")
            kept = date.fromisoformat(min(saved["sleep"]))
            refetched = [c[1:] for c in api.calls if c[0] == "sleep" and c[2] >= kept]
            self.assertEqual(refetched, [(date(2026, 2, 28), date(2026, 3, 1))])  # of the saved days, only the refresh

    def test_lock_makes_a_second_writer_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.json")
            events = []

            def second():
                with locked(path):
                    events.append("second")

            with locked(path):
                t = threading.Thread(target=second)
                t.start()
                time.sleep(0.2)
                events.append("first done")
            t.join()
            self.assertEqual(events, ["first done", "second"])


def raw(item, **extra):
    """`item` as Garmin would send it: with fields the dashboard doesn't use."""
    return dict(item, junkField="x" * 50, junkNested={"a": 1, "b": [1, 2, 3]}, nullField=None, **extra)


class SlimTest(unittest.TestCase):
    def test_keeps_only_listed_paths(self):
        sleep = raw({"sleepTimeSeconds": 25200, "napTimeSeconds": 600,
                     "sleepScores": {"overall": {"value": 80, "qualifierKey": "GOOD"}, "rem": {"value": 70}}})
        self.assertEqual(slim("sleep", sleep), {"sleepTimeSeconds": 25200, "sleepScores": {"overall": {"value": 80}}})

    def test_lists_nulls_and_empty_branches(self):
        act = raw({"activityId": 7, "distance": None, "eventType": None, "activityType": {"typeKey": "running", "typeId": 1},
                   "splitSummaries": [{"splitType": "RWD_RUN", "distance": 1}, {"splitType": "INTERVAL_REST"}]})
        self.assertEqual(slim("activities", act), {
            "activityId": 7, "activityType": {"typeKey": "running"},
            "splitSummaries": [{"splitType": "RWD_RUN"}, {"splitType": "INTERVAL_REST"}],
        })
        self.assertEqual(slim("sleep", {"sleepScores": {"overall": {"value": None}}}), {})
        self.assertIsNone(slim("hrv", None))

    def test_is_idempotent(self):
        once = slim("activities", raw(run(10.5, [25, 20, 15, 30, 10], ["INTERVAL_WARMUP"]), activityId=1))
        self.assertEqual(slim("activities", once), once)

    def test_api_output_is_unchanged_by_slimming(self):
        """The contract: KEEP covers every field api/metrics.py reads."""
        acts = [raw(run(8, [20, 70, 10, 0, 0]), startTimeLocal="2026-01-02 07:00:00", activityId=1),
                raw(dict(run(21.1, [0, 5, 30, 60, 5]), eventType={"typeKey": "race"}, activityName="Half", duration=5400),
                    startTimeLocal="2026-01-02 09:00:00", activityId=2),
                raw({"activityType": {"typeKey": "strength_training"}, "duration": 1800},
                    startTimeLocal="2026-01-03 18:00:00", activityId=3),
                # typed only by its splits (intervals), and only by its HR zones (tempo)
                raw(run(7, [30, 30, 39, 1, 0], ["INTERVAL_REST"]), startTimeLocal="2026-01-04 07:00:00", activityId=4),
                raw(run(10, [5, 15, 75, 5, 0]), startTimeLocal="2026-01-04 18:00:00", activityId=5)]
        full = json.loads(json.dumps(CACHE))
        full["profile"] = raw({"measurementSystem": "statute_us", "displayName": "me"})
        full["activities"] = {"2026-01-02": acts[:2], "2026-01-03": acts[2:3], "2026-01-04": acts[3:]}
        for source in ("sleep", "hrv", "summaries", "weight", "vo2max"):
            full[source] = {day: raw(v) if v else v for day, v in full[source].items()}
        slimmed = json.loads(json.dumps(full))
        slimmed["profile"] = slim("profile", slimmed["profile"])
        tidy(slimmed, date(2025, 12, 1))
        self.assertEqual(daily_metrics(slimmed, date(2026, 1, 1), date(2026, 1, 4)),
                         daily_metrics(full, date(2026, 1, 1), date(2026, 1, 4)))


class StoreTest(unittest.TestCase):
    def test_activities_are_stored_slim_in_start_order(self):
        cache = {"activities": {}}
        newest_first = [raw({"activityId": 2, "distance": 5000}, startTimeLocal="2026-01-02 18:00:00"),
                        raw({"activityId": 1, "distance": 3000}, startTimeLocal="2026-01-02 07:00:00")]
        store_activities(cache, date(2026, 1, 1), date(2026, 1, 2), newest_first)
        self.assertEqual(cache["activities"], {"2026-01-01": [], "2026-01-02": [{"activityId": 1, "distance": 3000},
                                                                                {"activityId": 2, "distance": 5000}]})

    def test_items_without_a_date_are_skipped(self):
        cache = {"sleep": {}}
        store_daily("sleep")(cache, date(2026, 1, 1), date(2026, 1, 1),
                             [{"calendarDate": None, "sleepTimeSeconds": None},
                              raw({"calendarDate": "2026-01-01", "sleepTimeSeconds": 100})])
        self.assertEqual(cache["sleep"], {"2026-01-01": {"sleepTimeSeconds": 100}})

    def test_a_day_keeps_its_first_weigh_in_with_body_fat_else_its_latest(self):
        cache, logs = {"weight": {}}, []
        store_weight(cache, date(2026, 1, 1), date(2026, 1, 4), [
            {"calendarDate": "2026-01-01", "weight": 72000, "bodyFat": None},
            {"calendarDate": "2026-01-01", "weight": 71800, "bodyFat": 18.1},  # the first complete one: kept
            {"calendarDate": "2026-01-01", "weight": 72300, "bodyFat": 18.4},
            {"calendarDate": "2026-01-01", "weight": 72500, "bodyFat": None},
            {"calendarDate": "2026-01-02", "weight": 72000, "bodyFat": None},
            {"calendarDate": "2026-01-02", "weight": 72200, "bodyFat": None},  # none complete: the latest
            {"calendarDate": None, "weight": None, "bodyFat": None},
        ], log=logs.append)
        self.assertEqual(cache["weight"], {"2026-01-01": {"weight": 71800, "bodyFat": 18.1},
                                           "2026-01-02": {"weight": 72200}, "2026-01-03": None, "2026-01-04": None})
        self.assertEqual(logs, [])  # nothing was there before

    def test_a_weigh_in_with_body_fat_is_kept_whatever_comes_in_later(self):
        full, logs = {"weight": 71800, "bodyFat": 18.1}, []
        cache = {"weight": {"2026-01-01": dict(full), "2026-01-02": {"weight": 72000}, "2026-01-03": dict(full)}}
        later = [{"calendarDate": "2026-01-01", "weight": 71800, "bodyFat": 18.1},
                 {"calendarDate": "2026-01-01", "weight": 73000, "bodyFat": None},
                 {"calendarDate": "2026-01-02", "weight": 72400, "bodyFat": 17.9},
                 {"calendarDate": "2026-01-03", "weight": 71800, "bodyFat": 18.1}]  # the same one again
        store_weight(cache, date(2026, 1, 1), date(2026, 1, 3), later, log=logs.append)
        self.assertEqual(cache["weight"], {"2026-01-01": full, "2026-01-02": {"weight": 72400, "bodyFat": 17.9},
                                           "2026-01-03": full})  # weight only, replaced
        self.assertEqual(logs, ["weight 2026-01-01: keeping 71.80 kg, 18.1% fat, ignoring 73.00 kg, no body fat "
                                "(the day already has weight and body fat)"])
        store_weight(cache, date(2026, 1, 1), date(2026, 1, 1), [], log=logs.append)  # gone from Garmin: kept too
        self.assertEqual(cache["weight"]["2026-01-01"], full)

    def test_tidy_drops_days_outside_the_window_and_converts_an_old_cache(self):
        cache = load_cache("/nonexistent/cache.json")
        cache["sleep"] = {"2020-12-31": raw({"sleepTimeSeconds": 1}), "null": {"calendarDate": None},
                          "2021-01-01": raw({"sleepTimeSeconds": 2}), "2021-01-02": None}
        cache["activities"] = {"2021-01-01": [raw({"activityId": 2}, startTimeLocal="2021-01-01 18:00:00"),
                                              raw({"activityId": 1}, startTimeLocal="2021-01-01 07:00:00")]}
        tidy(cache, date(2021, 1, 1))
        self.assertEqual(cache["sleep"], {"2021-01-01": {"sleepTimeSeconds": 2}, "2021-01-02": None})
        self.assertEqual(cache["activities"], {"2021-01-01": [{"activityId": 1}, {"activityId": 2}]})


class RetryTest(unittest.TestCase):
    def setUp(self):
        self.waits = []

    def call(self, failures, attempts=4):
        """with_retries over a function that raises each of `failures` in turn, then returns "ok"."""
        failures = list(failures)

        def fn():
            if failures:
                raise failures.pop(0)
            return "ok"

        return with_retries(fn, "GET x", log=lambda m: None, sleep=self.waits.append, attempts=attempts, base=10, cap=60)

    def test_transient_failures_back_off_exponentially(self):
        errors = [GarminError("x", 429), GarminError("x", 503), GarminError("network down")]
        self.assertEqual(self.call(errors), "ok")
        self.assertEqual(self.waits, [10, 20, 40])

    def test_backoff_is_capped_and_honours_retry_after(self):
        self.assertEqual(self.call([GarminError("x", 429, retry_after=45), GarminError("x", 500),
                                    GarminError("x", 500)], attempts=5), "ok")
        self.assertEqual(self.waits, [45, 20, 40])
        self.waits.clear()
        self.call([GarminError("x", 429, retry_after=3600)])
        self.assertEqual(self.waits, [60])

    def test_gives_up_after_the_last_attempt(self):
        with self.assertRaises(GarminError):
            self.call([GarminError("x", 500)] * 4)
        self.assertEqual(self.waits, [10, 20, 40])

    def test_client_errors_are_not_retried(self):
        for status in (400, 401, 403, 404):
            with self.assertRaises(GarminError):
                self.call([GarminError("x", status)])
        self.assertEqual(self.waits, [])
        with self.assertRaises(ValueError):  # nor are bugs
            with_retries(lambda: int("x"), "parse", log=lambda m: None, sleep=self.waits.append)

    def test_throttle_spaces_calls(self):
        now = [100.0]
        waits = []

        def sleep(s):
            waits.append(s)
            now[0] += s

        throttle = Throttle(2.0, sleep=sleep, clock=lambda: now[0])
        throttle.wait()  # first call: no wait
        now[0] += 0.5
        throttle.wait()  # 0.5s later: waits the remaining 1.5s
        now[0] += 5
        throttle.wait()  # long after: no wait
        self.assertEqual(waits, [1.5])


class ClientTest(unittest.TestCase):
    """The real client against a local server that answers each request from a script of (status, body)."""

    def serve(self, script):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def respond(self):
                seen.append((self.command, self.path))
                status, body = script.pop(0)
                data = json.dumps(body).encode() if not isinstance(body, str) else body.encode()
                self.send_response(status)
                if status == 429:
                    self.send_header("Retry-After", "7")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = respond

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patcher = mock.patch.object(client, "BASE_URL", f"http://127.0.0.1:{server.server_address[1]}")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_rate_limited_request_is_retried_after_retry_after(self):
        self.serve([(200, "tok"), (429, {}), (200, [{"calendarDate": "2026-01-01"}])])
        waits = []
        api = Garmin("key", log=lambda m: None, sleep=waits.append)
        self.assertIsNone(api.token)  # fetched on the first request
        self.assertEqual(api.sleep(date(2026, 1, 1), date(2026, 1, 1)), [{"calendarDate": "2026-01-01"}])
        self.assertEqual(api.token, "tok")
        self.assertEqual(len(self.seen), 3)
        self.assertIn(10, waits)  # max(first backoff, Retry-After 7)

    def test_vo2max_asks_for_running_only_and_returns_the_running_entries(self):
        generic = {"calendarDate": "2026-01-03", "vo2MaxPreciseValue": 54.2, "vo2MaxValue": 54.0,
                   "sport": "RUNNING", "subSport": "TRACK"}
        self.serve([(200, "tok"), (200, [{"generic": generic, "cycling": None}, {"generic": None, "cycling": None}])])
        api = Garmin("key", log=lambda m: None, sleep=lambda s: None)
        self.assertEqual(api.vo2max(date(2026, 1, 1), date(2026, 1, 31)), [generic])
        self.assertEqual(self.seen[1], ("GET", "/metrics-service/metrics/maxmet/daily/2026-01-01/2026-01-31?sport=RUNNING"))

    def test_weight_returns_every_reading_oldest_first(self):
        day = {"summaryDate": "2026-01-03", "allWeightMetrics": [
            {"timestampGMT": 2000, "weight": 72500.0, "bodyFat": None},
            {"timestampGMT": 1000, "weight": 71800.0, "bodyFat": 18.1, "bmi": 22.0}]}
        only_latest = {"summaryDate": "2026-01-04", "latestWeight": {"weight": 72000.0}}
        self.serve([(200, "tok"), (200, {"dailyWeightSummaries": [day, only_latest]})])
        api = Garmin("key", log=lambda m: None, sleep=lambda s: None)
        self.assertEqual(api.weight(date(2026, 1, 1), date(2026, 1, 31)), [
            {"calendarDate": "2026-01-03", "weight": 71800.0, "bodyFat": 18.1},
            {"calendarDate": "2026-01-03", "weight": 72500.0, "bodyFat": None},
            {"calendarDate": "2026-01-04", "weight": 72000.0, "bodyFat": None}])

    def test_client_error_fails_at_once(self):
        self.serve([(200, "tok"), (403, {"error": "forbidden"})])
        api = Garmin("key", log=lambda m: None, sleep=lambda s: None)
        with self.assertRaises(GarminError) as ctx:
            api.hrv(date(2026, 1, 1), date(2026, 1, 1))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(len(self.seen), 2)

    def test_token_is_reused_until_it_nearly_expires(self):
        now = [1000.0]
        token = jwt(exp=1000 + 24 * 3600)
        self.serve([(200, token), (200, {}), (200, {}), (200, "tok2"), (200, {})])
        api = Garmin("key", log=lambda m: None, sleep=lambda s: None, clock=lambda: now[0])
        api.hrv(date(2026, 1, 1), date(2026, 1, 1))
        now[0] += 23 * 3600  # an hour left: still in use
        api.hrv(date(2026, 1, 1), date(2026, 1, 1))
        now[0] += 3600 - client.TOKEN_MARGIN  # within the margin: a new one first
        api.hrv(date(2026, 1, 1), date(2026, 1, 1))
        self.assertEqual([m for m, _ in self.seen], ["POST", "GET", "GET", "POST", "GET"])
        self.assertEqual(api.token, "tok2")

    def test_a_rejected_token_is_replaced_and_the_request_retried(self):
        self.serve([(200, "tok"), (401, {}), (200, "tok2"), (200, {"hrvSummaries": [{"calendarDate": "2026-01-01"}]})])
        api = Garmin("key", log=lambda m: None, sleep=lambda s: None)
        self.assertEqual(api.hrv(date(2026, 1, 1), date(2026, 1, 1)), [{"calendarDate": "2026-01-01"}])
        self.assertEqual([m for m, _ in self.seen], ["POST", "GET", "POST", "GET"])

    def test_a_second_401_with_a_new_token_is_raised(self):
        self.serve([(200, "tok"), (401, {}), (200, "tok2"), (401, {})])
        api = Garmin("key", log=lambda m: None, sleep=lambda s: None)
        with self.assertRaises(GarminError) as ctx:
            api.hrv(date(2026, 1, 1), date(2026, 1, 1))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(len(self.seen), 4)


def jwt(**claims):
    """An unsigned token shaped like Garmin's (header.payload.signature), with these claims."""
    b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b64({'alg': 'RS256'})}.{b64(claims)}.sig"


class KeyRejectedTest(unittest.TestCase):
    serve = ClientTest.serve  # the local server, without rerunning ClientTest's own tests

    def test_a_refused_key_says_so(self):
        self.serve([(403, {"error": "forbidden"})])
        api = Garmin("key", log=lambda m: None, sleep=lambda s: None)
        with self.assertRaises(GarminError) as ctx:
            api.hrv(date(2026, 1, 1), date(2026, 1, 1))
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("may have expired or been revoked", str(ctx.exception))
        self.assertIn("token exchange failed: 403", str(ctx.exception))


class TokenExpiryTest(unittest.TestCase):
    def test_reads_the_jwt_exp_claim(self):
        self.assertEqual(token_expiry(jwt(exp=1796439442, iat=1796353042), now=0), 1796439442)

    def test_falls_back_to_24_hours_when_unreadable(self):
        for token in ("tok", "a.!!!.c", jwt(iat=5)):
            self.assertEqual(token_expiry(token, now=100), 100 + 24 * 3600)


class SyncTodayTest(unittest.TestCase):
    def test_today_and_stamps_are_in_local_time(self):  # tests/__init__.py sets TZ to UTC+8
        self.assertEqual(sync_today(datetime(2026, 12, 3, 15, 59, tzinfo=timezone.utc)), date(2026, 12, 3))
        self.assertEqual(sync_today(datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)), date(2026, 12, 4))
        self.assertEqual(stamp(1796353042), "2026-12-04T10:57:22+08:00")


class ChangedTest(unittest.TestCase):
    def test_sync_reports_each_fetched_source_and_whether_its_data_changed(self):
        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        start, end = date(2026, 1, 1), date(2026, 3, 1)
        self.assertEqual(sync(api, cache, start, end, log=lambda m: None),
                         {s: True for s in ("activities", "sleep", "hrv", "summaries", "weight", "vo2max")})
        cache["hrv"]["2026-03-01"] = {"lastNightAvg": 99}  # Garmin's 45 differs
        self.assertEqual(sync(api, cache, start, end, log=lambda m: None, due={"activities", "hrv"}),
                         {"activities": False, "hrv": True})

    def test_a_day_with_no_data_isnt_a_change(self):
        class Nothing(FakeGarmin):
            def weight(self, start, end):
                self.calls.append(("weight", start, end))
                return []

        cache = load_cache("/nonexistent/cache.json")
        fetched = sync(Nothing(), cache, date(2026, 1, 1), date(2026, 1, 5), log=lambda m: None)
        self.assertFalse(fetched["weight"])
        self.assertEqual(describe({"vo2max": False, "activities": True}), "activities (new data), vo2max")


class StatusTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = os.path.join(tmp.name, "garmin_cache.json")
        self.api = mock.Mock(token_issued=1796353042.0, token_expires=1796439442.0, token_rejected=None)

    def test_records_successes_failures_and_the_token(self):
        t0 = 1796353042  # 2026-12-04 10:57:22 at UTC+8
        record(self.cache, self.api, t0, fetched={"activities": True, "hrv": False})
        s = record(self.cache, self.api, t0 + 900, fetched={"activities": False})
        self.assertEqual(s["last_ok"], "2026-12-04T11:12:22+08:00")
        self.assertEqual(s["sources"]["activities"], {"fetched": "2026-12-04T11:12:22+08:00",
                                                      "changed": "2026-12-04T10:57:22+08:00"})
        self.assertEqual(s["sources"]["hrv"], {"fetched": "2026-12-04T10:57:22+08:00"})
        self.assertEqual(s["token"], {"issued": "2026-12-04T10:57:22+08:00", "expires": "2026-12-05T10:57:22+08:00"})

        record(self.cache, self.api, t0 + 1800, error="GarminError: GET /x failed: 503")
        s = record(self.cache, self.api, t0 + 2700, error="GarminError: GET /x failed: 502")
        self.assertEqual((s["failures_in_a_row"], s["failing_since"]), (2, "2026-12-04T11:27:22+08:00"))
        self.assertEqual(s["last_ok"], "2026-12-04T11:12:22+08:00")
        self.assertEqual(s["last_error"], {"at": "2026-12-04T11:42:22+08:00", "message": "GarminError: GET /x failed: 502"})

        s = record(self.cache, self.api, t0 + 3600, fetched={})
        self.assertEqual((s["failures_in_a_row"], s["failing_since"]), (0, None))
        self.assertIn("last_error", s)  # still there after recovering
        self.assertEqual(load_status(status_path(self.cache)), s)
        self.assertEqual(os.path.basename(status_path(self.cache)), "sync_status.json")

    def test_long_errors_keep_their_end(self):
        s = record(self.cache, self.api, 0, error="x" * 5000 + "the end")
        self.assertEqual(len(s["last_error"]["message"]), 1000)
        self.assertTrue(s["last_error"]["message"].endswith("the end"))


class DueTest(unittest.TestCase):
    def test_sources_not_due_only_fetch_missing_days_before_today(self):
        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        start, end = date(2026, 1, 1), date(2026, 3, 1)
        sync(api, cache, start, end, log=lambda m: None)
        del cache["sleep"]["2026-01-15"]
        del cache["hrv"]["2026-03-01"]  # today: waits until hrv is due
        api.calls.clear()
        sync(api, cache, start, end, log=lambda m: None, due={"activities"})
        self.assertEqual(sorted(api.calls), [("activities", date(2026, 2, 28), date(2026, 3, 1)),
                                             ("sleep", date(2026, 1, 15), date(2026, 1, 15))])
        self.assertEqual(api.profiles, 1)  # only the first sync: "profile" wasn't due

    def test_sources_not_in_only_are_not_fetched(self):
        api, cache = FakeGarmin(), load_cache("/nonexistent/cache.json")
        start, end = date(2026, 1, 1), date(2026, 3, 1)
        sync(api, cache, start, end, log=lambda m: None, due={"sleep"}, only={"sleep", "hrv"})
        self.assertEqual({c[0] for c in api.calls}, {"sleep", "hrv"})
        self.assertEqual(api.profiles, 1)  # none cached yet
        self.assertNotIn("2026-02-01", cache["activities"])


DAY = date(2026, 3, 10)


def at(hour, minute=0, day=DAY, second=0):
    """Epoch seconds of that local time."""
    return datetime(day.year, day.month, day.day, hour, minute, second).timestamp()


# Sleep, HRV and resting HR hourly from 08:00, weight from 10:05, the profile once a day; activities only on
# webhooks, and VO2 max only after new activities.
MORNINGS = {"SYNC_START": "08:00", "SYNC_START_WEIGHT": "10:05", "SYNC_INTERVAL_ACTIVITIES": "0",
        "SYNC_INTERVAL_VO2MAX": "0", "SYNC_INTERVAL_PROFILE": "1440"}
DAILY = {"sleep", "hrv", "summaries"}


class ReadPlanTest(unittest.TestCase):
    def test_every_hour_round_the_clock_by_default(self):
        plan = read_plan({})
        self.assertEqual(set(plan), {"activities", "sleep", "hrv", "summaries", "weight", "vo2max", "profile"})
        self.assertEqual(set(plan.values()), {(60, clock(0))})

    def test_overrides(self):
        plan = read_plan(dict(MORNINGS, SYNC_INTERVAL="30", SYNC_INTERVAL_WEIGHT="", OTHER="x"))
        self.assertEqual(plan["sleep"], (30, clock(8)))
        self.assertEqual(plan["weight"], (30, clock(10, 5)))  # empty: the default
        self.assertEqual(plan["activities"], (0, clock(8)))
        self.assertEqual(plan["profile"], (1440, clock(8)))
        self.assertIn("activities off, sleep every 30 min from 08:00", describe_plan(plan))

    def test_bad_values_name_the_variable(self):
        for env, message in (({"SYNC_INTERVAL": "-5"}, "SYNC_INTERVAL="), ({"SYNC_INTERVAL_HRV": "1441"}, "HRV"),
                             ({"SYNC_INTERVAL": "1h"}, "SYNC_INTERVAL="), ({"SYNC_START": "8"}, "SYNC_START="),
                             ({"SYNC_START_SLEEP": "25:00"}, "SLEEP"), ({"SYNC_INTERVAL_RHR": "60"}, "no such source")):
            with self.subTest(env=env), self.assertRaisesRegex(ValueError, message):
                read_plan(env)


class LatestSlotTest(unittest.TestCase):
    def test_every_interval_from_the_start_until_midnight(self):
        self.assertEqual(latest_slot(at(10, 30), 60, clock(8)), at(10))
        self.assertEqual(latest_slot(at(8), 60, clock(8)), at(8))
        self.assertEqual(latest_slot(at(7, 59), 60, clock(8)), at(23, day=DAY - timedelta(days=1)))
        self.assertEqual(latest_slot(at(23, 59), 90, clock(0)), at(22, 30))
        self.assertEqual(latest_slot(at(0, 10), 90, clock(0)), at(0))
        self.assertEqual(latest_slot(at(10, 6), 60, clock(10, 5)), at(10, 5))
        self.assertEqual(latest_slot(at(7), 1440, clock(8)), at(8, day=DAY - timedelta(days=1)))


class Later(FakeGarmin):
    """Today's sleep, HRV, resting HR and weight only show up once their name is in `ready`."""

    def __init__(self):
        super().__init__()
        self.ready = set()
        self.today = DAY

    def _daily(self, name, start, end, item):
        items = super()._daily(name, start, end, item)
        return [i for i in items if name in self.ready or name == "vo2max" or i["calendarDate"] != self.today.isoformat()]


class NewRuns(FakeGarmin):
    """A run every morning, plus `extra` more on the last day asked for."""

    def __init__(self):
        super().__init__()
        self.extra = 0

    def activities(self, start, end):
        runs = super().activities(start, end)
        return runs + [{"activityId": 100 + i, "startTimeLocal": f"{end.isoformat()} 1{i}:00:00", "distance": 3000,
                        "activityType": {"typeKey": "running"}} for i in range(self.extra)]


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "cache.json")

    def check(self, api, now, webhooks=None):
        """One check of the loop: what was due, syncing it if anything."""
        api.calls.clear()
        api.profiles = 0
        self.due = self.scheduler.due(now, webhooks)
        self.fetched, self.why, self.logs = {}, {}, []
        if self.due:
            self.fetched, self.why = self.scheduler.tick(self.path, api, now, self.due, webhooks, log=self.logs.append)
        return set(self.due)

    def test_by_default_everything_syncs_every_hour(self):
        self.scheduler = Scheduler(read_plan({}))
        api = FakeGarmin()
        everything = {"activities", "sleep", "hrv", "summaries", "weight", "vo2max", "profile"}
        self.assertEqual(self.check(api, at(3, 20)), everything)
        self.assertEqual(api.profiles, 1)
        self.assertEqual(self.check(api, at(3, 59)), set())
        self.assertEqual(self.check(api, at(4)), {"activities", "vo2max", "profile"})  # today's values are all in
        self.assertEqual(self.check(api, at(4, 30)), set())

    def test_start_times_and_sources_turned_off(self):
        self.scheduler = Scheduler(read_plan(MORNINGS))
        api = Later()
        self.assertEqual(self.check(api, at(3)), DAILY | {"weight", "profile"})  # the first: all that are on
        self.assertEqual({c[0] for c in api.calls}, DAILY | {"weight"})  # no activities or VO2 max
        for hour, minute in ((3, 30), (6, 0), (7, 59)):
            self.assertEqual(self.check(api, at(hour, minute)), set())
        self.assertEqual(self.check(api, at(8)), DAILY | {"profile"})
        self.assertIn(("sleep", DAY - timedelta(days=1), DAY), api.calls)  # today and yesterday
        self.assertEqual(self.check(api, at(8, 30)), set())
        self.assertEqual(self.check(api, at(9)), DAILY)
        self.assertEqual(self.check(api, at(10)), DAILY)
        self.assertEqual(self.check(api, at(10, 4, second=59)), set())
        self.assertEqual(self.check(api, at(10, 5)), {"weight"})
        self.assertEqual(self.check(api, at(11)), DAILY)
        self.assertEqual(self.check(api, at(11, 5)), {"weight"})
        self.assertEqual(self.check(api, at(23, 5)), DAILY | {"weight"})  # no values all day: hourly to the end
        tomorrow = DAY + timedelta(days=1)
        self.assertEqual(self.check(api, at(0, 30, day=tomorrow)), set())
        self.assertEqual(self.check(api, at(8, day=tomorrow)), DAILY | {"profile"})
        self.assertIn(("hrv", DAY, tomorrow), api.calls)

    def test_values_stop_for_the_day_once_today_has_one(self):
        self.scheduler = Scheduler(read_plan(dict(MORNINGS, SYNC_INTERVAL_PROFILE="60")))
        api = Later()
        self.check(api, at(3))
        self.assertEqual(self.check(api, at(8)), DAILY | {"profile"})
        api.ready |= {"sleep", "hrv"}
        self.assertEqual(self.check(api, at(9)), DAILY | {"profile"})
        self.assertEqual(self.check(api, at(10)), {"summaries", "profile"})  # sleep and HRV are in: done for today
        api.ready |= {"summaries", "weight"}
        self.assertEqual(self.check(api, at(10, 5)), {"weight"})
        self.assertEqual(self.check(api, at(11)), {"summaries", "profile"})
        self.assertEqual(self.check(api, at(12)), {"profile"})  # the profile isn't one of them
        tomorrow = DAY + timedelta(days=1)
        api.today, api.ready = tomorrow, set()
        self.assertEqual(self.check(api, at(8, day=tomorrow)), DAILY | {"profile"})  # a new day starts again
        self.assertIn(("hrv", DAY, tomorrow), api.calls)  # yesterday's final values come with it
        api.ready = set(DAILY)
        self.assertEqual(self.check(api, at(9, day=tomorrow)), DAILY | {"profile"})  # not weight: its day is done
        self.assertEqual(self.check(api, at(10, 5, day=tomorrow)), {"weight", "profile"})  # DAILY: done at 09:00
        self.assertIn(("weight", DAY, tomorrow), api.calls)

    def test_values_already_there_need_no_more_syncs_today(self):
        self.scheduler = Scheduler(read_plan(MORNINGS))
        api = Later()
        api.ready = DAILY | {"weight"}
        self.check(api, at(3))  # the first sync: today's values are already in
        self.assertEqual(self.check(api, at(8)), {"profile"})
        self.assertEqual(self.check(api, at(10, 5)), set())

    def test_weight_stops_for_the_day_only_once_it_has_body_fat(self):
        class NoFatYet(Later):
            fat = False

            def weight(self, start, end):
                return [dict(w, bodyFat=18.0 if self.fat else None) for w in super().weight(start, end)]

        self.scheduler = Scheduler(read_plan(MORNINGS))
        api, logs = NoFatYet(), []
        api.ready = DAILY | {"weight"}
        self.check(api, at(8))
        self.assertEqual(self.check(api, at(10, 5)), {"weight"})
        self.assertEqual(self.check(api, at(11, 5)), {"weight"})  # weight only: not done
        api.fat = True
        self.assertEqual(self.check(api, at(12, 5)), {"weight"})
        self.assertEqual(self.check(api, at(13, 5)), set())  # weight and body fat: done for today
        api.fat = False  # a later weigh-in without body fat, on a webhook
        due = self.scheduler.due(at(13, 10), {"weight": {"requested": "a"}})
        self.assertEqual(due, {"weight": "webhook"})
        self.scheduler.tick(self.path, api, at(13, 10), due, {"weight": {"requested": "a"}}, log=logs.append)
        self.assertEqual(load_cache(self.path)["weight"][DAY.isoformat()], {"weight": 72000, "bodyFat": 18.0})
        self.assertIn(f"weight {DAY}: keeping 72.00 kg, 18.0% fat, ignoring 72.00 kg, no body fat "
                      "(the day already has weight and body fat)", logs)

    def test_each_source_is_logged_with_why_it_was_fetched(self):
        self.scheduler = Scheduler(read_plan(dict(MORNINGS, SYNC_INTERVAL_ACTIVITIES="60")))
        api = NewRuns()
        self.check(api, at(7), {"activities": {"requested": "a"}})
        self.assertEqual(self.due["activities"], "startup and webhook")
        self.assertEqual(self.due["sleep"], "startup")
        self.assertIn("sleep: today's value is in; no more scheduled syncs until 08:00 tomorrow", self.logs)
        self.check(api, at(8, 30))
        self.assertEqual(describe(self.fetched, self.why), "activities (scheduled), profile (scheduled)")
        self.assertEqual(self.logs[-1], "[1/1] activities 2026-03-09 → 2026-03-10")  # no done notes again
        api.extra = 1
        self.check(api, at(8, 40), {"activities": {"requested": "b"}})
        self.assertEqual(describe(self.fetched, self.why),
                         "activities (webhook, new data), vo2max (after new activities)")  # VO2 max unchanged
        api.extra = 0
        self.check(api, at(9), {"activities": {"requested": "c"}})
        self.assertEqual(self.why["activities"], "scheduled and webhook")
        with locked(self.path):
            cache = load_cache(self.path)
            del cache["hrv"]["2026-03-01"]  # a past day gone from the cache
            save_cache(self.path, cache)
        self.check(api, at(9, 10), {"weight": {"requested": "d"}})
        self.assertEqual(describe(self.fetched, self.why), "hrv (backfill, new data), weight (webhook)")

    def test_a_missed_time_is_caught_up_once(self):
        self.scheduler = Scheduler(read_plan(MORNINGS))
        api = FakeGarmin()
        self.check(api, at(23, 30, day=DAY - timedelta(days=1)))
        self.assertEqual(self.check(api, at(9, 40)), DAILY | {"profile"})  # 08:00 and 09:00, at once
        self.assertEqual(self.check(api, at(9, 50)), set())

    def test_a_webhook_fetches_activities_even_when_off_and_vo2max_follows_new_data(self):
        self.scheduler = Scheduler(read_plan(MORNINGS))
        api = NewRuns()
        self.check(api, at(20))
        self.assertEqual(self.check(api, at(20, 2)), set())
        api.extra = 1
        self.assertEqual(self.check(api, at(20, 3), {"activities": {"requested": "a"}}), {"activities"})
        self.assertEqual(set(self.fetched), {"activities", "vo2max"})  # new data: VO2 max too, though it's off
        self.assertEqual({c[0] for c in api.calls}, {"activities", "vo2max"})
        self.assertEqual(self.check(api, at(20, 4), {"activities": {"requested": "a"}}), set())  # already handled

    def test_each_webhook_fetches_once_with_no_follow_up(self):
        self.scheduler = Scheduler(read_plan({"SYNC_INTERVAL": "0"}))
        api = NewRuns()
        self.assertEqual(self.check(api, at(20)), set())  # everything off: nothing to do
        t = at(21)
        self.assertEqual(self.check(api, t, {"activities": {"requested": "a"}}), {"activities"})  # the backfill: new data
        self.assertEqual(self.check(api, t + 100, {"activities": {"requested": "b"}}), {"activities"})
        self.assertEqual(self.fetched, {"activities": False})  # nothing new...
        for later in (160, 220, 700, 3600):
            self.assertEqual(self.check(api, t + later, {"activities": {"requested": "b"}}), set())  # ...and no fetching again
        self.assertEqual(self.check(api, t + 3700, {"activities": {"requested": "c"}}), {"activities"})  # until the next webhook

    def test_a_webhook_before_the_first_sync_is_answered_by_it(self):
        self.scheduler = Scheduler(read_plan(MORNINGS))
        api = FakeGarmin()
        self.assertEqual(self.check(api, at(20), {"activities": {"requested": "a"}}), DAILY | {"weight", "profile", "activities"})
        self.assertEqual(self.check(api, at(20, 1), {"activities": {"requested": "a"}}), set())

    def test_the_weight_webhook_fetches_weight_even_once_today_has_a_value(self):
        self.scheduler = Scheduler(read_plan(dict(MORNINGS, SYNC_INTERVAL_WEIGHT="0")))
        api = Later()
        api.ready = DAILY | {"weight"}
        self.check(api, at(8))
        self.assertEqual(self.check(api, at(9)), set())  # weight is off, and the rest are in for today
        hooks = {"weight": {"requested": "a"}}
        self.assertEqual(self.check(api, at(9, 1), hooks), {"weight"})
        self.assertEqual(set(self.fetched), {"weight"})  # the backfill (weight is off); no VO2 max: that's activities'
        self.assertEqual(self.check(api, at(9, 2), hooks), set())  # already handled
        hooks = {"weight": {"requested": "a"}, "activities": {"requested": "b"}}
        self.assertEqual(self.check(api, at(9, 3), hooks), {"activities"})  # each source's webhooks are its own
        hooks = {"weight": {"requested": "c"}, "activities": {"requested": "d"}}
        self.assertEqual(self.check(api, at(9, 4), hooks), {"weight", "activities"})
        self.assertIn(("weight", DAY - timedelta(days=1), DAY), api.calls)  # today and yesterday
        self.assertEqual(self.check(api, at(9, 5), hooks), set())


class RunForeverTest(unittest.TestCase):
    def test_syncs_when_due_pauses_after_a_failure_and_answers_webhooks(self):
        clock_, logs = [at(7, 59)], []

        class FailsOnce(Later):
            failed = False

            def sleep(self, start, end):
                if end == DAY and not FailsOnce.failed and clock_[0] >= at(8):
                    FailsOnce.failed = True
                    raise GarminError("sleep failed: 503", 503)
                return super().sleep(start, end)

        api = FailsOnce()
        api.ready = {"hrv", "summaries", "weight"}  # today's sleep isn't in yet
        inbox = Inbox()
        with tempfile.TemporaryDirectory() as tmp:
            cache = os.path.join(tmp, "cache.json")

            def wait(seconds):
                clock_[0] += seconds
                if clock_[0] == at(8, 20):  # a webhook arrives
                    inbox.post("activities")
                if clock_[0] == at(8, 25):  # and another, for both
                    inbox.post("activities")
                    inbox.post("weight")

            run_forever(cache, api, read_plan(MORNINGS), every=60, inbox=inbox, log=logs.append,
                        wall=lambda: clock_[0], wait=wait, checks=47)  # to 08:45
            status = load_status(status_path(cache))
        syncs = [line for line in logs if line.startswith(("sync ok", "sync failed", "trying again"))]
        self.assertEqual(syncs[0], "sync ok: fetched hrv (startup, new data), profile (startup), "
                                   "sleep (startup, new data), summaries (startup, new data), "
                                   "weight (startup, new data)")  # 07:59: all that are on
        self.assertTrue(syncs[1].startswith("sync failed:"))  # 08:00
        self.assertEqual(syncs[2], "trying again in 5 minutes")
        self.assertEqual(syncs[3], "sync ok: fetched profile (scheduled), sleep (scheduled)")  # 08:05; HRV and
        # resting HR were in at 07:59
        self.assertEqual(syncs[4], "sync ok: fetched activities (webhook, new data), "
                                   "vo2max (after new activities, new data)")  # 08:20
        self.assertEqual(syncs[5], "sync ok: fetched activities (webhook), weight (webhook)")  # 08:25
        self.assertEqual(len(syncs), 6)
        done = [line for line in logs if line.endswith("tomorrow")]
        self.assertEqual(done, ["hrv: today's value is in; no more scheduled syncs until 08:00 tomorrow",
                                "summaries: today's value is in; no more scheduled syncs until 08:00 tomorrow",
                                "weight: today's weigh-in has weight and body fat; later readings are ignored; "
                                "no more scheduled syncs until 10:05 tomorrow"])  # each once, at 07:59
        self.assertEqual(status["webhooks"]["activities"]["synced"], "2026-03-10T08:25:00+08:00")
        self.assertFalse(status["webhooks"]["activities"]["new_data"])
        self.assertEqual(status["webhooks"]["weight"]["synced"], "2026-03-10T08:25:00+08:00")
        self.assertFalse(status["webhooks"]["weight"]["new_data"])
        self.assertEqual(status["failures_in_a_row"], 0)
        self.assertIn("sleep failed: 503", status["last_error"]["message"])
        self.assertEqual(status["last_check"], "2026-03-10T08:45:00+08:00")  # idle heartbeats, every 10 minutes
        self.assertEqual(status["last_ok"], "2026-03-10T08:25:00+08:00")


class WebhookTest(unittest.TestCase):
    def setUp(self):
        self.inbox, self.logs = Inbox(), []
        server = serve(self.inbox, "s3cret", 0, host="127.0.0.1", log=self.logs.append)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def post(self, body, secret=None, path="/webhooks/activities"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method="POST",
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {secret}"} if secret else {})})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_a_post_wakes_the_loop_whatever_its_body(self):
        self.assertEqual(self.post({"x": 1})[0], 401)  # no token
        self.assertEqual(self.post({"x": 1}, secret="wrong")[0], 401)
        self.assertEqual(self.inbox.latest(), {})

        woke = threading.Event()
        waiter = threading.Thread(target=lambda: (self.inbox.wait(30), woke.set()))
        waiter.start()
        status, body = self.post({"anything": ["at", "all"]}, secret="s3cret")
        self.assertEqual((status, body["queued"]), (202, True))
        waiter.join(5)
        self.assertTrue(woke.is_set())  # well before the 30 seconds
        self.assertEqual(self.inbox.latest(), {"activities": {"requested": body["requested"]}})
        self.assertEqual(self.logs, ["webhook: fetching activities"])
        status, weight = self.post({}, secret="s3cret", path="/webhooks/weight")
        self.assertEqual(status, 202)
        self.assertEqual(self.inbox.latest(), {"activities": {"requested": body["requested"]},
                                               "weight": {"requested": weight["requested"]}})
        self.assertEqual(self.logs[-1], "webhook: fetching weight")
        for other in (b"", b"not json", [1, 2]):  # the body doesn't matter
            again = self.post(other, secret="s3cret")
            self.assertEqual(again[0], 202)
            self.assertNotEqual(again[1]["requested"], body["requested"])  # each webhook is a new request

    def test_other_paths_and_big_bodies_are_refused(self):
        for path in ("/api/days", "/webhooks/sleep", "/webhooks/", "/webhooks", "/weight"):
            self.assertEqual(self.post({"x": 1}, secret="s3cret", path=path)[0], 404)
        self.assertEqual(self.post({"pad": "x" * 70000}, secret="s3cret")[0], 413)
        self.assertEqual(self.inbox.latest(), {})


if __name__ == "__main__":
    unittest.main()
