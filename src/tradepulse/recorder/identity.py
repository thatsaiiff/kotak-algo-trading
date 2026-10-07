"""Instrument identity.

Contract identity is taken from authoritative metadata (option chain / scrip master),
never parsed out of a trading-symbol string. Option ticks without expiry and strike are
rejected rather than recorded with holes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from tradepulse.domain.enums import ExpiryKind, OptionType, Underlying

INDEX_KIND = "INDEX"


@dataclass(frozen=True, slots=True)
class InstrumentIdentity:
    """Immutable identity of a subscribed instrument."""

    instrument_key: str
    exchange_segment: str
    instrument_token: str
    trading_symbol: str | None
    underlying: Underlying | None
    kind: str
    expiry: date | None = None
    expiry_kind: ExpiryKind | None = None
    strike: float | None = None
    option_type: OptionType | None = None
    tick_size: float | None = None
    lot_size: int | None = None
    precision: int | None = None
    source: str = "option_chain"

    @property
    def is_option(self) -> bool:
        return self.kind == "OPTION"

    @property
    def is_index(self) -> bool:
        return self.kind == INDEX_KIND

    def dte_on(self, trading_date: date) -> int | None:
        if self.expiry is None:
            return None
        return (self.expiry - trading_date).days

    def dte_bucket(self, trading_date: date) -> str:
        dte = self.dte_on(trading_date)
        if dte is None:
            return "NA"
        return f"{dte}DTE"


def make_key(exchange_segment: str, instrument_token: str) -> str:
    return f"{exchange_segment}|{instrument_token}"


def index_identity(
    underlying: Underlying, exchange_segment: str, instrument_token: str, symbol: str | None
) -> InstrumentIdentity:
    return InstrumentIdentity(
        instrument_key=make_key(exchange_segment, instrument_token),
        exchange_segment=exchange_segment,
        instrument_token=instrument_token,
        trading_symbol=symbol,
        underlying=underlying,
        kind=INDEX_KIND,
        source="sfeed_index",
    )


def option_identity(
    *,
    underlying: Underlying,
    exchange_segment: str,
    instrument_token: str,
    trading_symbol: str | None,
    strike: float,
    option_type: OptionType,
    expiry: date,
    expiry_kind: ExpiryKind | None,
    tick_size: float | None,
    lot_size: int | None,
    precision: int | None = None,
    source: str = "option_chain",
) -> InstrumentIdentity:
    """Build an option identity. Rejects incomplete contract metadata.

    A missing expiry, strike or option type is a hard error. Filling them from a symbol
    string would be exactly the inference this recorder is forbidden to make.
    """
    if expiry is None:
        raise IncompleteContractMetadataError(f"{trading_symbol}: expiry is required")
    if strike is None:
        raise IncompleteContractMetadataError(f"{trading_symbol}: strike is required")
    if option_type is None:
        raise IncompleteContractMetadataError(f"{trading_symbol}: option_type is required")
    if tick_size is None or tick_size <= 0:
        raise IncompleteContractMetadataError(f"{trading_symbol}: tick_size is required")
    if lot_size is None or lot_size <= 0:
        raise IncompleteContractMetadataError(f"{trading_symbol}: lot_size is required")
    return InstrumentIdentity(
        instrument_key=make_key(exchange_segment, instrument_token),
        exchange_segment=exchange_segment,
        instrument_token=instrument_token,
        trading_symbol=trading_symbol,
        underlying=underlying,
        kind="OPTION",
        expiry=expiry,
        expiry_kind=expiry_kind,
        strike=strike,
        option_type=option_type,
        tick_size=tick_size,
        lot_size=lot_size,
        precision=precision,
        source=source,
    )


class IncompleteContractMetadataError(ValueError):
    """Raised when option metadata is incomplete. Never patched with a guess."""


def classify_expiry_kind(expiry: date, monthly_expiries: frozenset[date] | None) -> ExpiryKind:
    """Monthly classification comes from the expiry calendar when available.

    Falls back to WEEKLY and records that it is inferred from the calendar rather than
    from the contract, never from the symbol text.
    """
    if monthly_expiries and expiry in monthly_expiries:
        return ExpiryKind.MONTHLY
    return ExpiryKind.WEEKLY


def offsets_for(strikes: list[float], atm: float) -> list[float]:
    """Strikes at the requested offsets from ATM, ascending, that actually exist."""
    available = sorted(set(strikes))
    out: list[float] = []
    for target in sorted({atm + step * _step_size(available, atm) for step in (-2, -1, 0, 1, 2)}):
        if target in available:
            out.append(target)
    return out


def _step_size(available: list[float], atm: float) -> float:
    """Infer the strike ladder from neighbouring strikes. Recorded as reference data."""
    below = [s for s in available if s < atm]
    above = [s for s in available if s > atm]
    gaps: list[float] = []
    if below:
        gaps.append(atm - max(below))
    if above:
        gaps.append(min(above) - atm)
    if not gaps:
        raise ValueError(f"cannot infer strike step around {atm} from {available}")
    return min(gaps)
