"""The sync's clock: dates, schedules and log times in the machine's local time zone (TZ, or /etc/localtime).

In a container that is UTC unless set: give the pod TZ (e.g. Europe/London; the image has the zone files). "Today"
for the sync, and every SYNC_START time, follows it.
"""

import time
from datetime import date, datetime


def local(epoch=None):
    """Epoch seconds (default now) as a naive local datetime. Its .timestamp() maps back through the local zone, so
    arithmetic on it follows the clock on the wall, daylight saving included."""
    return datetime.fromtimestamp(time.time() if epoch is None else epoch)


def sync_today(now=None):
    """Today's local date; `now` is an aware datetime (default: the current time)."""
    return now.astimezone().date() if now else date.today()


def stamp(epoch=None):
    """Epoch seconds (default now) as an ISO local time with its offset, to the second: "2026-12-04T10:57:22+08:00"."""
    return local(epoch).astimezone().isoformat(timespec="seconds")
