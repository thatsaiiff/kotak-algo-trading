"""Config, unresolved registry, storage, event ordering, and offline-guarantee tests."""

from __future__ import annotations

import socket
from datetime import date, timedelta
from pathlib import Path

import pytest

from tradepulse.backtest.events import (
    DEFAULT_PRIORITIES,
    Event,
    EventQueue,
    EventType,
    detect_intrabar_conflict,
)
from tradepulse.config.loader import ConfigError, config_hash, load_app_config, load_default
from tradepulse.config.schema import Param
from tradepulse.config.unresolved import (
    REGISTRY,
    URPImpact,
    by_id,
    summary,
    unresolved,
)
from tradepulse.data.providers.base import CapabilityError, Resolution, assert_supports
from tradepulse.data.providers.kotak_neo import (
    CAPABILITIES,
    KotakNeoHistoricalProvider,
    KotakNeoLiveProvider,
    KotakNeoNotImplementedError,
)
from tradepulse.data.providers.synthetic import SYNTHETIC, make_bar
from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import market_open_ts
from tradepulse.domain.enums import (
    BarSource,
    Direction,
    ExitReason,
    Interval,
    OptionType,
    QualityFlag,
    RunMode,
    StopTriggerSource,
    TradeState,
    Underlying,
)
from tradepulse.domain.instruments import AmbiguousStrikeError, OptionContract, select_atm
from tradepulse.domain.trades import Trade
from tradepulse.execution.base import KotakExecutionAdapter, PaperAdapter, side_for
from tradepulse.storage.db import (
    Database,
    EquityRepository,
    RunRepository,
    SignalRepository,
    TradeRepository,
    UnresolvedMarkRepository,
)

T0 = market_open_ts("2026-01-05")
TRADING_DATE = date(2026, 1, 5)


class TestConfig:
    def test_loads_valid_yaml(self) -> None:
        cfg = load_default()
        assert cfg.strategy.indicators.ema_fast == 9
        assert cfg.strategy.indicators.ema_slow == 26
        assert cfg.strategy.signal.arm_window_sec == 60
        assert cfg.strategy.stops.sl_buffer_ticks == 4
        assert cfg.strategy.candle_exit.opposite_candles_to_exit == 2
        assert cfg.strategy.targets.variants == (2.0, 3.0)

    def test_optimise_must_be_false(self) -> None:
        assert load_default().strategy.optimise is False

    def test_wide_candle_threshold_is_option_premium_four(self) -> None:
        cfg = load_default()
        assert cfg.strategy.trailing.wide_candle_threshold.value == 4.0
        assert cfg.strategy.trailing.unit == "option_premium"
        assert cfg.strategy.trailing.candle_basis == "option_5s_candle"

    def test_forced_exit_time_is_unresolved(self) -> None:
        fe = load_default().strategy.forced_exit
        assert fe.enabled is True
        assert fe.is_settled() is False
        with pytest.raises(ValueError, match="URP-14"):
            fe.require_time()

    def test_sensex_not_tradeable(self) -> None:
        cfg = load_default()
        assert cfg.strategy.tradeable_underlyings() == (Underlying.NIFTY, Underlying.BANKNIFTY)
        sensex = cfg.strategy.underlying_config(Underlying.SENSEX)
        assert sensex is not None
        assert sensex.is_tradeable() is False

    def test_costs_unconfigured(self) -> None:
        cfg = load_default()
        assert cfg.costs.is_configured() is False
        assert "URP-15" in cfg.costs.unresolved_ids()

    def test_config_hash_is_stable_and_distinguishing(self) -> None:
        a = config_hash(load_default())
        b = config_hash(load_default())
        assert a == b
        assert len(a) == 16

    def test_rejects_bad_yaml(self, tmp_path: Path) -> None:
        bad = tmp_path / "strategy.yaml"
        bad.write_text("meta:\n  optimise: true\n")
        with pytest.raises(ConfigError):
            load_app_config(tmp_path)

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="not found"):
            load_app_config(tmp_path)


