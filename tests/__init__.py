import os
import time

# The sync works in local time (sync/times.py): pin it, so the tests' times mean the same everywhere. A POSIX zone
# string needs no zone files: UTC+8 with no daylight saving (POSIX writes the offset west of UTC, hence -8).
os.environ["TZ"] = "TEST-8"
time.tzset()
