"""Kotak Neo SFeed adapter — market data only.

The ONLY module permitted to import the Kotak SDK, and every import is function-local so
importing this module never loads the SDK or opens anything.

Safety boundary: the SDK client is wrapped in `MarketDataOnly` before anything else
touches it. That wrapper is an allowlist, so `place_order`, `modify_order`,
`cancel_order`, position queries and the order WebSocket are unreachable from here and
from every caller. `assert_no_order_capability` is a second, independent check.

Credentials arrive as a mapping supplied by the caller. Nothing is read implicitly from
a file and nothing is persisted.

STATIC IP (verified against Kotak's own documentation, effective 1 April 2026):
whitelisting is enforced **only on order APIs** — place, modify, cancel. Login, report,
portfolio, **data APIs and WebSocket streams are explicitly exempt**. The recorder calls
no order API, so a static IP is not required to record market data.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator, Callable, Mapping, MutableMapping, Sequence
from datetime import datetime
from typing import Any

from tradepulse.domain.clock import to_utc, utc_now
from tradepulse.recorder.models import DepthRow, FeedLevel, FeedMessage
from tradepulse.recorder.safety import (
    MarketDataOnly,
    OrderSurfaceBlockedError,
    assert_no_order_surface,
)

FEED_URL = "wss://sfeed.kotaksecurities.com/apifeed"

CREDENTIAL_ENV_VARS = (
    "KOTAK_CONSUMER_KEY",
    "KOTAK_MOBILE",
    "KOTAK_UCC",
)

# Documented cap across all subscribe requests; a request over it sends nothing.
MAX_SUBSCRIPTIONS = 3000

SUBSCRIBE_METHOD: dict[FeedLevel, str] = {
    FeedLevel.TOUCHLINE: "subscribe_scrips",
    FeedLevel.DEPTH: "subscribe_depth",
    FeedLevel.FULL_DEPTH: "subscribe_full_depth",
    FeedLevel.INDEX: "subscribe_index",
}

UNSUBSCRIBE_PREFIX = "unsubscribe_"

LEVEL_FOR_DEPTH = {5: FeedLevel.DEPTH, 8: FeedLevel.DEPTH, 16: FeedLevel.FULL_DEPTH}


class CredentialMissingError(RuntimeError):
    """A required credential variable was not supplied."""


class AuthenticationFailedError(RuntimeError):
    """Kotak rejected one of the two authentication steps.

    Carries only the failing step and a redacted summary of the server's reply. It
    never holds a credential, a token, a ``sid`` or a raw request body.
    """


def load_credentials(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Read credential values from an explicit mapping.

    MPIN is not read here: it is supplied through a callback so it never lands in the
    environment or in a log line.
    """
    source = env if env is not None else os.environ
    out: dict[str, str] = {}
    missing: list[str] = []
    for name in CREDENTIAL_ENV_VARS:
        value = source.get(name)
        if not value:
            missing.append(name)
        else:
            out[name] = value
    if missing:
        raise CredentialMissingError(
            f"missing credential values for {missing}. The recorder needs a market-data "
            "session only; no order capability is used."
        )
    return out


# The SDK's REST layer logs the full HTTP request body on every response with
# status >= 400, and applies no redaction, so its log file holds the mobile number, UCC,
# TOTP and MPIN in plaintext. The rotating file handler is attached when the SDK's
# logger module is imported, which makes the import itself the only reliable point at
# which to prevent the file.
SDK_LOG_FILE_ENV = "NEO_LOG_FILE_ENABLED"


def configure_sdk_logging(env: MutableMapping[str, str] | None = None) -> str:
    """Turn the SDK's unredacted request-body file log off unless a caller opted in.

    Defaults to off because the recorder drives live authentication secrets, so the
    risk of writing them to disk is not worth the diagnostics. ``setdefault`` semantics
    mean a deliberate ``NEO_LOG_FILE_ENABLED=true`` from an operator is respected rather
    than silently overwritten.

    Must be called before ``neo_api_client`` is imported. Returns the effective value.
    """
    target = os.environ if env is None else env
    return target.setdefault(SDK_LOG_FILE_ENV, "false")


# Fields the SDK echoes back on failure. Read in this order so the summary is stable.
_ERROR_FIELDS = ("errorCode", "error_code", "code", "errorMessage", "error", "Error", "message")

# A run of 4+ digits is a mobile number, a UCC or a token fragment. Runs of 24+ token
# characters are session tokens, sids and Auth headers. Both are scrubbed from any text
# that reaches an exception message or a log line.
_DIGIT_RUN = re.compile(r"\d{4,}")
_TOKEN_RUN = re.compile(r"[A-Za-z0-9+/=_-]{24,}")
_SUMMARY_LIMIT = 200


