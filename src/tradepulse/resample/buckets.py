"""Resampling: raw updates -> 1s, 5s, 1m, 5m candles.

Candles are always derived, never primary. Each derived candle carries a coverage
status derived from the raw data and the recorded gaps:

  COMPLETE  every expected sub-interval had at least one tick
  PARTIAL   some sub-intervals had ticks, others did not
  GAP       a recorded gap overlaps the bucket
  UNKNOWN   no ticks at all and no gap explains it

A bucket with no ticks never becomes a flat candle. `resample` omits it entirely;
`resample_dense` emits it with null prices so the hole is visible rather than inferred.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from tradepulse.domain.clock import to_utc
from tradepulse.recorder.gaps import overlaps
from tradepulse.recorder.models import CoverageStatus, GapRecord, RawTick

INTERVAL_SECONDS: dict[str, int] = {
    "1s": 1,
    "5s": 5,
    "1m": 60,
    "5m": 300,
}

BASE_INTERVAL = "1s"


@dataclass(frozen=True, slots=True)
class DerivedBar:
    ts: datetime
    instrument_key: str
    underlying: str | None
    interval: str
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: float | None
    tick_count: int
    sub_interval_count: int
    filled_sub_intervals: int
    coverage: CoverageStatus
    first_receive_ts: datetime | None
    last_receive_ts: datetime | None
    exchange_ts_present: bool
    timestamp_skew_ms_max: float | None

    @property
    def has_prices(self) -> bool:
        return self.close is not None


def floor_bucket(ts: datetime, interval_seconds: int) -> datetime:
    epoch = int(to_utc(ts).timestamp())
    return datetime.fromtimestamp(epoch - (epoch % interval_seconds), tz=to_utc(ts).tzinfo)


def _price(tick: RawTick) -> float | None:
    return tick.last_traded_price


def resample(
    ticks: Iterable[RawTick], interval: str, *, gaps: Iterable[GapRecord] = ()
) -> tuple[DerivedBar, ...]:
    """Buckets that contain at least one tick. Empty buckets are omitted, never faked."""
    if interval not in INTERVAL_SECONDS:
        raise ValueError(
            f"unknown interval '{interval}'; expected one of {sorted(INTERVAL_SECONDS)}"
        )
    seconds = INTERVAL_SECONDS[interval]
    gap_list = tuple(gaps)
    buckets: dict[datetime, list[RawTick]] = {}
    for tick in ticks:
        price = _price(tick)
        if price is None:
            continue
        buckets.setdefault(floor_bucket(tick.receive_ts, seconds), []).append(tick)

    out: list[DerivedBar] = []
    for bucket_ts in sorted(buckets):
        members = sorted(buckets[bucket_ts], key=lambda t: (to_utc(t.receive_ts), t.seq))
        out.append(_build(bucket_ts, members, seconds, interval, gap_list))
    return tuple(out)


def resample_dense(
    ticks: Iterable[RawTick],
    interval: str,
    *,
    start: datetime,
    end: datetime,
    gaps: Iterable[GapRecord] = (),
    instrument_key: str | None = None,
) -> tuple[DerivedBar, ...]:
    """Emits every bucket in [start, end), including empty ones marked with coverage.

    This is the honest view: a hole in the data appears as a hole, not as a flat bar.
    """
    if interval not in INTERVAL_SECONDS:
        raise ValueError(f"unknown interval '{interval}'")
    seconds = INTERVAL_SECONDS[interval]
    gap_list = tuple(gaps)
    grouped: dict[datetime, list[RawTick]] = {}
    for tick in ticks:
        if instrument_key is not None and tick.instrument_key != instrument_key:
            continue
        price = _price(tick)
        if price is None:
            continue
        grouped.setdefault(floor_bucket(tick.receive_ts, seconds), []).append(tick)

    out: list[DerivedBar] = []
    cursor = floor_bucket(start, seconds)
    while cursor < to_utc(end):
        members = sorted(grouped.get(cursor, []), key=lambda t: (to_utc(t.receive_ts), t.seq))
        out.append(_build(cursor, members, seconds, interval, gap_list))
        cursor += timedelta(seconds=seconds)
    return tuple(out)


def _build(
    bucket_ts: datetime,
    members: list[RawTick],
    seconds: int,
    interval: str,
    gaps: tuple[GapRecord, ...],
) -> DerivedBar:
    bucket_end = bucket_ts + timedelta(seconds=seconds)
    sub_total = seconds // 1  # base granularity is 1 second
    filled_sub = {int((to_utc(t.receive_ts) - bucket_ts).total_seconds()) for t in members}

    overlapping = [g for g in gaps if overlaps(g, bucket_ts, bucket_end)]

    if not members:
        coverage = CoverageStatus.GAP if overlapping else CoverageStatus.UNKNOWN
        return DerivedBar(
            ts=bucket_ts,
            instrument_key="",
            underlying=None,
            interval=interval,
            open=None,
            high=None,
            low=None,
            close=None,
            volume=None,
            tick_count=0,
            sub_interval_count=sub_total,
            filled_sub_intervals=0,
            coverage=coverage,
            first_receive_ts=None,
            last_receive_ts=None,
            exchange_ts_present=False,
            timestamp_skew_ms_max=None,
        )

    prices = [p for p in (_price(t) for t in members) if p is not None]
    first = members[0]
    last = members[-1]
    skews = [t.timestamp_skew_ms for t in members if t.timestamp_skew_ms is not None]
    exchange_ts_present = any(t.exchange_ts is not None for t in members)

    if overlapping:
        coverage = CoverageStatus.GAP
    elif len(filled_sub) >= sub_total:
        coverage = CoverageStatus.COMPLETE
    else:
        coverage = CoverageStatus.PARTIAL

    return DerivedBar(
        ts=bucket_ts,
        instrument_key=first.instrument_key,
        underlying=first.underlying,
        interval=interval,
        open=prices[0],
        high=max(prices),
        low=min(prices),
        close=prices[-1],
        volume=_volume(members),
        tick_count=len(members),
        sub_interval_count=sub_total,
        filled_sub_intervals=len(filled_sub),
        coverage=coverage,
        first_receive_ts=to_utc(first.receive_ts),
        last_receive_ts=to_utc(last.receive_ts),
        exchange_ts_present=exchange_ts_present,
        timestamp_skew_ms_max=max(skews) if skews else None,
    )


def _volume(members: list[RawTick]) -> float | None:
    """Volume from cumulative totals, so it is only available once enough ticks exist."""
    totals = [t.volume_traded_today for t in members if t.volume_traded_today is not None]
    if len(totals) < 2:
        return None
    first, last = totals[0], totals[-1]
    if last is None or first is None or last < first:
        return None
    return last - first


def coverage_summary(bars: Iterable[DerivedBar]) -> dict[str, int]:
    counts: dict[str, int] = {c.value: 0 for c in CoverageStatus}
    for bar in bars:
        counts[bar.coverage.value] += 1
    return counts


def completeness_ratio(bars: Iterable[DerivedBar]) -> float:
    bars = tuple(bars)
    if not bars:
        return 0.0
    complete = sum(1 for b in bars if b.coverage is CoverageStatus.COMPLETE)
    return complete / len(bars)


def to_strategy_bar(bar: DerivedBar) -> object:
    """Convert to the engine's Bar type. Refuses to invent prices for an empty bucket."""
    from tradepulse.domain.candles import Bar
    from tradepulse.domain.enums import BarSource, Interval

    if not bar.has_prices:
        raise EmptyBucketError(
            f"{bar.instrument_key} {bar.interval} bucket {bar.ts.isoformat()} has no ticks "
            f"(coverage={bar.coverage}). A gap must never be turned into a flat candle."
        )
    assert bar.open is not None and bar.high is not None
    assert bar.low is not None and bar.close is not None
    return Bar(
        ts=bar.ts,
        instrument=bar.instrument_key,
        underlying=bar.underlying or "",
        interval=Interval(bar.interval),
        open=bar.open,
        high=bar.high,
        low=bar.low,
        close=bar.close,
        volume=int(bar.volume or 0),
        source=BarSource.SECOND_DERIVED,
    )


class EmptyBucketError(ValueError):
    """Raised when a price-less bucket is asked to become a tradable bar."""


def to_strategy_bars(bars: Iterable[DerivedBar]) -> tuple[object, ...]:
    """Converts only bars that carry prices. Gaps are dropped, never fabricated."""
    return tuple(to_strategy_bar(b) for b in bars if b.has_prices)


def skew_observations(bars: Iterable[DerivedBar]) -> dict[str, float | None]:
    skews = [b.timestamp_skew_ms_max for b in bars if b.timestamp_skew_ms_max is not None]
    if not skews:
        return {"count": 0.0, "min_ms": None, "mean_ms": None, "max_ms": None}
    return {
        "count": float(len(skews)),
        "min_ms": float(min(skews)),
        "mean_ms": sum(skews) / len(skews),
        "max_ms": float(max(skews)),
    }
