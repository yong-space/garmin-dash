"""The sync loop: one long-running process that fetches each source from Garmin on its own schedule.

    python3 -m sync --loop

Each source syncs every SYNC_INTERVAL minutes (default 60; 0 turns its scheduled sync off), on the clock from
SYNC_START (HH:MM, default 00:00) each day, until midnight: with 60 and 08:00, at 08:00, 09:00, ... 23:00. Either can
be overridden per source with SYNC_INTERVAL_<SOURCE> and SYNC_START_<SOURCE>, for SOURCES (SUMMARIES is the daily
summaries, which hold resting HR). Times are local (times.py). Read by read_plan().

The first check after starting syncs every source whose interval isn't 0. Sleep, HRV, daily summaries and weight
(DAILY_VALUES) stop for the day once today has a value (for weight, one with both weight and body fat): they sync on
schedule until it shows up, then not again until their first time tomorrow. Besides the schedule:

  - activities and weight: fetched once, at once, each time their webhook is posted to (webhook.py), whatever their
    SYNC_INTERVAL is, so with webhooks it can be 0; weight's webhook fetches it even once today's value is in (a
    later weigh-in: backfill.store_weight keeps the day's first with both weight and body fat, ignoring the rest);
  - VO2 max: refreshed whenever an activities fetch brings new data (Garmin updates it after a run), whatever
    SYNC_INTERVAL_VO2MAX is.

A source that is fetched refetches today and yesterday (REFRESH_DAYS), so a day's first fetch also picks up
yesterday's final values. Days before today missing from the cache are fetched with any sync, for every source whose
interval isn't 0, so deleting the cache or adding a source backfills at the next one.

The token is reused across syncs (see client.Garmin). A failed sync is logged and noted in the status file, and
nothing is tried for FAILURE_PAUSE seconds; then whatever is still due is retried. While idle, the loop notes a
heartbeat in the status file every HEARTBEAT seconds, so a loop that has stopped shows as stale (api/server.py).
"""

import time
import traceback
from datetime import timedelta, time as clock

from .backfill import complete, history_start, sync
from .cache import load_cache, locked, save_cache
from .status import heartbeat, record
from .times import local

SOURCES = ("activities", "sleep", "hrv", "summaries", "weight", "vo2max", "profile")
DAILY_VALUES = ("sleep", "hrv", "summaries", "weight")  # one value a day: no more syncs that day once it's in
# (weight: once it has body fat too)
DEFAULT_INTERVAL = 60  # minutes
DEFAULT_START = clock(0)
CHECK_SECONDS = 30  # how often the loop checks (in memory, no Garmin request) whether anything is due
FAILURE_PAUSE = 300  # seconds to wait after a failed sync before trying again
HEARTBEAT = 600  # seconds between the idle loop's heartbeats in the status file


def read_plan(env):
    """{source: (interval in minutes, start time)} for SOURCES, from SYNC_INTERVAL, SYNC_START and their
    per-source overrides in `env` (os.environ). Raises ValueError, naming the variable, for a bad value or an
    override for a source that doesn't exist."""
    def interval(name, default):
        value = env.get(name, "").strip()
        if not value:
            return default
        if not value.isdigit() or int(value) > 1440:
            raise ValueError(f"{name}={value!r}: expected minutes from 0 (off) to 1440 (once a day)")
        return int(value)

    def start(name, default):
        value = env.get(name, "").strip()
        if not value:
            return default
        try:
            hour, minute = value.split(":")
            return clock(int(hour), int(minute))
        except ValueError:
            raise ValueError(f"{name}={value!r}: expected a time of day, HH:MM") from None

    for name in env:
        for prefix in ("SYNC_INTERVAL_", "SYNC_START_"):
            if name.startswith(prefix) and name[len(prefix):].lower() not in SOURCES:
                raise ValueError(f"{name}: no such source (sources: {', '.join(s.upper() for s in SOURCES)})")
    every, first = interval("SYNC_INTERVAL", DEFAULT_INTERVAL), start("SYNC_START", DEFAULT_START)
    return {s: (interval(f"SYNC_INTERVAL_{s.upper()}", every), start(f"SYNC_START_{s.upper()}", first))
            for s in SOURCES}


def describe_plan(plan):
    """The plan, for the log: "activities off, sleep every 60 min from 08:00, ..."."""
    return ", ".join(f"{s} off" if minutes == 0 else f"{s} every {minutes} min from {first:%H:%M}"
                     for s, (minutes, first) in plan.items())


