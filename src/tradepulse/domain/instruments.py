"""Instrument reference data and ATM strike resolution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from tradepulse.domain.enums import Direction, ExpiryKind, OptionType, Underlying

NSE_FO = "NSE"
BSE_FO = "BSE"

UNDERLYING_EXCHANGE: dict[Underlying, str] = {
    Underlying.NIFTY: NSE_FO,
    Underlying.BANKNIFTY: NSE_FO,
    Underlying.SENSEX: BSE_FO,
}


@dataclass(frozen=True, slots=True)
class OptionContract:
    contract_id: str
    exchange: str
    symbol: str
    underlying: Underlying
    strike: float
    option_type: OptionType
    expiry: date
    expiry_kind: ExpiryKind
    tick_size: float
    lot_size: int
    instrument_token: int | None = None
    source: str = "unknown"

    def __post_init__(self) -> None:
        if self.tick_size <= 0:
            raise ValueError("tick_size must be positive")
        if self.lot_size <= 0:
            raise ValueError("lot_size must be positive")
        if self.strike <= 0:
            raise ValueError("strike must be positive")

    def option_type_for(self, direction: Direction) -> OptionType:
        return OptionType.CE if direction is Direction.LONG else OptionType.PE

    def dte_on(self, trading_date: date) -> int:
        return (self.expiry - trading_date).days

    def is_at_or_near(self, spot: float, tolerance_ticks: int = 0) -> bool:
        return abs(self.strike - spot) <= tolerance_ticks * self.tick_size


def strike_distance(contract: OptionContract, spot: float) -> float:
    return abs(contract.strike - spot)


def select_atm(
    contracts: tuple[OptionContract, ...],
    spot: float,
    direction: Direction,
    *,
    tie_break: str | None = None,
) -> OptionContract | None:
    """Nearest valid ATM strike at entry time, filtered by required option type.

    `tie_break` is deliberately None by default. The equidistant-strike case is
    UNRESOLVED_RESEARCH_PARAMETER URP-16; supplying it selects the explicit rule,
    leaving it None makes the ambiguity visible instead of silently resolved.
    """
    wanted = OptionType.CE if direction is Direction.LONG else OptionType.PE
    candidates = [c for c in contracts if c.option_type is wanted]
    if not candidates:
        return None
    candidates.sort(key=lambda c: (strike_distance(c, spot), c.strike))
    if len(candidates) > 1:
        d0 = strike_distance(candidates[0], spot)
        d1 = strike_distance(candidates[1], spot)
        if d0 == d1:
            if tie_break == "lower":
                return candidates[0]
            if tie_break == "upper":
                return candidates[1]
            raise AmbiguousStrikeError(
                f"equidistant ATM strike at spot={spot}: "
                f"{candidates[0].strike} and {candidates[1].strike}; URP-16 unresolved"
            )
    return candidates[0]


class AmbiguousStrikeError(ValueError):
    """Raised when ATM selection hits the URP-16 equidistant case."""


def dte_bucket(dte: int) -> str:
    if dte == 0:
        return "0DTE"
    if dte == 1:
        return "1DTE"
    return f"{dte}DTE"


def r_multiple(entry_premium: float, exit_premium: float, risk: float | None) -> float | None:
    """R multiple on option premium. Returns None when risk is unknown.

    Never estimates. A missing risk yields a missing R, not an assumed one.
    """
    if risk is None or risk == 0:
        return None
    return (exit_premium - entry_premium) / risk


def target_premium(entry_premium: float, risk: float | None, target_r: float) -> float | None:
    if risk is None or risk == 0:
        return None
    return entry_premium + (risk * target_r)
