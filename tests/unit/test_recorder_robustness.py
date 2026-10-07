"""Three robustness fixes found by the after-close live run.

Offline. No Kotak API call and no WebSocket connection anywhere in this file.

1. The smoke duration was only checked inside the message loop, so a silent feed meant
   the deadline was never evaluated. The real run overran 300 s by 93 minutes and only
   ended when it was interrupted.
2. ``observe_disconnect`` incremented ``health.reconnects``, so every disconnect read as
   a reconnect. The same run reported "reconnects: 1" with an empty reconnect table.
3. ``_ts`` called ``datetime.fromtimestamp`` outside its exception guard, so a timestamp
   in an unexpected unit would raise out of ``translate`` and kill the recording loop.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from tradepulse.domain.clock import utc_now
from tradepulse.domain.enums import Underlying
from tradepulse.recorder.feed_kotak import _ts, translate
from tradepulse.recorder.models import RecorderHealth
from tradepulse.recorder.smoke import SmokeConfig
from tradepulse.recorder.smoke_runner import SmokeRunner

# ==========================================================================
# 1. Duration enforcement
# ==========================================================================


class SilentSession:
    """A feed that connects and then never delivers anything."""

    def __init__(self) -> None:
        self.stream_calls = 0

    async def connect(self) -> None: ...

    async def subscribe_market_status(self) -> None: ...

    async def subscribe(self, tokens: list[tuple[str, str]], level: Any) -> None: ...

    async def unsubscribe_all(self) -> None: ...

    async def close(self) -> None: ...

    async def stream(self) -> AsyncIterator[Any]:
        self.stream_calls += 1
        # Sleep forever, like a live socket that has gone quiet after the close.
        await asyncio.sleep(3600)
        yield None  # pragma: no cover - unreachable, keeps this an async generator


class ChattySession(SilentSession):
    """Delivers messages slowly but faster than the duration."""

    def __init__(self, gap: float = 0.01) -> None:
        super().__init__()
        self.gap = gap
        self.delivered = 0

    async def stream(self) -> AsyncIterator[Any]:
        while True:
            await asyncio.sleep(self.gap)
            self.delivered += 1
            yield None


class ExplodingSession(SilentSession):
    """Raises FeedDisconnectedError, which must still surface to the caller."""

    def __init__(self) -> None:
        super().__init__()

    async def stream(self) -> AsyncIterator[Any]:
        from tradepulse.recorder.feed_kotak import FeedDisconnectedError

        raise FeedDisconnectedError("socket closed")
        yield None  # pragma: no cover


@pytest.fixture
def config(tmp_path: Path, request: Any) -> SmokeConfig:
    duration = getattr(request, "param", 1)
    return SmokeConfig(
        duration_seconds=duration,
        underlyings=(Underlying.NIFTY,),
        db_path=tmp_path / "recorder.db",
        raw_root=tmp_path / "raw",
        trading_date=date(2026, 10, 6),
        confirm_live_connection=True,
    )


def drive(config: SmokeConfig, session: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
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

    def factory(*_a: Any, **_k: Any) -> Any:
        return session

    monkeypatch.setattr(mod, "MarketDataFeedSession", factory)
    printed: list[str] = []
    runner = SmokeRunner(config, printer=printed.append)
    try:
        asyncio.run(runner.run())
    finally:
        # Recorder.shutdown() accepts close_connection but discards it, so the catalog's
        # sqlite handle outlives the run and the interpreter reports a ResourceWarning.
        if runner.recorder is not None:
            runner.recorder.catalog.close()
    return printed


class TestDurationIsEnforcedOnASilentFeed:
    def test_silent_feed_still_ends_at_the_requested_duration(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The regression: previously this blocked on the sleep forever."""
        session = SilentSession()
        started = time.monotonic()
        printed = drive(config, session, monkeypatch)
        elapsed = time.monotonic() - started
        assert elapsed < 30, f"a silent feed must not outlive its duration (took {elapsed:.1f}s)"
        assert any("duration elapsed" in line for line in printed)

    def test_duration_is_reported_with_the_configured_seconds(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        printed = drive(config, SilentSession(), monkeypatch)
        assert any(f"duration elapsed after {config.duration_seconds}s" in line for line in printed)

    def test_chatty_feed_also_stops_at_the_duration(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = ChattySession()
        started = time.monotonic()
        printed = drive(config, session, monkeypatch)
        elapsed = time.monotonic() - started
        assert elapsed < 30
        assert any("duration elapsed" in line for line in printed)

    def test_disconnect_is_still_handled_by_the_reconnect_path(
        self, config: SmokeConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A socket drop must reach the reconnect path, not be swallowed by the timeout.

        ``run()`` handles FeedDisconnectedError itself, so the observable proof is that
        it reported a disconnect and did *not* report the duration elapsing.
        """
        printed = drive(config, ExplodingSession(), monkeypatch)
        assert any("feed disconnected" in line for line in printed)
        assert not any("duration elapsed" in line for line in printed)


# ==========================================================================
# 2. Reconnect accounting
# ==========================================================================


class TestReconnectAccounting:
    def test_disconnect_alone_does_not_count_as_a_reconnect(self) -> None:
        health = RecorderHealth()
        ts = utc_now()
        health.observe_connect(ts)
        health.observe_disconnect(ts, affected=2)
        assert health.connects == 1
        assert health.disconnects == 1
        assert health.reconnects == 0

    def test_reconnect_counts_when_one_occurs(self) -> None:
        health = RecorderHealth()
        ts = utc_now()
        health.observe_connect(ts)
        health.observe_disconnect(ts, affected=2)
        health.observe_reconnect(ts, resubscribed=2)
        assert health.reconnects == 1
        assert health.resubscribed == 2

    def test_the_two_counters_are_independent(self) -> None:
        """Three disconnects with one reconnect must not read as three reconnects."""
        health = RecorderHealth()
        ts = utc_now()
        for _ in range(3):
            health.observe_disconnect(ts, affected=1)
        health.observe_reconnect(ts, resubscribed=0)
        assert health.disconnects == 3
        assert health.reconnects == 1

    def test_last_disconnect_ts_is_still_recorded(self) -> None:
        health = RecorderHealth()
        ts = utc_now()
        health.observe_disconnect(ts, affected=7)
        assert health.last_disconnect_ts == ts
        assert health.affected_by_last_disconnect == 7


# ==========================================================================
# 3. Timestamp translation hardening
# ==========================================================================


class TestTimestampHardening:
    def test_valid_seconds_are_still_parsed(self) -> None:
        assert _ts(1759742350) is not None

    def test_zero_and_negative_stay_none(self) -> None:
        """The SDK's 1900-01-01 IST sentinel arrives as 0 or negative."""
        assert _ts(0) is None
        assert _ts(-1) is None
        assert _ts(None) is None

    def test_millisecond_value_degrades_to_none_instead_of_raising(self) -> None:
        """The regression: fromtimestamp was outside the guard and would raise."""
        assert _ts(1759742350000) is None

    def test_absurd_value_degrades_to_none(self) -> None:
        assert _ts(10**30) is None

    def test_non_numeric_degrades_to_none(self) -> None:
        assert _ts("not-a-number") is None
        assert _ts(object()) is None

    def test_a_bad_timestamp_does_not_break_translation(self) -> None:
        """The whole point: one bad field must not take the recording loop down."""

        class BadIndex:
            type = "index"
            exchange_segment = "nse_cm"
            instrument_token = "4186839668"
            name = "Nifty 50"
            trading_symbol = None
            last_traded_price = 22776.1
            last_trade_time = 10**30
            precision = 2
            multiplier = 1.0

        message = translate(BadIndex(), utc_now())
        assert message is not None
        assert message.last_trade_time is None
        assert message.last_traded_price == pytest.approx(22776.1), "the rest still translates"

    def test_missing_timestamp_still_degrades_cleanly(self) -> None:
        class NoTime:
            type = "index"
            exchange_segment = "nse_cm"
            instrument_token = "4186839668"
            name = "Nifty 50"
            trading_symbol = None
            last_traded_price = 22776.1
            last_trade_time = None
            last_update_time = None
            precision = 2
            multiplier = 1.0

        message = translate(NoTime(), utc_now())
        assert message is not None
        assert message.last_trade_time is None
        assert message.last_update_time is None
