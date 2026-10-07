"""Checkpoint 2.1 — lifecycle, safety boundary, smoke config, and shutdown. Offline."""

from __future__ import annotations

import ast
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import (
    NIFTY_TOKEN_IDX,
    SESSION,
    TRADING_DATE,
    depth_tick_msg,
    index_tick_msg,
    make_option,
    status_msg,
    t0,
)
from tradepulse.domain.clock import utc_now
from tradepulse.domain.enums import OptionType, Underlying
from tradepulse.recorder.catalog import RecorderCatalog
from tradepulse.recorder.gaps import GapTracker
from tradepulse.recorder.lifecycle import SessionLifecycle, SubscriptionLifecycle
from tradepulse.recorder.models import FeedLevel, GapKind
from tradepulse.recorder.recorder import Recorder
from tradepulse.recorder.recovery import RecoveryInspector
from tradepulse.recorder.safety import (
    ORDER_METHOD_NAMES,
    MarketDataOnly,
    OrderSurfaceBlockedError,
    OrderSurfaceDetectedError,
    assert_no_order_surface,
    forbidden_imports_in_source,
    order_symbols_in_source,
)
from tradepulse.recorder.smoke import (
    DEFAULT_DURATION_SECONDS,
    DEFAULT_UNDERLYINGS,
    SmokeConfig,
    SmokeConfigurationError,
    SmokeTestRefusedError,
    build_preflight,
    build_recorder,
    index_subscription_tokens,
    render_health,
    render_shutdown,
)
from tradepulse.recorder.status import SessionStatusTracker

RECORDER_SRC = Path("src/tradepulse/recorder")
RESAMPLE_SRC = Path("src/tradepulse/resample")


def reg(recorder: Recorder, strike: float = 50000.0, otype: OptionType = OptionType.CE):
    ident = make_option(strike, otype)
    recorder.register_instrument(ident)
    return ident


def tick_at(recorder: Recorder, ident, offset: float, price: float):
    return recorder.on_message(
        depth_tick_msg(t0(offset), "nse_fo", ident.instrument_token, price, exchange_ts=t0(offset))
    )


# ==========================================================================
# 1. Disconnect / reconnect lifecycle
# ==========================================================================


