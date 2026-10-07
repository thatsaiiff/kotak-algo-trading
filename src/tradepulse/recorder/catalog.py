"""Recorder catalog: SQLite tables for session state.

Raw ticks live in Parquet. Everything that describes *what was captured* — coverage,
gaps, subscriptions, ATM transitions, status events, health — lives here, so a dataset
can always be audited for what it is missing.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Any

from tradepulse.recorder.models import (
    AtmTransition,
    GapRecord,
    StatusEvent,
    SubscriptionRecord,
)

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recorder_sessions (
    session_id              TEXT PRIMARY KEY,
    trading_date            TEXT NOT NULL,
    started_ts              TEXT NOT NULL,
    ended_ts                TEXT,
    underlyings             TEXT NOT NULL,
    config_json             TEXT NOT NULL,
    store_root              TEXT NOT NULL,
    forced_exit_code        INTEGER NOT NULL DEFAULT 8,
    forced_exit_ts          TEXT,
    last_tradable_tick_ts   TEXT
);

CREATE TABLE IF NOT EXISTS recorder_subscriptions (
    subscription_id   TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL REFERENCES recorder_sessions(session_id),
    instrument_key    TEXT NOT NULL,
    exchange_segment  TEXT NOT NULL,
    level             TEXT NOT NULL,
    trading_symbol    TEXT,
    requested_ts      TEXT NOT NULL,
    acknowledged_ts   TEXT,
    unsubscribe_ts    TEXT,
    reason            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subs_session
    ON recorder_subscriptions(session_id, instrument_key);

CREATE TABLE IF NOT EXISTS recorder_contracts (
    instrument_key   TEXT PRIMARY KEY,
    exchange_segment TEXT NOT NULL,
    instrument_token TEXT NOT NULL,
    trading_symbol   TEXT,
    underlying       TEXT,
    kind             TEXT NOT NULL,
    expiry           TEXT,
    dte_at_listing   INTEGER,
    expiry_kind      TEXT,
    strike           REAL,
    option_type      TEXT,
    tick_size        REAL,
    lot_size         INTEGER,
    precision        INTEGER,
    metadata_source  TEXT NOT NULL,
    first_seen_ts    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recorder_gaps (
    gap_id          TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    kind            TEXT NOT NULL,
    start_ts        TEXT NOT NULL,
    end_ts          TEXT,
    instrument_key  TEXT,
    exchange_segment TEXT,
    detail          TEXT,
    duration_ms     REAL
);

CREATE INDEX IF NOT EXISTS idx_gaps_session ON recorder_gaps(session_id, kind);
CREATE INDEX IF NOT EXISTS idx_gaps_window ON recorder_gaps(start_ts, end_ts);

CREATE TABLE IF NOT EXISTS recorder_atm_transitions (
    transition_id    TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL,
    ts               TEXT NOT NULL,
    underlying       TEXT NOT NULL,
    expiry           TEXT NOT NULL,
    kind             TEXT NOT NULL,
    old_atm_strike   REAL,
    new_atm_strike   REAL NOT NULL,
    source           TEXT NOT NULL,
    tokens_added     TEXT NOT NULL,
    tokens_removed   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recorder_status_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    ts          TEXT NOT NULL,
    exchange_segment TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    status_text TEXT NOT NULL,
    is_cts_close INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS recorder_partitions (
    partition_path  TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    trading_date    TEXT NOT NULL,
    underlying      TEXT NOT NULL,
    instrument_key  TEXT NOT NULL,
    row_count       INTEGER NOT NULL DEFAULT 0,
    first_ts        TEXT,
    last_ts         TEXT,
    byte_size       INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_parts_session
    ON recorder_partitions(session_id, trading_date, instrument_key);

CREATE TABLE IF NOT EXISTS recorder_reconnects (
    gap_id          TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    disconnected_at TEXT NOT NULL,
    reconnected_at  TEXT NOT NULL,
    duration_ms     REAL NOT NULL,
    resubscribe     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recorder_health (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL,
    ts             TEXT NOT NULL,
    metrics_json   TEXT NOT NULL
);
"""


