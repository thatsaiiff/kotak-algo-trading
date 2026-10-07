"""SQLite storage. WAL mode. This is the only module that knows SQLite exists.

Strategy, backtest, and analysis code reach persistence exclusively through the
repository classes below, so a future PostgreSQL backend is a substitution rather
than a rewrite.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradepulse.domain.enums import RunMode
from tradepulse.domain.trades import Trade

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id                   TEXT PRIMARY KEY,
    mode                     TEXT NOT NULL,
    config_hash              TEXT NOT NULL,
    git_sha                  TEXT,
    data_hash                TEXT,
    started_at               TEXT NOT NULL,
    ended_at                 TEXT,
    engine_version           TEXT NOT NULL,
    unresolved_params_used   TEXT NOT NULL DEFAULT '[]',
    costs_configured         INTEGER NOT NULL DEFAULT 0,
    contains_synthetic       INTEGER NOT NULL DEFAULT 0,
    notes                    TEXT
);

CREATE TABLE IF NOT EXISTS signals (
    signal_id          TEXT NOT NULL,
    run_id             TEXT NOT NULL REFERENCES runs(run_id),
    underlying         TEXT NOT NULL,
    direction          TEXT NOT NULL,
    cross_ts           TEXT NOT NULL,
    intersection_price REAL NOT NULL,
    armed_until_ts     TEXT NOT NULL,
    status             TEXT NOT NULL,
    reject_reason      TEXT NOT NULL,
    regime_at_signal   TEXT NOT NULL,
    ema9_at_cross      REAL,
    ema26_at_cross     REAL,
    separation_at_cross REAL,
    PRIMARY KEY (run_id, signal_id)
);

CREATE TABLE IF NOT EXISTS trades (
    trade_id                    TEXT PRIMARY KEY,
    run_id                      TEXT NOT NULL REFERENCES runs(run_id),
    signal_id                   TEXT,
    underlying                  TEXT NOT NULL,
    contract_id                 TEXT,
    expiry                      TEXT,
    dte                         INTEGER,
    expiry_kind                 TEXT,
    direction                   TEXT NOT NULL,
    side                        TEXT NOT NULL DEFAULT 'BUY',
    state                       TEXT NOT NULL,
    entry_ts                    TEXT,
    option_entry_price          REAL,
    underlying_stop_level       REAL,
    stop_trigger_source         TEXT NOT NULL,
    option_sl_premium           REAL,
    option_sl_reason            TEXT,
    risk_per_unit               REAL,
    initial_tsl                 REAL,
    final_tsl                   REAL,
    tsl_reference_basis         TEXT,
    exit_ts                     TEXT,
    option_exit_price           REAL,
    exit_reason                 TEXT,
    exit_fill_assumption        TEXT,
    option_R_multiple           REAL,
    pnl_gross                   REAL,
    costs_total                 REAL,
    pnl_net                     REAL,
    mfe_points                  REAL,
    mae_points                  REAL,
    mfe_r                       REAL,
    mae_r                       REAL,
    target_r_variant            REAL,
    opposite_candle_count       INTEGER NOT NULL DEFAULT 0,
    retest_delay_sec            REAL,
    bars_held                   INTEGER NOT NULL DEFAULT 0,
    regime_at_signal            TEXT NOT NULL,
    data_quality                TEXT NOT NULL,
    ambiguous_fill_conflicts    INTEGER NOT NULL DEFAULT 0,
    unresolved_notes            TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_run ON trades(run_id);
CREATE INDEX IF NOT EXISTS idx_trades_underlying ON trades(underlying);
CREATE INDEX IF NOT EXISTS idx_trades_exit_reason ON trades(exit_reason);

CREATE TABLE IF NOT EXISTS equity_points (
    run_id        TEXT NOT NULL REFERENCES runs(run_id),
    ts            TEXT NOT NULL,
    equity        REAL NOT NULL,
    cumulative_r  REAL NOT NULL,
    drawdown      REAL NOT NULL,
    open_position INTEGER NOT NULL,
    PRIMARY KEY (run_id, ts)
);

CREATE TABLE IF NOT EXISTS unresolved_marks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    ref_id      TEXT,
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS data_coverage (
    instrument   TEXT NOT NULL,
    interval     TEXT NOT NULL,
    trade_date   TEXT NOT NULL,
    bar_count    INTEGER NOT NULL,
    ambiguous    INTEGER NOT NULL DEFAULT 0,
    source       TEXT NOT NULL,
    PRIMARY KEY (instrument, interval, trade_date)
);
"""


