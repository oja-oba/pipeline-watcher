"""Recurrence rules for schedules, small on purpose (no cron library needed yet).

    daily@08:00   every day at 08:00 in WATCHER_TIMEZONE (default Europe/Lisbon)
    every:30m     every 30 minutes      every:2h   every 2 hours

All due times are stored in UTC; only the daily rule needs a time zone, so 08:00 stays
08:00 across summer and winter time.
"""

import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

EVERY = re.compile(r"^every:(\d+)([mh])$")
DAILY = re.compile(r"^daily@([01]\d|2[0-3]):([0-5]\d)$")


def local_tz() -> ZoneInfo:
    return ZoneInfo(os.getenv("WATCHER_TIMEZONE", "Europe/Lisbon"))


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate(rule: str) -> None:
    if not (EVERY.match(rule) or DAILY.match(rule)):
        raise ValueError(f"unknown recurrence '{rule}': use 'daily@HH:MM' or 'every:<n>m' / 'every:<n>h'")


def next_occurrence(rule: str, after: datetime) -> datetime:
    """The first occurrence strictly after `after` (an aware datetime)."""
    validate(rule)
    if m := EVERY.match(rule):
        amount = int(m.group(1))
        step = timedelta(minutes=amount) if m.group(2) == "m" else timedelta(hours=amount)
        return after + step
    m = DAILY.match(rule)
    local = after.astimezone(local_tz())
    candidate = local.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    if candidate <= local:
        candidate = (candidate + timedelta(days=1)).replace(hour=int(m.group(1)), minute=int(m.group(2)))
    return candidate.astimezone(timezone.utc)