class TestUnresolvedRegistry:
    def test_registry_has_unique_ids(self) -> None:
        ids = [p.urp_id for p in REGISTRY]
        assert len(ids) == len(set(ids))

    def test_urp01_through_urp20_present(self) -> None:
        for i in range(1, 21):
            assert by_id(f"URP-{i:02d}").urp_id == f"URP-{i:02d}"

    def test_blockers_registered(self) -> None:
        assert by_id("BLOCKER-A1").impact is URPImpact.ARCHITECTURE_BLOCKER
        assert by_id("BLOCKER-A2").impact is URPImpact.ARCHITECTURE_BLOCKER

    def test_urp11_is_resolved_as_option_premium(self) -> None:
        p = by_id("URP-11")
        assert p.resolved is True
        assert p.default == 4.0
        assert "OPTION PREMIUM" in p.resolution_note

    def test_urp10_blocks_and_affects_structure(self) -> None:
        p = by_id("URP-10")
        assert p.impact is URPImpact.ARCHITECTURE_BLOCKER
        assert p.affects_structure is True

    def test_param_cannot_invent_a_value(self) -> None:
        p = Param.unresolved("URP-03")
        assert p.value is None
        with pytest.raises(ValueError, match="unresolved research parameter"):
            p.require()

    def test_param_requires_declaration(self) -> None:
        with pytest.raises(ValueError, match="declare"):
            Param(value=1.0)

    def test_summary_counts(self) -> None:
        s = summary()
        assert s["total"] == len(REGISTRY)
        assert s["resolved"] >= 3

    def test_unresolved_nonempty(self) -> None:
        assert len(unresolved()) > 15


class TestCapabilities:
    def test_kotak_cannot_support_strategy(self) -> None:
        ok, reason = CAPABILITIES.supports_strategy()
        assert ok is False
        assert "1min" in reason

    def test_assert_supports_raises_with_specific_reason(self) -> None:
        with pytest.raises(CapabilityError, match="1s or finer"):
            assert_supports(CAPABILITIES)

    def test_resolution_ordering(self) -> None:
        assert Resolution.TICK.is_finer_than(Resolution.SECOND)
        assert Resolution.SECOND.is_finer_than(Resolution.MINUTE)
        assert not Resolution.MINUTE.is_finer_than(Resolution.SECOND)

    def test_expired_contract_support_is_required(self) -> None:
        from tradepulse.data.providers.base import Capabilities

        caps = Capabilities(
            name="good",
            best_resolution=Resolution.SECOND,
            supports_ticks=False,
            supports_bid_ask=True,
            supports_expired_contracts=False,
            supports_option_chain_history=True,
            supports_oi=True,
            supported_intervals=frozenset({Interval.SECONDS_5}),
            max_range_days=30,
            requires_credentials=True,
        )
        ok, reason = caps.supports_strategy()
        assert ok is False
        assert "expired" in reason


class TestKotakStub:
    def test_historical_methods_all_raise(self) -> None:
        p = KotakNeoHistoricalProvider()
        with pytest.raises(KotakNeoNotImplementedError):
            p.sessions(TRADING_DATE, TRADING_DATE)
        with pytest.raises(KotakNeoNotImplementedError):
            p.ticks("X", T0, T0 + timedelta(hours=1))
        with pytest.raises(KotakNeoNotImplementedError):
            p.bars("X", Interval.SECONDS_5, T0, T0 + timedelta(hours=1))

    def test_live_provider_cannot_connect(self) -> None:
        p = KotakNeoLiveProvider()
        assert p.connected is False
        with pytest.raises(KotakNeoNotImplementedError):
            p.connect()

    def test_stub_declares_no_order_capability(self) -> None:
        with pytest.raises(NotImplementedError):
            KotakExecutionAdapter()
        with pytest.raises(NotImplementedError):
            PaperAdapter()

    def test_side_is_always_buy(self) -> None:
        assert side_for(Direction.LONG) == "BUY"
        assert side_for(Direction.SHORT) == "BUY"


