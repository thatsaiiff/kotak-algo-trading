"""Strategy state machine.

Single global position. Per-underlying signal observation. The rules encoded here are
identical for historical replay, paper trading, and live execution; nothing in this
module knows which of the three is driving it.

Bar ordering contract: this machine is driven by *completed* bars only. Intrabar
ordering of barriers within a single bar is not assumed here; that is the event
engine's responsibility and is handled conservatively.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum

from tradepulse.config.schema import StrategyConfig
from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import to_utc
from tradepulse.domain.enums import (
    CandleColour,
    DataQuality,
    Direction,
    ExitReason,
    Regime,
    SignalRejectReason,
    SignalStatus,
    TradeState,
    Underlying,
)
from tradepulse.domain.signals import Signal, UnderlyingSignals
from tradepulse.domain.trades import OppositeCandleCounter, Trade, TrailingState
from tradepulse.strategy.stops import UnderlyingStop, structural_stop
from tradepulse.strategy.targets import TargetSpec, target_hit


class MachineState(StrEnum):
    FLAT = "FLAT"
    ARMED = "ARMED"
    IN_POSITION = "IN_POSITION"


@dataclass(frozen=True, slots=True)
class EntryIntent:
    """A validated entry opportunity, ready for the caller to fill."""

    signal: Signal
    underlying: Underlying
    direction: Direction
    entry_premium: float
    underlying_stop: UnderlyingStop | None
    risk_per_unit: float | None
    regime: Regime
    target_variant: float | None
    unresolved_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ExitIntent:
    reason: ExitReason
    price: float
    at_bar: Bar
    basis: str = ""
    assumption: str = "BAR_CONSERVATIVE"


@dataclass(slots=True)
class StrategyMachine:
    """Owns regime state, per-underlying arming, and at most one open position."""

    config: StrategyConfig
    run_id: str = "run-0"

    underlyings: dict[Underlying, UnderlyingSignals] = field(default_factory=dict)
    regimes: dict[Underlying, Regime] = field(default_factory=dict)

    state: MachineState = MachineState.FLAT
    trade: Trade | None = None
    trailing: TrailingState | None = None
    opposite: OppositeCandleCounter | None = None
    target_spec: TargetSpec | None = None

    signals_emitted: list[Signal] = field(default_factory=list)
    entries: list[EntryIntent] = field(default_factory=list)
    exits: list[ExitIntent] = field(default_factory=list)
    completed_trades: list[Trade] = field(default_factory=list)

    doji_epsilon: float = 0.0
    forced_exit_time: datetime | None = None
    forced_exit_enabled: bool = True

    def __post_init__(self) -> None:
        for u in self.config.underlyings:
            self.underlyings[u.underlying] = UnderlyingSignals(
                underlying=u.underlying, arm_window_seconds=self.config.signal.arm_window_sec
            )
            self.regimes[u.underlying] = Regime.UNKNOWN
        self.target_spec = TargetSpec(variant=None, enabled=True)

    @property
    def position_open(self) -> bool:
        return self.state is MachineState.IN_POSITION

    def is_tradeable(self, underlying: Underlying) -> bool:
        uc = self.config.underlying_config(underlying)
        return uc is not None and uc.is_tradeable()

    def set_regime(self, underlying: Underlying, regime: Regime) -> None:
        self.regimes[underlying] = regime
        signals = self.underlyings.get(underlying)
        if signals is not None:
            signals.regime = regime

    def regime_for(self, underlying: Underlying) -> Regime:
        return self.regimes.get(underlying, Regime.UNKNOWN)

    def arm_signal(self, signal: Signal) -> None:
        signals = self.underlyings[signal.underlying]
        if signals.arming.intersection_price is not None:
            signals.arming.supersede()
        signals.arming.arm_from(signal)
        self.state = MachineState.ARMED if not self.position_open else self.state
        self.signals_emitted.append(signal)

    def on_underlying_5s_bar(self, bar: Bar) -> list[SignalRejectReason]:
        """Fold a completed underlying 5s bar. Advances arming and expiry."""
        try:
            underlying = Underlying(bar.underlying)
        except ValueError:
            return [SignalRejectReason.UNDERLYING_DISABLED]
        signals = self.underlyings.get(underlying)
        if signals is None:
            return [SignalRejectReason.UNDERLYING_DISABLED]
        reasons: list[SignalRejectReason] = []
        if signals.arming.is_armed():
            signals.arming.advance_bar(bar.ts)
            if signals.arming.expire_if_elapsed(bar.ts):
                reasons.append(SignalRejectReason.ARM_WINDOW_ELAPSED)
        return reasons

    def first_touch(
        self, underlying: Underlying, touch_ts: datetime, _price: float
    ) -> Signal | None:
        """Evaluate a first-touch of the frozen intersection price.

        Returns the signal when the touch is valid and entry is permitted, else None.
        Rejects same-bar touches and post-expiry touches by construction.
        """
        signals = self.underlyings.get(underlying)
        if signals is None:
            return None
        arming = signals.arming
        if not arming.is_armed():
            return None
        if not self.is_tradeable(underlying):
            arming.reset(reason="UNDERLYING_DISABLED")
            return None
        if not arming.first_touch_allowed(touch_ts):
            return None
        if not arming.consume_touch(touch_ts):
            return None
        live = [s for s in self.signals_emitted if s.status is SignalStatus.ARMED]
        return live[-1] if live else None

    def build_entry(
        self,
        signal: Signal,
        entry_premium: float,
        previous_underlying_bar: Bar | None,
        tick_size: float,
        _trading_date: date,
        risk_per_unit: float | None = None,
        target_variant: float | None = None,
        unresolved_reason: str | None = None,
    ) -> EntryIntent:
        """Construct an entry intent. Does not open a position."""
        regime = self.regime_for(signal.underlying)
        stop = structural_stop(
            previous_underlying_bar, signal.direction, tick_size, self.config.stops
        )
        intent = EntryIntent(
            signal=signal,
            underlying=signal.underlying,
            direction=signal.direction,
            entry_premium=entry_premium,
            underlying_stop=stop,
            risk_per_unit=risk_per_unit,
            regime=regime,
            target_variant=target_variant,
            unresolved_reason=unresolved_reason,
        )
        self.entries.append(intent)
        return intent

    def open_position(self, intent: EntryIntent, trade_id: str, trading_date: date) -> Trade:
        if self.position_open:
            raise RuntimeError("global one-position rule violated")
        from tradepulse.domain.trades import build_trade_from_contract

        trade = build_trade_from_contract(
            trade_id=trade_id,
            run_id=self.run_id,
            signal_id=intent.signal.signal_id,
            contract=None,
            underlying=intent.underlying,
            direction=intent.direction,
            trading_date=trading_date,
            entry_ts=intent.signal.cross_ts,
            entry_premium=intent.entry_premium,
            underlying_stop_level=intent.underlying_stop.level if intent.underlying_stop else None,
            regime_at_signal=intent.regime,
        )
        if intent.risk_per_unit is not None:
            trade = trade.with_risk(intent.risk_per_unit)
        else:
            trade = trade.mark_unresolved(
                intent.unresolved_reason or "option_sl_premium undetermined (URP-10)"
            )
        trade = trade.open_position(intent.signal.cross_ts, intent.entry_premium)

        self.trade = trade
        self.trailing = TrailingState(
            direction=intent.direction,
            wide_candle_threshold=self.config.trailing.wide_candle_threshold.or_default(4.0),
        )
        self.trailing.seed(intent.entry_premium)
        self.opposite = OppositeCandleCounter(
            direction=intent.direction, limit=self.config.candle_exit.opposite_candles_to_exit
        )
        self.target_spec = TargetSpec(variant=intent.target_variant, enabled=True)
        self.state = MachineState.IN_POSITION
        return trade

    def on_option_5s_bar(self, bar: Bar) -> ExitIntent | None:
        """Fold a completed option 5-second bar.

        Ordering matters and is deliberate:

        1. Evaluate exits against the TSL established from *previous* completed bars.
           Updating the TSL first would be circular: for a LONG the reference is the
           candle's own low, so the bar would always breach the level it just set.
        2. Observe the candle colour for the opposite-candle counter.
        3. Evaluate the fixed target.
        4. Only then ratchet the TSL from this bar, for use on the next bar.
        """
        if not self.position_open or self.trade is None:
            return None
        trade = self.trade

        intent = self._evaluate_exits(bar, trade)
        if intent is not None:
            self.exits.append(intent)
            self._close(intent)
            return intent

        if self.trailing is not None:
            self.trailing.update(bar)
        return None

    def _evaluate_exits(self, bar: Bar, trade: Trade) -> ExitIntent | None:
        risk = trade.risk_per_unit
        entry = trade.option_entry_price

        # Direction-agnostic: the position is always a long option, so the stop sits
        # below the entry premium and a hit is always price <= stop.
        sl = trade.option_sl_premium
        if entry is not None and sl is not None and risk is not None and bar.low <= sl:
            return ExitIntent(ExitReason.INITIAL_STOP, sl, bar, "option_sl_premium")

        if self.trailing is not None and self.trailing.current_tsl is not None:
            tsl = self.trailing.current_tsl
            basis = self.trailing.basis.value if self.trailing.basis else ""
            # Direction-agnostic for the same reason as the initial stop: the TSL is a
            # rising option-premium stop (URP-21), so a hit is always price <= tsl.
            if bar.low <= tsl:
                return ExitIntent(ExitReason.TRAILING_STOP, tsl, bar, basis)

        colour = bar.colour(self.doji_epsilon)
        opposite_fired = self.opposite.observe(colour) if self.opposite else False
        if opposite_fired and self.opposite is not None:
            return ExitIntent(ExitReason.OPPOSITE_CANDLES, bar.close, bar, "candle_colour")

        if (
            self.target_spec is not None
            and self.target_spec.variant is not None
            and entry is not None
            and target_hit(bar.close, entry, risk, self.target_spec.variant)
        ):
            level = self.target_spec.level(entry, risk)
            price = level if level is not None else bar.close
            return ExitIntent(ExitReason.TARGET, price, bar, f"{self.target_spec.variant}R")

        return None

    def _close(self, intent: ExitIntent) -> None:
        if self.trade is None:
            return
        closed = self.trade.close_position(
            intent.at_bar.ts,
            intent.price,
            intent.reason,
            exit_fill_assumption=intent.assumption,
            costs_total=None,
        )
        if self.opposite is not None:
            closed = closed_with_opposite_count(closed, self.opposite.count)
        self.completed_trades.append(closed)
        self.trade = None
        self.state = MachineState.FLAT
        self.trailing = None
        self.opposite = None

    def check_forced_exit(self, now: datetime) -> ExitIntent | None:
        """Forced exit for 0DTE/1DTE. Inactive until URP-14 supplies a time."""
        if not self.forced_exit_enabled or self.forced_exit_time is None:
            return None
        if not self.position_open or self.trade is None:
            return None
        if to_utc(now) < to_utc(self.forced_exit_time):
            return None
        placeholder = Bar(
            ts=now,
            instrument="forced",
            underlying=self.trade.underlying.value,
            interval=self.config.signal_tf,
            open=self.trade.option_entry_price or 0.0,
            high=self.trade.option_entry_price or 0.0,
            low=self.trade.option_entry_price or 0.0,
            close=self.trade.option_entry_price or 0.0,
        )
        intent = ExitIntent(ExitReason.FORCED_EXIT, placeholder.close, placeholder, "URP-14")
        self.exits.append(intent)
        self._close(intent)
        return intent

    def mark_unresolved_entry(
        self, intent: EntryIntent, trade_id: str, _trading_date: date
    ) -> Trade:
        """Record a signal whose option data was unavailable, without opening a position."""
        trade = Trade(
            trade_id=trade_id,
            run_id=self.run_id,
            signal_id=intent.signal.signal_id,
            underlying=intent.underlying,
            contract_id=None,
            expiry=None,
            dte=None,
            expiry_kind=None,
            direction=intent.direction,
            state=TradeState.DATA_UNRESOLVED,
            entry_ts=intent.signal.cross_ts,
            option_entry_price=intent.entry_premium,
            underlying_stop_level=intent.underlying_stop.level if intent.underlying_stop else None,
            regime_at_signal=intent.regime,
        ).mark_unresolved(intent.unresolved_reason or "option data unavailable")
        self.completed_trades.append(trade)
        signals = self.underlyings.get(intent.underlying)
        if signals is not None:
            signals.reset_arming()
        self.state = MachineState.FLAT
        return trade

    def summary(self) -> dict[str, int]:
        return {
            "signals": len(self.signals_emitted),
            "entries": len(self.entries),
            "exits": len(self.exits),
            "trades": len(self.completed_trades),
            "unresolved": sum(
                1
                for t in self.completed_trades
                if t.data_quality is DataQuality.UNRESOLVED_OPTION_DATA
            ),
        }


def closed_with_opposite_count(trade: Trade, count: int) -> Trade:
    from dataclasses import replace

    return replace(trade, opposite_candle_count_at_exit=count)


def walk_bars(bars: Iterable[Bar]) -> tuple[Bar, ...]:
    return tuple(bars)


def arm_window_deadline(signal: Signal) -> datetime:
    return signal.cross_ts + timedelta(seconds=60)


def colour_is_opposite(direction: Direction, colour: CandleColour) -> bool:
    if colour is CandleColour.DOJI:
        return False
    if direction is Direction.LONG:
        return colour is CandleColour.RED
    return colour is CandleColour.GREEN
