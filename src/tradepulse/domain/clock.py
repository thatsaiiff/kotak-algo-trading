"""Timezone-aware time helpers. All engine time flows through these."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

MARKET_TZ_NAME = "Asia/Kolkata"
MARKET_TZ = ZoneInfo(MARKET_TZ_NAME)


def to_market_tz(ts: datetime) -> datetime:
    """Convert a datetime to market timezone (Asia/Kolkata)."""
    if ts.tzinfo is None:
        raise ValueError("naive datetime rejected; engine requires tz-aware timestamps")
    return ts.astimezone(MARKET_TZ)


def to_utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        raise ValueError("naive datetime rejected; engine requires tz-aware timestamps")
    return ts.astimezone(UTC)


def utc_now() -> datetime:
    """Timezone-aware current time. The engine rejects naive datetimes everywhere."""
    return datetime.now(tz=UTC)


def from_epoch_ms(epoch_ms: int) -> datetime:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=UTC)


def epoch_ms(ts: datetime) -> int:
    return int(ts.timestamp() * 1000)


def session_date(ts: datetime) -> str:
    """Trading date (YYYY-MM-DD) in market timezone."""
    return to_market_tz(ts).date().isoformat()


MARKET_OPEN = (9, 15)
MARKET_CLOSE = (15, 30)


def market_open_ts(date_str: str) -> datetime:
    d = datetime.fromisoformat(date_str).date()
    return datetime(d.year, d.month, d.day, MARKET_OPEN[0], MARKET_OPEN[1], tzinfo=MARKET_TZ)


def market_close_ts(date_str: str) -> datetime:
    d = datetime.fromisoformat(date_str).date()
    return datetime(d.year, d.month, d.day, MARKET_CLOSE[1], MARKET_CLOSE[0], tzinfo=MARKET_TZ)


def within_regular_session(ts: datetime) -> bool:
    m = to_market_tz(ts)
    minutes = m.hour * 60 + m.minute
    open_min = MARKET_OPEN[0] * 60 + MARKET_OPEN[1]
    close_min = MARKET_CLOSE[1] * 60 + MARKET_CLOSE[0]
    return m.weekday() < 5 and open_min <= minutes <= close_min


def seconds_between(earlier: datetime, later: datetime) -> float:
    delta: timedelta = to_utc(later) - to_utc(earlier)
    return delta.total_seconds()


def bar_boundary(ts: datetime, interval_seconds: int) -> datetime:
    """Floor a timestamp to its interval boundary in market timezone."""
    m = to_market_tz(ts)
    epoch = int(m.timestamp())
    floored = epoch - (epoch % interval_seconds)
    return datetime.fromtimestamp(floored, tz=UTC).astimezone(MARKET_TZ)