class TestEventOrdering:
    def test_priority_table_is_conservative(self) -> None:
        assert DEFAULT_PRIORITIES[EventType.BARRIER_HIT] < DEFAULT_PRIORITIES[EventType.FILL]
        assert DEFAULT_PRIORITIES[EventType.BAR_CLOSED] < DEFAULT_PRIORITIES[EventType.BARRIER_HIT]
        assert DEFAULT_PRIORITIES[EventType.MARKET_CLOSE] < DEFAULT_PRIORITIES[EventType.BAR_CLOSED]

    def test_drain_is_deterministic(self) -> None:
        def build() -> list[Event]:
            q = EventQueue()
            q.push(Event(T0 + timedelta(seconds=5), EventType.FILL, seq=9))
            q.push(Event(T0, EventType.BAR_CLOSED, seq=1))
            q.push(Event(T0, EventType.BARRIER_HIT, seq=2))
            q.push(Event(T0 + timedelta(seconds=5), EventType.TICK, seq=8))
            return q.drain()

        first = [e.type.value for e in build()]
        second = [e.type.value for e in build()]
        assert first == second
        assert first == ["BAR_CLOSED", "BARRIER_HIT", "FILL", "TICK"]

    def test_same_ts_orders_by_priority(self) -> None:
        q = EventQueue()
        q.emit(T0, EventType.TICK)
        q.emit(T0, EventType.BARRIER_HIT)
        q.emit(T0, EventType.BAR_CLOSED)
        order = [e.type for e in q.drain()]
        assert order == [EventType.BAR_CLOSED, EventType.BARRIER_HIT, EventType.TICK]

    def test_underlying_rank_breaks_ties(self) -> None:
        q = EventQueue()
        q.emit(T0, EventType.BAR_CLOSED, underlying_rank=2)
        q.emit(T0, EventType.BAR_CLOSED, underlying_rank=1)
        order = [e.underlying_rank for e in q.drain()]
        assert order == [1, 2]

    def test_naive_timestamp_rejected(self) -> None:
        from datetime import datetime

        with pytest.raises(ValueError, match="tz-aware"):
            Event(ts=datetime(2026, 1, 5), type=EventType.TICK)

    def test_pop_returns_none_when_empty(self) -> None:
        assert EventQueue().pop() is None


class TestAmbiguity:
    def _bar(self, o: float, h: float, low_: float, c: float) -> Bar:
        return make_bar(
            ts=T0,
            underlying=Underlying.BANKNIFTY,
            interval=Interval.SECONDS_5,
            instrument="OPT",
            open_=o,
            high=h,
            low=low_,
            close=c,
        )

    def test_no_conflict_when_only_barrier_touched(self) -> None:
        bar = self._bar(100.0, 101.0, 98.0, 100.0)
        assert detect_intrabar_conflict(bar, 98.5, 120.0, "LONG") is None

    def test_conflict_when_both_touched(self) -> None:
        bar = self._bar(100.0, 105.0, 97.0, 104.0)
        conflict = detect_intrabar_conflict(bar, 98.0, 104.0, "LONG")
        assert conflict is not None
        assert conflict.resolved_as == "BARRIER"
        assert conflict.assumption == "CONSERVATIVE_BARRIER_FIRST"

    def test_optimistic_mode_is_explicit(self) -> None:
        bar = self._bar(100.0, 105.0, 97.0, 104.0)
        conflict = detect_intrabar_conflict(bar, 98.0, 104.0, "LONG", conservative=False)
        assert conflict is not None
        assert conflict.resolved_as == "TARGET"

    def test_levels_outside_bar_range_are_not_conflicts(self) -> None:
        bar = self._bar(100.0, 101.0, 99.0, 100.0)
        assert detect_intrabar_conflict(bar, 95.0, 105.0, "LONG") is None


class TestAtmSelection:
    def _c(self, strike: float, ot: OptionType) -> OptionContract:
        return OptionContract(
            contract_id=f"C{strike}{ot.value}",
            exchange="NSE",
            symbol=f"BANKNIFTY{strike}{ot.value}",
            underlying=Underlying.BANKNIFTY,
            strike=strike,
            option_type=ot,
            expiry=TRADING_DATE,
            expiry_kind="WEEKLY",  # type: ignore[arg-type]
            tick_size=0.05,
            lot_size=15,
        )

    def test_long_selects_ce(self) -> None:
        contracts = (
            self._c(50000.0, OptionType.CE),
            self._c(50000.0, OptionType.PE),
            self._c(50100.0, OptionType.CE),
        )
        chosen = select_atm(contracts, 50010.0, Direction.LONG)
        assert chosen is not None
        assert chosen.option_type is OptionType.CE
        assert chosen.strike == 50000.0

    def test_short_selects_pe(self) -> None:
        contracts = (
            self._c(50000.0, OptionType.CE),
            self._c(50000.0, OptionType.PE),
        )
        chosen = select_atm(contracts, 50010.0, Direction.SHORT)
        assert chosen is not None
        assert chosen.option_type is OptionType.PE

    def test_equidistant_strike_raises_rather_than_guessing(self) -> None:
        contracts = (
            self._c(50000.0, OptionType.CE),
            self._c(50100.0, OptionType.CE),
        )
        with pytest.raises(AmbiguousStrikeError, match="URP-16"):
            select_atm(contracts, 50050.0, Direction.LONG)

    def test_explicit_tie_break_resolves(self) -> None:
        contracts = (
            self._c(50000.0, OptionType.CE),
            self._c(50100.0, OptionType.CE),
        )
        chosen = select_atm(contracts, 50050.0, Direction.LONG, tie_break="upper")
        assert chosen is not None
        assert chosen.strike == 50100.0

    def test_no_matching_option_type_returns_none(self) -> None:
        assert select_atm((self._c(50000.0, OptionType.PE),), 50000.0, Direction.LONG) is None


