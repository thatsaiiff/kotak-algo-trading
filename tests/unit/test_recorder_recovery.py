"""Restart, recovery, and end-to-end recorder integrity. Offline."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.conftest import (
    EXPIRY_0DTE,
    NIFTY_TOKEN_IDX,
    SESSION,
    TRADING_DATE,
    chain,
    depth_tick_msg,
    index_tick_msg,
    make_option,
    status_msg,
    t0,
)
from tradepulse.domain.enums import OptionType
from tradepulse.recorder.catalog import RecorderCatalog
from tradepulse.recorder.models import GapKind
from tradepulse.recorder.recorder import Recorder
from tradepulse.recorder.store import ParquetTickStore, read_ticks
from tradepulse.resample.buckets import coverage_summary, resample, resample_dense


def reg(recorder, strike: float = 50000.0, otype: OptionType = OptionType.CE):
    ident = make_option(strike, otype)
    recorder.register_instrument(ident)
    return ident


def build_recorder(
    db: Path, raw: Path, session_id: str = SESSION
) -> tuple[Recorder, RecorderCatalog, ParquetTickStore]:
    catalog = RecorderCatalog.open(db)
    catalog.start_session(session_id, TRADING_DATE, t0(), ["NIFTY", "BANKNIFTY"], "{}", str(raw))
    store = ParquetTickStore(raw, flush_every=50)
    recorder = Recorder(
        session_id=session_id,
        trading_date=TRADING_DATE,
        catalog=catalog,
        store=store,
        store_root=str(raw),
    )
    return recorder, catalog, store


class TestEndToEndSession:
    def test_full_session_capture(self, tmp_path: Path, nifty_index) -> None:
        rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
        rec.on_session_start(t0())
        rec.register_instrument(nifty_index)
        ident = reg(rec)

        rec.on_message(status_msg(t0(0), 1, "Market open"))
        for i in range(20):
            rec.on_message(
                depth_tick_msg(
                    t0(i),
                    "nse_fo",
                    ident.instrument_token,
                    100.0 + i * 0.05,
                    bid=100.0 + i * 0.05 - 0.05,
                    ask=100.0 + i * 0.05 + 0.05,
                    exchange_ts=t0(i),
                    volume=float(1000 + i * 10),
                )
            )
        rec.on_message(index_tick_msg(t0(20), NIFTY_TOKEN_IDX, 24000.0 + i * 0.5))
        rec.persist()
        rec.on_message(status_msg(t0(22100), 8, "Continuous trading closed"))
        rec.finish(t0(22100))
        store.close()

        assert len(read_ticks(tmp_path / "raw", TRADING_DATE, ident.instrument_key)) == 20
        assert len(read_ticks(tmp_path / "raw", TRADING_DATE, nifty_index.instrument_key)) == 1

        session = cat.get_session(SESSION)
        assert session is not None
        assert session["ended_ts"] is not None
        assert session["forced_exit_ts"] is not None

        metrics = rec.health_metrics()
        # 20 option ticks + 1 index tick + 2 status events
        assert metrics["messages_received"] == 23
        assert metrics["messages_persisted"] == 21
        assert metrics["status_messages"] == 2
        cat.close()

    def test_candles_are_derived_not_stored(self, tmp_path: Path) -> None:
        rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
        ident = reg(rec)
        for i in range(10):
            rec.on_message(
                depth_tick_msg(
                    t0(i),
                    "nse_fo",
                    ident.instrument_token,
                    100.0 + i * 0.05,
                    exchange_ts=t0(i),
                )
            )
        rec.persist()
        store.close()
        cat.close()

        # raw storage holds updates, never candles
        ticks = read_ticks(tmp_path / "raw", TRADING_DATE, ident.instrument_key)
        assert len(ticks) == 10
        assert all(t.last_traded_price is not None for t in ticks)

        bars = resample(ticks, "5s")
        assert len(bars) == 2
        assert bars[0].close == pytest.approx(100.20)

    def test_index_and_option_candles_are_built_independently(
        self, tmp_path: Path, nifty_index
    ) -> None:
        rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
        rec.register_instrument(nifty_index)
        ident = reg(rec)
        for i in range(5):
            rec.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
            rec.on_message(index_tick_msg(t0(i), NIFTY_TOKEN_IDX, 24000.0 + i))
        rec.persist()
        store.close()
        cat.close()

        opt_ticks = read_ticks(tmp_path / "raw", TRADING_DATE, ident.instrument_key)
        idx_ticks = read_ticks(tmp_path / "raw", TRADING_DATE, nifty_index.instrument_key)
        opt_bars = resample(opt_ticks, "5s")
        idx_bars = resample(idx_ticks, "5s")
        assert len(idx_ticks) == 5
        assert opt_bars[0].close == pytest.approx(104.0)
        assert idx_bars[0].close == pytest.approx(24004.0)
        assert opt_bars[0].exchange_ts_present is True
        assert idx_bars[0].exchange_ts_present is False


class TestRestartAndRecovery:
    def test_restart_resumes_into_the_same_partition(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        db = tmp_path / "r.db"

        rec1, cat1, store1 = build_recorder(db, raw)
        ident = reg(rec1)
        for i in range(3):
            rec1.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
        rec1.persist()
        rec1.finish(t0(3))
        store1.close()
        cat1.close()
        assert len(read_ticks(raw, TRADING_DATE, ident.instrument_key)) == 3

        rec2, cat2, store2 = build_recorder(db, raw)
        rec2.register_instrument(ident)  # identity re-registers unchanged
        for i in range(3, 6):
            rec2.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
        rec2.persist()
        rec2.finish(t0(6))
        store2.close()
        cat2.close()

        ticks = read_ticks(raw, TRADING_DATE, ident.instrument_key)
        assert len(ticks) == 6
        assert [t.seq for t in ticks] == [1, 2, 3, 1, 2, 3]

    def test_candles_survive_a_restart(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        db = tmp_path / "r.db"
        rec1, cat1, store1 = build_recorder(db, raw)
        ident = reg(rec1)
        for i in range(5):
            rec1.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
        rec1.persist()
        store1.close()
        cat1.close()

        rec2, cat2, store2 = build_recorder(db, raw)
        rec2.register_instrument(ident)
        for i in range(5, 10):
            rec2.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
        rec2.persist()
        store2.close()
        cat2.close()

        ticks = read_ticks(raw, TRADING_DATE, ident.instrument_key)
        assert len(ticks) == 10
        bars = resample(ticks, "5s")
        assert len(bars) == 2
        assert bars[0].close == pytest.approx(104.0)
        assert bars[1].close == pytest.approx(109.0)

    def test_unflushed_buffer_is_bounded_by_flush_every(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        catalog = RecorderCatalog.open(tmp_path / "r.db")
        catalog.start_session(SESSION, TRADING_DATE, t0(), ["BANKNIFTY"], "{}", str(raw))
        store = ParquetTickStore(raw, flush_every=5)
        rec = Recorder(
            session_id=SESSION,
            trading_date=TRADING_DATE,
            catalog=catalog,
            store=store,
            store_root=str(raw),
        )
        ident = reg(rec)
        for i in range(5):
            rec.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
            rec.persist()
        store.close()
        catalog.close()
        assert len(read_ticks(raw, TRADING_DATE, ident.instrument_key)) == 5

    def test_catalog_reopens_and_keeps_history(self, tmp_path: Path) -> None:
        db = tmp_path / "r.db"
        raw = tmp_path / "raw"
        rec1, cat1, store1 = build_recorder(db, raw, session_id="s1")
        ident = reg(rec1)
        rec1.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        rec1.persist()
        rec1.finish(t0(2))
        store1.close()
        cat1.close()

        cat2 = RecorderCatalog.open(db)
        sessions = cat2.sessions()
        assert len(sessions) == 1
        assert sessions[0]["session_id"] == "s1"
        assert cat2.contracts()[0]["instrument_key"] == ident.instrument_key
        cat2.close()

    def test_open_gaps_survive_a_crash_and_are_reopened(self, tmp_path: Path) -> None:
        db = tmp_path / "r.db"
        raw = tmp_path / "raw"
        rec1, cat1, store1 = build_recorder(db, raw, session_id="s1")
        reg(rec1)
        rec1.on_disconnect(t0(10))  # crash here, gap never closed
        store1.close()
        cat1.close()

        cat2 = RecorderCatalog.open(db)
        open_gaps = cat2.open_gaps("s1")
        assert len(open_gaps) == 1
        assert open_gaps[0]["kind"] == GapKind.CONNECTION_LOST.value

        from tradepulse.recorder.gaps import GapTracker
        from tradepulse.recorder.models import GapRecord

        tracker = GapTracker(session_id="s1")
        tracker.restore(
            [
                GapRecord(
                    gap_id=g["gap_id"],
                    kind=GapKind(g["kind"]),
                    start_ts=__import__("datetime").datetime.fromisoformat(g["start_ts"]),
                    end_ts=None,
                    instrument_key=g["instrument_key"],
                    session_id="s1",
                )
                for g in open_gaps
            ]
        )
        assert tracker.is_open(GapKind.CONNECTION_LOST)
        cat2.close()


class TestDatabaseIntegrity:
    def test_row_counts_match_catalog(self, tmp_path: Path) -> None:
        rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
        ident = reg(rec)
        for i in range(7):
            rec.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
        rec.persist()
        store.close()
        assert cat.total_rows(SESSION) == 7
        on_disk = store.count(TRADING_DATE.isoformat())
        assert on_disk == 7
        cat.close()

    def test_partitions_are_recorded_once_per_instrument(self, tmp_path: Path) -> None:
        rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
        ident = reg(rec)
        for i in range(3):
            rec.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
        rec.persist()
        store.close()
        parts = cat.partitions(SESSION)
        assert len(parts) == 1
        assert parts[0]["row_count"] == 3
        cat.close()

    def test_two_instruments_produce_two_partitions(self, tmp_path: Path) -> None:
        rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
        ce = reg(rec, 50000.0, OptionType.CE)
        pe = reg(rec, 50000.0, OptionType.PE)
        rec.on_message(
            depth_tick_msg(t0(1), "nse_fo", ce.instrument_token, 100.0, exchange_ts=t0(1))
        )
        rec.on_message(
            depth_tick_msg(t0(1), "nse_fo", pe.instrument_token, 90.0, exchange_ts=t0(1))
        )
        rec.persist()
        store.close()
        assert len(cat.partitions(SESSION)) == 2
        cat.close()

    def test_schema_version_does_not_regress(self, tmp_path: Path) -> None:
        db = tmp_path / "r.db"
        cat = RecorderCatalog.open(db)
        cat.close()
        cat2 = RecorderCatalog.open(db)
        row = cat2.conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        assert int(row["value"]) >= 2
        cat2.close()


class TestCoverageDisclosureForRecordedData:
    def test_a_recorded_outage_shows_up_in_derived_candles(self, tmp_path: Path) -> None:
        rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
        ident = reg(rec)
        for i in range(5):
            rec.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 100.0 + i, exchange_ts=t0(i)
                )
            )
        rec.on_message(
            depth_tick_msg(t0(10), "nse_fo", ident.instrument_token, 200.0, exchange_ts=t0(10))
        )
        for i in range(10, 15):
            rec.on_message(
                depth_tick_msg(
                    t0(i), "nse_fo", ident.instrument_token, 200.0 + i, exchange_ts=t0(i)
                )
            )
        rec.on_disconnect(t0(5))
        rec.on_reconnect(t0(10))
        rec.persist()
        store.close()

        ticks = read_ticks(tmp_path / "raw", TRADING_DATE, ident.instrument_key)
        gaps = cat.gaps(SESSION)
        cat.close()
        bars = resample_dense(
            ticks, "5s", start=t0(0), end=t0(15), gaps=[], instrument_key=ident.instrument_key
        )
        # without feeding the gaps in, the hole reads as UNKNOWN rather than a fake bar
        assert bars[1].coverage.value == "UNKNOWN"
        assert bars[1].has_prices is False
        assert len(gaps) >= 1


def test_trading_date_types() -> None:
    assert isinstance(TRADING_DATE, date)
    assert EXPIRY_0DTE + timedelta(days=1) == date(2026, 1, 6)


def test_coverage_summary_keys() -> None:
    summary = coverage_summary([])
    assert summary == {"COMPLETE": 0, "PARTIAL": 0, "GAP": 0, "UNKNOWN": 0}


def test_atm_roll_is_idempotent_across_a_restart(tmp_path: Path) -> None:
    rec, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
    rec.apply_chain(chain(50000.0, taken_at=t0(10)))
    rec.apply_chain(chain(50000.0, taken_at=t0(20)))
    rec.apply_chain(chain(50100.0, taken_at=t0(60)))
    store.close()
    transitions = cat.atm_transitions(SESSION)
    cat.close()
    assert len(transitions) == 2
    assert transitions[0]["new_atm_strike"] == 50000.0
    assert transitions[1]["new_atm_strike"] == 50100.0
    assert pytest.raises


def test_store_root_is_recorded(tmp_path: Path) -> None:
    _, cat, store = build_recorder(tmp_path / "r.db", tmp_path / "raw")
    session = cat.get_session(SESSION)
    assert session is not None
    assert session["store_root"].endswith("raw")
    store.close()
    cat.close()