def redact(text: str) -> str:
    """Strip credential-shaped runs out of text destined for a message or a log."""
    scrubbed = _TOKEN_RUN.sub("<redacted>", _DIGIT_RUN.sub("<redacted>", text))
    return scrubbed[:_SUMMARY_LIMIT]


def summarise_auth_failure(stage: str, payload: Any, *, cause: BaseException | None = None) -> str:
    """Build a short, secret-free description of why an authentication step failed.

    Only a fixed set of error fields is read. The payload's data block (which holds the
    token and sid on success) is never inspected, and every extracted string is redacted
    before it is returned.
    """
    if cause is not None:
        return f"{stage} raised {type(cause).__name__}"

    if not isinstance(payload, Mapping):
        return f"{stage} returned no usable session data"

    found = [
        f"{key}={redact(str(payload[key]))}"
        for key in _ERROR_FIELDS
        if payload.get(key) not in (None, "", {})
    ]
    if found:
        return f"{stage} rejected by Kotak: {', '.join(found)}"
    if payload.get("data") is None:
        return f"{stage} returned no session data"
    return f"{stage} returned an unrecognised response"


def assert_market_data_only(client: Any) -> MarketDataOnly:
    """Wrap an SDK client in the allowlist boundary.

    The SDK client legitimately carries order methods. What must not happen is the
    recorder holding one, so the client is sealed behind `MarketDataOnly` and the raw
    reference is not returned.
    """
    return MarketDataOnly(client)


def translate(message: Any, receive_ts: datetime) -> FeedMessage | None:
    """SDK model -> normalised FeedMessage. Returns None for non-price packets."""
    from tradepulse.recorder.status import cas_is_not_closing_auction, classify_message_level

    name = type(message).__name__
    level_name = classify_message_level(name)
    segment = str(getattr(message, "exchange_segment", "") or "")
    payload = _payload(message)

    if level_name == "status":
        return FeedMessage(
            message_type=name,
            level=FeedLevel.STATUS,
            receive_ts=to_utc(receive_ts),
            exchange_segment=segment,
            status_code=int(getattr(message, "status_code", 0) or 0),
            raw_payload=payload,
        )

    token = getattr(message, "instrument_token", None)
    if token is None:
        return None

    if name == "SFeedCasChange":
        if cas_is_not_closing_auction(
            getattr(message, "ref_price", None), getattr(message, "imbalance_qty", None)
        ):
            return None
        return FeedMessage(
            message_type=name,
            level=FeedLevel.CAS,
            receive_ts=to_utc(receive_ts),
            exchange_segment=segment,
            instrument_token=str(token),
            trading_symbol=getattr(message, "trading_symbol", None),
            ref_price=getattr(message, "ref_price", None),
            imbalance_qty=getattr(message, "imbalance_qty", None),
            raw_payload=payload,
        )

    buy = _rows(message, "buy")
    sell = _rows(message, "sell")
    # An index is subscribed by name ("nse_cm", "Nifty 50") but the streamed packet
    # carries the numeric token the server resolved it to. SFeedIndex.name is that
    # subscribe-name; trading_symbol is the server's canonical symbol for it and is NOT
    # guaranteed to equal the configured name, so the two are carried separately rather
    # than one being used as a fallback for the other.
    return FeedMessage(
        message_type=name,
        level=_level_for(name, bool(buy or sell)),
        receive_ts=to_utc(receive_ts),
        exchange_segment=segment,
        instrument_token=str(token),
        trading_symbol=getattr(message, "trading_symbol", None),
        instrument_name=getattr(message, "name", None),
        last_traded_price=_f(getattr(message, "last_traded_price", None)),
        last_trade_time=_ts(getattr(message, "last_trade_time", None)),
        last_update_time=_ts(getattr(message, "last_update_time", None)),
        volume_traded_today=_f(getattr(message, "volume_traded_today", None)),
        last_trade_qty=_f(getattr(message, "last_trade_qty", None)),
        open_interest=_f(getattr(message, "open_interest", None)),
        total_buy_quantity=_f(getattr(message, "total_buy_quantity", None)),
        total_sell_quantity=_f(getattr(message, "total_sell_quantity", None)),
        market_lot=getattr(message, "market_lot", None),
        precision=getattr(message, "precision", None),
        depth_rows=tuple(buy) + tuple(sell),
        raw_payload=payload,
    )


def _level_for(name: str, has_depth: bool) -> FeedLevel:
    if name == "SFeedIndex":
        return FeedLevel.INDEX
    if name == "SFeedScripLite":
        return FeedLevel.TOUCHLINE
    return FeedLevel.DEPTH if has_depth else FeedLevel.TOUCHLINE


