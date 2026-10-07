"""Signal record and the underlying-signal state machine."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from tradepulse.domain.clock import seconds_between, to_utc
from tradepulse.domain.enums import (
    Direction,
    Regime,
    SignalRejectReason,
    SignalStatus,
    Underlying,
)


@dataclass(frozen=True, slots=True)
class CrossoverEvent:
    """A completed-bar EMA9/EMA26 sign change with its interpolated intersection price."""

    underlying: Underlying
    direction: Direction
    bar_ts: datetime
    bar_index: int
    intersection_price: float
    ema9: float
    ema26: float


@dataclass(frozen=True, slots=True)
class Signal:
    signal_id: str
    underlying: Underlying
    direction: Direction
    cross_ts: datetime
    cross_bar_ts: datetime
    intersection_price: float
    frozen_at_ts: datetime
    armed_until_ts: datetime
    status: SignalStatus = SignalStatus.ARMED
    reject_reason: SignalRejectReason = SignalRejectReason.NONE
    regime_at_signal: Regime = Regime.UNKNOWN
    ema9_at_cross: float = 0.0
    ema26_at_cross: float = 0.0
    slope_norm_at_cross: float | None = None
    separation_at_cross: float | None = None
    first_touch_ts: datetime | None = None
    bars_after_cross: int = 0

    def is_armed(self) -> bool:
        return self.status is SignalStatus.ARMED

    def arm_elapsed(self, now: datetime) -> bool:
        return seconds_between(self.armed_until_ts, now) >= 0

    def remaining_seconds(self, now: datetime) -> float:
        return max(0.0, -seconds_between(self.armed_until_ts, now))

    def close(self, status: SignalStatus, reason: SignalRejectReason) -> Signal:
        return replace(self, status=status, reject_reason=reason)


@dataclass(slots=True)
class ArmingState:
    """Per-underlying arming tracker.

    Holds at most one live signal. The frozen intersection price is never recomputed.
    """

    underlying: Underlying
    arm_window_seconds: int = 60
    allow_same_bar_touch: bool = False
    armed_since_cross: bool = False
    cross_ts: datetime | None = None
    cross_bar_ts: datetime | None = None
    intersection_price: float | None = None
    direction: Direction | None = None
    armed_until_ts: datetime | None = None
    bars_after_cross: int = 0
    touch_consumed: bool = False
    last_event: str | None = None

    def is_armed(self) -> bool:
        return self.armed_since_cross and not self.touch_consumed

    def arm(self, event: CrossoverEvent, bar_ts: datetime) -> None:
        self.armed_since_cross = True
        self.cross_ts = event.bar_ts
        self.cross_bar_ts = bar_ts
        self.intersection_price = event.intersection_price
        self.direction = event.direction
        self.armed_until_ts = event.bar_ts + timedelta(seconds=self.arm_window_seconds)
        self.bars_after_cross = 0
        self.touch_consumed = False
        self.last_event = "ARMED"

    def advance_bar(self, bar_ts: datetime) -> None:
        later_bar = self.cross_bar_ts is not None and to_utc(bar_ts) > to_utc(self.cross_bar_ts)
        if self.is_armed() and later_bar:
            self.bars_after_cross += 1

    def expire_if_elapsed(self, now: datetime) -> bool:
        if not self.is_armed():
            return False
        if self.armed_until_ts is not None and to_utc(now) >= to_utc(self.armed_until_ts):
            self.reset(reason="ARM_WINDOW_ELAPSED")
            return True
        return False

    def first_touch_allowed(self, touch_ts: datetime) -> bool:
        """Same-bar touches are rejected by construction per strategy spec."""
        if not self.is_armed() or self.cross_bar_ts is None:
            return False
        return to_utc(touch_ts) > to_utc(self.cross_bar_ts)

    def consume_touch(self, touch_ts: datetime) -> bool:
        allowed = self.first_touch_allowed(touch_ts)
        if allowed:
            self.touch_consumed = True
            self.last_event = "FIRST_TOUCH"
        return allowed

    def supersede(self) -> None:
        self.reset(reason="RECROSS_BEFORE_TOUCH")

    def reset(self, reason: str | None = None) -> None:
        self.armed_since_cross = False
        self.cross_ts = None
        self.cross_bar_ts = None
        self.intersection_price = None
        self.direction = None
        self.armed_until_ts = None
        self.bars_after_cross = 0
        self.touch_consumed = False
        self.last_event = reason

    def arm_from(self, signal: Signal) -> None:
        """Adopt an already-built Signal as the live arming state."""
        self.armed_since_cross = True
        self.cross_ts = signal.cross_ts
        self.cross_bar_ts = signal.cross_bar_ts
        self.intersection_price = signal.intersection_price
        self.direction = signal.direction
        self.armed_until_ts = signal.armed_until_ts
        self.bars_after_cross = 0
        self.touch_consumed = False
        self.last_event = "ARMED"


@dataclass(slots=True)
class UnderlyingSignals:
    """Signal observation for one underlying, independent of global position state."""

    underlying: Underlying
    regime: Regime = Regime.UNKNOWN
    arm_window_seconds: int = 60
    arming: ArmingState = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.arming = self._new_arming()

    def _new_arming(self) -> ArmingState:
        return ArmingState(underlying=self.underlying, arm_window_seconds=self.arm_window_seconds)

    def reset_arming(self) -> None:
        self.arming = self._new_arming()
