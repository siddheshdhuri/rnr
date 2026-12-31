"""Time handling shared by fasting views and Telegram commands."""

import re
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def fasting_calendar_start(today: date) -> date:
    """Return the inclusive start of the six-calendar-month window ending today."""
    year, month = divmod(today.year * 12 + today.month - 1 - 6, 12)
    month += 1
    anchor = date(year, month, min(today.day, monthrange(year, month)[1]))
    return anchor + timedelta(days=1)


def parse_fast_time(value: str, timezone: ZoneInfo) -> datetime:
    """Parse an ISO time, rejecting DST gaps and requiring an offset for overlaps."""
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?",
        value,
    ):
        raise ValueError("Invalid date and time")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        local = parsed.astimezone(timezone)
        if (
            local.replace(tzinfo=None) != parsed.replace(tzinfo=None)
            or local.utcoffset() != parsed.utcoffset()
        ):
            raise ValueError("Offset does not match local time")
        return parsed.astimezone(UTC)
    first = parsed.replace(tzinfo=timezone, fold=0)
    second = parsed.replace(tzinfo=timezone, fold=1)
    if first.utcoffset() != second.utcoffset():
        raise ValueError("Ambiguous or nonexistent local time")
    return first.astimezone(UTC)


def format_fast_duration(start: datetime, end: datetime) -> str:
    minutes = int((as_utc(end) - as_utc(start)).total_seconds() // 60)
    if minutes < 0:
        return "Invalid times; correct this fast with /editfast."
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02}m"