"""Normalised EMA slope, EMA separation, and crossover detection.

Normalised slope = (EMA_now - EMA_{N bars ago}) / ATR, per the strategy spec.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from tradepulse.domain.enums import Direction


@dataclass(slots=True)
class NormalizedSlope:
    """(EMA_now - EMA_N_bars_ago) / ATR.

    ATR may be zero, in which case the slope is undefined and returned as None.
    Never substitutes a large finite number for an undefined value.
    """

    lookback: int
    atr_period: int
    history: deque[float] = field(default_factory=deque)

    def __post_init__(self) -> None:
        if self.lookback < 1:
            raise ValueError("lookback must be >= 1")
        if not self.history:
            self.history = deque(maxlen=self.lookback + 1)

    def update(self, ema_value: float | None, atr_value: float | None) -> float | None:
        if ema_value is None:
            return None
        self.history.append(ema_value)
        if len(self.history) <= self.lookback:
            return None
        if atr_value is None or atr_value <= 0:
            return None
        oldest = self.history[0]
        return (ema_value - oldest) / atr_value


@dataclass(slots=True)
class EmaSeparation:
    """|EMA_fast - EMA_slow|, plus the ATR-normalised form used by the regime gate."""

    fast: float | None = None
    slow: float | None = None
    atr: float | None = None

    def update(self, fast: float | None, slow: float | None, atr: float | None = None) -> None:
        self.fast = fast
        self.slow = slow
        self.atr = atr

    @property
    def absolute(self) -> float | None:
        if self.fast is None or self.slow is None:
            return None
        return abs(self.fast - self.slow)

    @property
    def signed(self) -> float | None:
        if self.fast is None or self.slow is None:
            return None
        return self.fast - self.slow

    @property
    def normalised(self) -> float | None:
        """Separation divided by ATR. None when ATR is unknown or zero."""
        absolute = self.absolute
        if absolute is None or self.atr is None or self.atr <= 0:
            return None
        return absolute / self.atr


def crossover_direction(
    prev_fast: float | None,
    prev_slow: float | None,
    curr_fast: float | None,
    curr_slow: float | None,
) -> Direction | None:
    """Detect a sign change of (fast - slow) between two completed bars.

    Returns None when either side is not ready, or when there is no sign change.
    A zero difference on either side is not a crossover.
    """
    if prev_fast is None or prev_slow is None or curr_fast is None or curr_slow is None:
        return None
    prev_diff = prev_fast - prev_slow
    curr_diff = curr_fast - curr_slow
    if prev_diff == 0 or curr_diff == 0:
        return None
    if prev_diff < 0 < curr_diff:
        return Direction.LONG
    if prev_diff > 0 > curr_diff:
        return Direction.SHORT
    return None


def linear_intersection(
    prev_fast: float,
    prev_slow: float,
    curr_fast: float,
    curr_slow: float,
) -> float | None:
    """Price at which the two EMA lines cross inside the current bar.

    Each EMA is modelled as linear between the previous and current bar's values.
    Solves fast(t) == slow(t) for t in [0, 1] and interpolates the fast series.

    Returns None when the lines do not cross inside the interval (including the
    degenerate parallel case).
    """
    d_prev = prev_fast - prev_slow
    d_curr = curr_fast - curr_slow
    if d_prev == 0:
        return None
    if d_curr == 0:
        return prev_fast
    if (d_prev > 0) == (d_curr > 0):
        return None
    t = d_prev / (d_prev - d_curr)
    if not 0.0 <= t <= 1.0:
        return None
    return prev_fast + t * (curr_fast - prev_fast)


@dataclass(frozen=True, slots=True)
class CrossPoint:
    ts: datetime
    direction: Direction
    price: float
    prev_fast: float
    prev_slow: float
    curr_fast: float
    curr_slow: float

    @property
    def separation(self) -> float:
        return abs(self.curr_fast - self.curr_slow)
