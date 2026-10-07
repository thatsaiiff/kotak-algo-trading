"""Immutable bar and tick primitives."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from tradepulse.domain.clock import to_utc
from tradepulse.domain.enums import (
    BarSource,
    CandleColour,
    Interval,
    QualityFlag,
)


@dataclass(frozen=True, slots=True)
class Tick:
    ts: datetime
    instrument: str
    last: float
    bid: float | None = None
    ask: float | None = None
    qty: int = 0
    seq: int = 0
    source: BarSource = BarSource.FEED_NATIVE

    def __post_init__(self) -> None:
        if self.ts.tzinfo is None:
            raise ValueError("Tick.ts must be tz-aware")
        if self.last < 0:
            raise ValueError("Tick.last must be non-negative")


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime
    instrument: str
    underlying: str
    interval: Interval
    open: float
    high: float
    low: float
    close: float
    volume: int = 0
    oi: float | None = None
    source: BarSource = BarSource.SECOND_DERIVED
    quality_flags: frozenset[QualityFlag] = field(default_factory=frozenset)
    is_complete: bool = True

    def __post_init__(self) -> None:
        if self.ts.tzinfo is None:
            raise ValueError("Bar.ts must be tz-aware")
        if self.high < self.low:
            raise ValueError(f"Bar.high {self.high} < low {self.low}")
        if not (self.low <= self.open <= self.high):
            raise ValueError(f"Bar.open {self.open} outside [{self.low}, {self.high}]")
        if not (self.low <= self.close <= self.high):
            raise ValueError(f"Bar.close {self.close} outside [{self.low}, {self.high}]")
        if self.high == self.low:
            object.__setattr__(self, "quality_flags", self.quality_flags | {QualityFlag.ZERO_RANGE})

    @property
    def range(self) -> float:
        return self.high - self.low

    @property
    def body(self) -> float:
        return abs(self.close - self.open)

    @property
    def body_midpoint(self) -> float:
        return (self.open + self.close) / 2.0

    @property
    def has_ambiguous_intrabar(self) -> bool:
        return QualityFlag.AMBIGUOUS_INTRABAR in self.quality_flags

    def with_flags(self, *flags: QualityFlag) -> Bar:
        return replace(self, quality_flags=self.quality_flags | frozenset(flags))

    def colour(self, doji_epsilon: float = 0.0) -> CandleColour:
        """Classify by body direction.

        A doji (|close - open| <= doji_epsilon) is reported as DOJI and is neither
        same-colour nor opposite-colour for the consecutive-candle exit rule.
        """
        delta = self.close - self.open
        if abs(delta) <= doji_epsilon:
            return CandleColour.DOJI
        return CandleColour.GREEN if delta > 0 else CandleColour.RED


@dataclass(frozen=True, slots=True)
class BarSeries:
    """Ordered, non-overlapping bars with the invariant that timestamps strictly increase."""

    instrument: str
    underlying: str
    interval: Interval
    bars: tuple[Bar, ...]

    def __post_init__(self) -> None:
        for a, b in zip(self.bars, self.bars[1:], strict=False):
            if to_utc(a.ts) >= to_utc(b.ts):
                raise ValueError("BarSeries must be strictly increasing in ts")

    def __len__(self) -> int:
        return len(self.bars)

    def __iter__(self) -> Iterator[Bar]:
        return iter(self.bars)

    def __getitem__(self, idx: int) -> Bar:
        return self.bars[idx]

    def upto(self, ts: datetime) -> BarSeries:
        """Truncated view ending at (and including) the last bar with ts <= given ts.

        This is the mechanism that makes look-ahead structurally impossible:
        strategy code receives views produced by this method only.
        """
        cut = to_utc(ts)
        kept = tuple(b for b in self.bars if to_utc(b.ts) <= cut)
        return replace(self, bars=kept)

    def last(self) -> Bar | None:
        return self.bars[-1] if self.bars else None

    def closes(self) -> tuple[float, ...]:
        return tuple(b.close for b in self.bars)

    def slice(self, start: int, stop: int | None = None) -> BarSeries:
        return replace(self, bars=self.bars[start:stop])

    def extends(self, bar: Bar) -> BarSeries:
        if self.bars and to_utc(bar.ts) <= to_utc(self.bars[-1].ts):
            raise ValueError("cannot extend with non-increasing bar")
        return replace(self, bars=(*self.bars, bar))

    @classmethod
    def from_bars(
        cls, instrument: str, underlying: str, interval: Interval, bars: Iterable[Bar]
    ) -> BarSeries:
        return cls(
            instrument=instrument, underlying=underlying, interval=interval, bars=tuple(bars)
        )


def bars_sorted(bars: Sequence[Bar]) -> tuple[Bar, ...]:
    return tuple(sorted(bars, key=lambda b: to_utc(b.ts)))
