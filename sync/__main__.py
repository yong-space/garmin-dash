"""Sync once: fetch what's missing from Garmin into the cache file, then exit (non-zero on failure). Or, with
--loop, keep syncing on a schedule (see schedule.py).

    python3 -m sync [--cache garmin_cache.json] [--refetch-activities START [END]] [--refetch-weight START [END]]
    python3 -m sync [--cache garmin_cache.json] --loop [--webhook-port PORT]

A one-off sync refreshes every source, whatever the schedule says. --refetch-activities and --refetch-weight fetch
that source from START to END (inclusive; END defaults to START) again, replacing what's cached, e.g. after editing
an activity or deleting a weigh-in in Garmin Connect. --loop runs until stopped, syncing each source as SYNC_INTERVAL,
SYNC_START and their per-source overrides say (schedule.read_plan); with --webhook-port and SYNC_WEBHOOK_SECRET set,
it also listens on PORT for the activities and weight webhooks, which wake it at once (webhook.py). Dates, schedules
and log times are local (times.py). Every sync, one-off or a tick, is noted in sync_status.json beside the cache
(status.py).
"""

import argparse
import os
import sys
import time
import traceback
from datetime import date

from .backfill import history_start, refresh, sync_today
from .client import Garmin, read_api_key
from .schedule import describe, describe_plan, read_plan, run_forever
from .status import record
from .times import stamp
from .webhook import SOURCES as WEBHOOKS, Inbox, serve

REFETCHABLE = ("activities", "weight")  # sources with a --refetch-SOURCE flag


def parse_date(s):
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {s!r}")


def main():
    ap = argparse.ArgumentParser(prog="python3 -m sync", description="Fetch Garmin data into the cache file.")
    ap.add_argument("--cache", default="garmin_cache.json")
    for source in REFETCHABLE:
        ap.add_argument(f"--refetch-{source}", nargs="+", metavar=("START", "END"), type=parse_date,
                        help=f"fetch the {source} from START to END (default START), YYYY-MM-DD, again")
    ap.add_argument("--loop", action="store_true",
                    help="keep running, syncing each source on its schedule (SYNC_INTERVAL, SYNC_START; sync/schedule.py)")
    ap.add_argument("--webhook-port", type=int, metavar="PORT",
                    help="with --loop and SYNC_WEBHOOK_SECRET: listen on PORT for the activities and weight webhooks")
    args = ap.parse_args()
    today = sync_today()
    refetch = {}
    for source in REFETCHABLE:
        dates = getattr(args, f"refetch_{source}")
        if not dates:
            continue
        flag = f"--refetch-{source}"
        if len(dates) > 2:
            ap.error(f"{flag} takes START and an optional END")
        first, last = dates[0], dates[-1]
        if first > last:
            ap.error(f"{flag}: END is before START")
        if last > today or first < history_start(today):
            ap.error(f"{flag}: dates must be from {history_start(today)} to {today}")
        refetch[source] = (first, last)
    if args.loop and refetch:
        ap.error("--loop takes no --refetch flags")
    plan = None
    if args.loop:
        try:
            plan = read_plan(os.environ)
        except ValueError as e:
            ap.error(str(e))

    def log(message):
        print(f"{stamp()} {message}", flush=True)

    try:
        api = Garmin(read_api_key(), log=log)  # the token is fetched on the first request
    except Exception:
        log("sync failed: no API key (GARMIN_PERSONAL_API_KEY, or the garmin-key secret via kubectl):\n"
            + traceback.format_exc().rstrip())
        sys.exit(1)
    if args.loop:
        inbox, secret = None, os.environ.get("SYNC_WEBHOOK_SECRET")
        if args.webhook_port and secret:
            inbox = Inbox()
            serve(inbox, secret, args.webhook_port, log=log)
        hooks = f"webhooks on port {args.webhook_port} ({', '.join(WEBHOOKS)})" if inbox else "webhooks off"
        log(f"sync loop started: {describe_plan(plan)}; {hooks}")
        run_forever(args.cache, api, plan, inbox=inbox, log=log)
    try:
        fetched = refresh(args.cache, api, today, log=log, refetch=refetch)
    except Exception as e:
        log("sync failed:\n" + traceback.format_exc().rstrip())
        record(args.cache, api, time.time(), error=f"{type(e).__name__}: {e}")
        sys.exit(1)
    record(args.cache, api, time.time(), fetched=fetched)
    log(f"sync ok: fetched {describe(fetched)}")


if __name__ == "__main__":
    main()
