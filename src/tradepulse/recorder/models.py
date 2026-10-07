"""Recorder data models.

The raw update is the unit of capture. Candles are derived later by the resampling
layer and are never the primary stored dataset.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum

from tradepulse.domain.enums import BarSource


class FeedLevel(StrEnum):
    TOUCHLINE = "touchline"
    DEPTH = "depth"
    FULL_DEPTH = "full_depth"
    INDEX = "index"
    STATUS = "status"
    CAS = "cas"


class TimestampQuality(StrEnum):
    """Provenance of the timestamp attached to a captured update.

    ABSENT means the feed supplied nothing, so arrival time is all we have. That case
    is recorded rather than papered over: pretending arrival time is exchange time
    would corrupt every candle built on the index.
    """

    EXCHANGE_PRECISE = "EXCHANGE_PRECISE"
    EXCHANGE_ZERO_SENTINEL = "EXCHANGE_ZERO_SENTINEL"
    EXCHANGE_COARSE = "EXCHANGE_COARSE"
    ABSENT = "ABSENT"


class GapKind(StrEnum):
    CONNECTION_LOST = "CONNECTION_LOST"
    RECONNECT_WINDOW = "RECONNECT_WINDOW"
    SUBSCRIPTION_ACK_WINDOW = "SUBSCRIPTION_ACK_WINDOW"
    SUBSCRIPTION_MISSING = "SUBSCRIPTION_MISSING"
    INSTRUMENT_STALE = "INSTRUMENT_STALE"
    SESSION_NOT_OPEN = "SESSION_NOT_OPEN"


class CoverageStatus(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    GAP = "GAP"
    UNKNOWN = "UNKNOWN"


class AtmTransitionKind(StrEnum):
    ROLL_FORWARD = "ROLL_FORWARD"
    ROLL_BACK = "ROLL_BACK"
    UNCHANGED = "UNCHANGED"
    FIRST_RESOLUTION = "FIRST_RESOLUTION"


class RecorderSource(StrEnum):
    KOTAK_SFEED = "KOTAK_SFEED"


@dataclass(frozen=True, slots=True)
class DepthRow:
    """One level of the order book. `side` is required: without it the best bid and
    the best ask cannot be told apart."""

    price: float
    quantity: float
    orders: int | None = None
    side: str = "buy"

    def __post_init__(self) -> None:
        if self.side not in ("buy", "sell"):
            raise ValueError(f"DepthRow.side must be 'buy' or 'sell', got {self.side!r}")


@dataclass(frozen=True, slots=True)
class FeedMessage:
    """Normalised, transport-agnostic feed message.

    The Kotak adapter translates SDK models into this shape. Nothing else in the
    recorder knows what an SDK type is.
    """

    message_type: str
    level: FeedLevel
    receive_ts: datetime
    exchange_segment: str
    instrument_token: str | None = None
    trading_symbol: str | None = None
    # The subscribe-name the wire carries, distinct from trading_symbol. An index is
    # subscribed by name but streams under a numeric token, and trading_symbol is the
    # server's canonical symbol for it -- neither is guaranteed to equal the name the
    # recorder registered an identity under, so both are carried.
    instrument_name: str | None = None
    last_traded_price: float | None = None
    last_trade_time: datetime | None = None
    last_update_time: datetime | None = None
    volume_traded_today: float | None = None
    last_trade_qty: float | None = None
    open_interest: float | None = None
    total_buy_quantity: float | None = None
    total_sell_quantity: float | None = None
    market_lot: int | None = None
    precision: int | None = None
    depth_rows: tuple[DepthRow, ...] = ()
    status_code: int | None = None
    ref_price: float | None = None
    imbalance_qty: float | None = None
    raw_payload: dict[str, object] | None = None

    def __post_init__(self) -> None:
        if self.receive_ts.tzinfo is None:
            raise ValueError("FeedMessage.receive_ts must be tz-aware")
        if self.instrument_token is None and self.level is not FeedLevel.STATUS:
            raise ValueError("instrument_token is required for non-status messages")

    @property
    def is_status(self) -> bool:
        return self.level is FeedLevel.STATUS


@dataclass(frozen=True, slots=True)
class RawTick:
    """One captured raw market-data update. This is the source of truth."""

    receive_ts: datetime
    instrument_key: str
    exchange_segment: str
    instrument_token: str
    level: FeedLevel
    message_type: str
    source: RecorderSource

    trading_symbol: str | None = None
    underlying: str | None = None
    contract_id: str | None = None
    expiry: date | None = None
    dte: int | None = None
    expiry_kind: str | None = None
    strike: float | None = None
    option_type: str | None = None

    last_traded_price: float | None = None
    bid: float | None = None
    ask: float | None = None
    bid_qty: float | None = None
    ask_qty: float | None = None
    depth_levels: int | None = None

    volume_traded_today: float | None = None
    last_trade_qty: float | None = None
    open_interest: float | None = None
    total_buy_quantity: float | None = None
    total_sell_quantity: float | None = None
    market_lot: int | None = None
    precision: int | None = None

    exchange_ts: datetime | None = None
    timestamp_quality: TimestampQuality = TimestampQuality.ABSENT
    timestamp_skew_ms: float | None = None

    trading_date: str = ""
    seq: int = 0
    raw_payload: str | None = None

    @property
    def dte_bucket(self) -> str:
        if self.dte is None:
            return "NA"
        return f"{self.dte}DTE"

    @property
    def is_option(self) -> bool:
        return self.option_type in ("CE", "PE")


@dataclass(frozen=True, slots=True)
class GapRecord:
    """A first-class record of missing data. Never interpolated away."""

    gap_id: str
    kind: GapKind
    start_ts: datetime
    end_ts: datetime | None
    instrument_key: str | None
    exchange_segment: str | None = None
    detail: str = ""
    session_id: str | None = None

    @property
    def duration_ms(self) -> float | None:
        if self.end_ts is None:
            return None
        return (self.end_ts - self.start_ts).total_seconds() * 1000.0

    @property
    def is_open(self) -> bool:
        return self.end_ts is None


@dataclass(frozen=True, slots=True)
class SubscriptionRecord:
    subscription_id: str
    session_id: str
    instrument_key: str
    exchange_segment: str
    level: FeedLevel
    requested_ts: datetime
    acknowledged_ts: datetime | None
    unsubscribe_ts: datetime | None = None
    reason: str = "PRE_OPEN"

    @property
    def ack_latency_ms(self) -> float | None:
        if self.acknowledged_ts is None:
            return None
        return (self.acknowledged_ts - self.requested_ts).total_seconds() * 1000.0

    @property
    def acknowledged(self) -> bool:
        return self.acknowledged_ts is not None


@dataclass(frozen=True, slots=True)
class AtmTransition:
    transition_id: str
    session_id: str
    ts: datetime
    underlying: str
    expiry: date
    kind: AtmTransitionKind
    old_atm_strike: float | None
    new_atm_strike: float
    source: str
    tokens_added: tuple[str, ...] = ()
    tokens_removed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StatusEvent:
    session_id: str
    ts: datetime
    exchange_segment: str
    status_code: int
    status_text: str
    is_continuous_trading_close: bool = False


@dataclass(slots=True)
class RecorderHealth:
    """Operational counters. Reported, never optimised against."""

    messages_received: int = 0
    messages_persisted: int = 0
    duplicate_messages: int = 0
    malformed_messages: int = 0
    status_messages: int = 0
    reconnects: int = 0
    connects: int = 0
    disconnects: int = 0
    resubscribed: int = 0
    last_connect_ts: datetime | None = None
    last_disconnect_ts: datetime | None = None
    last_reconnect_ts: datetime | None = None
    affected_by_last_disconnect: int = 0
    total_reconnect_gap_ms: float = 0.0
    subscription_acks: int = 0
    subscription_ack_timeouts: int = 0
    gap_count: int = 0
    total_gap_ms: float = 0.0
    started_ts: datetime | None = None
    last_message_ts: datetime | None = None
    per_instrument_counts: dict[str, int] = field(default_factory=dict)
    exchange_ts_skew_samples: list[float] = field(default_factory=list)
    ack_latency_samples: list[float] = field(default_factory=list)
    exchange_ts_absent: int = 0

    def observe_message(self, instrument_key: str | None, ts: datetime) -> None:
        self.messages_received += 1
        self.last_message_ts = ts
        if instrument_key is not None:
            self.per_instrument_counts[instrument_key] = (
                self.per_instrument_counts.get(instrument_key, 0) + 1
            )

    def observe_persisted(self) -> None:
        self.messages_persisted += 1

    def observe_duplicate(self) -> None:
        self.duplicate_messages += 1

    def observe_malformed(self) -> None:
        self.malformed_messages += 1

    def observe_skew(self, skew_ms: float) -> None:
        self.exchange_ts_skew_samples.append(skew_ms)

    def observe_absent_exchange_ts(self) -> None:
        self.exchange_ts_absent += 1

    def observe_gap(self, duration_ms: float | None) -> None:
        self.gap_count += 1
        if duration_ms:
            self.total_gap_ms += duration_ms

    def observe_connect(self, ts: datetime) -> None:
        self.connects += 1
        self.last_connect_ts = ts

    def observe_disconnect(self, ts: datetime, affected: int) -> None:
        self.disconnects += 1
        self.last_disconnect_ts = ts
        self.affected_by_last_disconnect = affected

    def observe_reconnect(self, ts: datetime, resubscribed: int) -> None:
        # Only an actual reconnect counts. A disconnect that is never followed by one
        # (a shutdown, an interrupt) must leave reconnects at zero, or the two counters
        # become the same number and neither says anything.
        self.reconnects += 1
        self.last_reconnect_ts = ts
        self.resubscribed += resubscribed

    def observe_reconnect_gap(self, duration_ms: float) -> None:
        self.total_reconnect_gap_ms += duration_ms

    def observe_ack(self, latency_ms: float | None) -> None:
        self.subscription_acks += 1
        if latency_ms is not None:
            self.ack_latency_samples.append(latency_ms)

    def observe_ack_timeout(self) -> None:
        self.subscription_ack_timeouts += 1

    def uptime_ms(self, now: datetime) -> float | None:
        if self.started_ts is None:
            return None
        return (now - self.started_ts).total_seconds() * 1000.0

    def skew_stats(self) -> dict[str, float | None]:
        if not self.exchange_ts_skew_samples:
            return {"count": 0.0, "min_ms": None, "mean_ms": None, "max_ms": None}
        s = self.exchange_ts_skew_samples
        return {
            "count": float(len(s)),
            "min_ms": min(s),
            "mean_ms": sum(s) / len(s),
            "max_ms": max(s),
        }

    def ack_latency_stats(self) -> dict[str, float | None]:
        if not self.ack_latency_samples:
            return {"count": 0.0, "min_ms": None, "mean_ms": None, "max_ms": None}
        a = self.ack_latency_samples
        return {
            "count": float(len(a)),
            "min_ms": min(a),
            "mean_ms": sum(a) / len(a),
            "max_ms": max(a),
        }

    def exchange_ts_coverage(self) -> float:
        total = self.messages_received - self.status_messages
        if total <= 0:
            return 0.0
        with_ts = total - self.exchange_ts_absent
        return max(0.0, with_ts / total)


SOURCE_KOTAK = RecorderSource.KOTAK_SFEED
BARSOURCE_FEED = BarSource.FEED_NATIVE
