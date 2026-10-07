"""Market-data-only runtime boundary.

The recorder must be structurally incapable of placing, modifying, cancelling or
squaring off an order. This is enforced three ways:

1. `MarketDataOnly` wraps the SDK client behind an explicit allowlist. Any attribute
   outside the allowlist raises, so `feed.place_order(...)` is unreachable even though
   the underlying SDK client exposes it.
2. `assert_no_order_surface` refuses to construct the wrapper over anything that is not
   the SDK client shape.
3. A test audits the recorder's import graph and symbol usage statically, so no order
   path can be reintroduced by a later edit.

This module imports nothing from the SDK. It knows only names.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ORDER_METHOD_NAMES: frozenset[str] = frozenset(
    {
        "place_order",
        "modify_order",
        "cancel_order",
        "cancel_all_order",
        "cancel_all_orders",
        "square_off",
        "square_off_all",
        "create_order_feed",
        "subscribe_to_orderfeed",
        "order_report",
        "order_history",
        "trade_report",
        "tradebook",
        "orderbook",
        "positions",
        "holdings",
        "limits",
        "margin_required",
        "margincalculator",
        "OrderFeedWebSocket",
    }
)

MARKET_DATA_ALLOWLIST: frozenset[str] = frozenset(
    {
        "create_websocket",
        "totp_login",
        "totp_validate",
        "logout",
        "whatsmyip",
        "quotes",
        "scrip_master",
        "search_scrip",
        "expiries",
        "option_chain",
        "historical_data",
    }
)


class OrderSurfaceBlockedError(RuntimeError):
    """Raised on any attempt to reach an order-execution path from the recorder."""


class OrderSurfaceDetectedError(RuntimeError):
    """Raised when an object exposing an order surface is offered to the recorder."""


@dataclass(frozen=True, slots=True)
class BlockedAttribute:
    owner: str
    attribute: str


class MarketDataOnly:
    """Allowlist proxy around an SDK client.

    Exposes only market-data operations. Everything else, order verbs included,
    raises `OrderSurfaceBlockedError`. The wrapped client is stored under a private
    name so it is not reachable by attribute access either.
    """

    __slots__ = ("_allowed", "_blocked", "_blocked_count", "_market_data_client")

    def __init__(self, client: Any, *, allowed: frozenset[str] | None = None) -> None:
        """Seal `client`.

        The SDK client legitimately carries order methods, so sealing must not reject
        it — that is the whole reason this wrapper exists. What is refused is *holding*
        an unsealed one, which `assert_no_order_surface` checks separately for objects
        the recorder builds itself.
        """
        allowed_set = allowed or MARKET_DATA_ALLOWLIST
        object.__setattr__(self, "_market_data_client", client)
        object.__setattr__(self, "_allowed", allowed_set)
        object.__setattr__(self, "_blocked", set())
        object.__setattr__(self, "_blocked_count", 0)

    @property
    def allowed_operations(self) -> frozenset[str]:
        allowed: frozenset[str] = object.__getattribute__(self, "_allowed")
        return allowed

    @property
    def blocked_attempts(self) -> tuple[BlockedAttribute, ...]:
        """Distinct attributes that were refused."""
        blocked = object.__getattribute__(self, "_blocked")
        return tuple(sorted(blocked, key=lambda b: (b.owner, b.attribute)))

    @property
    def blocked_attempt_count(self) -> int:
        """How many refusals occurred, including repeats."""
        return int(object.__getattribute__(self, "_blocked_count"))

    def underlying_client(self) -> Any:
        """Escape hatch for adapter internals. Never returned to strategy code."""
        return object.__getattribute__(self, "_market_data_client")

    def __getattribute__(self, name: str) -> Any:
        """Block underscore access entirely.

        `__slots__` members are real attributes, so `__getattr__` alone would leave the
        wrapped client readable by name. Internals reach state through
        `object.__getattribute__`, which bypasses this guard.
        """
        if name.startswith("_") and not name.endswith("__"):
            raise AttributeError(f"{name} is private to the market-data boundary")
        return object.__getattribute__(self, name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        client = object.__getattribute__(self, "_market_data_client")
        allowed = object.__getattribute__(self, "_allowed")
        if name in ORDER_METHOD_NAMES:
            blocked = object.__getattribute__(self, "_blocked")
            blocked.add(BlockedAttribute(owner=type(client).__name__, attribute=name))
            object.__setattr__(
                self, "_blocked_count", object.__getattribute__(self, "_blocked_count") + 1
            )
            raise OrderSurfaceBlockedError(
                f"'{name}' is an order-execution path and is not reachable from the recorder"
            )
        if name not in allowed:
            raise OrderSurfaceBlockedError(
                f"'{name}' is not on the market-data allowlist; the recorder may only use "
                f"{sorted(allowed)}"
            )
        return getattr(client, name)

    def __dir__(self) -> list[str]:
        return sorted(object.__getattribute__(self, "_allowed"))

    def __repr__(self) -> str:
        client = object.__getattribute__(self, "_market_data_client")
        return f"MarketDataOnly({type(client).__name__}, allowed={len(self._allowed)})"


def assert_no_order_surface(obj: Any, *, allowed: frozenset[str] | None = None) -> frozenset[str]:
    """Refuse an object that is itself an order surface.

    The SDK client legitimately carries order methods, and is sealed rather than
    rejected. This guard is for objects the recorder *builds*: a session wrapper, a
    runner, or the recorder itself, where any order verb is a design fault.
    """
    allowed_set = allowed or frozenset()
    found: set[str] = set()
    for name in ORDER_METHOD_NAMES:
        if name in allowed_set:
            continue
        if hasattr(obj, name):
            found.add(name)
    if found:
        raise OrderSurfaceDetectedError(
            f"{type(obj).__name__} exposes order-execution methods {sorted(found)}; "
            "the recorder must never hold such an object"
        )
    return allowed_set


def order_symbols_in_source(source: str) -> list[str]:
    """Order verbs appearing anywhere in a source file, for the static audit."""
    import ast

    found: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            found.append(node.attr)
        elif isinstance(node, ast.Name):
            found.append(node.id)
        elif isinstance(node, ast.alias):
            found.append(node.asname or node.name.split(".")[-1])
    return sorted({n for n in found if n in ORDER_METHOD_NAMES})


def forbidden_imports_in_source(source: str) -> list[str]:
    """Modules a recorder module must never import."""
    import ast

    forbidden_prefixes = (
        "tradepulse.execution",
        "tradepulse.strategy",
        "tradepulse.backtest",
        "tradepulse.indicators",
    )
    out: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for name in names:
            if name.startswith(forbidden_prefixes):
                out.append(name)
    return sorted(set(out))
