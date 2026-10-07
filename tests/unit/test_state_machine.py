"""State machine transition tests: arming, same-bar rejection, expiry, one-position rule."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tradepulse.config.loader import load_default
from tradepulse.config.schema import RegimeConfig
from tradepulse.data.providers.synthetic import make_bar
from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import market_open_ts
from tradepulse.domain.enums import (
    CandleColour,
    DataQuality,
    Direction,
    ExitReason,
    Regime,
    StopTriggerSource,
    TradeState,
    Underlying,
)
from tradepulse.domain.signals import ArmingState, CrossoverEvent, Signal
from tradepulse.domain.trades import OppositeCandleCounter, Trade, TrailingState
from tradepulse.strategy.machine import MachineState, StrategyMachine
from tradepulse.strategy.stops import structural_stop
from tradepulse.strategy.targets import target_hit, target_level

T0 = market_open_ts("2026-01-05")
TRADING_DATE = "2026-01-05"
TICK = 0.05


def under_bar(i: int, o: float, h: float, low_: float, c: float) -> Bar:
    return make_bar(
        ts=T0 + timedelta(seconds=5 * i),
        underlying=Underlying.BANKNIFTY,
        interval="5s",
        instrument="BANKNIFTY-IDX",
        open_=o,
        high=h,
        low=low_,
        close=c,
    )


def opt_bar(
    i: int, o: float, h: float, low_: float, c: float, instrument: str = "OPT-ATM-CE"
) -> Bar:
    return make_bar(
        ts=T0 + timedelta(seconds=5 * i),
        underlying=Underlying.BANKNIFTY,
        interval="5s",
        instrument=instrument,
        open_=o,
        high=h,
        low=low_,
        close=c,
    )


def make_signal(index: int = 5, price: float = 50000.0) -> Signal:
    cross_ts = T0 + timedelta(seconds=5 * index)
    return Signal(
        signal_id=f"SIG-{index}",
        underlying=Underlying.BANKNIFTY,
        direction=Direction.LONG,
        cross_ts=cross_ts,
        cross_bar_ts=cross_ts,
        intersection_price=price,
        frozen_at_ts=cross_ts,
        armed_until_ts=cross_ts + timedelta(seconds=60),
        regime_at_signal=Regime.TRENDING,
        ema9_at_cross=50100.0,
        ema26_at_cross=49900.0,
    )


@pytest.fixture
def machine() -> StrategyMachine:
    return StrategyMachine(config=load_default().strategy, run_id="run-test")


class TestArming:
    def test_arm_freezes_intersection_price(self) -> None:
        arming = ArmingState(underlying=Underlying.BANKNIFTY, arm_window_seconds=60)
        event = CrossoverEvent(
            underlying=Underlying.BANKNIFTY,
            direction=Direction.LONG,
            bar_ts=T0,
            bar_index=0,
            intersection_price=50123.45,
            ema9=50200.0,
            ema26=49900.0,
        )
        arming.arm(event, T0)
        assert arming.is_armed()
        assert arming.intersection_price == 50123.45
        assert arming.armed_until_ts == T0 + timedelta(seconds=60)

    def test_frozen_price_survives_subsequent_bars(self) -> None:
        arming = ArmingState(underlying=Underlying.BANKNIFTY)
        event = CrossoverEvent(
            Underlying.BANKNIFTY, Direction.LONG, T0, 0, 50123.45, 50200.0, 49900.0
        )
        arming.arm(event, T0)
        arming.advance_bar(T0 + timedelta(seconds=5))
        assert arming.intersection_price == 50123.45

    def test_same_bar_touch_is_rejected(self) -> None:
        arming = ArmingState(underlying=Underlying.BANKNIFTY)
        arming.arm(
            CrossoverEvent(Underlying.BANKNIFTY, Direction.LONG, T0, 0, 100.0, 101.0, 99.0), T0
        )
        assert arming.first_touch_allowed(T0) is False
        assert arming.consume_touch(T0) is False

    def test_touch_after_cross_bar_is_allowed(self) -> None:
        arming = ArmingState(underlying=Underlying.BANKNIFTY)
        arming.arm(
            CrossoverEvent(Underlying.BANKNIFTY, Direction.LONG, T0, 0, 100.0, 101.0, 99.0), T0
        )
        assert arming.first_touch_allowed(T0 + timedelta(seconds=5)) is True

    def test_expires_after_sixty_seconds(self) -> None:
        arming = ArmingState(underlying=Underlying.BANKNIFTY, arm_window_seconds=60)
        arming.arm(
            CrossoverEvent(Underlying.BANKNIFTY, Direction.LONG, T0, 0, 100.0, 101.0, 99.0), T0
        )
        assert arming.expire_if_elapsed(T0 + timedelta(seconds=59)) is False
        assert arming.expire_if_elapsed(T0 + timedelta(seconds=60)) is True
        assert arming.is_armed() is False

    def test_only_first_touch_consumes(self) -> None:
        arming = ArmingState(underlying=Underlying.BANKNIFTY)
        arming.arm(
            CrossoverEvent(Underlying.BANKNIFTY, Direction.LONG, T0, 0, 100.0, 101.0, 99.0), T0
        )
        assert arming.consume_touch(T0 + timedelta(seconds=5)) is True
        assert arming.consume_touch(T0 + timedelta(seconds=10)) is False

    def test_recross_supersedes(self) -> None:
        arming = ArmingState(underlying=Underlying.BANKNIFTY)
        arming.arm(
            CrossoverEvent(Underlying.BANKNIFTY, Direction.LONG, T0, 0, 100.0, 101.0, 99.0), T0
        )
        arming.supersede()
        assert arming.is_armed() is False
        assert arming.last_event == "RECROSS_BEFORE_TOUCH"


class TestRegimeGate:
    def test_unresolved_thresholds_yield_unknown_not_choppy(self) -> None:
        from tradepulse.config.schema import RegimeConfig
        from tradepulse.indicators.stack import IndicatorState
        from tradepulse.strategy.regime import RegimeClassifier

        clf = RegimeClassifier(config=RegimeConfig(), stack=None)  # type: ignore[arg-type]
        state = IndicatorState(T0, 100.0, 99.0, 1.0, 1.0, 1.0, 1.0, True)
        assert clf.classify(state) is Regime.UNKNOWN

    def test_only_trending_permits_entry(self, trending_regime_config: RegimeConfig) -> None:
        from tradepulse.strategy.regime import RegimeClassifier

        clf = RegimeClassifier(config=trending_regime_config, stack=None)  # type: ignore[arg-type]
        assert clf.permits_entry(Regime.TRENDING) is True
        assert clf.permits_entry(Regime.CHOPPY) is False
        assert clf.permits_entry(Regime.UNKNOWN) is False


class TestUnderlyingEnablement:
    def test_sensex_is_not_tradeable(self, machine: StrategyMachine) -> None:
        assert machine.is_tradeable(Underlying.SENSEX) is False
        assert machine.is_tradeable(Underlying.NIFTY) is True
        assert machine.is_tradeable(Underlying.BANKNIFTY) is True

    def test_sensex_signal_is_rejected(self, machine: StrategyMachine) -> None:
        machine.set_regime(Underlying.SENSEX, Regime.TRENDING)
        machine.underlyings[Underlying.SENSEX].arming.arm(
            CrossoverEvent(Underlying.SENSEX, Direction.LONG, T0, 0, 100.0, 101.0, 99.0), T0
        )
        assert machine.first_touch(Underlying.SENSEX, T0 + timedelta(seconds=5), 100.0) is None


class TestStops:
    def test_long_stop_is_previous_low_minus_four_ticks(self) -> None:
        bar = under_bar(1, 100.0, 101.0, 99.0, 100.0)
        stop = structural_stop(bar, Direction.LONG, TICK)
        assert stop is not None
        assert stop.level == pytest.approx(99.0 - 4 * 0.05)

    def test_short_stop_is_previous_high_plus_four_ticks(self) -> None:
        bar = under_bar(1, 100.0, 101.0, 99.0, 100.0)
        stop = structural_stop(bar, Direction.SHORT, TICK)
        assert stop is not None
        assert stop.level == pytest.approx(101.0 + 4 * 0.05)

    def test_stop_source_is_underlying_structural(self) -> None:
        bar = under_bar(1, 100.0, 101.0, 99.0, 100.0)
        stop = structural_stop(bar, Direction.LONG, TICK)
        assert stop is not None
        assert stop.trigger_source is StopTriggerSource.UNDERLYING_STRUCTURAL

    def test_missing_previous_bar_yields_no_stop(self) -> None:
        assert structural_stop(None, Direction.LONG, TICK) is None

    def test_option_sl_premium_is_never_derived_from_underlying(self) -> None:
        from tradepulse.strategy.stops import risk_premium

        assert risk_premium(100.0, None) is None
        assert risk_premium(100.0, 98.0) == pytest.approx(2.0)


class TestTargets:
    def test_two_r_and_three_r_levels(self) -> None:
        assert target_level(100.0, 2.0, 2.0) == pytest.approx(104.0)
        assert target_level(100.0, 2.0, 3.0) == pytest.approx(106.0)

    def test_target_not_hit_when_risk_unknown(self) -> None:
        assert target_hit(500.0, 100.0, None, 2.0) is False

    def test_target_hit_is_direction_agnostic(self) -> None:
        # the position is always a long option, so the target is always above entry
        assert target_hit(104.5, 100.0, 2.0, 2.0) is True
        assert target_hit(103.5, 100.0, 2.0, 2.0) is False


class TestTrailing:
    def test_wide_candle_uses_body_midpoint(self) -> None:
        trail = TrailingState(direction=Direction.LONG, wide_candle_threshold=4.0)
        trail.seed(100.0)
        # range = 110 - 100 = 10 > 4, so body midpoint of (100, 110) = 105
        bar = opt_bar(1, 100.0, 111.0, 99.0, 110.0)
        assert trail.update(bar) == pytest.approx(105.0)
        assert trail.basis is not None and trail.basis.value == "OPTION_BODY_MID"

    def test_narrow_candle_uses_low_for_long(self) -> None:
        trail = TrailingState(direction=Direction.LONG, wide_candle_threshold=4.0)
        trail.seed(100.0)
        bar = opt_bar(1, 100.0, 101.0, 97.0, 100.5)  # range 4, not > 4
        assert trail.update(bar) is None
        assert trail.basis is None

    def test_narrow_candle_uses_high_for_short_but_still_ratchets_up(self) -> None:
        """URP-21: SHORT references the candle high, but the ratchet is still max()."""
        trail = TrailingState(direction=Direction.SHORT, wide_candle_threshold=4.0)
        trail.seed(100.0)
        bar = opt_bar(1, 100.0, 101.0, 97.0, 100.5)  # range 4, not > 4
        trail.update(bar)
        assert trail.current_tsl == pytest.approx(101.0)
        assert trail.basis is not None and trail.basis.value == "OPTION_CANDLE_HIGH"

        # a lower reference high is rejected: the ratchet is max() for both directions
        lower = TrailingState(direction=Direction.SHORT, wide_candle_threshold=4.0)
        lower.seed(100.8)
        assert lower.update(opt_bar(2, 100.5, 100.6, 100.4, 100.5)) is None
        assert lower.current_tsl == pytest.approx(100.8)

    def test_exact_threshold_is_not_wide(self) -> None:
        trail = TrailingState(direction=Direction.LONG, wide_candle_threshold=4.0)
        trail.seed(100.0)
        bar = opt_bar(1, 100.0, 102.0, 98.0, 101.0)  # range exactly 4
        assert trail.update(bar) is None

    def test_threshold_is_configurable(self) -> None:
        bar = opt_bar(1, 100.0, 111.0, 99.0, 110.0)  # range 10
        narrow = TrailingState(direction=Direction.LONG, wide_candle_threshold=20.0)
        narrow.seed(100.0)
        # range 10 is not > 20, so the reference is the candle low, which is below the
        # seeded TSL of 100 and therefore rejected as a backwards move
        assert narrow.update(bar) is None

        wide = TrailingState(direction=Direction.LONG, wide_candle_threshold=8.0)
        wide.seed(100.0)
        # range 10 is > 8, so the body midpoint (100,110) -> 105 is used instead
        assert wide.update(bar) == pytest.approx(105.0)

    def test_breach_detection_is_direction_agnostic(self) -> None:
        for d in (Direction.LONG, Direction.SHORT):
            trail = TrailingState(direction=d, wide_candle_threshold=4.0)
            trail.seed(100.0)
            assert trail.breached_by(100.0) is True
            assert trail.breached_by(99.5) is True
            assert trail.breached_by(100.5) is False


class TestOppositeCandles:
    def test_one_opposite_allowed_two_exit_long(self) -> None:
        c = OppositeCandleCounter(direction=Direction.LONG, limit=2)
        assert c.observe(CandleColour.RED) is False
        assert c.observe(CandleColour.RED) is True

    def test_green_resets_long(self) -> None:
        c = OppositeCandleCounter(direction=Direction.LONG, limit=2)
        c.observe(CandleColour.RED)
        assert c.observe(CandleColour.GREEN) is False
        assert c.count == 0
        assert c.observe(CandleColour.RED) is False

    def test_green_is_opposite_for_short(self) -> None:
        c = OppositeCandleCounter(direction=Direction.SHORT, limit=2)
        assert c.observe(CandleColour.RED) is False
        assert c.observe(CandleColour.GREEN) is False
        assert c.observe(CandleColour.GREEN) is True

    def test_doji_is_neither(self) -> None:
        c = OppositeCandleCounter(direction=Direction.LONG, limit=2)
        assert c.is_opposite(CandleColour.DOJI) is False


class TestTradeLifecycle:
    def _armed_machine(self) -> tuple[StrategyMachine, Signal]:
        machine = StrategyMachine(config=load_default().strategy, run_id="run-test")
        machine.set_regime(Underlying.BANKNIFTY, Regime.TRENDING)
        signal = make_signal()
        machine.arm_signal(signal)
        return machine, signal

    def test_open_position_seeds_tsl_at_entry(self) -> None:
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal, 100.0, under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0), TICK, TRADING_DATE
        )
        machine.open_position(intent, "T1", "2026-01-05")
        assert machine.state is MachineState.IN_POSITION
        assert machine.trade is not None
        assert machine.trailing is not None
        assert machine.trailing.current_tsl == pytest.approx(100.0)

    def test_one_position_rule(self) -> None:
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal, 100.0, under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0), TICK, TRADING_DATE
        )
        machine.open_position(intent, "T1", TRADING_DATE)
        with pytest.raises(RuntimeError, match="one-position"):
            machine.open_position(intent, "T2", TRADING_DATE)

    def test_tsl_hit_exits(self) -> None:
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal, 100.0, under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0), TICK, TRADING_DATE
        )
        machine.open_position(intent, "T1", TRADING_DATE)
        assert machine.trailing is not None
        machine.trailing.current_tsl = 98.0
        exit_intent = machine.on_option_5s_bar(opt_bar(5, 100.0, 100.5, 97.0, 99.0))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.TRAILING_STOP
        assert machine.state is MachineState.FLAT

    def test_initial_stop_takes_precedence_over_target(self) -> None:
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal,
            100.0,
            under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0),
            TICK,
            TRADING_DATE,
            risk_per_unit=2.0,
            target_variant=2.0,
        )
        trade = machine.open_position(intent, "T1", TRADING_DATE)
        from dataclasses import replace

        machine.trade = replace(trade, option_sl_premium=98.0)
        machine.trailing = TrailingState(direction=Direction.LONG, wide_candle_threshold=4.0)
        machine.trailing.seed(100.0)
        # bar spans both the 98 stop and the 104 target
        exit_intent = machine.on_option_5s_bar(opt_bar(5, 100.0, 105.0, 97.0, 104.0))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.INITIAL_STOP

    def test_two_opposite_candles_exit(self) -> None:
        """Reachable only when each red candle holds above the prior candle's low.

        The TSL is the previous candle's low, so a monotonically falling market hits the
        TSL first (see the next test). The two-red-candle rule fires in a structure
        with rising lows: green establishes the TSL, then red candles that dip without
        breaching it.
        """
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal, 100.0, under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0), TICK, TRADING_DATE
        )
        machine.open_position(intent, "T1", TRADING_DATE)
        assert machine.trailing is not None
        machine.trailing.current_tsl = 50.0  # well out of the way for these bars

        # green: sets TSL to 99.0
        assert machine.on_option_5s_bar(opt_bar(5, 100.0, 101.0, 99.0, 100.5)) is None
        assert machine.trailing.current_tsl == pytest.approx(99.0)
        # first red: low 99.5 stays above the TSL
        assert machine.on_option_5s_bar(opt_bar(6, 100.5, 100.6, 99.5, 100.0)) is None
        assert machine.trailing.current_tsl == pytest.approx(99.5)
        # second consecutive red: low 99.6 holds, but the colour rule fires
        exit_intent = machine.on_option_5s_bar(opt_bar(7, 100.0, 100.1, 99.6, 99.8))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.OPPOSITE_CANDLES
        assert machine.state is MachineState.FLAT

    def test_falling_market_hits_tsl_before_second_red_candle(self) -> None:
        """Documents a real characteristic of the specified strategy.

        For a LONG the TSL is the previous candle's low, so a market that keeps making
        lower lows exits via TSL on the first red candle and the two-red-candle rule
        never fires. The rule only contributes in a rising-lows structure.
        """
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal, 100.0, under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0), TICK, TRADING_DATE
        )
        machine.open_position(intent, "T1", TRADING_DATE)
        # the TSL is seeded at the entry premium of 100.0 and trails immediately
        assert machine.on_option_5s_bar(opt_bar(5, 100.2, 101.5, 100.1, 101.0)) is None
        assert machine.trailing is not None
        assert machine.trailing.current_tsl == pytest.approx(100.1)
        # this red candle makes a lower low and breaches the TSL
        exit_intent = machine.on_option_5s_bar(opt_bar(6, 101.0, 101.1, 99.5, 100.0))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.TRAILING_STOP

    def test_unresolved_option_data_records_no_position(self) -> None:
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal,
            100.0,
            under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0),
            TICK,
            TRADING_DATE,
            risk_per_unit=None,
            unresolved_reason="option SL premium undetermined (URP-10)",
        )
        trade = machine.mark_unresolved_entry(intent, "T1", TRADING_DATE)
        assert trade.state is TradeState.DATA_UNRESOLVED
        assert trade.risk_per_unit is None
        assert trade.data_quality is DataQuality.UNRESOLVED_OPTION_DATA
        assert machine.state is MachineState.FLAT

    def test_forced_exit_inactive_until_urp14_resolved(self) -> None:
        machine, signal = self._armed_machine()
        intent = machine.build_entry(
            signal, 100.0, under_bar(4, 50000.0, 50010.0, 49990.0, 50000.0), TICK, TRADING_DATE
        )
        machine.open_position(intent, "T1", TRADING_DATE)
        assert machine.forced_exit_time is None
        assert machine.check_forced_exit(T0 + timedelta(hours=6)) is None
        assert machine.position_open is True


class TestTradeInvariants:
    def test_r_is_none_without_risk(self) -> None:
        trade = Trade(
            trade_id="T",
            run_id="R",
            signal_id="S",
            underlying=Underlying.BANKNIFTY,
            contract_id=None,
            expiry=None,
            dte=0,
            expiry_kind=None,
            direction=Direction.LONG,
        )
        closed = trade.close_position(T0, 110.0, ExitReason.TRAILING_ONLY)
        assert closed.option_R_multiple is None
        assert closed.has_valid_r() is False

    def test_r_computed_when_risk_known(self) -> None:
        trade = Trade(
            trade_id="T",
            run_id="R",
            signal_id="S",
            underlying=Underlying.BANKNIFTY,
            contract_id=None,
            expiry=None,
            dte=0,
            expiry_kind=None,
            direction=Direction.LONG,
            risk_per_unit=2.0,
            option_entry_price=100.0,
        )
        closed = trade.close_position(T0, 104.0, ExitReason.TARGET)
        assert closed.option_R_multiple == pytest.approx(2.0)
        assert closed.pnl_gross == pytest.approx(4.0)

    def test_underlying_and_option_values_stay_separate(self) -> None:
        trade = Trade(
            trade_id="T",
            run_id="R",
            signal_id="S",
            underlying=Underlying.BANKNIFTY,
            contract_id=None,
            expiry=None,
            dte=0,
            expiry_kind=None,
            direction=Direction.LONG,
            underlying_stop_level=49980.0,
            option_entry_price=100.0,
        )
        assert trade.underlying_stop_level == 49980.0
        assert trade.option_entry_price == 100.0
        assert trade.option_sl_premium is None
        assert trade.risk_per_unit is None
