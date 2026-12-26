"""Single source of time. Shiftable so evals/tests can simulate reminders and fixed 'today'."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

_offset = timedelta(0)
_frozen: datetime | None = None


def now() -> datetime:
    """Current time (UTC, tz-aware)."""
    base = _frozen if _frozen is not None else datetime.now(timezone.utc)
    return base + _offset


def now_ist() -> datetime:
    return now().astimezone(IST)


def today_ist() -> date:
    return now_ist().date()


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def advance(seconds: float) -> None:
    global _offset
    _offset += timedelta(seconds=seconds)


def freeze(dt: datetime | None) -> None:
    """Freeze time at dt (tz-aware) or unfreeze with None."""
    global _frozen, _offset
    _frozen = dt
    _offset = timedelta(0)
