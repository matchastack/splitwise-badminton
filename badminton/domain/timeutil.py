"""Singapore time helpers (NFR-7). Singapore has no daylight saving, so a fixed
UTC+8 offset is exact and avoids depending on the system's timezone database.

Timestamps are stored as aware UTC datetimes; everything shown to users is SGT.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta, timezone

SGT = timezone(timedelta(hours=8), "SGT")

MAX_SESSION_MINUTES = 6 * 60
_HOURS_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)?$", re.IGNORECASE)
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def utc_now() -> datetime:
    """The only place that reads the clock; everything else takes ``now`` as an argument."""
    return datetime.now(UTC)


def to_sgt(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("expected a timezone-aware datetime")
    return moment.astimezone(SGT)


def sgt_date(moment: datetime) -> date:
    return to_sgt(moment).date()


def at_sgt(day: date, hour: int, minute: int = 0) -> datetime:
    """``day`` at ``hour:minute`` Singapore time."""
    return datetime.combine(day, time(hour, minute), tzinfo=SGT)


# Scheduled posts ------------------------------------------------------------

# The tick's posts that are due by date (attendance cards and reminders) wait until this
# hour each day, so a scheduler that runs more often than daily doesn't send them just
# after midnight. The Vercel cron in vercel.json (0 2 * * * UTC) runs in the same hour.
DAILY_POST_HOUR = 10


def is_daily_post_time(moment: datetime) -> bool:
    """Whether the tick may post at ``moment``: from 10:00 SGT each day."""
    return to_sgt(moment).hour >= DAILY_POST_HOUR


# Attendance reminder timing (FR-ATT-4) --------------------------------------


def reminder_date(session_start: datetime, days_before: int) -> date:
    return sgt_date(session_start) - timedelta(days=days_before)


def is_reminder_due(session_start: datetime, now: datetime, days_before: int) -> bool:
    """Due from the SGT calendar date ``days_before`` the session, so a missed run catches up."""
    return sgt_date(now) >= reminder_date(session_start, days_before)


# Formatting -----------------------------------------------------------------


def fmt_date(day: date) -> str:
    """``Sun 4 Oct``."""
    return f"{_WEEKDAYS[day.weekday()]} {day.day} {_MONTHS[day.month - 1]}"


def fmt_time(moment: datetime) -> str:
    """``11:00`` in SGT."""
    return to_sgt(moment).strftime("%H:%M")


def fmt_session(start: datetime, end: datetime) -> str:
    """``Sun 4 Oct, 11:00–13:00`` in SGT."""
    return f"{fmt_date(sgt_date(start))}, {fmt_time(start)}–{fmt_time(end)}"


def minutes_between(start: datetime, end: datetime) -> int:
    return int((end - start).total_seconds() // 60)


def fmt_hours(minutes: int) -> str:
    """``120`` -> ``2h``, ``90`` -> ``1.5h``."""
    hours = minutes / 60
    return f"{hours:g}h"


def parse_hours(text: str) -> int:
    """Parse a typed duration into minutes: ``3``, ``1.5``, ``2h`` or ``2 hours``.

    Durations are in 0.5-hour steps, up to 6 hours (FR-BK-5).
    """
    match = _HOURS_RE.fullmatch(text.strip())
    if match is None:
        raise ValueError("Enter the hours as a number, e.g. 3 or 1.5")
    half_hours = float(match.group(1)) * 2
    if half_hours != int(half_hours):
        raise ValueError("Use steps of half an hour, e.g. 1.5")
    minutes = int(half_hours) * 30
    if not 30 <= minutes <= MAX_SESSION_MINUTES:
        raise ValueError(f"Enter between 0.5 and {MAX_SESSION_MINUTES // 60} hours")
    return minutes
