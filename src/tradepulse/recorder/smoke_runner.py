"""Controlled live market-data smoke test.

The only command in this project that opens a network connection. It reaches Kotak's
market-data WebSocket and nothing else: the SDK client is sealed behind an allowlist
before any call, so no order path exists in this process.

Deliberately narrow. The default run subscribes two index feeds for five minutes. The
ATM +/-2 universe is never subscribed implicitly; options require an explicit expiry and
strike list.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradepulse.domain.clock import utc_now
from tradepulse.domain.enums import Underlying
from tradepulse.recorder.feed_kotak import (
    CredentialMissingError,
    FeedDisconnectedError,
    MarketDataFeedSession,
    load_credentials,
)
from tradepulse.recorder.models import FeedLevel
from tradepulse.recorder.recorder import Recorder, ShutdownReport
from tradepulse.recorder.safety import assert_no_order_surface
from tradepulse.recorder.smoke import (
    DEFAULT_DURATION_SECONDS,
    SmokeConfig,
    SmokeTestRefusedError,
    build_preflight,
    build_recorder,
    index_subscription_tokens,
    render_health,
    render_shutdown,
)


def _token_for(segment: str, name: str) -> tuple[str, str]:
    return (segment, name)


class SmokeRunner:
    """Drives one bounded market-data session and always shuts down cleanly."""

    def __init__(self, config: SmokeConfig, *, printer: Any = print) -> None:
        # The runner itself must not be capable of ordering anything.
        assert_no_order_surface(self)
        self.config = config
        self.printer = printer
        self.recorder: Recorder | None = None
        self.session: MarketDataFeedSession | None = None
        self.aborted = False

    # -- orchestration ----------------------------------------------------

    async def run(self) -> ShutdownReport:
        cfg = self.config
        tokens = index_subscription_tokens(cfg)
        preflight = build_preflight(cfg, [f"{seg}|{name}" for seg, name in tokens])
        self.printer(preflight.render())

        recorder = build_recorder(cfg)
        self.recorder = recorder
        credentials = load_credentials()
        session = MarketDataFeedSession(
            credentials,
            totp_provider=_interactive_totp,
            mpin_provider=_interactive_mpin,
        )
        self.session = session

        try:
            await session.connect()
            recorder.on_connected(utc_now())
            self.printer(f"\nconnected to {cfg.raw_root.parent.name or 'feed'}")

            # Market status is not an instrument: the wire packet carries no instrument
            # token, so there is nothing to register in the recorder's identity map and
            # nothing to acknowledge. Status events arrive through the message path
            # (translate -> on_message -> _handle_status) instead.
            await session.subscribe_market_status()

            for segment, name in tokens:
                key = f"{segment}|{name}"
                recorder.request_subscription(key, FeedLevel.INDEX, reason="SMOKE")
            await session.subscribe(tokens, FeedLevel.INDEX)
            for segment, name in tokens:
                recorder.on_acknowledged([f"{segment}|{name}"], utc_now(), reason="SMOKE")

            await self._stream(session, recorder)
        except FeedDisconnectedError as exc:
            recorder.on_disconnect(utc_now(), scope="stream-ended")
            self.printer(f"\nfeed disconnected: {exc}")
            self.printer(render_health(recorder))
            plan = recorder.on_reconnect(utc_now())
            self.printer(
                f"recorded {plan.duration_ms:.0f} ms gap; "
                f"{len(plan.resubscribe)} subscription(s) require re-establishment"
            )
        except KeyboardInterrupt, asyncio.CancelledError:
            recorder.on_disconnect(utc_now(), scope="interrupted")
            self.aborted = True
            self.printer("\ninterrupted; recording an outage before shutdown")
        finally:
            report = await self._shutdown(session, recorder)
        return report

    async def _stream(self, session: MarketDataFeedSession, recorder: Recorder) -> None:
        cfg = self.config
        next_report = asyncio.get_running_loop().time() + 30.0
        # asyncio.timeout bounds the wait for the *next* message, so the run ends at the
        # requested duration even when the feed has gone silent. Checking a deadline only
        # inside the loop body cannot do that: a quiet feed never runs the body, so the
        # deadline is never evaluated and the run never ends on its own.
        try:
            async with asyncio.timeout(cfg.duration_seconds):
                async for message in session.stream():
                    if message is not None:
                        recorder.on_message(message)
                        recorder.persist()
                    now = asyncio.get_running_loop().time()
                    if now >= next_report:
                        self.printer("\n" + render_health(recorder))
                        next_report = now + 30.0
        except TimeoutError:
            # Duration elapsed. Shutdown proceeds exactly as it would on a clean stop.
            self.printer(f"\nduration elapsed after {cfg.duration_seconds}s")

    async def _shutdown(
        self, session: MarketDataFeedSession | None, recorder: Recorder
    ) -> ShutdownReport:
        # 1. stop subscriptions, 2. close connection
        if session is not None:
            await session.unsubscribe_all()
        if session is not None:
            await session.close()
        # 3-7. close gaps, flush parquet, commit sqlite, health, verify counts
        report = recorder.shutdown(utc_now())
        # 8. report
        self.printer("\n" + render_health(recorder))
        self.printer("\n" + render_shutdown(report))
        return report


def _interactive_totp() -> str:
    return input("TOTP (authenticator): ").strip()


def _interactive_mpin() -> str:
    return input("MPIN: ").strip()


def run_sync(config: SmokeConfig, *, printer: Any = print) -> ShutdownReport:
    return asyncio.run(SmokeRunner(config, printer=printer).run())


def parse_underlyings(values: Sequence[str]) -> tuple[Underlying, ...]:
    out: list[Underlying] = []
    for v in values:
        try:
            out.append(Underlying(v.upper()))
        except ValueError as exc:
            raise ValueError(
                f"unknown underlying '{v}'; expected one of {[u.value for u in Underlying]}"
            ) from exc
    return tuple(out)


def parse_dates(values: Sequence[str]) -> tuple[date, ...]:
    out: list[date] = []
    for v in values:
        try:
            out.append(date.fromisoformat(v))
        except ValueError as exc:
            raise ValueError(f"expiry must be YYYY-MM-DD, got '{v}'") from exc
    return tuple(out)


def parse_floats(values: Sequence[str]) -> tuple[float, ...]:
    out: list[float] = []
    for v in values:
        try:
            out.append(float(v))
        except ValueError as exc:
            raise ValueError(f"strike must be numeric, got '{v}'") from exc
    return tuple(out)


def config_from_args(args: Any) -> SmokeConfig:
    underlyings = getattr(args, "underlyings", None) or ["NIFTY", "BANKNIFTY"]
    return SmokeConfig(
        duration_seconds=int(getattr(args, "duration", DEFAULT_DURATION_SECONDS)),
        underlyings=parse_underlyings(underlyings),
        include_options=bool(getattr(args, "include_options", False)),
        option_underlyings=parse_underlyings(getattr(args, "option_underlying", []) or []),
        option_expiries=parse_dates(getattr(args, "expiry", []) or []),
        option_strikes=parse_floats(getattr(args, "strike", []) or []),
        db_path=Path(getattr(args, "db", "data/recorder.db")),
        raw_root=Path(getattr(args, "raw", "data/raw")),
        trading_date=date.fromisoformat(getattr(args, "date", None) or date.today().isoformat()),
        confirm_live_connection=bool(getattr(args, "confirm_live_connection", False)),
        flush_every=int(getattr(args, "flush_every", 200)),
        session_id=getattr(args, "session_id", None),
    )


def now_iso() -> str:
    return datetime.now(tz=utc_now().tzinfo).isoformat(timespec="seconds")


__all__ = [
    "CredentialMissingError",
    "SmokeRunner",
    "SmokeTestRefusedError",
    "config_from_args",
    "now_iso",
    "run_sync",
]
