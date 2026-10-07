"""Initial stop placement.

The stop originates from the UNDERLYING's previous completed 5-second candle and is
expressed in index points. It is never converted into an option premium: that value
must come from real option quotes (URP-10 / BLOCKER-A4), and until it does, the
option-side risk stays NULL rather than being estimated.
"""

from __future__ import annotations

from dataclasses import dataclass

from tradepulse.config.schema import StopConfig
from tradepulse.domain.candles import Bar
from tradepulse.domain.enums import Direction, StopTriggerSource


@dataclass(frozen=True, slots=True)
class UnderlyingStop:
    level: float
    trigger_source: StopTriggerSource
    reference_bar_ts: object | None
    buffer_ticks: int
    tick_size: float

    @property
    def is_valid(self) -> bool:
        return self.level > 0


def structural_stop(
    previous_5s_bar: Bar | None,
    direction: Direction,
    tick_size: float,
    config: StopConfig | None = None,
) -> UnderlyingStop | None:
    """Previous completed 5-second candle low/high, offset by the tick buffer.

    LONG  -> prev.low  - buffer_ticks * tick_size
    SHORT -> prev.high + buffer_ticks * tick_size
    """
    if previous_5s_bar is None:
        return None
    if tick_size <= 0:
        raise ValueError("tick_size must come from reference data and be positive")
    cfg = config or StopConfig()
    buffer = cfg.sl_buffer_ticks * tick_size
    if direction is Direction.LONG:
        level = previous_5s_bar.low - buffer
    else:
        level = previous_5s_bar.high + buffer
    return UnderlyingStop(
        level=level,
        trigger_source=StopTriggerSource.UNDERLYING_STRUCTURAL,
        reference_bar_ts=previous_5s_bar.ts,
        buffer_ticks=cfg.sl_buffer_ticks,
        tick_size=tick_size,
    )


def breached_by_underlying(stop: UnderlyingStop, direction: Direction, price: float) -> bool:
    if direction is Direction.LONG:
        return price <= stop.level
    return price >= stop.level


def risk_premium(entry_premium: float, option_sl_premium: float | None) -> float | None:
    """1R in premium terms. None when the option stop premium is undetermined.

    Deliberately not derivable from the underlying stop: that would require a delta
    assumption, which the strategy spec forbids.
    """
    if option_sl_premium is None:
        return None
    return abs(entry_premium - option_sl_premium)
