"""5-second signal detection, arming, and retest.

Signal is a clean EMA9/EMA26 crossover on completed underlying 5-second bars. The
intersection price is computed once by linear interpolation, frozen, and used as the
retest trigger for a maximum of 60 seconds. A same-bar touch is rejected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from tradepulse.config.schema import SignalConfig
from tradepulse.domain.enums import Regime, SignalRejectReason, SignalStatus
from tradepulse.domain.signals import ArmingState, CrossoverEvent, Signal
from tradepulse.indicators.stack import IndicatorStack, IndicatorState


@dataclass(frozen=True, slots=True)
class CrossoverDecision:
    accepted: bool
    event: CrossoverEvent | None
    reason: SignalRejectReason = SignalRejectReason.NONE


class SignalDetector:
    """Turns folded indicator state into arming instructions.

    Independent of position state: the machine decides whether a signal may become a
    trade. This class only answers "did a clean cross occur, and is the price frozen?"
    """

    def __init__(self, config: SignalConfig) -> None:
        self.config = config

    def detect(
        self, stack: IndicatorStack, bar_index: int, state: IndicatorState
    ) -> CrossoverDecision:
        pending = stack.pending_crossover()
        if pending is None:
            return CrossoverDecision(accepted=False, event=None)
        direction, price = pending

        min_sep = self.config.min_separation_at_cross
        too_close = min_sep.value is not None and (
            state.separation is None or state.separation < min_sep.value
        )
        if too_close:
            return CrossoverDecision(accepted=False, event=None)

        event = CrossoverEvent(
            underlying=stack.underlying,
            direction=direction,
            bar_ts=state.ts,
            bar_index=bar_index,
            intersection_price=price,
            ema9=state.ema_fast or 0.0,
            ema26=state.ema_slow or 0.0,
        )
        return CrossoverDecision(accepted=True, event=event)


def arm(
    arming: ArmingState,
    event: CrossoverEvent,
    regime: Regime,
    min_separation: float | None = None,
) -> Signal | None:
    """Freeze the intersection price and start the arm window.

    Returns None when the regime gate blocks arming. The armed signal is rejected
    outright rather than queued, because the 5-minute regime is a hard gate.
    """
    if regime is not Regime.TRENDING:
        arming.reset(reason="BLOCKED_REGIME")
        return None
    arming.arm(event, event.bar_ts)

    direction = event.direction
    assert direction is not None
    return Signal(
        signal_id=f"{arming.underlying.value}-{event.bar_index}",
        underlying=arming.underlying,
        direction=direction,
        cross_ts=event.bar_ts,
        cross_bar_ts=event.bar_ts,
        intersection_price=event.intersection_price,
        frozen_at_ts=event.bar_ts,
        armed_until_ts=arming.armed_until_ts,  # type: ignore[arg-type]
        status=SignalStatus.ARMED,
        regime_at_signal=regime,
        ema9_at_cross=event.ema9,
        ema26_at_cross=event.ema26,
        separation_at_cross=min_separation,
    )


def evaluate_touch(
    arming: ArmingState,
    signal: Signal | None,
    touch_ts: datetime,
    price: float | None,
) -> tuple[bool, SignalRejectReason]:
    """Check a first-touch candidate against the frozen intersection price.

    Returns (should_enter, reason). The touch price itself is not used to decide;
    only the frozen intersection price and the timestamps matter.
    """
    if signal is None or not arming.is_armed():
        return False, SignalRejectReason.ARM_WINDOW_ELAPSED
    if arming.expire_if_elapsed(touch_ts):
        return False, SignalRejectReason.ARM_WINDOW_ELAPSED
    if not arming.first_touch_allowed(touch_ts):
        return False, SignalRejectReason.NONE
    if price is None:
        return False, SignalRejectReason.DATA_GAP
    return True, SignalRejectReason.NONE


def touch_candidate(prices: list[float], target: float) -> int | None:
    """Index of the first sample at-or-through the target, or None.

    Used with tick or second-resolution samples to model the retest precisely.
    """
    for i, p in enumerate(prices):
        if p <= target:
            return i
    return None


def touch_candidate_above(prices: list[float], target: float) -> int | None:
    for i, p in enumerate(prices):
        if p >= target:
            return i
    return None
