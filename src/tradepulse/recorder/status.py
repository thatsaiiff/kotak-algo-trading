"""Exchange session status and the continuous-trading-close signal.

URP-14 resolution candidate: drive the forced exit from the exchange's own
continuous-trading close rather than an invented clock time. The event timestamp and
the last tradable tick are recorded separately and are NOT assumed to be equal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum

from tradepulse.domain.clock import to_utc
from tradepulse.recorder.models import StatusEvent

CONTINUOUS_TRADING_CLOSE_CODE = 8
MARKET_OPEN_CODE = 1
PREOPEN_ENDED_CODE = 4
CLOSING_START_CODE = 6


class MarketStatusCode(IntEnum):
    BCAST_OPEN_MESSAGE = 1
    BCAST_CLOSE_MESSAGE = 2
    BCAST_PREOPEN_SHUTDOWN_MSG = 3
    BCAST_NORMAL_MKT_PREOPEN_ENDED = 4
    BCAST_AUCTION_STATUS_CHANGE = 5
    BCAST_CLOSING_START = 6
    BCAST_CLOSING_END = 7
    BCAST_CTS_CLOSE_FOR_CAS = 8
    BCAST_REVISED_PRICE_BAND_COMPLETED = 9
    BCAST_CAS_START = 10
    BCAST_MARKET_ORDER_RESTRICTED = 11
    BCAST_CAS_END = 12


@dataclass(slots=True)
class SessionStatusTracker:
    """Records status events verbatim and flags the close signal.

    Deliberately does not decide what a strategy should do at the close. It reports
    that the exchange said continuous trading ended, when it said it, and separately
    what the last observed tradable tick was.
    """

    session_id: str
    events: list[StatusEvent] = field(default_factory=list)
    first_market_open_ts: datetime | None = None
    continuous_close_ts: datetime | None = None
    last_tradable_tick_ts: datetime | None = None

    def record(
        self,
        ts: datetime,
        exchange_segment: str,
        status_code: int,
        status_text: str,
    ) -> StatusEvent:
        event = StatusEvent(
            session_id=self.session_id,
            ts=to_utc(ts),
            exchange_segment=exchange_segment,
            status_code=status_code,
            status_text=status_text,
            is_continuous_trading_close=status_code == CONTINUOUS_TRADING_CLOSE_CODE,
        )
        self.events.append(event)
        if status_code == MARKET_OPEN_CODE and self.first_market_open_ts is None:
            self.first_market_open_ts = event.ts
        if event.is_continuous_trading_close and self.continuous_close_ts is None:
            self.continuous_close_ts = event.ts
        return event

    def observe_tradable_tick(self, ts: datetime) -> None:
        utc = to_utc(ts)
        if self.last_tradable_tick_ts is None or utc > self.last_tradable_tick_ts:
            self.last_tradable_tick_ts = utc

    @property
    def is_continuous_trading_closed(self) -> bool:
        return self.continuous_close_ts is not None

    def close_signal_lag_ms(self) -> float | None:
        """Gap between the last tradable tick and the close announcement.

        Recorded, never assumed to be zero. A non-zero value is a measurement, not an
        error, and it is what a forced-exit policy would have to account for.
        """
        if self.continuous_close_ts is None or self.last_tradable_tick_ts is None:
            return None
        return (self.continuous_close_ts - self.last_tradable_tick_ts).total_seconds() * 1000.0

    def event_counts(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for e in self.events:
            counts[e.status_code] = counts.get(e.status_code, 0) + 1
        return counts

    def timeline(self) -> tuple[tuple[datetime, int, str], ...]:
        return tuple((e.ts, e.status_code, e.status_text) for e in self.events)


def classify_message_level(message_type: str) -> str:
    """Map an SFeed model name to a recorder feed level.

    SFeedCasChange arrives alongside touch-line and depth subscriptions, so it is
    labelled separately rather than being stored as if it were a price tick.
    """
    mapping = {
        "SFeedScripLite": "touchline",
        "SFeedScrip": "touchline",
        "SFeedIndex": "index",
        "SFeedMarketStatus": "status",
        "SFeedCasChange": "cas",
    }
    return mapping.get(message_type, "unknown")


def cas_is_not_closing_auction(ref_price: float | None, imbalance: float | None) -> bool:
    """The SDK drops the all-zero CAS packet; this mirrors that rule defensively."""
    return ref_price is None and imbalance is None
