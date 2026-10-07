"""DataProvider interface and capability declaration.

`Capabilities` exists so a run can be refused *before* it starts when a provider cannot
supply what the strategy requires. Discovering the gap halfway through a backtest is how
silently wrong numbers get produced.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from tradepulse.domain.candles import Bar, Tick
from tradepulse.domain.enums import Interval, Underlying
from tradepulse.domain.instruments import OptionContract

_RESOLUTION_ORDER = {"TICK": 0, "1s": 1, "1min": 2, "D": 3}


class Resolution(StrEnum):
    TICK = "TICK"
    SECOND = "1s"
    MINUTE = "1min"
    DAILY = "D"

    def is_finer_than(self, other: Resolution) -> bool:
        return _RESOLUTION_ORDER[self.value] < _RESOLUTION_ORDER[other.value]


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What a provider can actually deliver. Declared honestly, never aspirationally."""

    name: str
    best_resolution: Resolution
    supports_ticks: bool
    supports_bid_ask: bool
    supports_expired_contracts: bool
    supports_option_chain_history: bool
    supports_oi: bool
    supported_intervals: frozenset[Interval]
    max_range_days: int
    requires_credentials: bool

    def supports_strategy(self, required: Resolution = Resolution.SECOND) -> tuple[bool, str]:
        """Whether this provider can feed the 5-second strategy.

        Returns (ok, reason). The reason names the specific unmet requirement rather
        than a generic failure.
        """
        if required.is_finer_than(self.best_resolution):
            return False, (
                f"strategy needs {required} or finer; provider '{self.name}' floors at "
                f"{self.best_resolution}"
            )
        if not self.supports_expired_contracts:
            return False, (
                f"provider '{self.name}' returns no data for expired contracts; "
                "0DTE/1DTE instruments are always expired at query time"
            )
        if not self.supports_option_chain_history:
            return False, f"provider '{self.name}' has no historical option contract data"
        return True, "ok"


@dataclass(frozen=True, slots=True)
class Session:
    date: date
    open: datetime
    close: datetime
    is_holiday: bool = False


@dataclass(frozen=True, slots=True)
class ExpiryDay:
    underlying: Underlying
    expiry: date
    kind: str
    dte: int


@runtime_checkable
class DataProvider(Protocol):
    name: str

    def capabilities(self) -> Capabilities: ...

    def sessions(self, start: date, end: date) -> Iterator[Session]: ...

    def expiry_calendar(
        self, underlying: Underlying, start: date, end: date
    ) -> Iterator[ExpiryDay]: ...

    def instruments(self, underlying: Underlying, expiry: date) -> Iterator[OptionContract]: ...

    def ticks(self, instrument: str, start: datetime, end: datetime) -> Iterator[Tick]: ...

    def bars(
        self, instrument: str, interval: Interval, start: datetime, end: datetime
    ) -> Iterator[Bar]: ...


class CapabilityError(RuntimeError):
    """Raised when a run is attempted against a provider that cannot support it."""


def assert_supports(caps: Capabilities, required: Resolution = Resolution.SECOND) -> None:
    ok, reason = caps.supports_strategy(required)
    if not ok:
        raise CapabilityError(reason)
