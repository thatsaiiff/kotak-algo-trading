"""Indicator facade.

Single entry point that streams underlying bars and emits per-bar indicator state.
Consumed by the regime classifier, the signal detector, and the state machine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from tradepulse.domain.candles import Bar
from tradepulse.domain.enums import Direction, Underlying
from tradepulse.indicators.atr import ATR
from tradepulse.indicators.ema import EMA
from tradepulse.indicators.slope import (
    EmaSeparation,
    NormalizedSlope,
    crossover_direction,
    linear_intersection,
)


@dataclass(frozen=True, slots=True)
class IndicatorState:
    ts: datetime
    ema_fast: float | None
    ema_slow: float | None
    atr: float | None
    slope_norm: float | None
    separation: float | None
    separation_norm: float | None
    ready: bool


@dataclass(slots=True)
class IndicatorStack:
    """Streaming EMA9/26 + ATR + normalised slope + separation over completed bars."""

    fast_period: int = 9
    slow_period: int = 26
    atr_period: int = 14
    slope_lookback: int = 3
    underlying: Underlying = Underlying.NIFTY

    fast: EMA = field(init=False)
    slow: EMA = field(init=False)
    atr: ATR = field(init=False)
    slope: NormalizedSlope = field(init=False)
    sep: EmaSeparation = field(init=False)

    prev_fast: float | None = None
    prev_slow: float | None = None
    last_ts: datetime | None = None
    bars_seen: int = 0
    last_slope: float | None = None

    def __post_init__(self) -> None:
        self.fast = EMA(period=self.fast_period)
        self.slow = EMA(period=self.slow_period)
        self.atr = ATR(period=self.atr_period)
        self.slope = NormalizedSlope(lookback=self.slope_lookback, atr_period=self.atr_period)
        self.sep = EmaSeparation()

    def snapshot(self) -> IndicatorState:
        return IndicatorState(
            ts=self.last_ts,  # type: ignore[arg-type]
            ema_fast=self.fast.value,
            ema_slow=self.slow.value,
            atr=self.atr.value,
            slope_norm=self.last_slope,
            separation=self.sep.absolute,
            separation_norm=self.sep.normalised,
            ready=self.is_ready(),
        )

    def update(self, bar: Bar) -> IndicatorState:
        """Fold one completed bar. Never revisits earlier values."""
        self.prev_fast = self.fast.value
        self.prev_slow = self.slow.value
        self.fast.update_bar(bar)
        self.slow.update_bar(bar)
        a = self.atr.update_bar(bar)
        self.sep.update(self.fast.value, self.slow.value, a)
        self.last_slope = self.slope.update(self.fast.value, a)
        self.last_ts = bar.ts
        self.bars_seen += 1
        return IndicatorState(
            ts=bar.ts,
            ema_fast=self.fast.value,
            ema_slow=self.slow.value,
            atr=a,
            slope_norm=self.last_slope,
            separation=self.sep.absolute,
            separation_norm=self.sep.normalised,
            ready=self.is_ready(),
        )

    def is_ready(self) -> bool:
        return (
            self.fast.value is not None
            and self.slow.value is not None
            and self.atr.value is not None
        )

    def pending_crossover(self) -> tuple[Direction, float] | None:
        """Crossover into the most recently folded bar, with its interpolated price.

        Returns (direction, intersection_price) or None.
        """
        curr_fast = self.fast.value
        curr_slow = self.slow.value
        direction = crossover_direction(self.prev_fast, self.prev_slow, curr_fast, curr_slow)
        if direction is None:
            return None
        price = linear_intersection(
            self.prev_fast,  # type: ignore[arg-type]
            self.prev_slow,  # type: ignore[arg-type]
            curr_fast,  # type: ignore[arg-type]
            curr_slow,  # type: ignore[arg-type]
        )
        if price is None:
            return None
        return direction, price


def indicator_ready_bars(fast: int, slow: int, atr: int, slope_lookback: int) -> int:
    """Bars required before any bar can be classified."""
    ema_need = max(fast, slow)
    atr_need = atr + 1
    slope_need = ema_need + slope_lookback
    return max(ema_need, atr_need, slope_need)
