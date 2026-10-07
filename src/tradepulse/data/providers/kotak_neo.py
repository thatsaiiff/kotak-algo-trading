"""Kotak Neo provider stub.

Deliberately non-functional. Checkpoint 1 contains no Kotak connection, no
credentials handling, and no network code path. This file exists so the interface is
proven against a real-shaped provider and so nothing can accidentally construct a
live client before the paper-trading checkpoint is approved.

Verified facts encoded in CAPABILITIES (from Kotak's published documentation):
  - finest historical interval is 1min, with no 5s or tick granularity
  - only ACTIVE contracts return historical data; expired instruments do not
  - historical candle rows carry no bid/ask
  - open interest is not populated in Phase 1
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime

from tradepulse.data.providers.base import (
    Capabilities,
    ExpiryDay,
    Resolution,
    Session,
)
from tradepulse.domain.candles import Bar, Tick
from tradepulse.domain.enums import Interval, Underlying
from tradepulse.domain.instruments import OptionContract

NOT_IMPLEMENTED = (
    "Kotak Neo provider is not implemented. Checkpoint 1 is offline-only by design. "
    "Historical data strategy is Path B (prospective recording), implemented at a later "
    "checkpoint after explicit approval."
)

CAPABILITIES = Capabilities(
    name="kotak_neo",
    best_resolution=Resolution.MINUTE,
    supports_ticks=False,
    supports_bid_ask=False,
    supports_expired_contracts=False,
    supports_option_chain_history=False,
    supports_oi=False,
    supported_intervals=frozenset(
        {
            Interval.MINUTES_5,
        }
    ),
    max_range_days=30,
    requires_credentials=True,
)


class KotakNeoNotImplementedError(NotImplementedError):
    """Raised on every operation. There is no code path that reaches the network."""


class KotakNeoHistoricalProvider:
    """Interface-shaped stub. Every method raises."""

    name = "kotak_neo"

    def __init__(self, consumer_key_env: str | None = None) -> None:
        self.consumer_key_env = consumer_key_env
        self.connected = False

    def capabilities(self) -> Capabilities:
        return CAPABILITIES

    def sessions(self, start: date, end: date) -> Iterator[Session]:
        raise KotakNeoNotImplementedError(NOT_IMPLEMENTED)

    def expiry_calendar(
        self, underlying: Underlying, start: date, end: date
    ) -> Iterator[ExpiryDay]:
        raise KotakNeoNotImplementedError(NOT_IMPLEMENTED)

    def instruments(self, underlying: Underlying, expiry: date) -> Iterator[OptionContract]:
        raise KotakNeoNotImplementedError(NOT_IMPLEMENTED)

    def ticks(self, instrument: str, start: datetime, end: datetime) -> Iterator[Tick]:
        raise KotakNeoNotImplementedError(NOT_IMPLEMENTED)

    def bars(
        self, instrument: str, interval: Interval, start: datetime, end: datetime
    ) -> Iterator[Bar]:
        raise KotakNeoNotImplementedError(NOT_IMPLEMENTED)


class KotakNeoLiveProvider:
    """Live feed stub. Never constructs a socket."""

    name = "kotak_neo_live"

    def __init__(self, credentials_env: str | None = None) -> None:
        self.credentials_env = credentials_env
        self.connected = False

    def capabilities(self) -> Capabilities:
        return CAPABILITIES

    def connect(self) -> None:
        raise KotakNeoNotImplementedError(NOT_IMPLEMENTED)

    def subscribe(self, instrument: str) -> None:
        raise KotakNeoNotImplementedError(NOT_IMPLEMENTED)

    def disconnect(self) -> None:
        self.connected = False
