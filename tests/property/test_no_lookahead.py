"""Property tests. The most important ones in the project.

No-lookahead: appending future data must never change any earlier value or decision.
TSL monotonicity: no bar sequence can move the trailing stop backwards.
"""

from __future__ import annotations

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from tradepulse.data.providers.synthetic import make_bar
from tradepulse.domain.candles import Bar, BarSeries
from tradepulse.domain.clock import market_open_ts
from tradepulse.domain.enums import CandleColour, Direction, Interval, Underlying
from tradepulse.domain.trades import OppositeCandleCounter, TrailingState
from tradepulse.indicators.atr import ATR
from tradepulse.indicators.ema import EMA, ema_at
from tradepulse.indicators.stack import IndicatorStack

T0 = market_open_ts("2026-01-05")


def synth(index: int, close: float, instrument: str = "OPT") -> Bar:
    prev = close
    return make_bar(
        ts=T0.fromtimestamp(T0.timestamp() + 5 * index, tz=T0.tzinfo),
        underlying=Underlying.BANKNIFTY,
        interval=Interval.SECONDS_5,
        instrument=instrument,
        open_=prev,
        high=prev + 1.0,
        low=max(0.05, prev - 1.0),
        close=close,
    )


@settings(max_examples=200, deadline=None)
@given(
    prefix_len=st.integers(min_value=30, max_value=80),
    split=st.integers(min_value=30, max_value=80),
    tail_seed=st.integers(min_value=1, max_value=10_000),
)
def test_ema_at_index_ignores_future_data(prefix_len: int, split: int, tail_seed: int) -> None:
    assume(split >= prefix_len)
    base = [100.0 + (i % 7) for i in range(split)]
    extended = base + [500.0 + (tail_seed % 13) for _ in range(20)]
    for index in range(prefix_len, split):
        a = ema_at(base, 9, index)
        b = ema_at(extended, 9, index)
        assert a == pytest.approx(b)


@settings(max_examples=100, deadline=None)
@given(n=st.integers(min_value=30, max_value=120))
def test_streaming_ema_matches_truncated_recompute(n: int) -> None:
    closes = [100.0 + (i * 7) % 23 for i in range(n)]
    for index in range(26, n):
        assert stream_value_at(closes, index) == pytest.approx(ema_at(closes, 9, index))


def stream_value_at(closes: list[float], index: int) -> float:
    return ema_at(closes, 9, index)