def _rows(message: Any, attr: str) -> list[DepthRow]:
    rows = getattr(message, attr, None) or []
    out: list[DepthRow] = []
    for r in rows:
        price = _f(getattr(r, "price", None))
        if price is None:
            continue
        out.append(
            DepthRow(
                price=price,
                quantity=_f(getattr(r, "quantity", None)) or 0.0,
                orders=getattr(r, "orders", None),
                side="buy" if attr == "buy" else "sell",
            )
        )
    return out


def _payload(message: Any) -> dict[str, Any] | None:
    dumper = getattr(message, "model_dump", None)
    if callable(dumper):
        try:
            return dict(dumper())
        except Exception:  # forensics must never break capture
            return None
    return None


def _f(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _ts(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        seconds = int(value)
        if seconds <= 0:
            return None
        # Inside the guard on purpose: the feed's time fields are Unix seconds, but a
        # value in another unit would otherwise raise out here and take the whole
        # recording loop down. An unusable timestamp degrades to None, which the model
        # already treats as "no exchange timestamp" (TimestampQuality.ABSENT).
        return datetime.fromtimestamp(seconds, tz=utc_now().tzinfo)
    except TypeError, ValueError, OverflowError, OSError:
        return None


class FeedDisconnectedError(Exception):
    """Raised by the stream when the socket drops, so the recorder can record a gap."""


class MarketDataFeedSession:
    """Async market-data session over the SFeed WebSocket.

    Construction requires an explicit credentials mapping plus TOTP and MPIN providers.
    The SDK client is sealed behind the allowlist before any feed call.
    """

    def __init__(
        self,
        credentials: Mapping[str, str],
        totp_provider: Callable[[], str],
        mpin_provider: Callable[[], str],
        *,
        environment: str = "prod",
        feed_url: str = FEED_URL,
        max_subscriptions: int = MAX_SUBSCRIPTIONS,
    ) -> None:
        if not credentials.get("KOTAK_CONSUMER_KEY"):
            raise CredentialMissingError("KOTAK_CONSUMER_KEY is required")
        if max_subscriptions > MAX_SUBSCRIPTIONS:
            raise ValueError(
                f"max_subscriptions={max_subscriptions} exceeds the documented cap "
                f"{MAX_SUBSCRIPTIONS}; the feed rejects the entire request when over the limit"
            )
        self.credentials = dict(credentials)
        self.totp_provider = totp_provider
        self.mpin_provider = mpin_provider
        self.environment = environment
        self.feed_url = feed_url
        self.max_subscriptions = max_subscriptions
        self._client: Any = None
        self._ws: Any = None
        self._market_data: MarketDataOnly | None = None
        self.subscribed_tokens: list[tuple[str, str]] = []
        self.connected = False

    # -- lifecycle --------------------------------------------------------

    def _build_client(self) -> Any:
        # Must precede the import below: the SDK opens its log file at import time.
        configure_sdk_logging()
        from neo_api_client import NeoAPI

        client = NeoAPI(
            consumer_key=self.credentials["KOTAK_CONSUMER_KEY"],
            environment=self.environment,
        )
        # seal before authentication so no order method is ever reachable
        self._market_data = assert_market_data_only(client)
        self._authenticate(self._market_data)
        return client

    def _authenticate(self, market_data: Any) -> None:
        """Run the two-step login and stop at the first failure.

        The SDK returns the server's payload instead of raising when ``raise_on_error``
        is off, and even a 2xx can carry an error body with no ``data`` block. Both are
        checked here so ``totp_validate`` is never sent without a ``sid`` and view token
        that Kotak actually issued.
        """
        try:
            login = market_data.totp_login(
                mobile_number=self.credentials.get("KOTAK_MOBILE"),
                ucc=self.credentials.get("KOTAK_UCC"),
                totp=self.totp_provider(),
            )
        except Exception as exc:
            # Deliberately not chained: the SDK's ApiException.__str__ embeds the raw
            # HTTP response body, which would escape into any traceback that prints it.
            raise AuthenticationFailedError(
                summarise_auth_failure("totp_login", None, cause=exc)
            ) from None

        if not isinstance(login, Mapping) or not isinstance(login.get("data"), Mapping):
            raise AuthenticationFailedError(summarise_auth_failure("totp_login", login))

        try:
            validated = market_data.totp_validate(mpin=self.mpin_provider())
        except Exception as exc:
            raise AuthenticationFailedError(
                summarise_auth_failure("totp_validate", None, cause=exc)
            ) from None

        if isinstance(validated, Mapping) and validated.get("data") is None:
            raise AuthenticationFailedError(summarise_auth_failure("totp_validate", validated))

    async def connect(self) -> None:
        self._client = self._build_client()
        assert self._market_data is not None
        self._ws = self._market_data.create_websocket()
        await self._ws.connect()
        self.connected = True

    async def close(self) -> None:
        """Close the socket. Safe to call when never connected."""
        if self._ws is not None:
            try:
                await self._ws.close()
            finally:
                self._ws = None
        self.connected = False
        self.subscribed_tokens.clear()
        if self._client is not None:
            try:
                self._market_data.logout()  # type: ignore[union-attr]
            except OrderSurfaceBlockedError:
                raise
            except Exception:  # logout failure must not mask shutdown
                pass
            finally:
                self._client = None
                self._market_data = None

    # -- subscriptions ----------------------------------------------------

    def _tokens(self, tokens: Sequence[tuple[str, str]]) -> list[Any]:
        from neo_api_client.websocket.feed import WsToken

        return [WsToken(segment, token) for segment, token in tokens]

    def _check_budget(self, tokens: Sequence[tuple[str, str]]) -> None:
        new = {(s, t) for s, t in tokens} - set(self.subscribed_tokens)
        if len(self.subscribed_tokens) + len(new) > self.max_subscriptions:
            raise ValueError(
                f"subscribing {len(new)} new token(s) would exceed the cap of "
                f"{self.max_subscriptions}; the feed would reject the whole request"
            )

    async def subscribe(self, tokens: Sequence[tuple[str, str]], level: FeedLevel) -> None:
        if self._ws is None:
            raise RuntimeError("connect() first")
        method = SUBSCRIBE_METHOD.get(level)
        if method is None:
            raise ValueError(f"{level} has no subscription method")
        self._check_budget(tokens)
        await getattr(self._ws, method)(self._tokens(tokens))
        for token in tokens:
            if token not in self.subscribed_tokens:
                self.subscribed_tokens.append(token)

    async def subscribe_market_status(self) -> None:
        if self._ws is None:
            raise RuntimeError("connect() first")
        await self._ws.subscribe_exchange()

    async def unsubscribe(self, tokens: Sequence[tuple[str, str]], level: FeedLevel) -> None:
        if self._ws is None:
            return
        method = SUBSCRIBE_METHOD.get(level)
        if method is None:
            return
        try:
            await getattr(self._ws, f"{UNSUBSCRIBE_PREFIX}{method.removeprefix('subscribe_')}")(
                self._tokens(tokens)
            )
        except Exception:  # unsubscribing from a dead socket is fine
            return
        for token in tokens:
            if token in self.subscribed_tokens:
                self.subscribed_tokens.remove(token)

    async def unsubscribe_all(self) -> None:
        """Stop everything. Grouped by level because each has its own method."""
        by_level: dict[FeedLevel, list[tuple[str, str]]] = {}
        for segment, token in self.subscribed_tokens:
            level = FeedLevel.INDEX if segment == "nse_cm" else FeedLevel.DEPTH
            by_level.setdefault(level, []).append((segment, token))
        for level, tokens in by_level.items():
            await self.unsubscribe(tokens, level)

    # -- stream -----------------------------------------------------------

    async def stream(self) -> AsyncIterator[FeedMessage | None]:
        """Yield normalised messages stamped with local arrival time.

        Raises `FeedDisconnectedError` when the iterator ends, so the caller can record an
        outage instead of treating a dead socket as a clean end of stream.
        """
        if self._ws is None:
            raise RuntimeError("connect() first")
        try:
            async for message in self._ws:
                yield translate(message, utc_now())
        except Exception as exc:
            self.connected = False
            raise FeedDisconnectedError(repr(exc)) from exc
        finally:
            self.connected = False


async def run_market_data_stream(
    session: MarketDataFeedSession,
    on_message: Callable[[FeedMessage], None],
    *,
    duration_seconds: float,
    on_tick: Callable[[], None] | None = None,
    poll_seconds: float = 1.0,
) -> int:
    """Consume the feed for a bounded duration. Returns the messages handled."""
    if duration_seconds <= 0:
        raise ValueError("duration_seconds must be positive")
    handled = 0
    deadline = asyncio.get_running_loop().time() + duration_seconds
    async for message in session.stream():
        if message is not None:
            on_message(message)
            handled += 1
        now = asyncio.get_running_loop().time()
        if on_tick is not None and now >= deadline:
            on_tick()
            break
        if now >= deadline:
            break
        await asyncio.sleep(0)
    del poll_seconds
    return handled


def is_order_blocked(name: str) -> bool:
    """Whether an attribute name is an order path the boundary will refuse."""
    from tradepulse.recorder.safety import ORDER_METHOD_NAMES

    return name in ORDER_METHOD_NAMES


def assert_recorder_cannot_order(recorder: Any) -> None:
    """Final belt-and-braces check before a live session starts."""
    assert_no_order_surface(recorder, allowed=frozenset())
