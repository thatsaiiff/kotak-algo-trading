"""Restart and recovery inspection.

Answers one question: after an abnormal termination, what do we have, and what is
missing? Recovery never invents data and never closes a gap it cannot prove closed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from tradepulse.domain.clock import utc_now
from tradepulse.recorder.catalog import RecorderCatalog
from tradepulse.recorder.store import ParquetTickStore


@dataclass(frozen=True, slots=True)
class PartitionState:
    instrument_key: str
    catalog_rows: int
    disk_rows: int | None
    catalog_present: bool
    disk_present: bool

    @property
    def consistent(self) -> bool:
        if self.catalog_present and not self.disk_present:
            return False
        if self.catalog_present and self.disk_rows is not None:
            return self.catalog_rows == self.disk_rows
        return True

    @property
    def problem(self) -> str:
        if self.catalog_present and not self.disk_present:
            return "catalog claims rows that are not on disk"
        if (
            self.catalog_present
            and self.disk_rows is not None
            and self.catalog_rows != self.disk_rows
        ):
            return f"row count differs: catalog={self.catalog_rows} disk={self.disk_rows}"
        return ""


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    session_id: str
    trading_date: str
    session_present: bool
    session_ended: bool
    open_gap_count: int
    open_gap_kinds: tuple[str, ...]
    total_open_gap_ms: float | None
    partitions: tuple[PartitionState, ...]
    resume_safe: bool
    notes: tuple[str, ...] = ()

    def problems(self) -> tuple[str, ...]:
        out = list(self.notes)
        for p in self.partitions:
            if not p.consistent:
                out.append(f"{p.instrument_key}: {p.problem}")
        return tuple(out)

    def render(self) -> str:
        lines = [
            f"RECOVERY REPORT session={self.session_id} date={self.trading_date}",
            f"  session present      : {self.session_present}",
            f"  session ended cleanly: {self.session_ended}",
            f"  open gaps            : {self.open_gap_count} {list(self.open_gap_kinds)}",
            f"  partitions           : {len(self.partitions)}",
        ]
        for p in self.partitions:
            mark = "ok" if p.consistent else "MISMATCH"
            disk = "absent" if p.disk_rows is None else str(p.disk_rows)
            lines.append(
                f"      {p.instrument_key:<44} catalog={p.catalog_rows:<7} disk={disk:<7} [{mark}]"
            )
        lines.append(f"  resume safe          : {self.resume_safe}")
        problems = self.problems()
        if self.open_gap_count:
            lines.append(f"  {self.open_gap_count} open gap(s) {list(self.open_gap_kinds)}: the")
            lines.append("      affected intervals are lost permanently. Gaps stay open as")
            lines.append("      evidence of missing data; they are never filled or cleared.")
        if problems:
            lines.append("  problems:")
            for problem in problems:
                lines.append(f"      - {problem}")
        return "\n".join(lines)


@dataclass(slots=True)
class RecoveryInspector:
    db_path: Path
    raw_root: Path
    _catalog: RecorderCatalog | None = field(default=None, init=False)
    _store: ParquetTickStore | None = field(default=None, init=False)

    def inspect(
        self, session_id: str | None = None, trading_date: date | None = None
    ) -> RecoveryReport:
        catalog = self._ensure_catalog()
        session = catalog.get_session(session_id) if session_id else catalog.latest_session()
        if session is None:
            return RecoveryReport(
                session_id=session_id or "<none>",
                trading_date=trading_date.isoformat() if trading_date else "<none>",
                session_present=False,
                session_ended=False,
                open_gap_count=0,
                open_gap_kinds=(),
                total_open_gap_ms=None,
                partitions=(),
                resume_safe=True,
                notes=("no recorder session recorded in this database",),
            )
        sid = str(session["session_id"])
        d = trading_date.isoformat() if trading_date else str(session["trading_date"])

        open_gaps = catalog.open_gaps(sid)
        kinds = tuple(sorted({str(g["kind"]) for g in open_gaps}))
        total_ms: float | None = None
        if open_gaps:
            closed_or_none = [g["duration_ms"] for g in open_gaps if g["duration_ms"] is not None]
            total_ms = sum(float(x) for x in closed_or_none) if closed_or_none else None

        catalog_parts = {p["instrument_key"]: int(p["row_count"]) for p in catalog.partitions(sid)}
        disk_parts: dict[str, int] = {}
        store = self._ensure_store()
        try:
            for entry in store.partition_stats():
                if entry["trading_date"] == d:
                    disk_parts[str(entry["instrument_key"])] = int(entry["rows"])
        except Exception as exc:  # a broken store must be reported, not hidden
            disk_parts = {}
            catalog_parts = dict(catalog_parts)
            notes: tuple[str, ...] = (f"raw store could not be read: {exc!r}",)
        else:
            notes = ()

        keys = sorted(set(catalog_parts) | set(disk_parts))
        partitions = tuple(
            PartitionState(
                instrument_key=k,
                catalog_rows=catalog_parts.get(k, 0),
                disk_rows=disk_parts.get(k),
                catalog_present=k in catalog_parts,
                disk_present=k in disk_parts,
            )
            for k in keys
        )
        problems = tuple(p.problem for p in partitions if not p.consistent)
        return RecoveryReport(
            session_id=sid,
            trading_date=d,
            session_present=True,
            session_ended=session["ended_ts"] is not None,
            open_gap_count=len(open_gaps),
            open_gap_kinds=kinds,
            total_open_gap_ms=total_ms,
            partitions=partitions,
            resume_safe=not problems,
            notes=notes,
        )

    def _ensure_catalog(self) -> RecorderCatalog:
        if self._catalog is None:
            self._catalog = RecorderCatalog.open(self.db_path)
        return self._catalog

    def _ensure_store(self) -> ParquetTickStore:
        if self._store is None:
            self._store = ParquetTickStore(self.raw_root)
        return self._store

    def close(self) -> None:
        if self._catalog is not None:
            self._catalog.close()
            self._catalog = None


def newest_gap_start(catalog: RecorderCatalog, session_id: str) -> datetime | None:
    rows = catalog.gaps(session_id)
    starts = [str(r["start_ts"]) for r in rows]
    if not starts:
        return None
    return datetime.fromisoformat(max(starts))


def stale_session_warnings(report: RecoveryReport, now: datetime | None = None) -> tuple[str, ...]:
    """Warn when a session looks abandoned."""
    now = now or utc_now()
    if not report.session_present or report.session_ended:
        return ()
    if report.open_gap_count:
        return (f"session {report.session_id} never recorded an end; gaps remain open",)
    return ()
