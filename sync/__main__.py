"""Sync once: fetch what's missing from Garmin into the cache file, then exit (non-zero on failure).

    python3 -m sync [--cache garmin_cache.json] [--refetch-activities START [END]] [--refetch-weight START [END]]

Run it on a schedule (the k8s container runs it in a loop every REFRESH_SECONDS). --refetch-activities and
--refetch-weight fetch that source from START to END (inclusive; END defaults to START) again, replacing what's
cached, e.g. after editing an activity or deleting a weigh-in in Garmin Connect.
"""

import argparse
import sys
import traceback
from datetime import date

from .backfill import history_start, refresh
from .client import Garmin, read_api_key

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
    args = ap.parse_args()
    today = date.today()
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

    log = lambda m: print(m, flush=True)
    try:
        refresh(args.cache, Garmin(read_api_key(), log=log), today, log=log, refetch=refetch)
    except Exception:
        log("sync failed:\n" + traceback.format_exc())
        sys.exit(1)
    log("sync ok")


if __name__ == "__main__":
    main()
