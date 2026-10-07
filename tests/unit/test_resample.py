"""Resampling and coverage tests.

The central property: a gap must never become a flat candle.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.conftest import SESSION, t0
from tradepulse.recorder.gaps import connection_gap
from tradepulse.recorder.models import CoverageStatus, FeedLevel, RawTick, RecorderSource
from tradepulse.resample.buckets import (
    INTERVAL_SECONDS,
    EmptyBucketError,
    completeness_ratio,
    coverage_summary,
    floor_bucket,
    resample,
    resample_dense,
    skew_observations,
    to_strategy_bar,
    to_strategy_bars,
)


def tick(offset: float, price: float, *, key: str = "nse_fo|OPT", seq: int = 1) -> RawTick:
    return RawTick(
        receive_ts=t0(offset),
        instrument_key=key,
        exchange_segment="nse_fo",
        instrument_token="OPT",
        level=FeedLevel.DEPTH,
        message_type="SFeedScrip",
        source=RecorderSource.KOTAK_SFEED,
        underlying="BANKNIFTY",
        last_traded_price=price,
        exchange_ts=t0(offset),
        trading_date="2026-01-05",
        seq=seq,
    )


class TestIntervalSupport:
    def test_all_required_intervals_are_supported(self) -> None:
        assert set(INTERVAL_SECONDS) == {"1s", "5s", "1m", "5m"}

    def test_unknown_interval_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown interval"):
            resample([tick(0, 100.0)], "3m")

    def test_floor_bucket_snaps_to_the_interval(self) -> None:
        assert floor_bucket(t0(7), 5) == t0(5)
        assert floor_bucket(t0(7), 1) == t0(7)
        assert floor_bucket(t0(299), 300) == t0(0)


class TestOneSecondCandles:
    def test_one_tick_per_second_becomes_one_candle(self) -> None:
        bars = resample([tick(float(i), 100.0 + i) for i in range(5)], "1s")
        assert len(bars) == 5
        assert all(b.interval == "1s" for b in bars)
        assert all(b.tick_count == 1 for b in bars)
        assert all(b.coverage is CoverageStatus.COMPLETE for b in bars)

    def test_ohlc_within_one_second(self) -> None:
        bars = resample([tick(0, 100.0, seq=1), tick(0, 101.5, seq=2), tick(0, 99.5, seq=3)], "1s")
        assert len(bars) == 1
        bar = bars[0]
        assert bar.open == pytest.approx(100.0)
        assert bar.high == pytest.approx(101.5)
        assert bar.low == pytest.approx(99.5)
        assert bar.close == pytest.approx(99.5)


class TestFiveSecondCandles:
    def test_five_ticks_in_a_five_second_window(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)]
        bars = resample(ticks, "5s")
        assert len(bars) == 1
        bar = bars[0]
        assert bar.open == pytest.approx(100.0)
        assert bar.high == pytest.approx(104.0)
        assert bar.low == pytest.approx(100.0)
        assert bar.close == pytest.approx(104.0)
        assert bar.tick_count == 5
        assert bar.coverage is CoverageStatus.COMPLETE

    def test_single_tick_in_a_five_second_window_is_partial(self) -> None:
        bars = resample([tick(1, 100.0)], "5s")
        assert bars[0].tick_count == 1
        assert bars[0].filled_sub_intervals == 1
        assert bars[0].sub_interval_count == 5
        assert bars[0].coverage is CoverageStatus.PARTIAL

    def test_two_five_second_candles(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(10)]
        bars = resample(ticks, "5s")
        assert len(bars) == 2
        assert bars[0].close == pytest.approx(104.0)
        assert bars[1].open == pytest.approx(105.0)

    def test_uses_receive_time_for_index_candles(self) -> None:
        """The index feed has no exchange timestamp, so arrival time is the only anchor.

        This is recorded as coverage metadata rather than hidden: the strategy consumes
        these candles, so the approximation has to travel with them.
        """
        index_style = replace(
            tick(3, 24000.0), exchange_ts=None, message_type="SFeedIndex", level=FeedLevel.INDEX
        )
        bars = resample([index_style], "5s")
        assert bars[0].ts == t0(0)
        assert bars[0].exchange_ts_present is False
        assert bars[0].timestamp_skew_ms_max is None


class TestMinuteAndFiveMinute:
    def test_one_minute_candle(self) -> None:
        ticks = [tick(float(i * 5), 100.0 + i, seq=i + 1) for i in range(12)]
        bars = resample(ticks, "1m")
        assert len(bars) == 1
        assert bars[0].ts == t0(0)
        # 12 distinct seconds were observed out of the 60 the bucket spans
        assert bars[0].sub_interval_count == 60
        assert bars[0].filled_sub_intervals == 12
        assert bars[0].coverage is CoverageStatus.PARTIAL

    def test_five_minute_candles(self) -> None:
        ticks = [tick(float(i * 5), 100.0 + i, seq=i + 1) for i in range(120)]
        bars = resample(ticks, "5m")
        assert len(bars) == 2
        assert all(b.interval == "5m" for b in bars)

    def test_regime_timeframe_built_from_five_minute_candles(self) -> None:
        ticks = [tick(float(i * 5), 100.0 + i, seq=i + 1) for i in range(375)]
        bars = resample(ticks, "5m")
        # 375 five-second ticks span 1875 seconds, which is 7 five-minute buckets
        assert len(bars) == 7
        assert bars[0].ts == t0(0)
        assert bars[-1].ts == t0(1800)


class TestGapHandling:
    def test_missing_interval_is_omitted_not_flattened(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)] + [
            tick(float(i), 200.0 + i, seq=100 + i) for i in range(5, 10)
        ]
        bars = resample(ticks, "5s")
        assert [b.ts for b in bars] == [t0(0), t0(5)]

    def test_dense_view_emits_the_hole_with_null_prices(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)]
        bars = resample_dense(ticks, "5s", start=t0(0), end=t0(15))
        assert len(bars) == 3
        assert bars[0].has_prices is True
        assert bars[1].has_prices is False
        assert all(b.close is None and b.high is None for b in bars[1:])

    def test_empty_bucket_marked_unknown_when_no_gap_explains_it(self) -> None:
        bars = resample_dense([tick(0, 100.0)], "5s", start=t0(0), end=t0(10))
        assert bars[1].coverage is CoverageStatus.UNKNOWN
        assert bars[1].coverage is not CoverageStatus.GAP

    def test_empty_bucket_marked_gap_when_a_gap_overlaps(self) -> None:
        gap = connection_gap(SESSION, t0(5), t0(12))
        bars = resample_dense(
            [tick(0, 100.0), tick(1, 100.5), tick(2, 101.0)],
            "5s",
            start=t0(0),
            end=t0(15),
            gaps=[gap],
        )
        assert bars[0].coverage is CoverageStatus.PARTIAL  # 3 of 5 seconds
        assert bars[1].coverage is CoverageStatus.GAP
        assert bars[2].coverage is CoverageStatus.GAP

    def test_a_gap_starting_inside_a_bucket_marks_that_bucket_too(self) -> None:
        """Overlap is judged against the bucket, not just against bucket boundaries."""
        gap = connection_gap(SESSION, t0(4), t0(8))
        bars = resample_dense(
            [tick(0, 100.0), tick(1, 100.5), tick(2, 101.0), tick(3, 101.5), tick(4, 102.0)],
            "5s",
            start=t0(0),
            end=t0(15),
            gaps=[gap],
        )
        assert bars[0].coverage is CoverageStatus.GAP
        assert bars[1].coverage is CoverageStatus.GAP

    def test_partially_covered_bucket_overlapping_a_gap_is_gap(self) -> None:
        gap = connection_gap(SESSION, t0(4), t0(8))
        bars = resample_dense(
            [tick(0, 100.0), tick(7, 101.0)], "5s", start=t0(5), end=t0(10), gaps=[gap]
        )
        assert bars[0].coverage is CoverageStatus.GAP
        assert bars[0].has_prices is True

    def test_gap_does_not_contaminate_neighbouring_buckets(self) -> None:
        gap = connection_gap(SESSION, t0(6), t0(9))
        bars = resample_dense(
            [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)],
            "5s",
            start=t0(0),
            end=t0(15),
            gaps=[gap],
        )
        assert bars[0].coverage is CoverageStatus.COMPLETE  # [0,5)
        assert bars[1].coverage is CoverageStatus.GAP  # [5,10)

    def test_session_wide_gap_applies_to_every_instrument(self) -> None:
        gap = connection_gap(SESSION, t0(0), t0(10))
        bars = resample_dense(
            [tick(0, 100.0, key="nse_fo|A")],
            "5s",
            start=t0(0),
            end=t0(5),
            gaps=[gap],
            instrument_key="nse_fo|A",
        )
        assert bars[0].coverage is CoverageStatus.GAP


class TestCoverageReporting:
    def test_coverage_summary_counts_each_status(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)]
        bars = resample_dense(ticks, "5s", start=t0(0), end=t0(20))
        summary = coverage_summary(bars)
        assert summary["COMPLETE"] == 1
        assert summary["UNKNOWN"] == 3
        assert summary["GAP"] == 0

    def test_completeness_ratio(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)]
        bars = resample_dense(ticks, "5s", start=t0(0), end=t0(10))
        assert completeness_ratio(bars) == pytest.approx(0.5)

    def test_zero_bars_gives_zero_ratio_not_a_division_error(self) -> None:
        assert completeness_ratio([]) == 0.0


class TestNoFabricatedCandles:
    def test_empty_bucket_cannot_become_a_strategy_bar(self) -> None:
        bars = resample_dense([], "5s", start=t0(0), end=t0(5))
        with pytest.raises(EmptyBucketError, match="never be turned into a flat candle"):
            to_strategy_bar(bars[0])

    def test_bars_without_prices_are_dropped_from_the_strategy_view(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)]
        bars = resample_dense(ticks, "5s", start=t0(0), end=t0(15))
        strategy_bars = to_strategy_bars(bars)
        assert len(strategy_bars) == 1
        assert strategy_bars[0].close == pytest.approx(104.0)

    def test_no_price_is_never_defaulted_to_the_previous_close(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)]
        bars = resample_dense(ticks, "5s", start=t0(0), end=t0(15))
        assert bars[1].close is None
        assert bars[1].open is None
        assert bars[1].high is None
        assert bars[1].low is None

    def test_volume_is_none_until_cumulative_totals_exist(self) -> None:
        single = resample([tick(0, 100.0)], "5s")
        assert single[0].volume is None

    def test_strategy_bar_is_a_real_engine_bar(self) -> None:
        ticks = [tick(float(i), 100.0 + i, seq=i + 1) for i in range(5)]
        bars = resample_dense(ticks, "5s", start=t0(0), end=t0(5))
        b = to_strategy_bar(bars[0])
        assert b.close == pytest.approx(104.0)
        assert b.high == pytest.approx(104.0)
        assert b.low == pytest.approx(100.0)


class TestTimestampSkewReporting:
    def test_skew_is_carried_into_the_candle(self) -> None:
        skewed = replace(tick(0, 100.0), timestamp_skew_ms=250.0)
        bars = resample([skewed], "5s")
        assert bars[0].timestamp_skew_ms_max == pytest.approx(250.0)

    def test_skew_stats_are_reported(self) -> None:
        ticks = []
        for skew in (100.0, 200.0, 300.0):
            ticks.append(replace(tick(0, 100.0), timestamp_skew_ms=skew))
        bars = resample(ticks, "5s")
        stats = skew_observations(bars)
        assert stats["count"] == 1.0
        assert stats["max_ms"] == pytest.approx(300.0)

    def test_absent_skew_reports_none_not_zero(self) -> None:
        bars = resample([tick(0, 100.0)], "5s")
        stats = skew_observations(bars)
        assert stats["count"] == 0.0
        assert stats["mean_ms"] is None


class TestDeterminism:
    def test_same_input_same_output(self) -> None:
        ticks = [tick(float(i), 100.0 + (i % 3), seq=i + 1) for i in range(20)]
        a = resample(ticks, "5s")
        b = resample(list(reversed(ticks)), "5s")
        assert [(x.ts, x.open, x.close, x.coverage) for x in a] == [
            (x.ts, x.open, x.close, x.coverage) for x in b
        ]

    def test_out_of_order_ticks_sort_into_the_right_bucket(self) -> None:
        late = tick(4, 104.0, seq=2)
        early = tick(1, 101.0, seq=1)
        bars = resample([late, early], "5s")
        assert len(bars) == 1
        assert bars[0].open == pytest.approx(101.0)
        assert bars[0].close == pytest.approx(104.0)

    def test_instrument_filter_is_honoured(self) -> None:
        ticks = [tick(0, 100.0, key="nse_fo|A"), tick(0, 200.0, key="nse_fo|B")]
        bars = resample_dense(ticks, "5s", start=t0(0), end=t0(5), instrument_key="nse_fo|A")
        assert bars[0].close == pytest.approx(100.0)


def test_timedelta_used() -> None:
    assert timedelta(seconds=5) == timedelta(milliseconds=5000)


def test_datetime_is_tz_aware() -> None:
    assert t0(0).tzinfo is not None
    assert isinstance(t0(0), datetime)
