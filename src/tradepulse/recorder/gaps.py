"""Gap tracking.

Every category of missing data becomes a persisted GapRecord. Nothing is ever
interpolated, and a missing interval never silently becomes a flat candle.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from tradepulse.domain.clock import to_utc
from tradepulse.recorder.models import GapKind, GapRecord


@dataclass(slots=True)
class GapTracker:
    """Tracks gaps by category and instrument.

    Connection-level gaps carry a NULL instrument_key so they apply to the whole
    session; instrument-level gaps narrow the blast radius when only one contract went
    quiet.
    """

    session_id: str
    _next_id: int = 1
    _open: dict[tuple[GapKind, str | None], GapRecord] = field(default_factory=dict)
    _closed: list[GapRecord] = field(default_factory=list)
    recorded: list[GapRecord] = field(default_factory=list)
    """Gaps that still need writing to the catalog. Drained by the recorder."""

    def _new_id(self, kind: GapKind) -> str:
        gid = f"{kind.value}-{self._next_id:06d}"
        self._next_id += 1
        return gid

    def open(
        self,
        kind: GapKind,
        ts: datetime,
        instrument_key: str | None = None,
        exchange_segment: str | None = None,
        detail: str = "",
    ) -> GapRecord:
        key = (kind, instrument_key)
        existing = self._open.get(key)
        if existing is not None:
            return existing
        record = GapRecord(
            gap_id=self._new_id(kind),
            kind=kind,
            start_ts=to_utc(ts),
            end_ts=None,
            instrument_key=instrument_key,
            exchange_segment=exchange_segment,
            detail=detail,
            session_id=self.session_id,
        )
        self._open[key] = record
        return record

    def close(
        self, kind: GapKind, ts: datetime, instrument_key: str | None = None
    ) -> GapRecord | None:
        key = (kind, instrument_key)
        record = self._open.pop(key, None)
        if record is None:
            return None
        closed = GapRecord(
            gap_id=record.gap_id,
            kind=record.kind,
            start_ts=record.start_ts,
            end_ts=to_utc(ts),
            instrument_key=record.instrument_key,
            exchange_segment=record.exchange_segment,
            detail=record.detail,
            session_id=record.session_id,
        )
        self._closed.append(closed)
        return closed

    def record(self, gap: GapRecord) -> None:
        """Queue a gap for persistence. Used when a gap closes after being opened."""
        self.recorded.append(gap)

    def drain_recorded(self) -> tuple[GapRecord, ...]:
        out = tuple(self.recorded)
        self.recorded.clear()
        return out

    def is_open(self, kind: GapKind, instrument_key: str | None = None) -> bool:
        return (kind, instrument_key) in self._open

    def open_gaps(self) -> tuple[GapRecord, ...]:
        return tuple(self._open.values())

    def closed_gaps(self) -> tuple[GapRecord, ...]:
        return tuple(self._closed)

    def all_gaps(self) -> tuple[GapRecord, ...]:
        return (*self._closed, *self._open.values())

    def total_gap_ms(self) -> float:
        return sum(g.duration_ms or 0.0 for g in self.all_gaps())

    def restore(self, records: Iterable[GapRecord]) -> None:
        """Reopen gaps that were still open when a previous run ended.

        A crash mid-outage must not lose the fact that data was missing.
        """
        for r in records:
            if not r.is_open:
                continue
            self._open[(r.kind, r.instrument_key)] = r
            try:
                ordinal = int(r.gap_id.rsplit("-", 1)[1])
            except IndexError, ValueError:
                continue
            self._next_id = max(self._next_id, ordinal + 1)


def connection_gap(
    session_id: str, disconnected_at: datetime, reconnected_at: datetime, detail: str = ""
) -> GapRecord:
    """A full-session gap covering an entire disconnect window."""
    return GapRecord(
        gap_id=f"{GapKind.RECONNECT_WINDOW.value}-{session_id}",
        kind=GapKind.RECONNECT_WINDOW,
        start_ts=to_utc(disconnected_at),
        end_ts=to_utc(reconnected_at),
        instrument_key=None,
        detail=detail or "ticks during the outage are not replayed by the feed",
        session_id=session_id,
    )


def overlaps(gap: GapRecord, start: datetime, end: datetime) -> bool:
    """Whether a gap intersects the half-open window [start, end)."""
    gs = to_utc(gap.start_ts)
    ge = to_utc(gap.end_ts) if gap.end_ts is not None else None
    if ge is not None and ge <= start:
        return False
    return gs < end


def instrument_matches(gap: GapRecord, instrument_key: str | None) -> bool:
    """A NULL instrument_key means the gap applies session-wide."""
    return gap.instrument_key is None or gap.instrument_key == instrument_key


def relevant(
    gaps: Iterable[GapRecord],
    instrument_key: str | None,
    start: datetime,
    end: datetime,
) -> tuple[GapRecord, ...]:
    return tuple(
        g for g in gaps if instrument_matches(g, instrument_key) and overlaps(g, start, end)
    )


def expected_intervals(start: datetime, end: datetime, interval_seconds: int) -> list[datetime]:
    """Bucket boundaries in [start, end) at the given interval."""
    out: list[datetime] = []
    cur = start
    while cur < end:
        out.append(cur)
        cur = cur + timedelta(seconds=interval_seconds)
    return out


@dataclass(slots=True)
class StaleInstrumentDetector:
    """Flags instruments that stop sending updates while the session is open.

    Throttled on purpose: a quiet contract is normal, an entirely silent one is a
    subscription problem. Uses receive timestamps because that is all an index
    contract has.
    """

    stale_after_seconds: int
    last_seen: dict[str, datetime] = field(default_factory=dict)
    expected_since: dict[str, datetime] = field(default_factory=dict)

    def observe(self, instrument_key: str, ts: datetime) -> None:
        self.last_seen[instrument_key] = to_utc(ts)

    def expect(self, instrument_key: str, since: datetime) -> None:
        """An instrument is expected to stream from the moment its subscription was sent."""
        self.expected_since.setdefault(instrument_key, to_utc(since))

    def forget(self, instrument_key: str) -> None:
        self.last_seen.pop(instrument_key, None)
        self.expected_since.pop(instrument_key, None)

    def stale(self, now: datetime, instrument_keys: Iterable[str]) -> tuple[str, ...]:
        """Instruments that have gone quiet for longer than the threshold.

        An instrument that was subscribed but has never sent anything counts as stale
        once the threshold has elapsed since the subscription request: silence for the
        whole session is a gap, not an absence of data.
        """
        now_utc = to_utc(now)
        out: list[str] = []
        for key in instrument_keys:
            last = self.last_seen.get(key)
            reference = last or self.expected_since.get(key)
            if reference is None:
                continue
            if (now_utc - reference).total_seconds() > self.stale_after_seconds:
                out.append(key)
        return tuple(out)