def connect(path: Path | str, *, read_only: bool = False) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    if not read_only:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def initialise(conn: sqlite3.Connection, version: int = SCHEMA_VERSION) -> None:
    """Apply the trade/signal schema.

    The version never moves backwards: the recorder layers extra tables onto the same
    database, so re-running the trader initialiser must not downgrade the recorded value.
    """
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    current = int(row["value"]) if row else 0
    if version > current:
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
            (str(version),),
        )
    conn.commit()


@contextmanager
def session(path: Path | str) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.conn = connect(self.path)
        initialise(self.conn)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def journal_mode(self) -> str:
        row = self.conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]) if row else "unknown"

    def schema_version(self) -> int:
        row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        return int(row["value"]) if row else 0


class RunRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def start(
        self,
        run_id: str,
        mode: RunMode,
        config_hash: str,
        started_at: datetime,
        engine_version: str,
        unresolved_params: list[str] | None = None,
        costs_configured: bool = False,
        contains_synthetic: bool = False,
        git_sha: str | None = None,
        notes: str | None = None,
    ) -> None:
        import json

        self.db.conn.execute(
            """
            INSERT OR REPLACE INTO runs
            (run_id, mode, config_hash, git_sha, started_at, engine_version,
             unresolved_params_used, costs_configured, contains_synthetic, notes)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                run_id,
                mode.value,
                config_hash,
                git_sha,
                started_at.isoformat(),
                engine_version,
                json.dumps(unresolved_params or []),
                int(costs_configured),
                int(contains_synthetic),
                notes,
            ),
        )
        self.db.conn.commit()

    def finish(self, run_id: str, ended_at: datetime, data_hash: str | None = None) -> None:
        self.db.conn.execute(
            "UPDATE runs SET ended_at=?, data_hash=? WHERE run_id=?",
            (ended_at.isoformat(), data_hash, run_id),
        )
        self.db.conn.commit()

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.db.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def contains_synthetic(self, run_id: str) -> bool:
        row = self.get(run_id)
        return bool(row and row["contains_synthetic"])


class TradeRepository:
    COLUMNS: tuple[str, ...] = (
        "trade_id",
        "run_id",
        "signal_id",
        "underlying",
        "contract_id",
        "expiry",
        "dte",
        "expiry_kind",
        "direction",
        "side",
        "state",
        "entry_ts",
        "option_entry_price",
        "underlying_stop_level",
        "stop_trigger_source",
        "option_sl_premium",
        "option_sl_reason",
        "risk_per_unit",
        "initial_tsl",
        "final_tsl",
        "tsl_reference_basis",
        "exit_ts",
        "option_exit_price",
        "exit_reason",
        "exit_fill_assumption",
        "option_R_multiple",
        "pnl_gross",
        "costs_total",
        "pnl_net",
        "mfe_points",
        "mae_points",
        "mfe_r",
        "mae_r",
        "target_r_variant",
        "opposite_candle_count",
        "retest_delay_sec",
        "bars_held",
        "regime_at_signal",
        "data_quality",
        "ambiguous_fill_conflicts",
        "unresolved_notes",
    )

    def __init__(self, db: Database) -> None:
        self.db = db

    def insert(self, trade: Trade) -> None:
        row = trade_to_row(trade)
        placeholders = ",".join("?" for _ in self.COLUMNS)
        self.db.conn.execute(
            f"INSERT OR REPLACE INTO trades ({','.join(self.COLUMNS)}) VALUES ({placeholders})",
            tuple(row[c] for c in self.COLUMNS),
        )

    def insert_many(self, trades: list[Trade]) -> None:
        placeholders = ",".join("?" for _ in self.COLUMNS)
        sql = f"INSERT OR REPLACE INTO trades ({','.join(self.COLUMNS)}) VALUES ({placeholders})"
        self.db.conn.executemany(
            sql, [tuple(trade_to_row(t)[c] for c in self.COLUMNS) for t in trades]
        )

    def all_for_run(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM trades WHERE run_id=? ORDER BY entry_ts", (run_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def count(self, run_id: str) -> int:
        row = self.db.conn.execute(
            "SELECT COUNT(*) AS n FROM trades WHERE run_id=?", (run_id,)
        ).fetchone()
        return int(row["n"]) if row else 0

    def r_covered(self, run_id: str) -> tuple[int, int]:
        """(trades with a valid R, total trades). Drives the coverage disclosure."""
        row = self.db.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN option_R_multiple IS NOT NULL AND risk_per_unit IS NOT NULL
                            THEN 1 ELSE 0 END) AS covered
            FROM trades WHERE run_id=?
            """,
            (run_id,),
        ).fetchone()
        if not row:
            return 0, 0
        return int(row["covered"] or 0), int(row["total"] or 0)


class SignalRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def insert(self, run_id: str, signal: Any) -> None:
        self.db.conn.execute(
            """
            INSERT OR REPLACE INTO signals
            (signal_id, run_id, underlying, direction, cross_ts, intersection_price,
             armed_until_ts, status, reject_reason, regime_at_signal,
             ema9_at_cross, ema26_at_cross, separation_at_cross)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                signal.signal_id,
                run_id,
                signal.underlying.value,
                signal.direction.value,
                signal.cross_ts.isoformat(),
                signal.intersection_price,
                signal.armed_until_ts.isoformat(),
                signal.status.value,
                signal.reject_reason.value,
                signal.regime_at_signal.value,
                signal.ema9_at_cross,
                signal.ema26_at_cross,
                signal.separation_at_cross,
            ),
        )

    def count(self, run_id: str) -> int:
        row = self.db.conn.execute(
            "SELECT COUNT(*) AS n FROM signals WHERE run_id=?", (run_id,)
        ).fetchone()
        return int(row["n"]) if row else 0


class EquityRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def insert(
        self,
        run_id: str,
        ts: datetime,
        equity: float,
        cumulative_r: float,
        drawdown: float,
        open_position: bool,
    ) -> None:
        self.db.conn.execute(
            """
            INSERT OR REPLACE INTO equity_points
            (run_id, ts, equity, cumulative_r, drawdown, open_position)
            VALUES (?,?,?,?,?,?)
            """,
            (run_id, ts.isoformat(), equity, cumulative_r, drawdown, int(open_position)),
        )

    def curve(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM equity_points WHERE run_id=? ORDER BY ts", (run_id,)
        ).fetchall()
        return [dict(r) for r in rows]


class UnresolvedMarkRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def add(self, kind: str, ref_id: str | None, reason: str, created_at: datetime) -> None:
        self.db.conn.execute(
            "INSERT INTO unresolved_marks (kind, ref_id, reason, created_at) VALUES (?,?,?,?)",
            (kind, ref_id, reason, created_at.isoformat()),
        )

    def open_marks(self) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM unresolved_marks WHERE resolved_at IS NULL ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


def trade_to_row(trade: Trade) -> dict[str, Any]:
    return {
        "trade_id": trade.trade_id,
        "run_id": trade.run_id,
        "signal_id": trade.signal_id,
        "underlying": trade.underlying.value,
        "contract_id": trade.contract_id,
        "expiry": trade.expiry.isoformat() if trade.expiry else None,
        "dte": trade.dte,
        "expiry_kind": trade.expiry_kind,
        "direction": trade.direction.value,
        "side": trade.side,
        "state": trade.state.value,
        "entry_ts": trade.entry_ts.isoformat() if trade.entry_ts else None,
        "option_entry_price": trade.option_entry_price,
        "underlying_stop_level": trade.underlying_stop_level,
        "stop_trigger_source": trade.stop_trigger_source.value,
        "option_sl_premium": trade.option_sl_premium,
        "option_sl_reason": trade.option_sl_reason,
        "risk_per_unit": trade.risk_per_unit,
        "initial_tsl": trade.initial_tsl,
        "final_tsl": trade.final_tsl,
        "tsl_reference_basis": trade.tsl_reference_basis.value
        if trade.tsl_reference_basis
        else None,
        "exit_ts": trade.exit_ts.isoformat() if trade.exit_ts else None,
        "option_exit_price": trade.option_exit_price,
        "exit_reason": trade.exit_reason.value,
        "exit_fill_assumption": trade.exit_fill_assumption,
        "option_R_multiple": trade.option_R_multiple,
        "pnl_gross": trade.pnl_gross,
        "costs_total": trade.costs_total,
        "pnl_net": trade.pnl_net,
        "mfe_points": trade.mfe_points,
        "mae_points": trade.mae_points,
        "mfe_r": trade.mfe_r,
        "mae_r": trade.mae_r,
        "target_r_variant": trade.target_r_variant,
        "opposite_candle_count": trade.opposite_candle_count_at_exit,
        "retest_delay_sec": trade.retest_delay_sec,
        "bars_held": trade.bars_held,
        "regime_at_signal": trade.regime_at_signal.value,
        "data_quality": trade.data_quality.value,
        "ambiguous_fill_conflicts": trade.ambiguous_fill_conflicts,
        "unresolved_notes": "; ".join(trade.unresolved_notes) if trade.unresolved_notes else None,
    }


def trade_date_of(ts: datetime) -> str:
    return ts.date().isoformat()


def as_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None
