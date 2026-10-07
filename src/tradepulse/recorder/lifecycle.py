"""Session and subscription lifecycle.

Both gap kinds are emitted from real recorder state, not declared as labels:

- `SESSION_NOT_OPEN`  a tradable update arrived while the exchange session was closed
                      (before the open broadcast, or after the continuous-trading-close
                      broadcast). Grounded in observed status events, not a wall clock.
- `SUBSCRIPTION_MISSING` a subscription was requested and never became live, or was
                      acknowledged and then delivered nothing. Persists until the
                      instrument is demonstrably streaming again.

Both are driven by recorded events, so every transition is testable offline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from tradepulse.domain.clock import to_utc
from tradepulse.recorder.gaps import GapTracker
from tradepulse.recorder.models import GapKind, GapRecord
from tradepulse.recorder.status import (
    CONTINUOUS_TRADING_CLOSE_CODE,
    MARKET_OPEN_CODE,
    SessionStatusTracker,
)


@dataclass(slots=True)
class SessionLifecycle:
    """Tracks whether the exchange considers the market tradable.

    Starts closed. The first `BCAST_OPEN_MESSAGE` opens it. Any tradable update seen
    while closed is a session-state violation worth recording, because it means the
    recorder and the exchange disagree about what is tradable.
    """

    status: SessionStatusTracker
    gaps: GapTracker
    is_open: bool = False
    violations: int = 0
    _opened_at: datetime | None = None
    _close_gap: GapRecord | None = None

    @property
    def opened_at(self) -> datetime | None:
        return self._opened_at

    @property
    def closed_at(self) -> datetime | None:
        return self.status.continuous_close_ts

    def on_status(self, event: object) -> None:
        """React to a recorded StatusEvent."""
        code = getattr(event, "status_code", None)
        ts = getattr(event, "ts", None)
        if code is None or ts is None:
            return
        if code == MARKET_OPEN_CODE:
            self._open(to_utc(ts))
        elif code == CONTINUOUS_TRADING_CLOSE_CODE:
            self._close(to_utc(ts))

    def _open(self, ts: datetime) -> None:
        if self._close_gap is not None:
            closed = self.gaps.close(GapKind.SESSION_NOT_OPEN, ts)
            self._close_gap = None
            if closed is not None:
                self.gaps.record(closed)
        self.is_open = True
        if self._opened_at is None:
            self._opened_at = ts

    def _close(self, ts: datetime) -> None:
        self.is_open = False
        record = self.gaps.open(
            GapKind.SESSION_NOT_OPEN,
            ts,
            None,
            detail="exchange broadcast continuous-trading close",
        )
        self._close_gap = record
        self.gaps.record(record)

    def note_tradable_update(self, ts: datetime, instrument_key: str) -> GapRecord | None:
        """Record a tradable update that arrived while the session was closed."""
        if self.is_open:
            return None
        self.violations += 1
        exchange_segment = instrument_key.split("|", 1)[0] if "|" in instrument_key else None
        record = self.gaps.open(
            GapKind.SESSION_NOT_OPEN,
            to_utc(ts),
            None,
            exchange_segment,
            detail=(
                f"tradable update for {instrument_key} while the session was closed; "
                "this state must not be used to build candles"
            ),
        )
        return record


@dataclass(slots=True)
class SubscriptionLifecycle:
    """Tracks the path from requested to acknowledged to actually streaming."""

    gaps: GapTracker
    requested: set[str] = field(default_factory=set)
    acknowledged: set[str] = field(default_factory=set)
    streaming: set[str] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)

    def request(self, instrument_key: str) -> None:
        """A new request re-opens the question of whether it will go live."""
        self.requested.add(instrument_key)
        self.missing.discard(instrument_key)

    def acknowledge(self, instrument_key: str, ts: datetime) -> None:
        """The feed confirmed the subscription. `ts` is the ack time."""
        del ts
        self.acknowledged.add(instrument_key)

    def observe_update(self, instrument_key: str, ts: datetime) -> None:
        """A delivered update proves the subscription is live."""
        if instrument_key in self.streaming:
            return
        self.streaming.add(instrument_key)
        if instrument_key in self.missing:
            closed = self.gaps.close(GapKind.SUBSCRIPTION_MISSING, ts, instrument_key)
            if closed is not None:
                self.gaps.record(closed)
            self.missing.discard(instrument_key)

    def declare_missing(self, instrument_key: str, ts: datetime, detail: str) -> GapRecord:
        """Mark a subscription as never having become live."""
        self.missing.add(instrument_key)
        record = self.gaps.open(
            GapKind.SUBSCRIPTION_MISSING, to_utc(ts), instrument_key, detail=detail
        )
        self.gaps.record(record)
        return record

    def never_acknowledged(self) -> tuple[str, ...]:
        """Requested but never acknowledged. Derived from state, not a label."""
        return tuple(sorted(self.requested - self.acknowledged))

    def pending(self) -> tuple[str, ...]:
        """Requested and acknowledged but not yet proven live."""
        return tuple(sorted(self.acknowledged - self.streaming))
