from __future__ import annotations

import math

import pytest

from tests.conftest import ts_at
from tradepulse.data.providers.synthetic import make_bar
from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import market_open_ts
from tradepulse.domain.enums import Direction, Interval, Underlying
from tradepulse.indicators.atr import ATR
from tradepulse.indicators.ema import EMA, ema_at, ema_series
from tradepulse.indicators.slope import (
    EmaSeparation,
    NormalizedSlope,
    crossover_direction,
    linear_intersection,
)
from tradepulse.indicators.stack import IndicatorStack, indicator_ready_bars

"""Indicator tests: EMA seeding, ATR, slope, separation, crossover, interpolation."""

TRADING_DATE_STR = "2026-01-05"


def mkbar(index: int, o: float, h: float, low_: float, c: float) -> Bar:
    return make_bar(
        ts=ts_at(market_open_ts(TRADING_DATE_STR), index),
        underlying=Underlying.BANKNIFTY,
        interval=Interval.SECONDS_5,
        open_=o,
        high=h,
        low=low_,
        close=c,
    )


class TestEMA:
    def test_seed_is_simple_mean_of_first_period(self) -> None:
        ema = EMA(period=5)
        for i, p in enumerate([1.0, 2.0, 3.0, 4.0, 10.0], start=1):
            out = ema.update(p)
            assert (out is None) == (i < 5)
        assert ema.value == pytest.approx(4.0)

    def test_known_value_matches_closed_form(self) -> None:
        closes = [10.0] * 26
        value = ema_at(closes, 9, 25)
        assert value == pytest.approx(10.0)

    def test_recurrence_matches_manual(self) -> None:
        ema = EMA(period=3)
        ema.update(1.0)
        ema.update(2.0)
        ema.update(3.0)
        assert ema.value == pytest.approx(2.0)
        nxt = ema.update(6.0)
        a = 2.0 / 4.0
        assert nxt == pytest.approx(6.0 * a + 2.0 * (1 - a))

    def test_series_matches_streaming(self) -> None:
        closes = [100.0, 101.5, 99.0, 103.25, 98.75, 105.0]
        stack = ema_series(closes, 3)
        ema = EMA(period=3)
        streamed = [ema.update(c) if ema.value is not None else float("nan") for c in closes]
        for a, b in zip(stack, streamed, strict=True):
            if math.isnan(b):
                continue
            assert a == pytest.approx(b)

    def test_rejects_nonpositive_period(self) -> None:
        with pytest.raises(ValueError, match="period"):
            EMA(period=0)

    def test_rejects_negative_price(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            EMA(period=3).update(-1.0)


class TestATR:
    def test_true_range_uses_previous_close(self) -> None:
        atr = ATR(period=2)
        atr.update(high=10.0, low=10.0, close=10.0)
        # gap up: |12 - 10| = 2 exceeds the 1.0 intrabar range
        assert atr.update(high=12.0, low=11.0, close=11.5) is None
        assert atr.last_tr == pytest.approx(2.0)

    def test_seeds_after_period_plus_one_bars(self) -> None:
        atr = ATR(period=3)
        for _ in range(3):
            out = atr.update(high=10.0, low=9.0, close=9.5)
            assert out is None
        assert atr.update(high=10.0, low=9.0, close=9.5) == pytest.approx(1.0)

    def test_wilder_smoothing(self) -> None:
        atr = ATR(period=3)
        for _ in range(4):
            atr.update(high=10.0, low=9.0, close=9.5)
        assert atr.value == pytest.approx(1.0)
        nxt = atr.update(high=14.0, low=9.0, close=9.5)
        expected = (1.0 * 2 + 5.0) / 3
        assert nxt == pytest.approx(expected)

    def test_high_below_low_rejected(self) -> None:
        with pytest.raises(ValueError, match="high must be"):
            ATR(period=3).update(high=1.0, low=2.0, close=1.5)


class TestNormalizedSlope:
    def test_uses_lookback_and_atr(self) -> None:
        s = NormalizedSlope(lookback=3, atr_period=14)
        assert s.update(100.0, 2.0) is None
        assert s.update(102.0, 2.0) is None
        assert s.update(104.0, 2.0) is None
        assert s.update(110.0, 2.0) == pytest.approx((110.0 - 100.0) / 2.0)

    def test_undefined_when_atr_missing_or_zero(self) -> None:
        s = NormalizedSlope(lookback=2, atr_period=14)
        for p in (100.0, 101.0, 102.0):
            assert s.update(p, None) is None
        s2 = NormalizedSlope(lookback=2, atr_period=14)
        for p in (100.0, 101.0, 102.0):
            out = s2.update(p, 0.0)
        assert out is None

    def test_undefined_when_ema_not_ready(self) -> None:
        s = NormalizedSlope(lookback=2, atr_period=14)
        assert s.update(None, 2.0) is None


class TestSeparation:
    def test_absolute_and_signed(self) -> None:
        sep = EmaSeparation()
        sep.update(110.0, 100.0, 5.0)
        assert sep.absolute == pytest.approx(10.0)
        assert sep.signed == pytest.approx(10.0)
        assert sep.normalised == pytest.approx(2.0)

    def test_none_when_not_ready(self) -> None:
        sep = EmaSeparation()
        sep.update(None, 100.0, 5.0)
        assert sep.absolute is None
        assert sep.normalised is None

    def test_none_when_atr_zero(self) -> None:
        sep = EmaSeparation()
        sep.update(110.0, 100.0, 0.0)
        assert sep.normalised is None


class TestCrossover:
    def test_bullish_cross(self) -> None:
        assert crossover_direction(99.0, 100.0, 101.0, 100.0) is Direction.LONG

    def test_bearish_cross(self) -> None:
        assert crossover_direction(101.0, 100.0, 99.0, 100.0) is Direction.SHORT

    def test_no_cross_without_sign_change(self) -> None:
        # both differences positive: fast stays above slow, no sign change
        assert crossover_direction(101.0, 100.0, 100.5, 100.0) is None
        assert crossover_direction(99.0, 100.0, 99.5, 100.0) is None

    def test_zero_difference_is_not_a_cross(self) -> None:
        assert crossover_direction(100.0, 100.0, 101.0, 100.0) is None
        assert crossover_direction(99.0, 100.0, 100.0, 100.0) is None

    def test_unready_side_is_none(self) -> None:
        assert crossover_direction(None, 100.0, 101.0, 100.0) is None
        assert crossover_direction(99.0, 100.0, None, 100.0) is None


class TestLinearIntersection:
    def test_known_interior_cross(self) -> None:
        # fast: 10 -> 20, slow: 20 -> 10. They cross at t=0.5, value 15.
        price = linear_intersection(10.0, 20.0, 20.0, 10.0)
        assert price == pytest.approx(15.0)

    def test_cross_at_bar_start(self) -> None:
        assert linear_intersection(15.0, 15.0, 20.0, 10.0) is None

    def test_no_cross_same_side(self) -> None:
        assert linear_intersection(10.0, 8.0, 20.0, 18.0) is None

    def test_zero_current_difference(self) -> None:
        assert linear_intersection(10.0, 12.0, 15.0, 15.0) == pytest.approx(10.0)

    def test_parallel_lines_no_cross(self) -> None:
        assert linear_intersection(10.0, 10.0, 20.0, 20.0) is None


class TestIndicatorStack:
    def test_becomes_ready_after_slow_ema_seeds(self) -> None:
        st = IndicatorStack()
        # readiness means fast, slow and ATR all have values: the slow EMA dominates
        required = indicator_ready_bars(9, 26, 14, 3)
        assert required == 29
        seed_bars = max(9, 26, 14 + 1)
        price = 100.0
        for i in range(seed_bars - 1):
            st.update(mkbar(i, price - 0.5, price + 1, price - 1, price))
            assert not st.is_ready()
        st.update(mkbar(seed_bars - 1, price - 0.5, price + 1, price - 1, price))
        assert st.is_ready()
        assert required > seed_bars  # slope needs extra bars, readiness does not wait for it

    def test_detects_crossover_on_trend_reversal(self) -> None:
        st = IndicatorStack(slope_lookback=2)
        price = 200.0
        idx = 0
        crossings: list[tuple[Direction, float]] = []
        for _ in range(40):
            st.update(mkbar(idx, price - 0.5, price + 1, price - 1, price))
            p = st.pending_crossover()
            if p is not None:
                crossings.append(p)
            price -= 3.0
            idx += 1
        assert crossings == []  # persistent downtrend: no cross
        for _ in range(40):
            st.update(mkbar(idx, price - 0.5, price + 1, price - 1, price))
            p = st.pending_crossover()
            if p is not None:
                crossings.append(p)
            price += 3.0
            idx += 1
        assert len(crossings) == 1
        direction, price_at_cross = crossings[0]
        assert direction is Direction.LONG
        # the cross fires near the trough of the downtrend, not at the reversal's end
        trough = 200.0 - 3.0 * 39
        assert trough <= price_at_cross <= trough + 3.0 * 10

    def test_snapshot_matches_last_update(self) -> None:
        st = IndicatorStack()
        price = 100.0
        for i in range(40):
            st.update(mkbar(i, price - 0.5, price + 1, price - 1, price))
            price += 1.0
        state = st.update(mkbar(40, price - 0.5, price + 1, price - 1, price))
        snap = st.snapshot()
        assert snap.ema_fast == state.ema_fast
        assert snap.ema_slow == state.ema_slow
        assert snap.atr == state.atr
        assert snap.slope_norm == state.slope_norm
        assert snap.ready is True