class RecorderCatalog:
    def __init__(self, conn: Any) -> None:
        self.conn = conn

    @classmethod
    def open(cls, db_path: Path | str) -> RecorderCatalog:
        """Open the recorder catalog, layering its tables onto the trade schema.

        One database file holds both, so a recorded dataset and the trades derived from
        it stay auditable together.
        """
        from tradepulse.storage.db import connect, initialise

        conn = connect(db_path)
        initialise(conn)
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
        return cls(conn)

    _closed: bool = False

    def close(self) -> None:
        """Commit then close. Anything uncommitted would be discarded by sqlite.

        Idempotent: fixtures and explicit callers may both close.
        """
        if self._closed:
            return
        self._closed = True
        try:
            self.conn.commit()
        finally:
            self.conn.close()

    def commit(self) -> None:
        self.conn.commit()

    def checkpoint(self) -> None:
        """Make pending writes durable. Called at session milestones.

        Gap and status records are committed eagerly because losing one destroys the
        evidence that data is missing. Bulk row writes stay batched for throughput.
        """

    # -- sessions ---------------------------------------------------------

    def start_session(
        self,
        session_id: str,
        trading_date: date,
        started_ts: datetime,
        underlyings: Iterable[str],
        config_json: str,
        store_root: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO recorder_sessions
            (session_id, trading_date, started_ts, underlyings, config_json,
             store_root, forced_exit_code)
            VALUES (?,?,?,?,?,?,?)
            """,
            (
                session_id,
                trading_date.isoformat(),
                started_ts.isoformat(),
                ",".join(sorted(underlyings)),
                config_json,
                store_root,
                8,
            ),
        )
        self.conn.commit()

    def end_session(self, session_id: str, ended_ts: datetime) -> None:
        self.conn.execute(
            "UPDATE recorder_sessions SET ended_ts=? WHERE session_id=?",
            (ended_ts.isoformat(), session_id),
        )
        self.conn.commit()

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM recorder_sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def latest_session(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM recorder_sessions ORDER BY started_ts DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def record_forced_exit(
        self, session_id: str, ts: datetime, last_tradable_tick_ts: datetime | None
    ) -> None:
        self.conn.execute(
            "UPDATE recorder_sessions SET forced_exit_ts=?, last_tradable_tick_ts=? "
            "WHERE session_id=?",
            (
                ts.isoformat(),
                last_tradable_tick_ts.isoformat() if last_tradable_tick_ts else None,
                session_id,
            ),
        )
        self.conn.commit()

    def sessions(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM recorder_sessions ORDER BY started_ts").fetchall()
        return [dict(r) for r in rows]

    # -- contracts --------------------------------------------------------

    def upsert_contract(self, row: dict[str, Any]) -> None:
        """Insert a contract identity. An existing row is never overwritten."""
        existing = self.conn.execute(
            "SELECT * FROM recorder_contracts WHERE instrument_key=?", (row["instrument_key"],)
        ).fetchone()
        if existing is not None:
            for field_name in ("underlying", "expiry", "strike", "option_type", "kind"):
                if existing[field_name] != row.get(field_name):
                    raise ContractIdentityConflictError(
                        f"{row['instrument_key']}: {field_name} differs from recorded history "
                        f"({existing[field_name]} -> {row.get(field_name)}). Contract identity is "
                        "immutable once recorded."
                    )
            return
        self.conn.execute(
            """
            INSERT INTO recorder_contracts
            (instrument_key, exchange_segment, instrument_token, trading_symbol, underlying,
             kind, expiry, dte_at_listing, expiry_kind, strike, option_type, tick_size,
             lot_size, precision, metadata_source, first_seen_ts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                row["instrument_key"],
                row["exchange_segment"],
                row["instrument_token"],
                row.get("trading_symbol"),
                row.get("underlying"),
                row["kind"],
                row.get("expiry"),
                row.get("dte_at_listing"),
                row.get("expiry_kind"),
                row.get("strike"),
                row.get("option_type"),
                row.get("tick_size"),
                row.get("lot_size"),
                row.get("precision"),
                row.get("metadata_source", "unknown"),
                row.get("first_seen_ts", ""),
            ),
        )

    def contracts(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id is None:
            rows = self.conn.execute("SELECT * FROM recorder_contracts").fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT c.* FROM recorder_contracts c
                JOIN recorder_subscriptions s ON s.instrument_key = c.instrument_key
                WHERE s.session_id = ?
                GROUP BY c.instrument_key
                """,
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- subscriptions ----------------------------------------------------

    def record_subscription(self, rec: SubscriptionRecord) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO recorder_subscriptions
            (subscription_id, session_id, instrument_key, exchange_segment, level,
             requested_ts, acknowledged_ts, unsubscribe_ts, reason)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                rec.subscription_id,
                rec.session_id,
                rec.instrument_key,
                rec.exchange_segment,
                str(rec.level),
                rec.requested_ts.isoformat(),
                rec.acknowledged_ts.isoformat() if rec.acknowledged_ts else None,
                rec.unsubscribe_ts.isoformat() if rec.unsubscribe_ts else None,
                rec.reason,
            ),
        )

    def acknowledge(self, instrument_key: str, ts: datetime) -> None:
        """Stamp the acknowledgement.

        `reason` is intentionally not touched: it describes why the subscription was
        requested, and overwriting it on ack would erase the RECONNECT provenance.
        """
        self.conn.execute(
            "UPDATE recorder_subscriptions SET acknowledged_ts=? WHERE instrument_key=? "
            "AND acknowledged_ts IS NULL",
            (ts.isoformat(), instrument_key),
        )

    def unsubscribe(self, instrument_key: str, ts: datetime) -> None:
        self.conn.execute(
            "UPDATE recorder_subscriptions SET unsubscribe_ts=? WHERE instrument_key=? "
            "AND unsubscribe_ts IS NULL",
            (ts.isoformat(), instrument_key),
        )

    def subscriptions(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM recorder_subscriptions WHERE session_id=? ORDER BY requested_ts",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def unacknowledged(self, session_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT instrument_key FROM recorder_subscriptions "
            "WHERE session_id=? AND acknowledged_ts IS NULL AND unsubscribe_ts IS NULL",
            (session_id,),
        ).fetchall()
        return [str(r["instrument_key"]) for r in rows]

    # -- gaps -------------------------------------------------------------

    def record_gap(self, gap: GapRecord) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO recorder_gaps
            (gap_id, session_id, kind, start_ts, end_ts, instrument_key,
             exchange_segment, detail, duration_ms)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                gap.gap_id,
                gap.session_id,
                str(gap.kind),
                gap.start_ts.isoformat(),
                gap.end_ts.isoformat() if gap.end_ts else None,
                gap.instrument_key,
                gap.exchange_segment,
                gap.detail,
                gap.duration_ms,
            ),
        )

    def gaps(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id is None:
            rows = self.conn.execute("SELECT * FROM recorder_gaps ORDER BY start_ts").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM recorder_gaps WHERE session_id=? ORDER BY start_ts", (session_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def open_gaps(self, session_id: str) -> list[dict[str, Any]]:
        return [g for g in self.gaps(session_id) if g["end_ts"] is None]

    # -- ATM --------------------------------------------------------------

    def record_atm(self, t: AtmTransition) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO recorder_atm_transitions
            (transition_id, session_id, ts, underlying, expiry, kind, old_atm_strike,
             new_atm_strike, source, tokens_added, tokens_removed)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                t.transition_id,
                t.session_id,
                t.ts.isoformat(),
                t.underlying,
                t.expiry.isoformat(),
                str(t.kind),
                t.old_atm_strike,
                t.new_atm_strike,
                t.source,
                json.dumps(list(t.tokens_added)),
                json.dumps(list(t.tokens_removed)),
            ),
        )

    def atm_transitions(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM recorder_atm_transitions WHERE session_id=? ORDER BY ts",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- status -----------------------------------------------------------

    def record_status(self, e: StatusEvent) -> None:
        self.conn.execute(
            """
            INSERT INTO recorder_status_events
            (session_id, ts, exchange_segment, status_code, status_text, is_cts_close)
            VALUES (?,?,?,?,?,?)
            """,
            (
                e.session_id,
                e.ts.isoformat(),
                e.exchange_segment,
                e.status_code,
                e.status_text,
                int(e.is_continuous_trading_close),
            ),
        )

    def status_events(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM recorder_status_events WHERE session_id=? ORDER BY ts, id",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- partitions -------------------------------------------------------

    def record_partition(
        self,
        partition_path: str,
        session_id: str,
        trading_date: str,
        underlying: str,
        instrument_key: str,
        row_count: int,
        first_ts: str,
        last_ts: str,
        byte_size: int,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO recorder_partitions
            (partition_path, session_id, trading_date, underlying, instrument_key,
             row_count, first_ts, last_ts, byte_size)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                partition_path,
                session_id,
                trading_date,
                underlying,
                instrument_key,
                row_count,
                first_ts,
                last_ts,
                byte_size,
            ),
        )

    def partitions(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM recorder_partitions WHERE session_id=? ORDER BY partition_path",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def total_rows(self, session_id: str) -> int:
        row = self.conn.execute(
            "SELECT SUM(row_count) AS n FROM recorder_partitions WHERE session_id=?", (session_id,)
        ).fetchone()
        return int(row["n"] or 0) if row else 0

    # -- health -----------------------------------------------------------

    def record_reconnect(self, plan: Any) -> None:
        import json as _json

        self.conn.execute(
            """
            INSERT OR REPLACE INTO recorder_reconnects
            (gap_id, session_id, disconnected_at, reconnected_at, duration_ms, resubscribe)
            VALUES (?,?,?,?,?,?)
            """,
            (
                plan.gap_id,
                plan.session_id,
                plan.disconnected_at.isoformat(),
                plan.reconnected_at.isoformat(),
                plan.duration_ms,
                _json.dumps(list(plan.resubscribe)),
            ),
        )
        self.conn.commit()

    def reconnects(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM recorder_reconnects WHERE session_id=? ORDER BY reconnected_at",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_health(self, session_id: str, ts: datetime, metrics: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO recorder_health (session_id, ts, metrics_json) VALUES (?,?,?)",
            (session_id, ts.isoformat(), json.dumps(metrics, default=str)),
        )


class ContractIdentityConflictError(RuntimeError):
    """Raised when recorded contract metadata would change. Identity is immutable."""
