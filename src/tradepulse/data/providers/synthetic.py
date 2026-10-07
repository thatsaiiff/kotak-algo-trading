"""Synthetic data source for deterministic unit and state-machine tests only.

Every bar produced here is stamped `source=SYNTHETIC` and carries the SYNTHETIC quality
flag. The metrics layer refuses any run containing such records, and this module is never
imported by backtest or execution code paths.

These fixtures exist to exercise state transitions, not to produce performance numbers.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta

from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import market_open_ts
from tradepulse.domain.enums import (
    BarSource,
    ExpiryKind,
    Interval,
    OptionType,
    QualityFlag,
    Underlying,
)
from tradepulse.domain.instruments import OptionContract

SYNTHETIC = BarSource.SYNTHETIC
SYNTHETIC_FLAGS = frozenset({QualityFlag.SYNTHETIC})


def make_bar(
    ts: datetime,
    underlying: Underlying,
    *,
    interval: Interval = Interval.SECONDS_5,
    instrument: str | None = None,
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: int = 1000,
    synthetic: bool = True,
) -> Bar:
    source = SYNTHETIC if synthetic else BarSource.SECOND_DERIVED
    flags = SYNTHETIC_FLAGS if synthetic else frozenset()
    return Bar(
        ts=ts,
        instrument=instrument or f"{underlying.value}",
        underlying=underlying.value,
        interval=interval,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        source=source,
        quality_flags=flags,
    )


def ramp(
    count: int,
    start_price: float,
    step: float,
    underlying: Underlying = Underlying.BANKNIFTY,
    *,
    interval: Interval = Interval.SECONDS_5,
    start_ts: datetime | None = None,
    spread: float = 1.0,
    instrument: str | None = None,
) -> list[Bar]:
    """Deterministic linear ramp. No randomness, fully reproducible."""
    t0 = start_ts or market_open_ts("2026-01-05")
    interval_seconds = 5 if interval is Interval.SECONDS_5 else 300
    out: list[Bar] = []
    price = start_price
    for i in range(count):
        close = price
        out.append(
            make_bar(
                ts=t0 + timedelta(seconds=interval_seconds * i),
                underlying=underlying,
                interval=interval,
                instrument=instrument,
                open_=close - step / 2,
                high=close + spread,
                low=close - spread,
                close=close,
            )
        )
        price += step
    return out


def zigzags(
    legs: Iterable[float],
    start_price: float,
    underlying: Underlying = Underlying.BANKNIFTY,
    *,
    start_ts: datetime | None = None,
    spread: float = 1.0,
    instrument: str | None = None,
) -> list[Bar]:
    """Explicit up/down legs. Use to force a crossover at a known place."""
    t0 = start_ts or market_open_ts("2026-01-05")
    out: list[Bar] = []
    price = start_price
    for i, leg in enumerate(legs):
        close = price + leg
        out.append(
            make_bar(
                ts=t0 + timedelta(seconds=5 * i),
                underlying=underlying,
                instrument=instrument,
                open_=price,
                high=max(price, close) + spread,
                low=min(price, close) - spread,
                close=close,
            )
        )
        price = close
    return out


def option_bars_from_prices(
    closes: list[float],
    underlying: Underlying,
    instrument: str,
    *,
    start_ts: datetime | None = None,
    body_pad: float = 0.0,
) -> list[Bar]:
    """Option 5s bars with a controlled range so the wide-candle rule is testable."""
    t0 = start_ts or market_open_ts("2026-01-05")
    out: list[Bar] = []
    for i, c in enumerate(closes):
        prev = closes[i - 1] if i > 0 else c
        out.append(
            make_bar(
                ts=t0 + timedelta(seconds=5 * i),
                underlying=underlying,
                instrument=instrument,
                open_=prev + body_pad,
                high=max(prev, c) + body_pad + abs(c - prev) + 0.05,
                low=min(prev, c) - abs(c - prev) - 0.05,
                close=c,
            )
        )
    return out


def wide_option_bar(
    ts: datetime,
    underlying: Underlying,
    instrument: str,
    open_: float,
    high: float,
    low: float,
    close: float,
) -> Bar:
    return make_bar(
        ts=ts,
        underlying=underlying,
        instrument=instrument,
        open_=open_,
        high=high,
        low=low,
        close=close,
    )


def make_contract(
    underlying: Underlying = Underlying.BANKNIFTY,
    strike: float = 50000.0,
    option_type: OptionType = OptionType.CE,
    expiry: date | None = None,
    tick_size: float = 0.05,
    lot_size: int = 15,
) -> OptionContract:
    return OptionContract(
        contract_id=f"{underlying.value}-{expiry}-{strike}-{option_type.value}",
        exchange="NSE",
        symbol=f"{underlying.value}{strike}{option_type.value}",
        underlying=underlying,
        strike=strike,
        option_type=option_type,
        expiry=expiry or date(2026, 1, 5),
        expiry_kind=ExpiryKind.WEEKLY,
        tick_size=tick_size,
        lot_size=lot_size,
    )
