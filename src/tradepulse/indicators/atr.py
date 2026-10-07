"""Wilder's Average True Range."""

from __future__ import annotations

from dataclasses import dataclass, field

from tradepulse.domain.candles import Bar

TRUE_RANGE_KEY = "tr"


@dataclass(slots=True)
class ATR:
    """Wilder-smoothed ATR.

    Seeded with the simple mean of the first `period` true ranges, then smoothed.
    A true range for bar i requires bar i-1, so `value` is None until period+1 bars
    have been seen.
    """

    period: int
    value: float | None = None
    updates: int = 0
    last_tr: float | None = None
    _trs: list[float] = field(default_factory=list)
    _prev_close: float | None = None

    def __post_init__(self) -> None:
        if self.period < 1:
            raise ValueError("ATR period must be >= 1")

    @property
    def required_bars(self) -> int:
        return self.period + 1

    def true_range(self, high: float, low: float, prev_close: float) -> float:
        return max(high - low, abs(high - prev_close), abs(low - prev_close))

    def update(self, high: float, low: float, close: float) -> float | None:
        if high < low:
            raise ValueError("high must be >= low")
        if self._prev_close is None:
            self._prev_close = close
            self.updates += 1
            return None
        tr = self.true_range(high, low, self._prev_close)
        self._prev_close = close
        self.last_tr = tr
        self.updates += 1
        if self.value is None:
            self._trs.append(tr)
            if len(self._trs) == self.period:
                self.value = sum(self._trs) / self.period
        else:
            self.value = (self.value * (self.period - 1) + tr) / self.period
        return self.value

    def update_bar(self, bar: Bar) -> float | None:
        return self.update(bar.high, bar.low, bar.close)


def simple_atr(bars: list[Bar], period: int) -> float | None:
    ind = ATR(period=period)
    for b in bars:
        ind.update_bar(b)
    return ind.value