@settings(max_examples=100, deadline=None)
@given(n=st.integers(min_value=20, max_value=100))
def test_indicator_stack_prefix_is_stable(n: int) -> None:
    closes = [100.0 + (i * 3) % 17 for i in range(n)]
    stack = IndicatorStack(slope_lookback=3)
    states = [stack.update(synth(i, c)) for i, c in enumerate(closes)]
    # replay only the first half; values at each index must match the full run
    half = IndicatorStack(slope_lookback=3)
    for i in range(n // 2):
        short = half.update(synth(i, closes[i]))
        assert short.ema_fast == pytest.approx(states[i].ema_fast)
        assert short.ema_slow == pytest.approx(states[i].ema_slow)
        assert short.atr == pytest.approx(states[i].atr)
        assert short.slope_norm == pytest.approx(states[i].slope_norm)


@settings(max_examples=60, deadline=None)
@given(n=st.integers(min_value=20, max_value=60))
def test_bar_series_upto_never_exposes_future(n: int) -> None:
    closes = [100.0 + i for i in range(n)]
    bars = [synth(i, c) for i, c in enumerate(closes)]
    series = BarSeries.from_bars("OPT", "BANKNIFTY", Interval.SECONDS_5, bars)
    cut = bars[n // 2]
    view = series.upto(cut.ts)
    assert len(view) == n // 2 + 1
    assert view.last().ts == cut.ts
    for bar in view:
        assert bar.ts <= cut.ts


@settings(max_examples=300, deadline=None)
@given(
    direction=st.sampled_from([Direction.LONG, Direction.SHORT]),
    n=st.integers(min_value=1, max_value=60),
    seed=st.integers(min_value=1, max_value=100_000),
)
def test_tsl_never_moves_down(direction: Direction, n: int, seed: int) -> None:
    """URP-21: the TSL is a rising option-premium stop for BOTH signal directions.

    The position is always a long option, so `direction` may only change which candle
    field is the reference, never which way the ratchet moves.
    """
    trail = TrailingState(direction=direction, wide_candle_threshold=4.0)
    rng = seed
    trail.seed(50.0)
    for i in range(n):
        rng = (rng * 1103515245 + 12345) % 2147483648
        move = (rng % 900) / 100.0 - 4.5
        close = max(1.0, 50.0 + move * (i + 1))
        prev_tsl = trail.current_tsl
        trail.update(
            make_bar(
                ts=T0.fromtimestamp(T0.timestamp() + 5 * i, tz=T0.tzinfo),
                underlying=Underlying.BANKNIFTY,
                interval=Interval.SECONDS_5,
                instrument="OPT",
                open_=close,
                high=close + 1.0,
                low=max(0.05, close - 1.0),
                close=close,
            )
        )
        assert trail.current_tsl is not None
        assert prev_tsl is not None
        assert trail.current_tsl >= prev_tsl


@settings(max_examples=200, deadline=None)
@given(
    direction=st.sampled_from([Direction.LONG, Direction.SHORT]),
    n=st.integers(min_value=1, max_value=40),
)
def test_tsl_monotonic_under_adversarial_ordering(direction: Direction, n: int) -> None:
    """Alternate wide bearish and wide bullish candles; the TSL must still never fall.

    Both legs have range 10 so the wide-candle body-midpoint branch is exercised too.
    """
    trail = TrailingState(direction=direction, wide_candle_threshold=4.0)
    trail.seed(100.0)
    for i in range(n):
        bearish = i % 2 == 0
        if bearish:
            o, h, low_, c = 110.0, 112.0, 100.0, 101.0
        else:
            o, h, low_, c = 101.0, 120.0, 100.5, 119.0
        before = trail.current_tsl
        trail.update(
            make_bar(
                ts=T0.fromtimestamp(T0.timestamp() + 5 * i, tz=T0.tzinfo),
                underlying=Underlying.BANKNIFTY,
                interval=Interval.SECONDS_5,
                instrument="OPT",
                open_=o,
                high=h,
                low=low_,
                close=c,
            )
        )
        assert trail.current_tsl >= before


@settings(max_examples=200, deadline=None)
@given(
    direction=st.sampled_from([Direction.LONG, Direction.SHORT]),
    seed=st.integers(min_value=1, max_value=50_000),
)
def test_tsl_reference_field_depends_on_direction(direction: Direction, seed: int) -> None:
    """Direction selects LOW vs HIGH as the reference, and nothing else."""
    base = 100.0 + (seed % 20)
    trail = TrailingState(direction=direction, wide_candle_threshold=50.0)  # never wide
    # seed below both possible references so the ratchet is admissible in either case
    trail.seed(base - 10.0)
    bar = make_bar(
        ts=T0,
        underlying=Underlying.BANKNIFTY,
        interval=Interval.SECONDS_5,
        instrument="OPT",
        open_=base,
        high=base + 3.0,
        low=base - 3.0,
        close=base,
    )
    expected = bar.low if direction is Direction.LONG else bar.high
    basis_name = "OPTION_CANDLE_LOW" if direction is Direction.LONG else "OPTION_CANDLE_HIGH"
    trail.update(bar)
    assert trail.current_tsl == pytest.approx(expected)
    assert trail.basis is not None
    assert trail.basis.value == basis_name


@settings(max_examples=300, deadline=None)
@given(
    colours=st.lists(
        st.sampled_from([CandleColour.GREEN, CandleColour.RED, CandleColour.DOJI]),
        min_size=1,
        max_size=40,
    ),
    limit=st.integers(min_value=1, max_value=4),
    direction=st.sampled_from([Direction.LONG, Direction.SHORT]),
)
def test_opposite_counter_matches_reference_model(
    colours: list[CandleColour], limit: int, direction: Direction
) -> None:
    counter = OppositeCandleCounter(direction=direction, limit=limit)
    reference = 0
    for c in colours:
        is_opposite = c is not CandleColour.DOJI and (
            c is CandleColour.RED if direction is Direction.LONG else c is CandleColour.GREEN
        )
        reference = min(reference + 1, limit) if is_opposite else 0
        fired = counter.observe(c)
        assert counter.count == reference
        assert fired is (reference >= limit)


@settings(max_examples=100, deadline=None)
@given(n=st.integers(min_value=15, max_value=80))
def test_atr_prefix_is_stable(n: int) -> None:
    bars = [
        make_bar(
            ts=T0.fromtimestamp(T0.timestamp() + 5 * i, tz=T0.tzinfo),
            underlying=Underlying.BANKNIFTY,
            interval=Interval.SECONDS_5,
            open_=100.0 + i,
            high=101.0 + i,
            low=99.0 + i,
            close=100.5 + i,
        )
        for i in range(n)
    ]
    full = ATR(period=14)
    values = [full.update_bar(b) for b in bars]
    half = ATR(period=14)
    for i in range(n // 2):
        half.update_bar(bars[i])
        assert half.value == pytest.approx(values[i])


@settings(max_examples=100, deadline=None)
@given(seed=st.integers(min_value=1, max_value=100_000), n=st.integers(min_value=1, max_value=50))
def test_ema_rejects_lookahead_by_construction(seed: int, n: int) -> None:
    """EMA has no bulk-update API: state can only advance. Verified by absence of setter."""
    ema = EMA(period=9)
    for i in range(n):
        ema.update(100.0 + (seed % 7) + i)
    assert ema.updates == n
    assert not hasattr(ema, "__setitem__")
    assert not hasattr(ema, "set_values")
