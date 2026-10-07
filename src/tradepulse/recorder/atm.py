"""Dynamic ATM rolling.

ATM comes from the exchange's own `moneyness` label on the option chain. It is never
guessed locally, and historical contract identity is never rewritten: a roll adds and
removes subscriptions while the identities already recorded stay exactly as they were.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime

from tradepulse.domain.enums import OptionType, Underlying
from tradepulse.recorder.identity import InstrumentIdentity, make_key
from tradepulse.recorder.models import AtmTransition, AtmTransitionKind


@dataclass(frozen=True, slots=True)
class OptionChainEntry:
    """One strike leg as returned by the option chain, with server-side moneyness."""

    exchange_segment: str
    instrument_token: str
    trading_symbol: str | None
    strike: float
    option_type: OptionType
    moneyness: str
    last_traded_price: float | None = None


@dataclass(frozen=True, slots=True)
class ChainSnapshot:
    underlying: Underlying
    expiry: date
    taken_at: datetime
    entries: tuple[OptionChainEntry, ...]

    def atm_strike(self) -> float | None:
        """The ATM strike as labelled by the exchange, not computed from spot."""
        atm = sorted({e.strike for e in self.entries if e.moneyness.upper() == "ATM"})
        if not atm:
            return None
        if len(atm) > 1:
            raise AmbiguousAtmError(
                f"{self.underlying} {self.expiry}: {len(atm)} ATM strikes {atm}"
            )
        return atm[0]

    def strikes(self) -> list[float]:
        return sorted({e.strike for e in self.entries})

    def by_key(self) -> dict[str, OptionChainEntry]:
        return {make_key(e.exchange_segment, e.instrument_token): e for e in self.entries}


class AmbiguousAtmError(ValueError):
    """More than one strike labelled ATM. Never resolved by guessing."""


@dataclass(slots=True)
class AtmRoller:
    """Tracks ATM per (underlying, expiry) and emits subscription deltas on a roll."""

    session_id: str
    offsets: tuple[int, ...] = (-2, -1, 0, 1, 2)
    option_types: tuple[OptionType, ...] = (OptionType.CE, OptionType.PE)
    current_atm: dict[tuple[Underlying, date], float] = field(default_factory=dict)
    identities: dict[str, InstrumentIdentity] = field(default_factory=dict)
    transitions: list[AtmTransition] = field(default_factory=list)
    _next_id: int = 1

    def register(self, identity: InstrumentIdentity) -> None:
        """Record an identity. Immutable once set: a re-register is rejected."""
        existing = self.identities.get(identity.instrument_key)
        if existing is not None:
            if existing != identity:
                raise ContractIdentityMutationError(
                    f"{identity.instrument_key} already registered with different metadata; "
                    "historical contract identity must never be overwritten"
                )
            return
        self.identities[identity.instrument_key] = identity

    def _wanted_strikes(self, snapshot: ChainSnapshot, atm: float) -> list[float]:
        available = snapshot.strikes()
        step = _infer_step(available, atm)
        out: list[float] = []
        for offset in self.offsets:
            candidate = atm + offset * step
            if candidate in available:
                out.append(candidate)
        return out

    def apply(
        self, snapshot: ChainSnapshot, step: float | None = None
    ) -> tuple[AtmTransition | None, tuple[str, ...], tuple[str, ...]]:
        """Fold in a chain snapshot.

        Returns (transition_or_None, tokens_to_subscribe, tokens_to_unsubscribe). The
        transition is always recorded when the ATM strike moves; an unchanged ATM
        produces no transition and no subscription churn.
        """
        atm = snapshot.atm_strike()
        if atm is None:
            raise MissingAtmLabelError(
                f"{snapshot.underlying} {snapshot.expiry}: chain carries no ATM moneyness label"
            )
        if step is None:
            step = _infer_step(snapshot.strikes(), atm)

        key = (snapshot.underlying, snapshot.expiry)
        previous = self.current_atm.get(key)
        if previous == atm:
            return None, (), ()

        wanted = {atm + offset * step for offset in self.offsets}

        # everything currently known for this (underlying, expiry), which is the set the
        # new window has to be diffed against
        current: dict[str, float | None] = {
            token_key: ident.strike
            for token_key, ident in self.identities.items()
            if ident.underlying is snapshot.underlying and ident.expiry == snapshot.expiry
        }

        to_add: list[str] = []
        for wanted_strike in sorted(wanted):
            for otype in self.option_types:
                match = _find_entry(snapshot.entries, wanted_strike, otype)
                if match is None:
                    continue
                k = make_key(match.exchange_segment, match.instrument_token)
                if k not in current:
                    to_add.append(k)

        # a contract leaves the window only when its strike is no longer in it; tokens
        # still inside the window are left subscribed
        to_remove = tuple(
            sorted(token_key for token_key, strike in current.items() if strike not in wanted)
        )
        kind = (
            AtmTransitionKind.FIRST_RESOLUTION
            if previous is None
            else (AtmTransitionKind.ROLL_FORWARD if atm > previous else AtmTransitionKind.ROLL_BACK)
        )
        transition = AtmTransition(
            transition_id=f"ATM-{self._next_id:06d}",
            session_id=self.session_id,
            ts=snapshot.taken_at,
            underlying=snapshot.underlying.value,
            expiry=snapshot.expiry,
            kind=kind,
            old_atm_strike=previous,
            new_atm_strike=atm,
            source="option_chain.moneyness",
            tokens_added=tuple(to_add),
            tokens_removed=to_remove,
        )
        self._next_id += 1
        self.transitions.append(transition)
        self.current_atm[key] = atm
        return transition, tuple(to_add), to_remove

    def identities_for_expiry(
        self, underlying: Underlying, expiry: date
    ) -> tuple[InstrumentIdentity, ...]:
        return tuple(
            i for i in self.identities.values() if i.underlying is underlying and i.expiry == expiry
        )

    def known_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self.identities))


class ContractIdentityMutationError(RuntimeError):
    """Raised when recorded contract metadata would be changed in place."""


class MissingAtmLabelError(ValueError):
    """Raised when the chain carries no authoritative ATM label."""


def _find_entry(
    entries: Iterable[OptionChainEntry], strike: float, otype: OptionType
) -> OptionChainEntry | None:
    for e in entries:
        if e.strike == strike and e.option_type is otype:
            return e
    return None


def _infer_step(strikes: list[float], atm: float) -> float:
    below = [s for s in strikes if s < atm]
    above = [s for s in strikes if s > atm]
    gaps: list[float] = []
    if below:
        gaps.append(atm - max(below))
    if above:
        gaps.append(min(above) - atm)
    if not gaps:
        raise ValueError(f"cannot infer strike step around ATM {atm}")
    return min(gaps)
