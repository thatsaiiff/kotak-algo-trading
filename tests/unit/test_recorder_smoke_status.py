"""Regression: market status must not be treated as an instrument.

Offline. No Kotak API call and no WebSocket connection: the feed session is replaced by
a fake that replays the exact first-message shape a live run produces.

The live 5-minute index smoke test reached "connected to data" and then died with::

    KeyError: '__status__'

because the runner handed a synthetic ``"__status__"`` key to
``Recorder.request_subscription``, which resolves ``self.identities[instrument_key]``
and only index identities are ever registered. The SDK's ``SFeedMarketStatus`` packet
carries no instrument token at all, so there was never an instrument to register.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from tradepulse.domain.clock import utc_now
from tradepulse.domain.enums import Underlying
from tradepulse.recorder.feed_kotak import translate
from tradepulse.recorder.models import FeedLevel
from tradepulse.recorder.smoke import SmokeConfig, build_recorder, index_subscription_tokens
from tradepulse.recorder.smoke_runner import SmokeRunner

# --------------------------------------------------------------------------
# The exact SDK object shape for the first message on a live run.
# Field list taken from neo_api_client.websocket.feed.models.SFeedMarketStatus, which
# deliberately exposes exchange_segment + status_code + status and NO instrument_token.
# --------------------------------------------------------------------------


class SFeedMarketStatus:
    """Shaped exactly like the SDK model, including its deliberately absent token.

    ``translate`` dispatches on ``type(message).__name__``, so the class name matters
    as much as the attributes.
    """

    def __init__(self, status_code: int = 0, segment: str = "nse_cm") -> None:
        self.exchange_segment = segment
        self.status_code = status_code
        self.status = b"OK" * 3


def market_status_packet(status_code: int = 0) -> SFeedMarketStatus:
    return SFeedMarketStatus(status_code=status_code)


class FakeSession:
    """Stands in for MarketDataFeedSession; records calls, replays two messages."""

    def __init__(self, packets: list[Any]) -> None:
        self.packets = packets
        self.connected = False
        self.market_status_subscribed = False
        self.subscribed: list[tuple[list[tuple[str, str]], FeedLevel]] = []
        self.closed = False

    async def connect(self) -> None:
        self.connected = True

    async def subscribe_market_status(self) -> None:
        self.market_status_subscribed = True

    async def subscribe(self, tokens: list[tuple[str, str]], level: FeedLevel) -> None:
        self.subscribed.append((list(tokens), level))

    async def unsubscribe_all(self) -> None: ...

    async def close(self) -> None:
        self.closed = True

    async def stream(self) -> AsyncIterator[Any]:
        for packet in self.packets:
            yield translate(packet, utc_now())


@pytest.fixture
def config(tmp_path: Path) -> SmokeConfig:
    return SmokeConfig(
        duration_seconds=1,
        underlyings=(Underlying.NIFTY, Underlying.BANKNIFTY),
        db_path=tmp_path / "recorder.db",
        raw_root=tmp_path / "raw",
        trading_date=date(2026, 10, 6),
        confirm_live_connection=True,
    )


@dataclass
class SmokeResult:
    report: Any
    recorder: Any
    session: FakeSession
    printed: list[str]


def drive(
    config: SmokeConfig,
    session: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> SmokeResult:
    """Run the real SmokeRunner with only the feed session and credentials faked.

    ``run()`` builds its own session from ``load_credentials()``, so both are patched
    at the module boundary. No socket is opened and no credential is used or needed.
    """
    from tradepulse.recorder import smoke_runner as mod

    monkeypatch.setattr(
        mod,
        "load_credentials",
        lambda: {
            "KOTAK_CONSUMER_KEY": "synthetic-consumer-key",
            "KOTAK_MOBILE": "+919999999999",
            "KOTAK_UCC": "SYNTH1",
        },
    )

    def fake_session_factory(*_args: Any, **_kwargs: Any) -> FakeSession:
        return session

    monkeypatch.setattr(mod, "MarketDataFeedSession", fake_session_factory)

    printed: list[str] = []
    runner = SmokeRunner(config, printer=printed.append)
    try:
        report = asyncio.run(runner.run())
    finally:
        # Recorder.shutdown() takes a close_connection flag but discards it, so the
        # catalog's sqlite handle outlives the run. Close it here or the interpreter
        # reports an unraisable ResourceWarning.
        if runner.recorder is not None:
            runner.recorder.catalog.close()
    return SmokeResult(report=report, recorder=runner.recorder, session=session, printed=printed)


# ==========================================================================
# 1. The regression itself
# ==========================================================================


class TestMarketStatusIsNotAnInstrument:
    def test_smoke_run_does_not_raise_keyerror(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The exact prior failure: reaching the status step must not raise."""
        session = FakeSession([market_status_packet()])
        result = drive(config, session, monkeypatch)
        assert result.report is not None

    def test_recorder_identity_map_has_no_status_key(self, config: SmokeConfig) -> None:
        """Status is never an instrument, so it must not be registered as one."""
        recorder = build_recorder(config)
        try:
            assert "__status__" not in recorder.identities
            for segment, name in index_subscription_tokens(config):
                assert f"{segment}|{name}" in recorder.identities
        finally:
            recorder.catalog.close()

    def test_requesting_a_status_subscription_still_fails_loudly(self, config: SmokeConfig) -> None:
        """Guards the sentinel from creeping back: identities is not a free-form map."""
        recorder = build_recorder(config)
        try:
            with pytest.raises(KeyError):
                recorder.request_subscription("__status__", FeedLevel.STATUS, reason="SMOKE")
        finally:
            recorder.catalog.close()

    def test_no_subscription_bookkeeping_is_created_for_status(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = FakeSession([market_status_packet()])
        recorder = drive(config, session, monkeypatch).recorder
        assert recorder is not None
        assert "__status__" not in recorder.pending
        assert "__status__" not in recorder.active

    def test_the_sentinel_string_is_gone_from_production_source(self) -> None:
        """One grep-able definition of the bug, so it cannot be reintroduced silently."""
        src = Path("src/tradepulse/recorder/smoke_runner.py").read_text(encoding="utf-8")
        assert '"__status__"' not in src and "'__status__'" not in src


# ==========================================================================
# 2. The first message on a live run is a status packet, not market data
# ==========================================================================


class TestFirstEventIsStatusNotData:
    def test_status_packet_translates_to_a_status_message_with_no_token(self) -> None:
        message = translate(market_status_packet(), utc_now())
        assert message is not None
        assert message.level is FeedLevel.STATUS
        assert message.is_status
        assert message.instrument_token is None, "the wire packet carries no instrument"

    def test_status_message_needs_no_subscription_to_be_recorded(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Status is counted through the message path, with zero requested subscriptions."""
        session = FakeSession([market_status_packet(0), market_status_packet(1)])
        recorder = drive(config, session, monkeypatch).recorder
        assert recorder is not None
        assert recorder.health.status_messages == 2, "status events are observed, not requested"

    def test_market_status_subscribe_is_still_sent(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Removing the bookkeeping must not remove the real network subscribe."""
        session = FakeSession([])
        drive(config, session, monkeypatch)
        assert session.market_status_subscribed is True

    def test_index_subscriptions_still_reach_the_session(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = FakeSession([])
        drive(config, session, monkeypatch)
        assert len(session.subscribed) == 1
        tokens, level = session.subscribed[0]
        assert level is FeedLevel.INDEX
        assert tokens == index_subscription_tokens(config)


# ==========================================================================
# 3. The reported symptom: 0 requested / 0 acknowledged
# ==========================================================================


class TestSubscriptionCountsReflectWhereItFailed:
    def test_crash_before_subscribe_left_request_and_ack_at_zero(self, config: SmokeConfig) -> None:
        """Explains the observed 'subs req/ack 0/0': the old crash preceded subscribe()."""
        recorder = build_recorder(config)
        try:
            recorder.on_connected(utc_now())
            # Exactly what the old runner did next, in order.
            with pytest.raises(KeyError):
                recorder.request_subscription("__status__", FeedLevel.STATUS, reason="SMOKE")

            snap = recorder.health_snapshot()
            assert snap.subscriptions_requested == 0
            assert snap.subscriptions_acknowledged == 0
        finally:
            recorder.catalog.close()

    def test_after_the_fix_requests_and_acks_are_populated(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = FakeSession([market_status_packet()])
        recorder = drive(config, session, monkeypatch).recorder
        assert recorder is not None
        snap = recorder.health_snapshot()
        assert snap.subscriptions_requested == len(index_subscription_tokens(config))
        assert snap.subscriptions_acknowledged == len(index_subscription_tokens(config))
