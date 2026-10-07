"""Broker adapter interface and stubs.

Checkpoint 1 contains no order capability of any kind. The Kotak adapter raises on
construction, which makes "cannot place an order" a structural property rather than a
promise.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from tradepulse.domain.enums import Direction

NOT_IMPLEMENTED = (
    "Order execution is not implemented. Checkpoint 1 is research-only: "
    "no live orders, no paper trading, no broker connection."
)


@dataclass(frozen=True, slots=True)
class OrderIntent:
    tradepulse_symbol: str
    side: str
    quantity: int
    order_type: str
    limit_price: float | None = None
    tag: str | None = None


@dataclass(frozen=True, slots=True)
class Fill:
    order_id: str
    symbol: str
    quantity: int
    price: float
    ts: datetime
    assumption: str = "MARKET"


@runtime_checkable
class BrokerAdapter(Protocol):
    name: str
    can_place_orders: bool

    def submit(self, intent: OrderIntent) -> Fill: ...

    def cancel(self, order_id: str) -> None: ...

    def positions(self) -> Iterator[Fill]: ...


class KotakExecutionAdapter:
    """Cannot be constructed into a working state.

    `can_place_orders` is False and every method raises. No credential handling, no
    HTTP client, no socket.
    """

    name = "kotak"
    can_place_orders = False

    def __init__(self, credentials_env: str | None = None) -> None:
        raise NotImplementedError(NOT_IMPLEMENTED)


class PaperAdapter:
    """Placeholder for the paper-trading checkpoint. Not functional yet."""

    name = "paper"
    can_place_orders = False

    def __init__(self) -> None:
        raise NotImplementedError(NOT_IMPLEMENTED)


def assert_no_order_capability(adapter: object) -> None:
    if getattr(adapter, "can_place_orders", False):
        raise RuntimeError(
            "adapter reports order capability in a checkpoint where orders are forbidden"
        )


def side_for(direction: Direction) -> str:
    """Strategy buys ATM options, so both signal directions produce a BUY.

    A LONG underlying signal selects a CE; a SHORT underlying signal selects a PE.
    The contract choice is made by instrument selection, not by order side.
    """
    assert direction in (Direction.LONG, Direction.SHORT)
    return "BUY"