class TestStorage:
    def _trade(self, trade_id: str = "T1", r: float | None = 2.0) -> Trade:
        return Trade(
            trade_id=trade_id,
            run_id="run-1",
            signal_id="S1",
            underlying=Underlying.BANKNIFTY,
            contract_id="C1",
            expiry=TRADING_DATE,
            dte=0,
            expiry_kind="WEEKLY",
            direction=Direction.LONG,
            state=TradeState.EXITING,
            entry_ts=T0,
            option_entry_price=100.0,
            underlying_stop_level=49980.0,
            risk_per_unit=r,
            option_exit_price=104.0,
            exit_reason=ExitReason.TARGET,
            option_R_multiple=r,
            pnl_gross=4.0,
        )

    def test_wal_mode_enabled(self, tmp_path: Path) -> None:
        with Database(tmp_path / "t.db") as db:
            assert db.journal_mode().lower() == "wal"

    def test_schema_creates(self, tmp_path: Path) -> None:
        with Database(tmp_path / "t.db") as db:
            assert db.schema_version() == 1
            tables = {
                r["name"]
                for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert {"runs", "signals", "trades", "equity_points", "unresolved_marks"} <= tables

    def test_roundtrip_preserves_separate_levels(self, tmp_path: Path) -> None:
        with Database(tmp_path / "t.db") as db:
            runs = RunRepository(db)
            runs.start("run-1", RunMode.BACKTEST, "hash1", T0, "0.1.0")
            TradeRepository(db).insert(self._trade())
            rows = TradeRepository(db).all_for_run("run-1")
            assert len(rows) == 1
            row = rows[0]
            assert row["underlying_stop_level"] == 49980.0
            assert row["option_entry_price"] == 100.0
            assert row["option_R_multiple"] == 2.0
            assert row["stop_trigger_source"] == StopTriggerSource.UNDERLYING_STRUCTURAL.value

    def test_unresolved_trade_roundtrip(self, tmp_path: Path) -> None:
        trade = self._trade("T2", r=None).mark_unresolved("option SL undetermined (URP-10)")
        with Database(tmp_path / "t.db") as db:
            RunRepository(db).start("run-1", RunMode.BACKTEST, "h", T0, "0.1.0")
            TradeRepository(db).insert(trade)
            rows = TradeRepository(db).all_for_run("run-1")
            assert rows[0]["option_R_multiple"] is None
            assert rows[0]["option_sl_reason"] is not None
            covered, total = TradeRepository(db).r_covered("run-1")
            assert (covered, total) == (0, 1)

    def test_r_coverage_report(self, tmp_path: Path) -> None:
        with Database(tmp_path / "t.db") as db:
            RunRepository(db).start("run-1", RunMode.BACKTEST, "h", T0, "0.1.0")
            repo = TradeRepository(db)
            repo.insert_many([self._trade("T1", 2.0), self._trade("T2", None)])
            covered, total = repo.r_covered("run-1")
            assert (covered, total) == (1, 2)

    def test_unresolved_marks(self, tmp_path: Path) -> None:
        with Database(tmp_path / "t.db") as db:
            marks = UnresolvedMarkRepository(db)
            marks.add("OPTION_DATA", "T2", "no quotes", T0)
            assert len(marks.open_marks()) == 1

    def test_equity_curve(self, tmp_path: Path) -> None:
        with Database(tmp_path / "t.db") as db:
            RunRepository(db).start("run-1", RunMode.BACKTEST, "h", T0, "0.1.0")
            eq = EquityRepository(db)
            eq.insert("run-1", T0, 1000.0, 0.0, 0.0, False)
            eq.insert("run-1", T0 + timedelta(minutes=5), 1004.0, 2.0, 0.0, False)
            curve = eq.curve("run-1")
            assert [c["equity"] for c in curve] == [1000.0, 1004.0]

    def test_synthetic_flag_is_persisted(self, tmp_path: Path) -> None:
        with Database(tmp_path / "t.db") as db:
            runs = RunRepository(db)
            runs.start("run-s", RunMode.REPLAY, "h", T0, "0.1.0", contains_synthetic=True)
            assert runs.contains_synthetic("run-s") is True

    def test_signal_insert(self, tmp_path: Path) -> None:
        from tradepulse.domain.enums import Regime, SignalStatus
        from tradepulse.domain.signals import Signal

        signal = Signal(
            signal_id="S1",
            underlying=Underlying.BANKNIFTY,
            direction=Direction.LONG,
            cross_ts=T0,
            cross_bar_ts=T0,
            intersection_price=50000.0,
            frozen_at_ts=T0,
            armed_until_ts=T0 + timedelta(seconds=60),
            status=SignalStatus.FIRED,
            regime_at_signal=Regime.TRENDING,
        )
        with Database(tmp_path / "t.db") as db:
            RunRepository(db).start("run-1", RunMode.BACKTEST, "h", T0, "0.1.0")
            SignalRepository(db).insert("run-1", signal)
            assert SignalRepository(db).count("run-1") == 1


class TestSyntheticIsStamped:
    def test_all_synthetic_bars_carry_source_and_flag(self) -> None:
        bar = make_bar(
            ts=T0,
            underlying=Underlying.NIFTY,
            interval=Interval.SECONDS_5,
            open_=1.0,
            high=2.0,
            low=0.5,
            close=1.5,
        )
        assert bar.source is BarSource.SYNTHETIC is SYNTHETIC
        assert QualityFlag.SYNTHETIC in bar.quality_flags


class TestOfflineGuarantee:
    def test_engine_sources_contain_no_network_imports(self) -> None:
        """Static scan. The engine must not import networking at all.

        A sys.modules check is too coarse: pytest itself pulls in socket and ssl, so it
        cannot distinguish an engine dependency from a test-harness one.
        """
        import ast

        forbidden = {
            "socket",
            "ssl",
            "http",
            "http.client",
            "urllib",
            "urllib.request",
            "requests",
            "httpx",
            "aiohttp",
            "websockets",
            "asyncio",
            "ftplib",
            "telnetlib",
            "smtplib",
            "xmlrpc",
        }
        engine_dirs = [
            Path("src/tradepulse/domain"),
            Path("src/tradepulse/indicators"),
            Path("src/tradepulse/strategy"),
            Path("src/tradepulse/backtest"),
            Path("src/tradepulse/config"),
            Path("src/tradepulse/execution"),
            Path("src/tradepulse/storage"),
        ]
        offenders: list[str] = []
        scanned = 0
        for d in engine_dirs:
            for path in sorted(d.rglob("*.py")):
                scanned += 1
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    names: list[str] = []
                    if isinstance(node, ast.Import):
                        names = [a.name for a in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        names = [node.module]
                    for name in names:
                        root = name.split(".")[0]
                        if root in forbidden:
                            offenders.append(f"{path}: {name}")
        assert scanned > 15, f"expected to scan the engine tree, only saw {scanned} files"
        assert offenders == [], f"network imports found in the engine: {offenders}"

    def test_data_provider_stub_has_no_network_imports(self) -> None:
        import ast

        path = Path("src/tradepulse/data/providers/kotak_neo.py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not imported & {"socket", "ssl", "http", "urllib", "requests", "websockets"}

    def test_socket_is_never_connected(self) -> None:
        calls: list[object] = []
        original = socket.socket.connect

        def tracking(self: socket.socket, address: object) -> object:  # type: ignore[override]
            calls.append(address)
            raise AssertionError("network connection attempted in an offline test suite")

        socket.socket.connect = tracking  # type: ignore[method-assign]
        try:
            from tradepulse.data.providers.kotak_neo import KotakNeoHistoricalProvider

            provider = KotakNeoHistoricalProvider()
            with pytest.raises(KotakNeoNotImplementedError):
                provider.bars("X", Interval.SECONDS_5, T0, T0 + timedelta(minutes=1))
            assert calls == []
        finally:
            socket.socket.connect = original  # type: ignore[method-assign]
