"""Exponential Moving Average.

Streaming implementation. `update` accepts one bar and returns the new value; the
internal accumulator only ever moves forward. There is no API that accepts a future
bar and rewrites a past value, which is what makes look-ahead structurally
impossible rather than merely untested.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tradepulse.domain.candles import Bar


@dataclass(slots=True)
class EMA:
    period: int
    value: float | None = None
    updates: int = 0
    _seed_sum: float = 0.0

    def __post_init__(self) -> None:
        if self.period < 1:
            raise ValueError("EMA period must be >= 1")

    @property
    def is_ready(self) -> bool:
        return self.value is not None

    @property
    def required_bars(self) -> int:
        return self.period

    def update(self, price: float) -> float | None:
        if price < 0:
            raise ValueError("price must be non-negative")
        if self.value is None:
            self._seed_sum += price
            self.updates += 1
            if self.updates == self.period:
                self.value = self._seed_sum / self.period
            return self.value
        a = 2.0 / (self.period + 1.0)
        self.value = price * a + self.value * (1.0 - a)
        self.updates += 1
        return self.value

    def update_bar(self, bar: Bar) -> float | None:
        return self.update(bar.close)


def ema_series(closes: Sequence[float], period: int) -> tuple[float, ...]:
    """Non-streaming convenience helper. Yields None until the seed period completes."""
    ind = EMA(period=period)
    out: list[float] = []
    for c in closes:
        value = ind.update(c)
        out.append(value if value is not None else float("nan"))
    return tuple(out)


def ema_at(closes: Sequence[float], period: int, index: int) -> float | None:
    """Value at a given index, computed only from closes[0..index].

    Deliberately truncates before computing, so this function cannot leak future data.
    """
    if index < 0 or index >= len(closes):
        return None
    ind = EMA(period=period)
    for c in closes[: index + 1]:
        ind.update(c)
    return ind.value


def ema_pair_at(
    closes: Sequence[float], fast: int, slow: int, index: int
) -> tuple[float | None, float | None]:
    return ema_at(closes, fast, index), ema_at(closes, slow, index)