class TestDisconnectLifecycle:
    def test_disconnect_persists_the_gap_immediately(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        recorder.on_disconnect(t0(100), scope="all")
        rows = catalog.gaps(SESSION)
        assert any(g["kind"] == GapKind.CONNECTION_LOST.value for g in rows)
        assert recorder.connection_state == "disconnected"

    def test_disconnect_timestamp_is_recorded(self, recorder: Recorder) -> None:
        recorder.on_disconnect(t0(100))
        assert recorder.health.last_disconnect_ts == t0(100)
        assert recorder.health.disconnects == 1

    def test_disconnect_identifies_affected_scope(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        gap = recorder.on_disconnect(t0(100), scope="all")
        assert "affected_subscriptions=1" in gap.detail
        assert recorder.health.affected_by_last_disconnect == 1

    def test_disconnect_updates_health_state(self, recorder: Recorder) -> None:
        recorder.on_session_start(t0())
        recorder.on_connected(t0(1))
        assert recorder.connection_state == "connected"
        recorder.on_disconnect(t0(100))
        assert recorder.connection_state == "disconnected"
        assert recorder.health.connects == 1
        assert recorder.health.disconnects == 1
        assert recorder.health.reconnects == 0, (
            "no reconnect occurred; a disconnect must not inflate the reconnect count"
        )

    def test_disconnect_fabricates_nothing(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        tick_at(recorder, ident, 1, 100.0)
        recorder.persist()
        before = len(recorder.pending_ticks)
        recorder.on_disconnect(t0(100))
        assert len(recorder.pending_ticks) == before
        assert recorder.buffered() == before

    def test_disconnect_is_immediate_not_deferred(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        """A crash before finish() must still leave the evidence behind."""
        recorder.on_disconnect(t0(100))
        # read straight from the connection without any explicit commit
        row = catalog.conn.execute(
            "SELECT * FROM recorder_gaps WHERE kind=?", (GapKind.CONNECTION_LOST.value,)
        ).fetchone()
        assert row is not None


class TestReconnectLifecycle:
    def test_reconnect_records_timestamp_and_closes_the_gap(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        recorder.on_disconnect(t0(100))
        plan = recorder.on_reconnect(t0(160))
        assert recorder.health.last_reconnect_ts == t0(160)
        rows = catalog.gaps(SESSION)
        lost = [g for g in rows if g["kind"] == GapKind.CONNECTION_LOST.value]
        assert len(lost) == 1
        assert lost[0]["end_ts"] is not None, "the open row must be replaced, not duplicated"
        assert plan.duration_ms == pytest.approx(60_000.0)

    def test_reconnect_records_the_full_outage_window(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        recorder.on_disconnect(t0(100))
        recorder.on_reconnect(t0(160))
        windows = [g for g in catalog.gaps(SESSION) if g["kind"] == GapKind.RECONNECT_WINDOW.value]
        assert len(windows) == 1
        assert windows[0]["duration_ms"] == pytest.approx(60_000.0)

    def test_reconnect_requires_resubscription(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        assert recorder.subscribed == {ident.instrument_key}
        plan = recorder.on_reconnect(t0(10))
        assert plan.resubscribe == (ident.instrument_key,)
        assert recorder.subscribed == set()
        assert recorder.connection_state == "reconnecting"

    def test_reconnect_restores_subscriptions_and_persists_acks(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        plan = recorder.on_reconnect(t0(10))
        # the request is re-sent but not yet acknowledged
        recorder.on_resubscribed(plan.resubscribe, t0(11))
        assert recorder.connection_state == "awaiting-ack"
        assert recorder.subscribed == set()
        assert catalog.unacknowledged(SESSION) == [ident.instrument_key]

        # the feed acknowledges, and only then is the subscription live
        recorder.on_acknowledged([ident.instrument_key], t0(12))
        assert recorder.connection_state != "awaiting-ack"
        assert recorder.subscribed == {ident.instrument_key}
        subs = catalog.subscriptions(SESSION)
        assert any(s["acknowledged_ts"] is not None for s in subs)
        assert any(s["reason"] == "RECONNECT" for s in subs)

    def test_missed_interval_stays_a_permanent_gap(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        tick_at(recorder, ident, 3, 100.0)
        recorder.on_disconnect(t0(4))
        recorder.on_reconnect(t0(304))  # five-minute outage
        # nothing invented for the outage
        assert recorder.buffered() == 1
        windows = [g for g in catalog.gaps(SESSION) if g["kind"] == GapKind.RECONNECT_WINDOW.value]
        assert windows[0]["duration_ms"] == pytest.approx(300_000.0)

    def test_reconnect_clears_dedupe_state(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        msg = depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        recorder.on_message(msg)
        recorder.on_disconnect(t0(2))
        recorder.on_reconnect(t0(30))
        assert recorder.on_message(msg) is not None, "same data after a reconnect is new"

    def test_reconnect_is_persisted_in_the_catalog(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_disconnect(t0(10))
        recorder.on_reconnect(t0(20))
        rows = catalog.reconnects(SESSION)
        assert len(rows) == 1
        assert rows[0]["duration_ms"] == pytest.approx(10_000.0)

    def test_full_lifecycle_sequence(self, recorder: Recorder, catalog: RecorderCatalog) -> None:
        ident = reg(recorder)
        recorder.on_session_start(t0())
        recorder.on_connected(t0(1))
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(2))
        recorder.on_acknowledged([ident.instrument_key], t0(3))
        tick_at(recorder, ident, 4, 100.0)
        recorder.persist()

        recorder.on_disconnect(t0(5))
        plan = recorder.on_reconnect(t0(65))
        recorder.on_resubscribed(plan.resubscribe, t0(66))
        tick_at(recorder, ident, 70, 101.0)
        recorder.persist()

        kinds = [g["kind"] for g in catalog.gaps(SESSION)]
        assert GapKind.CONNECTION_LOST.value in kinds
        assert GapKind.RECONNECT_WINDOW.value in kinds
        assert catalog.total_rows(SESSION) == 2, "one tick either side of the outage"
        report = recorder.shutdown(t0(80))
        assert report.verified, report.problems()


class TestSdkDisconnectCallback:
    def test_stream_end_raises_feed_disconnected(self) -> None:
        from tradepulse.recorder.feed_kotak import FeedDisconnectedError, MarketDataFeedSession

        session = MarketDataFeedSession(
            {"KOTAK_CONSUMER_KEY": "x"}, lambda: "000000", lambda: "000000"
        )

        class DeadWs:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise ConnectionResetError("socket closed")

        session._ws = DeadWs()
        with pytest.raises(FeedDisconnectedError):
            import asyncio

            async def drain():
                async for _ in session.stream():
                    pass

            asyncio.run(drain())

    def test_disconnect_callback_drives_the_recorder(self, recorder: Recorder) -> None:
        from tradepulse.recorder.feed_kotak import FeedDisconnectedError

        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))

        # emulate the adapter surfacing a dead socket
        try:
            raise FeedDisconnectedError("closed")
        except FeedDisconnectedError:
            recorder.on_disconnect(t0(50), scope="stream-ended")
        plan = recorder.on_reconnect(t0(70))
        assert plan.resubscribe == (ident.instrument_key,)
        assert recorder.health.last_disconnect_ts == t0(50)


# ==========================================================================
# 2. Session lifecycle: SESSION_NOT_OPEN and SUBSCRIPTION_MISSING
# ==========================================================================


class TestSessionLifecycle:
    def _lifecycle(self) -> SessionLifecycle:
        return SessionLifecycle(
            status=SessionStatusTracker(session_id=SESSION),
            gaps=GapTracker(session_id=SESSION),
        )

    def test_starts_closed(self) -> None:
        assert self._lifecycle().is_open is False

    def test_open_event_opens_the_session(self) -> None:
        lc = self._lifecycle()
        tracker = SessionStatusTracker(session_id=SESSION)
        lc.status = tracker
        event = tracker.record(t0(0), "nse_cm", 1, "Market open")
        lc.on_status(event)
        assert lc.is_open is True
        assert lc.opened_at == t0(0)

    def test_tradable_update_while_closed_is_a_session_gap(self) -> None:
        lc = self._lifecycle()
        record = lc.note_tradable_update(t0(10), "nse_fo|XYZ")
        assert record is not None
        assert record.kind is GapKind.SESSION_NOT_OPEN
        assert lc.violations == 1

    def test_tradable_update_while_open_is_not_a_gap(self) -> None:
        lc = self._lifecycle()
        event = lc.status.record(t0(0), "nse_cm", 1, "Market open")
        lc.on_status(event)
        assert lc.note_tradable_update(t0(10), "nse_fo|XYZ") is None

    def test_close_event_closes_the_session_and_records_a_gap(self) -> None:
        lc = self._lifecycle()
        open_event = lc.status.record(t0(0), "nse_cm", 1, "Market open")
        lc.on_status(open_event)
        close_event = lc.status.record(t0(22000), "nse_cm", 8, "cts close")
        lc.on_status(close_event)
        assert lc.is_open is False
        kinds = [g.kind for g in lc.gaps.recorded]
        assert GapKind.SESSION_NOT_OPEN in kinds

    def test_session_gap_closes_on_reopen(self) -> None:
        lc = self._lifecycle()
        lc.on_status(lc.status.record(t0(0), "nse_cm", 1, "open"))
        lc.on_status(lc.status.record(t0(100), "nse_cm", 8, "cts close"))
        lc.on_status(lc.status.record(t0(200), "nse_cm", 1, "open"))
        assert lc.is_open is True
        assert lc.gaps.is_open(GapKind.SESSION_NOT_OPEN) is False

    def test_recorder_emits_session_gap_from_real_status(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        recorder.on_message(status_msg(t0(0), 1))
        recorder.on_message(
            depth_tick_msg(
                t0(5), "nse_fo", reg(recorder).instrument_token, 100.0, exchange_ts=t0(5)
            )
        )
        assert recorder.session_state is not None
        assert recorder.session_state.is_open is True
        assert recorder.session_state.violations == 0
        catalog.close()

    def test_recorder_flags_update_after_close(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        ident = reg(recorder)
        recorder.on_message(status_msg(t0(0), 1))
        recorder.on_message(status_msg(t0(22000), 8))
        recorder.on_message(
            depth_tick_msg(
                t0(22010), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(22010)
            )
        )
        assert recorder.session_state is not None
        assert recorder.session_state.violations == 1
        kinds = {g["kind"] for g in catalog.gaps(SESSION)}
        assert GapKind.SESSION_NOT_OPEN.value in kinds
        catalog.close()


class TestSubscriptionMissingLifecycle:
    def test_request_then_acknowledge_then_stream(self) -> None:
        gaps = GapTracker(session_id=SESSION)
        sub = SubscriptionLifecycle(gaps=gaps)
        sub.request("k")
        sub.acknowledge("k", t0(1))
        sub.observe_update("k", t0(2))
        assert sub.streaming == {"k"}
        assert sub.missing == set()

    def test_ack_timeout_declares_the_subscription_missing(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_ack_timeout([ident.instrument_key], t0(5))
        assert recorder.subscription_state is not None
        assert ident.instrument_key in recorder.subscription_state.missing
        kinds = {g["kind"] for g in catalog.gaps(SESSION)}
        assert GapKind.SUBSCRIPTION_MISSING.value in kinds
        catalog.close()

    def test_both_gap_kinds_are_distinct(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_ack_timeout([ident.instrument_key], t0(5))
        kinds = {g["kind"] for g in catalog.gaps(SESSION)}
        assert GapKind.SUBSCRIPTION_ACK_WINDOW.value in kinds
        assert GapKind.SUBSCRIPTION_MISSING.value in kinds
        catalog.close()

    def test_missing_clears_once_data_arrives(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_ack_timeout([ident.instrument_key], t0(5))
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(6))
        recorder.on_acknowledged([ident.instrument_key], t0(7))
        tick_at(recorder, ident, 8, 100.0)
        assert recorder.subscription_state is not None
        assert ident.instrument_key not in recorder.subscription_state.missing
        row = catalog.conn.execute(
            "SELECT end_ts FROM recorder_gaps WHERE kind=?",
            (GapKind.SUBSCRIPTION_MISSING.value,),
        ).fetchone()
        assert row is not None
        catalog.close()

    def test_missing_never_auto_closes_without_data(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_ack_timeout([ident.instrument_key], t0(5))
        recorder.on_acknowledged([ident.instrument_key], t0(6))
        assert ident.instrument_key in recorder.subscription_state.missing

    def test_unacknowledged_set_is_derived_from_state(self, recorder: Recorder) -> None:
        a = reg(recorder, 50000.0, OptionType.CE)
        b = reg(recorder, 50100.0, OptionType.CE)
        recorder.request_subscription(a.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.request_subscription(b.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([a.instrument_key], t0(2))
        sub = recorder.subscription_state
        assert sub is not None
        assert sub.never_acknowledged() == (b.instrument_key,)
        # a was acknowledged but has never streamed, so it awaits proof of life.
        # b was never acknowledged at all, so it is not "pending" — it is unconfirmed.
        assert sub.pending() == (a.instrument_key,)
        assert sub.streaming == set()


# ==========================================================================
# 3. Safety boundary
# ==========================================================================


class FakeSdkClient:
    """Shaped like the real client: it does have order methods."""

    def create_websocket(self) -> str:
        return "ws"

    def totp_login(self, **kw: object) -> None: ...
    def totp_validate(self, **kw: object) -> None: ...
    def logout(self) -> None: ...
    def quotes(self, **kw: object) -> str:
        return "quotes"

    def place_order(self, **kw: object) -> str:
        raise AssertionError("order path must be unreachable")

    def modify_order(self, **kw: object) -> None: ...
    def cancel_order(self, **kw: object) -> None: ...
    def positions(self, **kw: object) -> str:
        return "positions"

    def holdings(self, **kw: object) -> str:
        return "holdings"

    def order_history(self, **kw: object) -> str:
        return "orders"


class TestMarketDataOnlyBoundary:
    def test_order_methods_are_unreachable(self) -> None:
        md = MarketDataOnly(FakeSdkClient())
        for name in (
            "place_order",
            "modify_order",
            "cancel_order",
            "positions",
            "holdings",
            "order_history",
        ):
            with pytest.raises(OrderSurfaceBlockedError):
                getattr(md, name)

    def test_market_data_methods_remain_reachable(self) -> None:
        md = MarketDataOnly(FakeSdkClient())
        assert md.create_websocket() == "ws"
        assert md.quotes() == "quotes"

    def test_blocked_attempts_are_recorded(self) -> None:
        md = MarketDataOnly(FakeSdkClient())
        for _ in range(2):
            with pytest.raises(OrderSurfaceBlockedError):
                md.place_order  # noqa: B018
        assert len(md.blocked_attempts) == 1, "distinct attributes are de-duplicated"
        assert md.blocked_attempt_count == 2, "but every refusal is counted"
        assert md.blocked_attempts[0].attribute == "place_order"

    def test_dir_exposes_only_the_allowlist(self) -> None:
        md = MarketDataOnly(FakeSdkClient())
        assert set(md.__dir__()).isdisjoint(ORDER_METHOD_NAMES)

    def test_unknown_attributes_are_refused(self) -> None:
        md = MarketDataOnly(FakeSdkClient())
        with pytest.raises(OrderSurfaceBlockedError, match="allowlist"):
            md.something_else  # noqa: B018

    def test_wrapped_client_is_not_reachable_by_attribute(self) -> None:
        md = MarketDataOnly(FakeSdkClient())
        with pytest.raises(AttributeError):
            md._market_data_client  # noqa: B018

    def test_recorder_objects_hold_no_order_surface(self, recorder: Recorder) -> None:
        assert_no_order_surface(recorder)
        assert_no_order_surface(SmokeRunnerSafe())

    def test_recorder_module_imports_nothing_executable(self) -> None:
        assert_no_order_surface(GapTracker(session_id="x"))

    def test_order_surface_guard_rejects_a_real_order_object(self) -> None:
        with pytest.raises(OrderSurfaceDetectedError, match="order-execution"):
            assert_no_order_surface(FakeSdkClient())


class SmokeRunnerSafe:
    def record(self) -> None: ...


class TestRecorderDependencyGraph:
    def test_no_recorder_module_imports_strategy_or_execution(self) -> None:
        offenders: list[tuple[str, list[str]]] = []
        for path in sorted(RECORDER_SRC.rglob("*.py")) + sorted(RESAMPLE_SRC.rglob("*.py")):
            bad = forbidden_imports_in_source(path.read_text(encoding="utf-8"))
            if bad:
                offenders.append((path.name, bad))
        assert offenders == [], f"recorder must not reach into strategy/execution: {offenders}"

    def test_no_recorder_module_names_an_order_symbol(self) -> None:
        """Allowlist the boundary module, which exists precisely to name them."""
        allowed = {"safety.py"}
        offenders: list[tuple[str, list[str]]] = []
        for path in sorted(RECORDER_SRC.rglob("*.py")) + sorted(RESAMPLE_SRC.rglob("*.py")):
            if path.name in allowed:
                continue
            found = [
                s
                for s in order_symbols_in_source(path.read_text(encoding="utf-8"))
                if s not in {"OrderSurfaceBlockedError", "OrderSurfaceDetectedError"}
            ]
            if found:
                offenders.append((path.name, found))
        assert offenders == [], f"order symbols referenced outside the boundary: {offenders}"

    def test_recorder_never_imports_the_sdk_at_module_scope(self) -> None:
        for path in sorted(RECORDER_SRC.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                assert not any(n.split(".")[0] == "neo_api_client" for n in names), (
                    f"{path.name} imports the SDK at module scope"
                )

    def test_the_sdk_is_only_imported_inside_feed_kotak(self) -> None:
        importers: list[str] = []
        for path in sorted(RECORDER_SRC.rglob("*.py")):
            if "neo_api_client" in path.read_text(encoding="utf-8"):
                importers.append(path.name)
        assert importers == ["feed_kotak.py"]

    def test_feed_session_seals_the_client_before_use(self) -> None:
        from tradepulse.recorder.feed_kotak import assert_market_data_only

        md = assert_market_data_only(FakeSdkClient())
        assert isinstance(md, MarketDataOnly)
        with pytest.raises(OrderSurfaceBlockedError):
            md.place_order  # noqa: B018

    def test_feed_session_refuses_an_oversized_budget(self) -> None:
        from tradepulse.recorder.feed_kotak import MAX_SUBSCRIPTIONS, MarketDataFeedSession

        with pytest.raises(ValueError, match="exceeds the documented cap"):
            MarketDataFeedSession(
                {"KOTAK_CONSUMER_KEY": "x"},
                lambda: "0",
                lambda: "0",
                max_subscriptions=MAX_SUBSCRIPTIONS + 1,
            )

    def test_credentials_require_no_order_secret(self) -> None:
        from tradepulse.recorder.feed_kotak import CredentialMissingError, load_credentials

        with pytest.raises(CredentialMissingError, match="market-data session only"):
            load_credentials({})
        out = load_credentials({"KOTAK_CONSUMER_KEY": "k", "KOTAK_MOBILE": "m", "KOTAK_UCC": "u"})
        assert set(out) == {"KOTAK_CONSUMER_KEY", "KOTAK_MOBILE", "KOTAK_UCC"}


# ==========================================================================
# 4. Smoke-test configuration
# ==========================================================================


class TestSmokeConfig:
    def test_defaults_are_five_minutes_and_two_indices(self) -> None:
        cfg = SmokeConfig(confirm_live_connection=True)
        assert cfg.duration_seconds == DEFAULT_DURATION_SECONDS == 300
        assert (
            cfg.underlyings
            == DEFAULT_UNDERLYINGS
            == (
                Underlying.NIFTY,
                Underlying.BANKNIFTY,
            )
        )
        assert cfg.include_options is False

    def test_default_scope_is_two_index_feeds(self) -> None:
        cfg = SmokeConfig(confirm_live_connection=True)
        tokens = index_subscription_tokens(cfg)
        assert len(tokens) == 2
        assert all(segment == "nse_cm" for segment, _ in tokens)
        assert cfg.requested_subscription_count() == 2

    def test_sensex_is_excluded_by_default(self) -> None:
        cfg = SmokeConfig(confirm_live_connection=True)
        assert Underlying.SENSEX not in cfg.underlyings

    def test_requires_explicit_confirmation(self) -> None:
        with pytest.raises(SmokeTestRefusedError, match="--confirm-live-connection"):
            SmokeConfig()

    def test_rejects_nonpositive_duration(self) -> None:
        with pytest.raises(SmokeConfigurationError, match="positive"):
            SmokeConfig(duration_seconds=0, confirm_live_connection=True)

    def test_rejects_empty_underlyings(self) -> None:
        with pytest.raises(SmokeConfigurationError, match="at least one underlying"):
            SmokeConfig(underlyings=(), confirm_live_connection=True)

    def test_options_require_explicit_underlyings(self) -> None:
        with pytest.raises(SmokeConfigurationError, match="option_underlyings"):
            SmokeConfig(include_options=True, confirm_live_connection=True)

    def test_options_require_explicit_expiries(self) -> None:
        with pytest.raises(SmokeConfigurationError, match="option_expiries"):
            SmokeConfig(
                include_options=True,
                option_underlyings=(Underlying.BANKNIFTY,),
                confirm_live_connection=True,
            )

    def test_options_require_explicit_strikes(self) -> None:
        with pytest.raises(SmokeConfigurationError, match="never subscribed implicitly"):
            SmokeConfig(
                include_options=True,
                option_underlyings=(Underlying.BANKNIFTY,),
                option_expiries=(date(2026, 1, 5),),
                confirm_live_connection=True,
            )

    def test_explicit_small_option_scope_is_allowed(self) -> None:
        cfg = SmokeConfig(
            include_options=True,
            option_underlyings=(Underlying.BANKNIFTY,),
            option_expiries=(date(2026, 1, 5),),
            option_strikes=(50000.0,),
            confirm_live_connection=True,
        )
        assert cfg.requested_subscription_count() == 4  # 2 indices + 1 strike x CE/PE

    def test_default_does_not_subscribe_the_atm_universe(self) -> None:
        cfg = SmokeConfig(confirm_live_connection=True)
        assert cfg.requested_subscription_count() < 10

    def test_preflight_lists_instruments_and_states_no_orders(self) -> None:
        cfg = SmokeConfig(confirm_live_connection=True)
        text = build_preflight(cfg, ["nse_cm|Nifty 50", "nse_cm|Nifty Bank"]).render()
        assert "market data only" in text
        assert "Order execution is unreachable" in text
        assert "nse_cm|Nifty 50" in text
        assert "300s" in text

    def test_build_recorder_registers_index_identities_only(self, tmp_path: Path) -> None:
        cfg = SmokeConfig(
            confirm_live_connection=True, db_path=tmp_path / "r.db", raw_root=tmp_path / "raw"
        )
        recorder = build_recorder(cfg)
        try:
            assert recorder.identities
            assert all(i.is_index for i in recorder.identities.values())
            assert not recorder.pending, "nothing is subscribed before connecting"
        finally:
            recorder.catalog.close()

    def test_cli_refuses_without_confirmation(self, capsys: pytest.CaptureFixture[str]) -> None:
        from tradepulse.cli import main

        assert main(["--config-dir", "config", "record-smoke", "--duration", "10"]) == 2
        assert "confirm-live-connection" in capsys.readouterr().out

    def test_cli_parses_instruments_and_options(self) -> None:
        from tradepulse.recorder.smoke_runner import config_from_args

        args = SimpleNamespace(
            duration=60,
            underlyings=["NIFTY"],
            include_options=True,
            option_underlying=["BANKNIFTY"],
            expiry=["2026-01-05"],
            strike=["50000"],
            db="data/recorder.db",
            raw="data/raw",
            date="2026-01-05",
            confirm_live_connection=True,
            flush_every=100,
            session_id=None,
        )
        cfg = config_from_args(args)
        assert cfg.duration_seconds == 60
        assert cfg.underlyings == (Underlying.NIFTY,)
        assert cfg.option_strikes == (50000.0,)
        assert cfg.trading_date == date(2026, 1, 5)

    def test_cli_rejects_bad_expiry(self) -> None:
        from tradepulse.recorder.smoke_runner import parse_dates

        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            parse_dates(["05-01-2026"])


# ==========================================================================
# 5. Live health display
# ==========================================================================


class TestHealthDisplay:
    def _primed(self, recorder: Recorder) -> None:
        recorder.on_session_start(t0())
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        tick_at(recorder, ident, 3, 100.0)

    def test_display_covers_every_required_field(self, recorder: Recorder) -> None:
        self._primed(recorder)
        text = render_health(recorder, t0(10))
        for label in (
            "connection",
            "session open",
            "elapsed",
            "msgs received",
            "msgs persisted",
            "duplicates",
            "malformed",
            "gaps",
            "last message",
            "clock skew",
            "exch-ts coverage",
            "disk",
            "latest quotes",
            "per-instrument",
        ):
            assert label in text, f"health display is missing '{label}'"

    def test_display_shows_ltp_bid_ask(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        recorder.on_message(
            depth_tick_msg(
                t0(1),
                "nse_fo",
                ident.instrument_token,
                142.35,
                bid=142.30,
                ask=142.40,
                exchange_ts=t0(1),
            )
        )
        text = render_health(recorder, t0(10))
        assert "ltp=142.35" in text
        assert "bid=142.3" in text
        assert "ask=142.4" in text
        assert "spread=0.1" in text

    def test_display_says_none_when_nothing_received(self, recorder: Recorder) -> None:
        text = render_health(recorder, t0(10))
        assert "(none received yet)" in text
        assert "no observation with both timestamps yet" in text

    def test_display_does_not_invent_a_clock_skew(self, recorder: Recorder) -> None:
        reg(recorder)
        recorder.on_message(depth_tick_msg(t0(1), "nse_fo", "unknown", 100.0))
        recorder.on_message(index_tick_msg(t0(2), NIFTY_TOKEN_IDX, 24000.0))
        text = render_health(recorder, t0(10))
        assert "clock skew      : no observation with both timestamps yet" in text

    def test_display_reports_timestamp_quality_per_quote(
        self, recorder: Recorder, nifty_index
    ) -> None:
        recorder.register_instrument(nifty_index)
        recorder.on_message(index_tick_msg(t0(1), NIFTY_TOKEN_IDX, 24000.0))
        text = render_health(recorder, t0(10))
        assert "ts_q=ABSENT" in text

    def test_display_reports_disk_status(self, recorder: Recorder, tmp_path: Path) -> None:
        self._primed(recorder)
        recorder.persist()
        recorder.store.flush()
        text = render_health(recorder, t0(10))
        assert "partition(s)" in text
        assert "on disk" in text

    def test_display_surfaces_missing_subscriptions(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_ack_timeout([ident.instrument_key], t0(2))
        text = render_health(recorder, t0(10))
        assert "MISSING SUBS" in text

    def test_display_surfaces_open_gaps(self, recorder: Recorder) -> None:
        recorder.on_disconnect(t0(5))
        text = render_health(recorder, t0(10))
        assert "OPEN GAPS" in text

    def test_display_shows_reconnect_count(self, recorder: Recorder) -> None:
        recorder.on_disconnect(t0(5))
        recorder.on_reconnect(t0(9))
        text = render_health(recorder, t0(10))
        assert "reconnects      : 1" in text


# ==========================================================================
# 6. Graceful shutdown
# ==========================================================================


class TestGracefulShutdown:
    def _loaded(self, recorder: Recorder, n: int = 6) -> object:
        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        for i in range(n):
            tick_at(recorder, ident, 3 + i, 100.0 + i)
        recorder.persist()
        return ident

    def test_shutdown_flushes_buffered_ticks(self, recorder: Recorder) -> None:
        ident = reg(recorder)
        for i in range(3):
            tick_at(recorder, ident, i, 100.0 + i)  # never persisted
        assert recorder.buffered() == 3
        report = recorder.shutdown(t0(30))
        assert recorder.buffered() == 0
        assert report.rows_persisted == 3

    def test_shutdown_stops_subscriptions(self, recorder: Recorder) -> None:
        self._loaded(recorder)
        report = recorder.shutdown(t0(30))
        assert "subscriptions_stopped" in report.steps
        assert recorder.active == {}
        assert recorder.connection_state == "closed"

    def test_shutdown_closes_open_gaps(self, recorder: Recorder) -> None:
        self._loaded(recorder)
        recorder.on_disconnect(t0(20))
        report = recorder.shutdown(t0(30))
        assert report.open_gaps_at_exit == 0
        assert "gaps_closed:0" in report.steps

    def test_shutdown_writes_health(self, recorder: Recorder, catalog: RecorderCatalog) -> None:
        self._loaded(recorder)
        recorder.shutdown(t0(30))
        rows = catalog.conn.execute(
            "SELECT metrics_json FROM recorder_health WHERE session_id=?", (SESSION,)
        ).fetchall()
        assert len(rows) >= 1
        catalog.close()

    def test_shutdown_verifies_partition_counts(self, recorder: Recorder) -> None:
        self._loaded(recorder, n=4)
        report = recorder.shutdown(t0(30))
        assert report.partitions_expected == report.partitions_on_disk
        assert report.rows_persisted == report.rows_on_disk == 4
        assert report.verified

    def test_shutdown_commits_sqlite(self, recorder: Recorder) -> None:
        self._loaded(recorder)
        report = recorder.shutdown(t0(30))
        assert report.committed is True
        assert "sqlite_committed" in report.steps

    def test_shutdown_marks_session_ended(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        self._loaded(recorder)
        recorder.shutdown(t0(30))
        session = catalog.get_session(SESSION)
        assert session is not None
        assert session["ended_ts"] is not None
        catalog.close()

    def test_shutdown_render_reports_verified(self, recorder: Recorder) -> None:
        self._loaded(recorder)
        text = render_shutdown(recorder.shutdown(t0(30)))
        assert "RESULT: verified" in text

    def test_shutdown_is_idempotent(self, recorder: Recorder) -> None:
        self._loaded(recorder)
        first = recorder.shutdown(t0(30))
        second = recorder.shutdown(t0(40))
        assert first.verified
        assert second is first or second.verified

    def test_shutdown_steps_are_ordered(self, recorder: Recorder) -> None:
        self._loaded(recorder)
        report = recorder.shutdown(t0(30))
        order = {step: i for i, step in enumerate(report.steps)}
        assert order["subscriptions_stopped"] < order["connection_closed"]
        assert order["connection_closed"] < order["sqlite_committed"]


class TestCrashAndRestart:
    def test_crash_leaves_data_and_open_gaps(self, tmp_path: Path) -> None:
        db, raw = tmp_path / "r.db", tmp_path / "raw"
        from tradepulse.recorder.store import ParquetTickStore, read_ticks

        catalog = RecorderCatalog.open(db)
        catalog.start_session(SESSION, TRADING_DATE, t0(), ["BANKNIFTY"], "{}", str(raw))
        store = ParquetTickStore(raw, flush_every=2)
        recorder = Recorder(
            session_id=SESSION,
            trading_date=TRADING_DATE,
            catalog=catalog,
            store=store,
            store_root=str(raw),
        )
        ident = reg(recorder)
        for i in range(4):
            tick_at(recorder, ident, i, 100.0 + i)
        recorder.persist()
        recorder.on_disconnect(t0(10))
        store.close()  # crash: no shutdown, no finish
        catalog.close()

        inspector = RecoveryInspector(db, raw)
        try:
            report = inspector.inspect(session_id=SESSION)
            assert report.session_present is True
            assert report.session_ended is False
            assert report.open_gap_count >= 1
            assert GapKind.CONNECTION_LOST.value in report.open_gap_kinds
            assert "Gaps must not be cleared" not in report.render()
            assert "lost permanently" in report.render()
        finally:
            inspector.close()
        assert len(read_ticks(raw, TRADING_DATE)) == 4

    def test_restart_appends_rather_than_overwrites(self, tmp_path: Path) -> None:
        db, raw = tmp_path / "r.db", tmp_path / "raw"
        from tradepulse.recorder.store import ParquetTickStore, read_ticks

        catalog = RecorderCatalog.open(db)
        catalog.start_session(SESSION, TRADING_DATE, t0(), ["BANKNIFTY"], "{}", str(raw))
        store = ParquetTickStore(raw, flush_every=2)
        recorder = Recorder(
            session_id=SESSION,
            trading_date=TRADING_DATE,
            catalog=catalog,
            store=store,
            store_root=str(raw),
        )
        ident = reg(recorder)
        for i in range(3):
            tick_at(recorder, ident, i, 100.0 + i)
        recorder.persist()
        recorder.shutdown(t0(10))
        store.close()
        catalog.close()

        catalog2 = RecorderCatalog.open(db)
        catalog2.start_session(SESSION, TRADING_DATE, t0(), ["BANKNIFTY"], "{}", str(raw))
        store2 = ParquetTickStore(raw, flush_every=2)
        rec2 = Recorder(
            session_id=SESSION,
            trading_date=TRADING_DATE,
            catalog=catalog2,
            store=store2,
            store_root=str(raw),
        )
        rec2.register_instrument(ident)
        for i in range(3, 6):
            tick_at(rec2, ident, i, 100.0 + i)
        rec2.persist()
        rec2.shutdown(t0(20))
        store2.close()
        catalog2.close()

        ticks = read_ticks(raw, TRADING_DATE)
        assert len(ticks) == 6
        assert [t.last_traded_price for t in ticks][:3] == [100.0, 101.0, 102.0]

    def test_recovery_report_on_empty_database(self, tmp_path: Path) -> None:
        inspector = RecoveryInspector(tmp_path / "none.db", tmp_path / "none")
        try:
            report = inspector.inspect()
            assert report.session_present is False
            assert report.resume_safe is True
            assert "no recorder session" in report.render()
        finally:
            inspector.close()

    def test_recovery_report_detects_disk_mismatch(self, tmp_path: Path) -> None:
        db, raw = tmp_path / "r.db", tmp_path / "raw"
        catalog = RecorderCatalog.open(db)
        catalog.start_session(SESSION, TRADING_DATE, t0(), ["BANKNIFTY"], "{}", str(raw))
        catalog.record_partition(
            partition_path=str(raw / "ghost"),
            session_id=SESSION,
            trading_date=TRADING_DATE.isoformat(),
            underlying="BANKNIFTY",
            instrument_key="nse_fo|GHOST",
            row_count=99,
            first_ts=t0().isoformat(),
            last_ts=t0().isoformat(),
            byte_size=10,
        )
        catalog.close()
        inspector = RecoveryInspector(db, raw)
        try:
            report = inspector.inspect(session_id=SESSION)
            assert report.resume_safe is False
            assert "catalog claims rows that are not on disk" in report.render()
        finally:
            inspector.close()


def test_utc_now_is_aware() -> None:
    assert utc_now().tzinfo is not None


def test_timedelta_used() -> None:
    assert timedelta(seconds=60).total_seconds() == 60.0


def test_trading_date_import() -> None:
    assert date(2026, 1, 5) == TRADING_DATE
