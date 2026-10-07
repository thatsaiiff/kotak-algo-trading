"""Golden end-to-end replay: fully hand-simulated sessions with every value asserted.

Synthetic fixtures only. These tests prove the engine's arithmetic, not the strategy's
profitability. No figure here may ever be presented as trading performance.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from tradepulse.config.loader import load_default
from tradepulse.data.providers.synthetic import make_bar
from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import market_open_ts
from tradepulse.domain.enums import (
    Direction,
    ExitReason,
    OptionType,
    Regime,
    StopTriggerSource,
    TradeState,
    TslReferenceBasis,
    Underlying,
)
from tradepulse.domain.instruments import OptionContract
from tradepulse.domain.signals import Signal
from tradepulse.domain.trades import TrailingState
from tradepulse.strategy.machine import MachineState, StrategyMachine
from tradepulse.strategy.stops import structural_stop
from tradepulse.strategy.targets import target_level

T0 = market_open_ts("2026-01-05")
TRADING_DATE = "2026-01-05"
TICK = 0.05

# entry 100, risk 2 -> 2R = 104, 3R = 106
ENTRY = 100.0
RISK = 2.0


def under(i: int, o: float, h: float, low_: float, c: float) -> Bar:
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


def opt(i: int, o: float, h: float, low_: float, c: float) -> Bar:
    return make_bar(
        ts=T0 + timedelta(seconds=5 * i),
        underlying=Underlying.BANKNIFTY,
        interval="5s",
        instrument="BN-ATM-CE",
        open_=o,
        high=h,
        low=low_,
        close=c,
    )


def signal_for(direction: Direction) -> Signal:
    return Signal(
        signal_id=f"SIG-{direction.value}",
        underlying=Underlying.BANKNIFTY,
        direction=direction,
        cross_ts=T0,
        cross_bar_ts=T0,
        intersection_price=50000.0,
        frozen_at_ts=T0,
        armed_until_ts=T0 + timedelta(seconds=60),
        regime_at_signal=Regime.TRENDING,
        ema9_at_cross=50200.0,
        ema26_at_cross=49800.0,
    )


def machine_with(direction: Direction = Direction.LONG) -> tuple[StrategyMachine, Signal]:
    machine = StrategyMachine(config=load_default().strategy, run_id="run-golden")
    machine.set_regime(Underlying.BANKNIFTY, Regime.TRENDING)
    sig = signal_for(direction)
    machine.arm_signal(sig)
    return machine, sig


class TestStructuralStopArithmetic:
    def test_long_stop_is_prev_low_minus_four_ticks(self) -> None:
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        stop = structural_stop(prev, Direction.LONG, TICK)
        assert stop is not None
        assert stop.level == pytest.approx(49990.0 - 4 * 0.05)
        assert stop.level == pytest.approx(49989.80)
        assert stop.trigger_source is StopTriggerSource.UNDERLYING_STRUCTURAL

    def test_short_stop_is_prev_high_plus_four_ticks(self) -> None:
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        stop = structural_stop(prev, Direction.SHORT, TICK)
        assert stop is not None
        assert stop.level == pytest.approx(50010.0 + 4 * 0.05)
        assert stop.level == pytest.approx(50010.20)


class TestLongSessionHandComputed:
    """Bar plan, each step's TSL derived by hand.

    TSL is seeded at the entry premium of 100.0. For a LONG the reference is the
    candle's own low, and the exit check runs against the TSL from the PREVIOUS candle.

      bar0 o100.2 h100.50 l100.10 c100.40  range 0.40 <= 4 -> ref = low 100.10
           check: low 100.10 > TSL 100.00 -> hold;  TSL -> 100.10
      bar1 o100.4 h100.8 l100.20 c100.70  range 0.60 <= 4 -> ref = low 100.20
           check: low 100.20 > TSL 100.10 -> hold;  TSL -> 100.20
      bar2 o100.7 h101.0 l100.25 c100.90  range 0.75 <= 4 -> ref = low 100.25
           check: low 100.25 > TSL 100.20 -> hold;  TSL -> 100.25
      bar3 wide: o100.9 h104.5 l100.30 c103.50  range 4.20 > 4 -> ref = body mid
           (100.90 + 103.50)/2 = 102.20
           check: low 100.30 > TSL 100.25 -> hold;  TSL -> 102.20
      bar4 o103.5 h103.6 l101.50 c102.0
           check: low 101.50 <= TSL 102.20 -> TRAILING_STOP, fill 102.20
           R = (102.20 - 100.00) / 2.00 = 1.10

    The session runs with target_variant=None so the trailing logic is the only exit in
    play. Target arithmetic is verified separately in TestTargetArithmetic.
    """

    def test_full_trailing_lifecycle(self) -> None:
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(
            signal, ENTRY, prev, TICK, TRADING_DATE, risk_per_unit=RISK, target_variant=None
        )
        assert intent.underlying_stop is not None
        assert intent.underlying_stop.level == pytest.approx(49989.80)

        trade = machine.open_position(intent, "T-LONG", TRADING_DATE)
        assert trade.state is TradeState.IN_POSITION
        assert trade.option_entry_price == ENTRY
        assert trade.underlying_stop_level == pytest.approx(49989.80)
        assert trade.risk_per_unit == RISK
        assert machine.trailing is not None
        assert machine.trailing.current_tsl == pytest.approx(100.00)

        plan = [
            (0, 100.2, 100.50, 100.10, 100.40, 100.10),
            (1, 100.4, 100.80, 100.20, 100.70, 100.20),
            (2, 100.7, 101.00, 100.25, 100.90, 100.25),
            (3, 100.9, 104.50, 100.30, 103.50, 102.20),
        ]
        for i, o, h, low_, c, expected_tsl in plan:
            assert machine.on_option_5s_bar(opt(i, o, h, low_, c)) is None
            assert machine.trailing is not None
            assert machine.trailing.current_tsl == pytest.approx(expected_tsl), f"bar{i}"

        assert machine.trailing.basis is TslReferenceBasis.OPTION_BODY_MID
        exit_intent = machine.on_option_5s_bar(opt(4, 103.50, 103.60, 101.50, 102.00))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.TRAILING_STOP
        assert exit_intent.price == pytest.approx(102.20)
        assert machine.state is MachineState.FLAT

        closed = machine.completed_trades[-1]
        assert closed.option_R_multiple == pytest.approx(1.10)
        assert closed.pnl_gross == pytest.approx(2.20)
        assert closed.option_entry_price == pytest.approx(100.0)
        assert closed.option_exit_price == pytest.approx(102.20)

    def test_narrow_candles_record_low_basis(self) -> None:
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(signal, ENTRY, prev, TICK, TRADING_DATE)
        machine.open_position(intent, "T-BASIS", TRADING_DATE)
        assert machine.on_option_5s_bar(opt(0, 100.2, 100.50, 100.10, 100.40)) is None
        assert machine.trailing is not None
        assert machine.trailing.basis is TslReferenceBasis.OPTION_CANDLE_LOW


class TestTargetArithmetic:
    def test_two_r_exit(self) -> None:
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(
            signal, ENTRY, prev, TICK, TRADING_DATE, risk_per_unit=RISK, target_variant=2.0
        )
        machine.open_position(intent, "T-2R", TRADING_DATE)
        assert machine.trailing is not None
        machine.trailing.current_tsl = 1.0  # take the trail out of the way
        exit_intent = machine.on_option_5s_bar(opt(0, 100.0, 104.50, 99.50, 104.20))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.TARGET
        assert exit_intent.price == pytest.approx(104.0)
        closed = machine.completed_trades[-1]
        assert closed.option_R_multiple == pytest.approx(2.0)
        assert closed.pnl_gross == pytest.approx(4.0)

    def test_three_r_variant_needs_six(self) -> None:
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(
            signal, ENTRY, prev, TICK, TRADING_DATE, risk_per_unit=RISK, target_variant=3.0
        )
        machine.open_position(intent, "T-3R", TRADING_DATE)
        assert machine.trailing is not None
        machine.trailing.current_tsl = 1.0
        assert machine.on_option_5s_bar(opt(0, 100.0, 104.50, 99.50, 104.20)) is None
        exit_intent = machine.on_option_5s_bar(opt(1, 104.2, 106.40, 104.00, 106.20))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.TARGET
        assert exit_intent.price == pytest.approx(106.0)
        assert machine.completed_trades[-1].option_R_multiple == pytest.approx(3.0)

    def test_target_levels_match_spec(self) -> None:
        assert target_level(100.0, 2.0, 2.0) == pytest.approx(104.0)
        assert target_level(100.0, 2.0, 3.0) == pytest.approx(106.0)

    def test_trail_only_mode_has_no_target(self) -> None:
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(
            signal, ENTRY, prev, TICK, TRADING_DATE, risk_per_unit=RISK, target_variant=None
        )
        machine.open_position(intent, "T-TRAIL", TRADING_DATE)
        assert machine.target_spec is not None
        assert machine.target_spec.variant is None
        exit_intent = machine.on_option_5s_bar(opt(0, 100.0, 120.00, 99.90, 119.50))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.TRAILING_STOP


class TestShortSessionHandComputed:
    """URP-21: a SHORT underlying signal buys a PE, so the TSL still ratchets UP.

    The reference is the previous candle's HIGH, but `new_TSL = max(previous, reference)`
    for both directions, and a hit is always `price <= TSL`.

    STRUCTURAL CONSEQUENCE, pinned below. Because the SHORT reference is the candle high
    and the breach test is `low <= TSL`, the TSL sits at the top of the previous bar's
    range. Only a candle that trades entirely ABOVE the previous high survives, i.e. a
    gap up. In continuous trading a SHORT therefore exits on the very next bar. This is
    a direct consequence of the corrected rule combined with a long-option position, not
    an implementation artefact.

      bar0 o100.06 h100.10 l100.05 c100.07  range 0.05 -> SHORT ref = high 100.10
           check: low 100.05 > TSL 100.00 -> hold;  TSL -> 100.10
      bar1 gaps up but is red, so the SHORT opposite-candle counter does not advance:
           o100.55 h100.60 l100.15 c100.20  range 0.45 -> ref = high 100.60
           check: low 100.15 > TSL 100.10 -> hold;  TSL -> 100.60
      bar2 wide red: o105.00 h106.00 l100.65 c101.00  range 5.35 > 4 -> ref = body mid
           (105.00 + 101.00)/2 = 103.00
           check: low 100.65 > TSL 100.60 -> hold;  TSL -> 103.00
    """

    def test_short_trail_ratchets_upward_through_gap_ups(self) -> None:
        machine, signal = machine_with(Direction.SHORT)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        stop = structural_stop(prev, Direction.SHORT, TICK)
        assert stop is not None
        assert stop.level == pytest.approx(50010.20)

        intent = machine.build_entry(
            signal, ENTRY, prev, TICK, TRADING_DATE, risk_per_unit=RISK, target_variant=None
        )
        machine.open_position(intent, "T-SHORT", TRADING_DATE)
        assert machine.trailing is not None
        assert machine.trailing.current_tsl == pytest.approx(100.00)

        assert machine.on_option_5s_bar(opt(0, 100.06, 100.10, 100.05, 100.07)) is None
        assert machine.trailing.current_tsl == pytest.approx(100.10)
        assert machine.trailing.basis is TslReferenceBasis.OPTION_CANDLE_HIGH

        assert machine.on_option_5s_bar(opt(1, 100.55, 100.60, 100.15, 100.20)) is None
        assert machine.trailing.current_tsl == pytest.approx(100.60)

        assert machine.on_option_5s_bar(opt(2, 105.00, 106.00, 100.65, 101.00)) is None
        assert machine.trailing.basis is TslReferenceBasis.OPTION_BODY_MID
        assert machine.trailing.current_tsl == pytest.approx(103.00)

    def test_short_exits_on_the_next_bar_without_a_gap_up(self) -> None:
        """Pins the tight-stop consequence documented in the class docstring."""
        machine, signal = machine_with(Direction.SHORT)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(
            signal, ENTRY, prev, TICK, TRADING_DATE, risk_per_unit=RISK, target_variant=None
        )
        machine.open_position(intent, "T-SHORT-EXIT", TRADING_DATE)
        assert machine.trailing is not None
        assert machine.on_option_5s_bar(opt(0, 100.06, 100.10, 100.05, 100.07)) is None
        assert machine.trailing.current_tsl == pytest.approx(100.10)
        exit_intent = machine.on_option_5s_bar(opt(1, 100.07, 100.08, 99.00, 99.50))
        assert exit_intent is not None
        assert exit_intent.reason is ExitReason.TRAILING_STOP
        assert exit_intent.price == pytest.approx(100.10)
        closed = machine.completed_trades[-1]
        assert closed.pnl_gross == pytest.approx(0.10)
        assert closed.option_R_multiple == pytest.approx(0.05)

    def test_short_reference_never_drags_the_stop_down(self) -> None:
        """Candidate selection is max() for both directions, verified directly."""
        trail = TrailingState(direction=Direction.SHORT, wide_candle_threshold=4.0)
        trail.seed(100.60)
        assert trail.candidate(100.55) is None
        assert trail.candidate(100.60) is None
        assert trail.candidate(100.65) == pytest.approx(100.65)
        assert trail.current_tsl == pytest.approx(100.60)

    def test_short_signal_buys_a_put(self) -> None:
        contract = OptionContract(
            contract_id="C",
            exchange="NSE",
            symbol="BANKNIFTY50000PE",
            underlying=Underlying.BANKNIFTY,
            strike=50000.0,
            option_type=OptionType.PE,
            expiry=T0.date(),
            expiry_kind="WEEKLY",  # type: ignore[arg-type]
            tick_size=0.05,
            lot_size=15,
        )
        assert contract.option_type_for(Direction.SHORT) is OptionType.PE
        assert contract.option_type_for(Direction.LONG) is OptionType.CE
        assert contract.dte_on(T0.date()) == 0


class TestUnresolvedNeverFabricated:
    def test_no_option_sl_means_no_r(self) -> None:
        """The central honesty invariant."""
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(
            signal,
            ENTRY,
            prev,
            TICK,
            TRADING_DATE,
            risk_per_unit=None,
            unresolved_reason="option SL premium undetermined (URP-10)",
        )
        trade = machine.mark_unresolved_entry(intent, "T-UNRES", TRADING_DATE)
        assert trade.option_sl_premium is None
        assert trade.risk_per_unit is None
        assert trade.option_R_multiple is None
        assert trade.underlying_stop_level == pytest.approx(49989.80)
        assert trade.data_quality.value == "UNRESOLVED_OPTION_DATA"
        assert machine.position_open is False

    def test_underlying_and_option_quantities_never_conflate(self) -> None:
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(signal, ENTRY, prev, TICK, TRADING_DATE)
        trade = machine.open_position(intent, "T-SEP", TRADING_DATE)
        assert trade.underlying_stop_level == pytest.approx(49989.80)
        assert trade.option_entry_price == pytest.approx(100.00)
        assert abs(trade.underlying_stop_level - trade.option_entry_price) > 1000.0

    def test_summary_counts_unresolved(self) -> None:
        machine, signal = machine_with(Direction.LONG)
        prev = under(0, 50000.0, 50010.0, 49990.0, 50000.0)
        intent = machine.build_entry(signal, ENTRY, prev, TICK, TRADING_DATE, risk_per_unit=None)
        machine.mark_unresolved_entry(intent, "T-U1", TRADING_DATE)
        summary = machine.summary()
        assert summary["unresolved"] == 1
        assert summary["trades"] == 1
