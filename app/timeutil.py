from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    """Naive UTC 'now', the form every datetime is stored in."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_local(dt_utc: datetime, tz: str) -> datetime:
    return dt_utc.replace(tzinfo=UTC).astimezone(ZoneInfo(tz))


def to_utc(dt_local: datetime, tz: str) -> datetime:
    """Local wall-clock time (naive or aware) to naive UTC."""
    if dt_local.tzinfo is None:
        dt_local = dt_local.replace(tzinfo=ZoneInfo(tz))
    return dt_local.astimezone(UTC).replace(tzinfo=None)


def fmt_local(dt_utc: datetime, tz: str) -> str:
    """e.g. 'Sat 13 Dec 2026, 04:30 PM' in the clinic's time zone."""
    return to_local(dt_utc, tz).strftime("%a %d %b %Y, %I:%M %p")
