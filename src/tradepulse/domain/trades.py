"""Trade record.

The underlying structural stop and the option premium are deliberately separate
quantities. No delta, no synthetic premium, no inferred option stop price.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime

from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import seconds_between
from tradepulse.domain.enums import (
    CandleColour,
    DataQuality,
    Direction,
    ExitReason,
    Regime,
    StopTriggerSource,
    TradeState,
    TslReferenceBasis,
    Underlying,
)
from tradepulse.domain.instruments import OptionContract


@dataclass(frozen=True, slots=True)
class Trade:
    trade_id: str
    run_id: str
    signal_id: str
    underlying: Underlying
    contract_id: str | None
    expiry: date | None
    dte: int | None
    expiry_kind: str | None
    direction: Direction
    side: str = "BUY"
    state: TradeState = TradeState.ENTERING

    entry_ts: datetime | None = None
    option_entry_price: float | None = None
    entry_bid: float | None = None
    entry_ask: float | None = None
    entry_fill_assumption: str = "MARKET"

    underlying_stop_level: float | None = None
    stop_trigger_source: StopTriggerSource = StopTriggerSource.UNDERLYING_STRUCTURAL
    option_sl_premium: float | None = None
    option_sl_reason: str | None = None
    risk_per_unit: float | None = None
    risk_definition: str = "abs(option_entry_price - option_sl_premium)"

    initial_tsl: float | None = None
    final_tsl: float | None = None
    tsl_reference_basis: TslReferenceBasis | None = None

    exit_ts: datetime | None = None
    option_exit_price: float | None = None
    exit_reason: ExitReason = ExitReason.NONE
    exit_fill_assumption: str | None = None

    option_R_multiple: float | None = None  # noqa: N815 - mirrors the SQL column name
    pnl_gross: float | None = None
    costs_total: float | None = None
    pnl_net: float | None = None

    mfe_points: float | None = None
    mae_points: float | None = None
    mfe_r: float | None = None
    mae_r: float | None = None

    target_r_variant: float | None = None
    opposite_candle_count_at_exit: int = 0
    retest_delay_sec: float | None = None
    bars_held: int = 0
    regime_at_signal: Regime = Regime.UNKNOWN
    data_quality: DataQuality = DataQuality.RESOLVED
    ambiguous_fill_conflicts: int = 0
    unresolved_notes: tuple[str, ...] = ()

    def is_open(self) -> bool:
        return self.state is TradeState.IN_POSITION

    def with_risk(self, risk: float | None, reason: str | None = None) -> Trade:
        return replace(self, risk_per_unit=risk, option_sl_premium=None, option_sl_reason=reason)

    def open_position(self, ts: datetime, premium: float) -> Trade:
        if premium < 0:
            raise ValueError("option premium must be non-negative")
        return replace(
            self,
            state=TradeState.IN_POSITION,
            entry_ts=ts,
            option_entry_price=premium,
            initial_tsl=premium,
            final_tsl=premium,
        )

    def mark_unresolved(self, reason: str) -> Trade:
        return replace(
            self,
            state=TradeState.DATA_UNRESOLVED,
            data_quality=DataQuality.UNRESOLVED_OPTION_DATA,
            option_sl_premium=None,
            option_sl_reason=reason,
            risk_per_unit=None,
            unresolved_notes=(*self.unresolved_notes, reason),
        )

    def close_position(
        self,
        ts: datetime,
        premium: float,
        reason: ExitReason,
        *,
        costs_total: float | None = None,
        exit_fill_assumption: str | None = None,
        regime_at_signal: Regime | None = None,
    ) -> Trade:
        entry = self.option_entry_price
        gross = None if entry is None else premium - entry
        net = None if gross is None else gross - (costs_total or 0.0)
        r_calc = None
        if entry is not None and self.risk_per_unit:
            r_calc = (premium - entry) / self.risk_per_unit
        return replace(
            self,
            state=TradeState.EXITING,
            exit_ts=ts,
            option_exit_price=premium,
            exit_reason=reason,
            exit_fill_assumption=exit_fill_assumption,
            option_R_multiple=r_calc,
            pnl_gross=gross,
            costs_total=costs_total,
            pnl_net=net,
            regime_at_signal=regime_at_signal or self.regime_at_signal,
        )

    def holding_seconds(self) -> float | None:
        if self.entry_ts is None or self.exit_ts is None:
            return None
        return seconds_between(self.entry_ts, self.exit_ts)

    def has_valid_r(self) -> bool:
        return self.risk_per_unit is not None and self.option_R_multiple is not None

    def excursion_r(self, points: float | None) -> float | None:
        if points is None or self.risk_per_unit is None or self.risk_per_unit == 0:
            return None
        return points / self.risk_per_unit


@dataclass(slots=True)
class TrailingState:
    """Option-premium trailing stop.

    The position is ALWAYS a long option: a LONG underlying signal buys a CE and a SHORT
    underlying signal buys a PE. Profit therefore always means the premium rises, so the
    TSL is always a rising option-premium stop. It ratchets upward for BOTH directions.

    The underlying direction selects only two things, never the direction of the ratchet:

    - which option is bought (CE for LONG, PE for SHORT)
    - which candle field is the reference (previous LOW for LONG, previous HIGH for
      SHORT)

    Resolved decision URP-21. The earlier reading of `min(previous_TSL, reference)` for
    SHORT was incoherent in premium space and has been removed.
    """

    direction: Direction
    wide_candle_threshold: float
    current_tsl: float | None = None
    basis: TslReferenceBasis | None = None
    updates: int = 0

    def seed(self, entry_premium: float) -> None:
        if self.current_tsl is None:
            self.current_tsl = entry_premium

    def reference_for(self, bar: Bar) -> tuple[float, TslReferenceBasis]:
        """Candidate reference from a completed OPTION 5s candle.

        The Rs4 wide-candle rule replaces the directional reference with the body
        midpoint, but the ratchet direction is unaffected either way.
        """
        if bar.range > self.wide_candle_threshold:
            return bar.body_midpoint, TslReferenceBasis.OPTION_BODY_MID
        if self.direction is Direction.LONG:
            return bar.low, TslReferenceBasis.OPTION_CANDLE_LOW
        return bar.high, TslReferenceBasis.OPTION_CANDLE_HIGH

    def candidate(self, reference: float) -> float | None:
        """Monotonic ratchet. Always upward.

        Returns the new TSL, or None when the reference would move it down.
        """
        if self.current_tsl is None:
            return None
        if reference > self.current_tsl:
            return reference
        return None

    def update(self, bar: Bar) -> float | None:
        """Apply one completed option bar. Never moves the TSL down."""
        self.seed(bar.close)
        reference, basis = self.reference_for(bar)
        new_value = self.candidate(reference)
        if new_value is None:
            return None
        self.current_tsl = new_value
        self.basis = basis
        self.updates += 1
        return new_value

    def breached_by(self, price: float) -> bool:
        """A rising stop on a long option is breached when price falls to or below it."""
        if self.current_tsl is None:
            return False
        return price <= self.current_tsl


@dataclass(slots=True)
class OppositeCandleCounter:
    """Counts consecutive opposite-colour completed option candles."""

    direction: Direction
    limit: int = 2
    count: int = 0

    def is_opposite(self, colour: CandleColour) -> bool:
        if colour is CandleColour.DOJI:
            return False
        if self.direction is Direction.LONG:
            return colour is CandleColour.RED
        return colour is CandleColour.GREEN

    def observe(self, colour: CandleColour) -> bool:
        """Feed one completed candle. Returns True when the exit threshold is reached.

        The counter saturates at `limit`: once the threshold is met the trade is
        closing, so unbounded growth would only make the state harder to reason about.
        """
        if not self.is_opposite(colour):
            self.count = 0
            return False
        self.count = min(self.count + 1, self.limit)
        return self.count >= self.limit

    def reset(self) -> None:
        self.count = 0


def build_trade_from_contract(
    trade_id: str,
    run_id: str,
    signal_id: str,
    contract: OptionContract | None,
    underlying: Underlying,
    direction: Direction,
    trading_date: date,
    entry_ts: datetime,
    entry_premium: float,
    underlying_stop_level: float | None,
    regime_at_signal: Regime,
    retest_delay_sec: float | None = None,
) -> Trade:
    return Trade(
        trade_id=trade_id,
        run_id=run_id,
        signal_id=signal_id,
        underlying=underlying,
        contract_id=contract.contract_id if contract else None,
        expiry=contract.expiry if contract else None,
        dte=contract.dte_on(trading_date) if contract else None,
        expiry_kind=contract.expiry_kind.value if contract else None,
        direction=direction,
        entry_ts=entry_ts,
        option_entry_price=entry_premium,
        underlying_stop_level=underlying_stop_level,
        regime_at_signal=regime_at_signal,
        retest_delay_sec=retest_delay_sec,
    )
