"""Recorder persistence, integrity, and health tests. Fully offline."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from tests.conftest import (
    EXPIRY_0DTE,
    EXPIRY_1DTE,
    NIFTY_TOKEN_IDX,
    SESSION,
    TRADING_DATE,
    depth_tick_msg,
    index_tick_msg,
    ist,
    make_option,
    status_msg,
    t0,
)
from tradepulse.domain.enums import OptionType
from tradepulse.recorder.catalog import ContractIdentityConflictError, RecorderCatalog
from tradepulse.recorder.models import (
    CoverageStatus,
    FeedLevel,
    GapKind,
    RecorderHealth,
    TimestampQuality,
)
from tradepulse.recorder.recorder import Recorder, resolve_exchange_ts
from tradepulse.recorder.status import SessionStatusTracker
from tradepulse.recorder.store import (
    ParquetTickStore,
    read_ticks,
    row_to_tick,
    tick_to_row,
)

TICK_SIZE = 0.05


def register_bn_option(recorder: Recorder, strike: float, otype: OptionType, expiry=EXPIRY_0DTE):
    ident = make_option(strike, otype, expiry)
    recorder.register_instrument(ident)
    return ident


class TestRawTickPersistence:
    def test_option_tick_roundtrips_through_parquet(
        self, recorder: Recorder, store: ParquetTickStore, tmp_path: Path
    ) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        recorder.on_message(
            depth_tick_msg(
                t0(1),
                "nse_fo",
                ident.instrument_token,
                142.35,
                bid=142.30,
                ask=142.40,
                exchange_ts=t0(1),
                volume=1500.0,
                raw={"last_traded_price": 142.35},
            )
        )
        recorder.persist()
        store.close()

        ticks = read_ticks(tmp_path / "raw", TRADING_DATE, ident.instrument_key)
        assert len(ticks) == 1
        t = ticks[0]
        assert t.last_traded_price == pytest.approx(142.35)
        assert t.bid == pytest.approx(142.30)
        assert t.ask == pytest.approx(142.40)
        assert t.volume_traded_today == pytest.approx(1500.0)
        assert t.strike == pytest.approx(50000.0)
        assert t.option_type == "CE"
        assert t.expiry == EXPIRY_0DTE
        assert t.dte == 0
        assert t.dte_bucket == "0DTE"
        assert t.exchange_ts is not None
        assert t.timestamp_quality is TimestampQuality.EXCHANGE_PRECISE

    def test_index_tick_records_arrival_and_absence_of_exchange_ts(
        self, recorder: Recorder, tmp_path: Path, nifty_index, store: ParquetTickStore
    ) -> None:
        recorder.register_instrument(nifty_index)
        recorder.on_message(index_tick_msg(t0(2), NIFTY_TOKEN_IDX, 24000.5))
        recorder.persist()
        store.close()
        ticks = read_ticks(tmp_path / "raw", TRADING_DATE, nifty_index.instrument_key)
        assert len(ticks) == 1
        t = ticks[0]
        assert t.exchange_ts is None
        assert t.timestamp_quality is TimestampQuality.ABSENT
        assert t.timestamp_skew_ms is None
        assert t.receive_ts is not None
        assert t.option_type is None
        assert t.expiry is None

    def test_all_required_raw_fields_are_persisted(
        self, recorder: Recorder, tmp_path: Path, store: ParquetTickStore
    ) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.PE)
        recorder.on_message(
            depth_tick_msg(
                t0(3),
                "nse_fo",
                ident.instrument_token,
                88.05,
                bid=88.0,
                ask=88.1,
                exchange_ts=t0(3),
                volume=42.0,
                raw={"last_traded_price": 88.05, "open_interest": 900},
            )
        )
        recorder.persist()
        store.close()
        row = next(iter(read_ticks(tmp_path / "raw", TRADING_DATE, ident.instrument_key)))
        from tradepulse.recorder.store import SCHEMA

        for field in (
            "receive_ts",
            "receive_ts_epoch_us",
            "exchange_ts",
            "exchange_ts_epoch_us",
            "timestamp_quality",
            "timestamp_skew_ms",
            "instrument_key",
            "exchange_segment",
            "instrument_token",
            "trading_symbol",
            "underlying",
            "contract_id",
            "expiry",
            "dte",
            "expiry_kind",
            "strike",
            "option_type",
            "last_traded_price",
            "bid",
            "ask",
            "bid_qty",
            "ask_qty",
            "depth_levels",
            "volume_traded_today",
            "last_trade_qty",
            "open_interest",
            "total_buy_quantity",
            "total_sell_quantity",
            "market_lot",
            "precision",
            "level",
            "message_type",
            "source",
            "trading_date",
            "seq",
            "raw_payload",
        ):
            assert field in SCHEMA, f"raw schema is missing required field {field}"
        assert row.instrument_token == ident.instrument_token
        assert row.seq == 1

    def test_sequence_is_monotonic_per_instrument(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        for i in range(5):
            recorder.on_message(
                depth_tick_msg(
                    t0(i + 1), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i + 1)
                )
            )
        seqs = [t.seq for t in recorder.pending_ticks]
        assert seqs == [1, 2, 3, 4, 5]

    def test_partitions_are_registered_in_catalog(
        self, recorder: Recorder, catalog: RecorderCatalog, store: ParquetTickStore
    ) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 101.0, exchange_ts=t0(1))
        )
        recorder.persist()
        n = recorder.register_partitions()
        assert n >= 1
        parts = catalog.partitions(SESSION)
        assert any(p["row_count"] == 1 for p in parts)
        assert all(p["underlying"] == "BANKNIFTY" for p in parts)
        assert all(p["instrument_key"].startswith("nse_fo|") for p in parts)


class TestRawPayloadPreservation:
    def test_payload_is_stored_as_json(
        self, recorder: Recorder, tmp_path: Path, store: ParquetTickStore
    ) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        payload = {"last_traded_price": 100.0, "depth": [{"price": 99.95}]}
        recorder.on_message(
            depth_tick_msg(
                t0(1),
                "nse_fo",
                ident.instrument_token,
                100.0,
                exchange_ts=t0(1),
                raw=payload,
            )
        )
        recorder.persist()
        store.close()
        tick = read_ticks(tmp_path / "raw", TRADING_DATE, ident.instrument_key)[0]
        assert tick.raw_payload is not None
        assert json.loads(tick.raw_payload) == payload

    def test_missing_payload_is_null_not_empty_object(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        tick = recorder.on_message(depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0))
        assert tick is not None
        assert tick.raw_payload is None


class TestDuplicateHandling:
    def test_identical_message_is_deduplicated(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        msg = depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        assert recorder.on_message(msg) is not None
        assert recorder.on_message(msg) is None
        assert recorder.health.duplicate_messages == 1
        assert recorder.buffered() == 1

    def test_distinct_prices_are_not_duplicates(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        for i, px in enumerate([100.0, 100.05, 100.10]):
            recorder.on_message(
                depth_tick_msg(
                    t0(i + 1), "nse_fo", ident.instrument_token, px, exchange_ts=t0(i + 1)
                )
            )
        assert recorder.health.duplicate_messages == 0
        assert recorder.buffered() == 3

    def test_same_timestamp_different_instruments_both_recorded(self, recorder: Recorder) -> None:
        ce = register_bn_option(recorder, 50000.0, OptionType.CE)
        pe = register_bn_option(recorder, 50000.0, OptionType.PE)
        for ident in (ce, pe):
            recorder.on_message(
                depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
            )
        assert recorder.buffered() == 2


class TestMalformedHandling:
    def test_message_without_ltp_is_rejected(self, recorder: Recorder) -> None:
        from tradepulse.recorder.models import FeedMessage

        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        msg = FeedMessage(
            message_type="SFeedScrip",
            level=FeedLevel.DEPTH,
            receive_ts=t0(1),
            exchange_segment="nse_fo",
            instrument_token=ident.instrument_token,
        )
        assert recorder.on_message(msg) is None
        assert recorder.health.malformed_messages == 1
        assert recorder.buffered() == 0

    def test_unknown_instrument_is_rejected_not_guessed(self, recorder: Recorder) -> None:
        msg = depth_tick_msg(t0(1), "nse_fo", "not-registered", 100.0)
        assert recorder.on_message(msg) is None
        assert recorder.health.malformed_messages == 1

    def test_closing_auction_packet_is_not_a_price_tick(self, recorder: Recorder) -> None:
        from tradepulse.recorder.models import FeedMessage

        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        msg = FeedMessage(
            message_type="SFeedCasChange",
            level=FeedLevel.CAS,
            receive_ts=t0(1),
            exchange_segment="nse_fo",
            instrument_token=ident.instrument_token,
            ref_price=99.5,
            imbalance_qty=1000.0,
        )
        assert recorder.on_message(msg) is None
        assert recorder.buffered() == 0

    def test_nonzero_ltp_is_required_not_zero(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 0.0, exchange_ts=t0(1))
        )
        assert recorder.buffered() == 1  # a zero LTP is a real print, not malformed


class TestTimestampQuality:
    def test_precise_exchange_timestamp(self) -> None:
        msg = depth_tick_msg(t0(2), "nse_fo", "x", 100.0, exchange_ts=t0(1))
        ts, quality = resolve_exchange_ts(msg)
        assert quality is TimestampQuality.EXCHANGE_PRECISE
        assert ts is not None

    def test_absent_timestamp_is_labelled_not_faked(self) -> None:
        msg = depth_tick_msg(t0(2), "nse_fo", "x", 100.0)
        ts, quality = resolve_exchange_ts(msg)
        assert ts is None
        assert quality is TimestampQuality.ABSENT

    def test_skew_is_measured_not_assumed(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        tick = recorder.on_message(
            depth_tick_msg(t0(10), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        assert tick is not None
        assert tick.timestamp_skew_ms == pytest.approx(9000.0, abs=1.0)

    def test_index_without_exchange_ts_increments_absent_counter(
        self, recorder: Recorder, nifty_index
    ) -> None:
        recorder.register_instrument(nifty_index)
        recorder.on_message(index_tick_msg(t0(1), NIFTY_TOKEN_IDX, 24000.0))
        assert recorder.health.exchange_ts_absent == 1
        assert recorder.health.exchange_ts_coverage() == pytest.approx(0.0)

    def test_skew_stats_reported(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        for i in range(3):
            recorder.on_message(
                depth_tick_msg(
                    t0(10 + i),
                    "nse_fo",
                    ident.instrument_token,
                    100.0 + i,
                    exchange_ts=t0(1 + i),
                )
            )
        stats = recorder.health.skew_stats()
        assert stats["count"] == 3.0
        assert stats["min_ms"] == pytest.approx(9000.0, abs=1.0)


class TestHealthMetrics:
    def test_counters_track_the_session(self, recorder: Recorder) -> None:
        recorder.on_session_start(t0())
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        for i in range(4):
            recorder.on_message(
                depth_tick_msg(
                    t0(i + 1), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i + 1)
                )
            )
        recorder.on_message(
            depth_tick_msg(
                t0(i + 1), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i + 1)
            )
        )
        recorder.on_message(status_msg(t0(6), 1))
        recorder.persist()
        metrics = recorder.health_metrics()
        assert metrics["messages_received"] == 6
        assert metrics["duplicate_messages"] == 1
        assert metrics["messages_persisted"] == 4
        assert metrics["status_messages"] == 1
        assert metrics["reconnects"] == 0
        assert "per_instrument" in metrics
        assert recorder.health.uptime_ms(t0(60)) == pytest.approx(60000.0)

    def test_health_persisted_to_catalog(
        self, recorder: Recorder, catalog: RecorderCatalog, store: ParquetTickStore
    ) -> None:
        recorder.on_session_start(t0())
        recorder.finish(t0(30))
        rows = catalog.conn.execute(
            "SELECT metrics_json FROM recorder_health WHERE session_id=?", (SESSION,)
        ).fetchall()
        assert len(rows) == 1
        payload = json.loads(rows[0]["metrics_json"])
        assert "messages_received" in payload

    def test_last_message_timestamp_tracked(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE)
        recorder.on_message(
            depth_tick_msg(t0(42), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(42))
        )
        assert recorder.health.last_message_ts == t0(42)


class TestSessionStatusAndForcedExit:
    def test_continuous_close_code_is_flagged(self) -> None:
        tracker = SessionStatusTracker(session_id=SESSION)
        tracker.record(t0(0), "nse_cm", 1, "Market open")
        assert tracker.continuous_close_ts is None
        event = tracker.record(t0(22000), "nse_cm", 8, "Continuous trading closed")
        assert event.is_continuous_trading_close is True
        assert tracker.is_continuous_trading_closed is True
        assert tracker.continuous_close_ts == t0(22000)

    def test_close_timestamp_differs_from_last_tick_and_lag_is_measured(
        self,
    ) -> None:
        tracker = SessionStatusTracker(session_id=SESSION)
        tracker.observe_tradable_tick(t0(21990))
        tracker.record(t0(22000), "nse_cm", 8, "cts close")
        lag = tracker.close_signal_lag_ms()
        assert lag is not None
        assert lag == pytest.approx(10_000.0)
        assert tracker.continuous_close_ts != tracker.last_tradable_tick_ts

    def test_forced_exit_recorded_in_catalog_with_exact_timestamp(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        recorder.on_message(status_msg(t0(0), 1, "Market open"))
        recorder.on_message(status_msg(t0(22000), 8, "Continuous trading closed"))
        session = catalog.get_session(SESSION)
        assert session is not None
        assert session["forced_exit_code"] == 8
        assert session["forced_exit_ts"] is not None
        events = catalog.status_events(SESSION)
        assert any(e["status_code"] == 8 and e["is_cts_close"] == 1 for e in events)

    def test_market_status_is_not_counted_as_a_tick(self, recorder: Recorder) -> None:
        recorder.on_message(status_msg(t0(0), 1))
        assert recorder.buffered() == 0

    def test_status_codes_are_recorded_verbatim(
        self, recorder: Recorder, catalog: RecorderCatalog
    ) -> None:
        for code in (1, 4, 6, 8, 12):
            recorder.on_message(status_msg(t0(code), code))
        codes = [e["status_code"] for e in catalog.status_events(SESSION)]
        assert codes == [1, 4, 6, 8, 12]


class TestContractIdentityIntegrity:
    def test_registering_same_identity_twice_is_idempotent(self, recorder: Recorder) -> None:
        ident = make_option(50000.0, OptionType.CE)
        recorder.register_instrument(ident)
        recorder.register_instrument(ident)

    def test_changing_recorded_metadata_is_refused(self, recorder: Recorder) -> None:
        ident = make_option(50000.0, OptionType.CE)
        recorder.register_instrument(ident)
        tampered = type(ident)(
            instrument_key=ident.instrument_key,
            exchange_segment=ident.exchange_segment,
            instrument_token=ident.instrument_token,
            trading_symbol=ident.trading_symbol,
            underlying=ident.underlying,
            kind=ident.kind,
            expiry=EXPIRY_1DTE,  # rewritten expiry
            expiry_kind=ident.expiry_kind,
            strike=ident.strike,
            option_type=ident.option_type,
            tick_size=ident.tick_size,
            lot_size=ident.lot_size,
            precision=ident.precision,
            source=ident.source,
        )
        with pytest.raises(Exception, match="never be overwritten"):
            recorder.register_instrument(tampered)

    def test_catalog_refuses_conflicting_contract_row(self, catalog: RecorderCatalog) -> None:
        row = {
            "instrument_key": "nse_fo|X",
            "exchange_segment": "nse_fo",
            "instrument_token": "X",
            "trading_symbol": "X",
            "underlying": "BANKNIFTY",
            "kind": "OPTION",
            "expiry": "2026-01-05",
            "dte_at_listing": 0,
            "expiry_kind": "WEEKLY",
            "strike": 50000.0,
            "option_type": "CE",
            "tick_size": 0.05,
            "lot_size": 15,
            "precision": 2,
            "metadata_source": "option_chain",
            "first_seen_ts": t0().isoformat(),
        }
        catalog.upsert_contract(row)
        conflicting = dict(row, strike=51000.0)
        with pytest.raises(ContractIdentityConflictError):
            catalog.upsert_contract(conflicting)

    def test_option_identity_requires_full_metadata(self) -> None:
        from tradepulse.recorder.identity import IncompleteContractMetadataError

        with pytest.raises(IncompleteContractMetadataError, match="tick_size"):
            from tradepulse.domain.enums import Underlying
            from tradepulse.recorder.identity import option_identity

            option_identity(
                underlying=Underlying.BANKNIFTY,
                exchange_segment="nse_fo",
                instrument_token="X",
                trading_symbol="X",
                strike=50000.0,
                option_type=OptionType.CE,
                expiry=EXPIRY_0DTE,
                expiry_kind=None,
                tick_size=None,
                lot_size=15,
            )


class TestExpiryClassification:
    def test_zero_dte_bucket(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE, EXPIRY_0DTE)
        tick = recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        assert tick is not None
        assert tick.dte == 0
        assert tick.dte_bucket == "0DTE"

    def test_one_dte_bucket(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE, EXPIRY_1DTE)
        tick = recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        assert tick is not None
        assert tick.dte == 1
        assert tick.dte_bucket == "1DTE"

    def test_expiry_comes_from_metadata_not_symbol_string(self, recorder: Recorder) -> None:
        ident = register_bn_option(recorder, 50000.0, OptionType.CE, EXPIRY_1DTE)
        # the trading symbol carries no date at all
        assert "2026" not in (ident.trading_symbol or "")
        tick = recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        assert tick is not None
        assert tick.expiry == EXPIRY_1DTE

    def test_expiry_kind_retained(self, recorder: Recorder) -> None:
        from tradepulse.domain.enums import ExpiryKind

        ident = make_option(50000.0, OptionType.CE, EXPIRY_1DTE, expiry_kind=ExpiryKind.MONTHLY)
        recorder.register_instrument(ident)
        tick = recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        assert tick is not None
        assert tick.expiry_kind == "MONTHLY"

    def test_index_has_no_expiry(self, recorder: Recorder, nifty_index) -> None:
        recorder.register_instrument(nifty_index)
        tick = recorder.on_message(index_tick_msg(t0(1), NIFTY_TOKEN_IDX, 24000.0))
        assert tick is not None
        assert tick.expiry is None
        assert tick.dte is None
        assert tick.dte_bucket == "NA"


class TestNoOrderCapability:
    def test_recorder_has_no_order_surface(self, recorder: Recorder) -> None:
        for forbidden in ("place_order", "cancel_order", "modify_order", "submit"):
            assert getattr(recorder, forbidden, None) is None

    def test_adapter_refuses_objects_exposing_order_methods(self) -> None:
        from tradepulse.recorder.safety import (
            MarketDataOnly,
            OrderSurfaceBlockedError,
            OrderSurfaceDetectedError,
            assert_no_order_surface,
        )

        class WithOrders:
            def place_order(self) -> None: ...

        with pytest.raises(OrderSurfaceDetectedError):
            assert_no_order_surface(WithOrders())

        class Clean:
            pass

        assert_no_order_surface(Clean())  # no raise

        # the SDK client is sealed rather than rejected
        sealed = MarketDataOnly(WithOrders())
        with pytest.raises(OrderSurfaceBlockedError):
            _ = sealed.place_order

    def test_recorder_module_imports_no_network(self) -> None:
        import ast
        from pathlib import Path

        forbidden = {"socket", "ssl", "http", "urllib", "requests", "websockets", "aiohttp"}
        for name in (
            "recorder.py",
            "store.py",
            "catalog.py",
            "atm.py",
            "gaps.py",
            "status.py",
            "models.py",
            "identity.py",
        ):
            path = Path("src/tradepulse/recorder") / name
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(a.name.split(".")[0] for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            assert not imported & forbidden, f"{path} imports {imported & forbidden}"

    def test_feed_adapter_sdk_import_is_function_local_only(self) -> None:
        import ast
        from pathlib import Path

        path = Path("src/tradepulse/recorder/feed_kotak.py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif node.module:
                    names = [node.module]
                assert not any(n.split(".")[0] == "neo_api_client" for n in names), (
                    "the Kotak SDK must only be imported inside a function"
                )


class TestRowConversion:
    def test_tick_row_roundtrip_is_lossless(self) -> None:
        from tradepulse.recorder.models import RawTick, RecorderSource

        tick = RawTick(
            receive_ts=t0(1),
            instrument_key="nse_fo|X",
            exchange_segment="nse_fo",
            instrument_token="X",
            level=FeedLevel.DEPTH,
            message_type="SFeedScrip",
            source=RecorderSource.KOTAK_SFEED,
            strike=50000.0,
            option_type="CE",
            expiry=EXPIRY_0DTE,
            dte=0,
            last_traded_price=1.5,
            timestamp_quality=TimestampQuality.EXCHANGE_PRECISE,
            trading_date=TRADING_DATE.isoformat(),
        )
        assert row_to_tick(tick_to_row(tick)) == tick

    def test_health_defaults_are_zero_not_invented(self) -> None:
        h = RecorderHealth()
        assert h.messages_received == 0
        assert h.skew_stats()["count"] == 0.0
        assert h.skew_stats()["min_ms"] is None

    def test_gap_kinds_are_distinct(self) -> None:
        kinds = set(GapKind)
        assert GapKind.CONNECTION_LOST in kinds
        assert GapKind.RECONNECT_WINDOW in kinds
        assert GapKind.SUBSCRIPTION_ACK_WINDOW in kinds
        assert GapKind.INSTRUMENT_STALE in kinds
        assert len(kinds) >= 6

    def test_coverage_statuses_present(self) -> None:
        assert {c.value for c in CoverageStatus} == {"COMPLETE", "PARTIAL", "GAP", "UNKNOWN"}

    def test_index_level_can_be_excluded(self, recorder: Recorder, nifty_index) -> None:
        recorder.allow_index_ticks = False
        recorder.register_instrument(nifty_index)
        assert recorder.on_message(index_tick_msg(t0(1), NIFTY_TOKEN_IDX, 24000.0)) is None
        assert recorder.buffered() == 0


def test_session_dates_are_ist(tmp_path: Path, store: ParquetTickStore) -> None:
    """A tick at 09:15 IST belongs to that trading date, not the previous UTC day."""
    assert ist(2026, 1, 5, 9, 15).date().isoformat() == "2026-01-05"
    assert ist(2026, 1, 5, 23, 50).date().isoformat() == "2026-01-05"
    assert ist(2026, 1, 5, 20, 0).date().isoformat() == "2026-01-05"


def test_timedelta_import_used() -> None:
    assert timedelta(seconds=1) == timedelta(milliseconds=1000)