def latest_slot(now, minutes, first):
    """Epoch of the latest scheduled time at or before `now` (epoch): today's or, before today's first, yesterday's
    last. Scheduled times run every `minutes` from `first` until midnight."""
    wall = local(now)
    midnight = wall.replace(hour=0, minute=0, second=0, microsecond=0)
    for day, until in ((midnight, wall), (midnight - timedelta(days=1), midnight - timedelta(microseconds=1))):
        begins = day.replace(hour=first.hour, minute=first.minute)
        if begins <= until:
            step = timedelta(minutes=minutes)
            return (begins + (until - begins) // step * step).timestamp()
    return None


class Scheduler:
    """Decides what each check fetches, from `plan` (read_plan). Its state lives in memory, so a restarted process
    starts with a full sync. Webhooks come as {source: {"requested": unique time}}, as webhook.Inbox keeps the
    latest for each source."""

    def __init__(self, plan):
        self.plan = plan
        self.enabled = {s for s, (minutes, _) in plan.items() if minutes}
        self.started = False
        self.tried = {}  # source -> epoch of its last fetch
        self.done = {}  # source in DAILY_VALUES -> the last day whose value it got
        self.handled = {}  # source -> `requested` of the last webhook acted on

    def new_webhooks(self, webhooks):
        """The webhooks in `webhooks` ({source: webhook}, or None) not acted on yet."""
        return {s: w for s, w in (webhooks or {}).items() if w["requested"] != self.handled.get(s)}

    def due(self, now, webhooks=None):
        """The sources (and "profile") a sync at `now` (epoch) should refresh, given the latest webhooks, each with
        why, for the log: {source: "startup" | "scheduled" | "webhook" | "... and webhook"}; empty when nothing is
        due."""
        if not self.started:
            due = dict.fromkeys(self.enabled, "startup")
        else:
            due = {}
            for source in self.enabled:
                slot = latest_slot(now, *self.plan[source])
                if slot is None or self.done.get(source) == local(slot).date():  # that day's value is in
                    continue
                if self.tried.get(source, float("-inf")) < slot:
                    due[source] = "scheduled"
        for source in self.new_webhooks(webhooks):  # whether or not today's value is in
            due[source] = f"{due[source]} and webhook" if source in due else "webhook"
        return due

    def tick(self, cache_path, api, now, due, webhooks=None, log=print):
        """One sync of `due` (as due() returned it, not empty), then VO2 max if the activities brought new data.
        Returns ({source: changed} for each source fetched (see backfill.sync), {source: why} for each source
        fetched or due, for describe()). Raises on failure."""
        today = local(now).date()
        why = dict(due)
        with locked(cache_path):
            cache = load_cache(cache_path)
            save = lambda: save_cache(cache_path, cache)  # noqa: E731
            only = self.enabled | set(due)
            fetched = sync(api, cache, history_start(today), today, log=log, save=save, due=set(due), only=only)
            if "vo2max" not in due and fetched.get("activities"):
                log("new activity data: refreshing VO2 max")
                fetched.update(sync(api, cache, history_start(today), today, log=log, save=save, due={"vo2max"},
                                    only=only | {"vo2max"}))
                why["vo2max"] = "after new activities"
            for source in DAILY_VALUES:
                value = cache[source].get(today.isoformat())  # slimmed: no value is null or {}
                if value and (source != "weight" or complete(value)) and self.done.get(source) != today:
                    self.done[source] = today
                    self._note_done(source, log)
        for source in fetched:
            why.setdefault(source, "backfill")  # days before today missing from the cache
        refreshed = set(due) | set(fetched)
        for source in refreshed:
            self.tried[source] = now
        for source, webhook in self.new_webhooks(webhooks).items():
            if source in refreshed:
                self.handled[source] = webhook["requested"]
        self.started = True
        return fetched, why

    def _note_done(self, source, log):
        """Log that today's value for `source` is in: no more scheduled syncs today, if it has a schedule."""
        if source == "weight":
            note = "weight: today's weigh-in has weight and body fat; later readings are ignored"
        elif source in self.enabled:
            note = f"{source}: today's value is in"
        else:
            return
        if source in self.enabled:
            note += f"; no more scheduled syncs until {self.plan[source][1]:%H:%M} tomorrow"
        log(note)


def describe(fetched, why=None):
    """The sources a sync fetched, for the log: "activities (new data), vo2max"; with `why` ({source: reason}, as
    Scheduler.tick returns it), each with its reason, and "profile" too if it was due:
    "activities (webhook, new data), profile (scheduled), vo2max (after new activities)"."""
    if why is None:
        return ", ".join(f"{s} (new data)" if changed else s for s, changed in sorted(fetched.items())) or "nothing"
    sources = sorted(set(fetched) | ({"profile"} & set(why)))
    return ", ".join(f"{s} ({why[s]}{', new data' if fetched.get(s) else ''})" for s in sources) or "nothing"


def run_forever(cache_path, api, plan, every=CHECK_SECONDS, inbox=None, log=print, wall=time.time, wait=None,
                checks=None):
    """Check every `every` seconds, and whenever `inbox` (a webhook.Inbox, if webhooks are on) gets a webhook,
    whether anything in `plan` (read_plan) is due, and sync it. `wait` sleeps between checks (default: the inbox's,
    else time.sleep); `checks` stops after that many (for tests); None runs forever."""
    wait = wait or (inbox.wait if inbox else time.sleep)
    scheduler = Scheduler(plan)
    quiet_until = last_note = float("-inf")
    while checks is None or checks > 0:
        now = wall()
        latest = inbox.latest() if inbox else None
        due = scheduler.due(now, latest) if now >= quiet_until else {}
        if due:
            webhooks = scheduler.new_webhooks(latest)
            try:
                fetched, why = scheduler.tick(cache_path, api, now, due, latest, log=log)
            except Exception as e:
                log("sync failed:\n" + traceback.format_exc().rstrip())
                status = _record(cache_path, api, now, log, error=f"{type(e).__name__}: {e}")
                if status and status["failures_in_a_row"] > 1:
                    log(f"{status['failures_in_a_row']} syncs in a row have failed, since {status['failing_since']}")
                log(f"trying again in {FAILURE_PAUSE // 60} minutes")
                quiet_until = now + FAILURE_PAUSE
            else:
                log(f"sync ok: fetched {describe(fetched, why)}")
                _record(cache_path, api, now, log, fetched=fetched, webhooks=webhooks)
            last_note = now
        elif now - last_note >= HEARTBEAT:
            try:
                heartbeat(cache_path, now)
            except Exception:
                log("couldn't update the sync status file:\n" + traceback.format_exc().rstrip())
            last_note = now
        if checks is not None:
            checks -= 1
        wait(every)


def _record(cache_path, api, now, log, **outcome):
    """record(), logging (not raising) a failure to write the status file: that mustn't stop the sync."""
    try:
        return record(cache_path, api, now, **outcome)
    except Exception:
        log("couldn't update the sync status file:\n" + traceback.format_exc().rstrip())
        return None
