"""Raw tick persistence.

Raw updates are the source of truth and are stored as Parquet, partitioned by
trading date and instrument. Candles are derived later by the resampling layer, so a
change to a bucketing rule never requires re-recording.

The original feed payload is preserved as JSON where available, for forensics.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from tradepulse.recorder.models import FeedLevel, RawTick, RecorderSource, TimestampQuality

SCHEMA: dict[str, str] = {
    "receive_ts": "timestamp[us, tz=UTC]",
    "receive_ts_epoch_us": "int64",
    "exchange_ts": "timestamp[us, tz=UTC]",
    "exchange_ts_epoch_us": "int64",
    "timestamp_quality": "string",
    "timestamp_skew_ms": "float64",
    "instrument_key": "string",
    "exchange_segment": "string",
    "instrument_token": "string",
    "trading_symbol": "string",
    "underlying": "string",
    "contract_id": "string",
    "expiry": "date32",
    "dte": "int16",
    "expiry_kind": "string",
    "strike": "float64",
    "option_type": "string",
    "last_traded_price": "float64",
    "bid": "float64",
    "ask": "float64",
    "bid_qty": "float64",
    "ask_qty": "float64",
    "depth_levels": "int16",
    "volume_traded_today": "float64",
    "last_trade_qty": "float64",
    "open_interest": "float64",
    "total_buy_quantity": "float64",
    "total_sell_quantity": "float64",
    "market_lot": "int32",
    "precision": "int16",
    "level": "string",
    "message_type": "string",
    "source": "string",
    "trading_date": "string",
    "seq": "int64",
    "raw_payload": "string",
}

TICK_COLUMNS: tuple[str, ...] = tuple(SCHEMA)

_US = "timestamp[us, tz=UTC]"


def arrow_schema() -> Any:
    """Build the pyarrow schema.

    pyarrow cannot parse these type strings reliably (it lowercases them before parsing,
    which breaks the comma-space form), so the types are constructed directly.
    """
    import pyarrow as pa

    simple = {
        "int64": pa.int64(),
        "int32": pa.int32(),
        "int16": pa.int16(),
        "float64": pa.float64(),
        "string": pa.string(),
        "date32": pa.date32(),
    }
    fields: list[tuple[str, Any]] = []
    for name, spec in SCHEMA.items():
        if spec == _US:
            fields.append((name, pa.timestamp("us", tz="UTC")))
        else:
            fields.append((name, simple[spec]))
    return pa.schema(fields)


def epoch_us(ts: Any) -> int | None:
    if ts is None:
        return None
    return int(ts.timestamp() * 1_000_000)


def tick_to_row(tick: RawTick) -> dict[str, Any]:
    return {
        "receive_ts": tick.receive_ts,
        "receive_ts_epoch_us": epoch_us(tick.receive_ts),
        "exchange_ts": tick.exchange_ts,
        "exchange_ts_epoch_us": epoch_us(tick.exchange_ts),
        "timestamp_quality": str(tick.timestamp_quality),
        "timestamp_skew_ms": tick.timestamp_skew_ms,
        "instrument_key": tick.instrument_key,
        "exchange_segment": tick.exchange_segment,
        "instrument_token": tick.instrument_token,
        "trading_symbol": tick.trading_symbol,
        "underlying": tick.underlying,
        "contract_id": tick.contract_id,
        "expiry": tick.expiry,
        "dte": tick.dte,
        "expiry_kind": tick.expiry_kind,
        "strike": tick.strike,
        "option_type": tick.option_type,
        "last_traded_price": tick.last_traded_price,
        "bid": tick.bid,
        "ask": tick.ask,
        "bid_qty": tick.bid_qty,
        "ask_qty": tick.ask_qty,
        "depth_levels": tick.depth_levels,
        "volume_traded_today": tick.volume_traded_today,
        "last_trade_qty": tick.last_trade_qty,
        "open_interest": tick.open_interest,
        "total_buy_quantity": tick.total_buy_quantity,
        "total_sell_quantity": tick.total_sell_quantity,
        "market_lot": tick.market_lot,
        "precision": tick.precision,
        "level": str(tick.level),
        "message_type": tick.message_type,
        "source": str(tick.source),
        "trading_date": tick.trading_date,
        "seq": tick.seq,
        "raw_payload": tick.raw_payload,
    }


def row_to_tick(row: dict[str, Any]) -> RawTick:
    return RawTick(
        receive_ts=row["receive_ts"],
        instrument_key=row["instrument_key"],
        exchange_segment=row["exchange_segment"],
        instrument_token=row["instrument_token"],
        level=FeedLevel(row["level"]),
        message_type=row["message_type"],
        source=RecorderSource(row["source"]),
        trading_symbol=row["trading_symbol"],
        underlying=row["underlying"],
        contract_id=row["contract_id"],
        expiry=row["expiry"],
        dte=row["dte"],
        expiry_kind=row["expiry_kind"],
        strike=row["strike"],
        option_type=row["option_type"],
        last_traded_price=row["last_traded_price"],
        bid=row["bid"],
        ask=row["ask"],
        bid_qty=row["bid_qty"],
        ask_qty=row["ask_qty"],
        depth_levels=row["depth_levels"],
        volume_traded_today=row["volume_traded_today"],
        last_trade_qty=row["last_trade_qty"],
        open_interest=row["open_interest"],
        total_buy_quantity=row["total_buy_quantity"],
        total_sell_quantity=row["total_sell_quantity"],
        market_lot=row["market_lot"],
        precision=row["precision"],
        exchange_ts=row["exchange_ts"],
        timestamp_quality=TimestampQuality(row["timestamp_quality"]),
        timestamp_skew_ms=row["timestamp_skew_ms"],
        trading_date=row["trading_date"],
        seq=row["seq"],
        raw_payload=row["raw_payload"],
    )


class TickStore(Protocol):
    def append(self, ticks: Iterable[RawTick]) -> int: ...

    def read(
        self, trading_date: str, instrument_key: str | None = None
    ) -> Iterator[dict[str, Any]]: ...

    def flush(self) -> int: ...

    def close(self) -> None: ...

    def count(self) -> int: ...


class ParquetTickStore:
    """Append-only Parquet store.

    Each flush writes a NEW immutable segment file rather than appending into an open
    file. Parquet has no append primitive: reopening a writer over an existing path
    silently overwrites it, which would destroy everything captured before a restart.
    Segments are numbered per (trading_date, instrument_key) and numbered on disk at
    construction, so a restart continues the sequence instead of clobbering it.

    Readers glob the whole segment directory, so a day's raw updates are always
    readable regardless of how many flushes produced them.
    """

    def __init__(
        self, root: Path | str, *, flush_every: int = 500, compression: str = "zstd"
    ) -> None:
        self.root = Path(root)
        self.flush_every = flush_every
        self.compression = compression
        self._buffers: dict[str, list[dict[str, Any]]] = {}
        self._next_segment: dict[str, int] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._written: list[dict[str, Any]] = []

    def _dir_for(self, tick: RawTick) -> Path:
        safe = tick.instrument_key.replace("|", "_")
        return self.root / tick.trading_date / safe

    def _instrument_dir(self, trading_date: str, instrument_key: str) -> Path:
        return self.root / trading_date / instrument_key.replace("|", "_")

    def _segment_path(self, directory: Path, index: int) -> Path:
        return directory / f"part-{index:06d}.parquet"

    def _next_index(self, directory: Path) -> int:
        existing = sorted(directory.glob("part-*.parquet")) if directory.exists() else []
        return len(existing)

    def append(self, ticks: Iterable[RawTick]) -> int:
        n = 0
        for tick in ticks:
            directory = self._dir_for(tick)
            key = str(directory)
            if key not in self._buffers:
                self._buffers[key] = []
                self._next_segment[key] = self._next_index(directory)
                self._stats[key] = {
                    "instrument_key": tick.instrument_key,
                    "trading_date": tick.trading_date,
                    "rows": 0,
                    "first_ts": None,
                    "last_ts": None,
                    "byte_size": 0,
                }
            self._buffers[key].append(tick_to_row(tick))
            n += 1
            if len(self._buffers[key]) >= self.flush_every:
                self._write_buffer(key)
        return n

    def _write_buffer(self, key: str) -> int:
        buf = self._buffers.get(key)
        if not buf:
            return 0
        import pyarrow as pa
        import pyarrow.parquet as pq

        directory = Path(key)
        directory.mkdir(parents=True, exist_ok=True)
        index = self._next_segment.get(key, self._next_index(directory))
        path = self._segment_path(directory, index)

        columns = {name: [row.get(name) for row in buf] for name in SCHEMA}
        table = pa.Table.from_pydict(columns, schema=arrow_schema())
        pq.write_table(table, path, compression=self.compression)

        self._next_segment[key] = index + 1
        stats = self._stats[key]
        stats["rows"] += len(buf)
        stats["first_ts"] = stats["first_ts"] or buf[0]["receive_ts"].isoformat()
        stats["last_ts"] = buf[-1]["receive_ts"].isoformat()
        stats["byte_size"] = int(stats["byte_size"]) + path.stat().st_size
        self._written.append(
            {
                "partition_path": str(path),
                "instrument_key": stats["instrument_key"],
                "trading_date": stats["trading_date"],
                "rows": len(buf),
                "first_ts": buf[0]["receive_ts"].isoformat(),
                "last_ts": buf[-1]["receive_ts"].isoformat(),
                "byte_size": path.stat().st_size,
            }
        )
        self._buffers[key] = []
        return len(buf)

    def flush(self) -> int:
        return sum(self._write_buffer(key) for key in list(self._buffers))

    def close(self) -> None:
        self.flush()

    def partition_stats(self) -> list[dict[str, Any]]:
        """Cumulative stats per instrument, read back from the files on disk.

        Reflects every segment, not only the ones written by this process, so a restart
        reports the true state of the dataset.
        """
        import pyarrow.parquet as pq

        out: list[dict[str, Any]] = []
        for trading_dir in sorted(p for p in self.root.glob("*") if p.is_dir()):
            for inst_dir in sorted(p for p in trading_dir.iterdir() if p.is_dir()):
                rows = 0
                first: str | None = None
                last: str | None = None
                size = 0
                instrument_key = None
                for segment in sorted(inst_dir.glob("part-*.parquet")):
                    meta = pq.ParquetFile(segment).metadata
                    rows += meta.num_rows
                    size += segment.stat().st_size
                    bounds = self._segment_bounds(segment)
                    if instrument_key is None:
                        instrument_key = self._segment_field(segment, "instrument_key")
                    if first is None:
                        first = bounds[0]
                    last = bounds[1]
                if rows == 0 or instrument_key is None:
                    continue
                out.append(
                    {
                        "partition_path": str(inst_dir),
                        "instrument_key": instrument_key,
                        "trading_date": trading_dir.name,
                        "rows": rows,
                        "first_ts": first,
                        "last_ts": last,
                        "byte_size": size,
                    }
                )
        return out

    def _segment_field(self, segment: Path, column: str) -> str | None:
        import pyarrow.parquet as pq

        table = pq.read_table(segment, columns=[column])
        values = [v for v in table.column(column).to_pylist() if v is not None]
        return values[0] if values else None

    def _segment_bounds(self, segment: Path) -> tuple[str, str]:
        import pyarrow.parquet as pq

        table = pq.read_table(segment, columns=["receive_ts"])
        column = table.column("receive_ts").to_pylist()
        return column[0].isoformat(), column[-1].isoformat()

    def read(
        self, trading_date: str, instrument_key: str | None = None
    ) -> Iterator[dict[str, Any]]:
        import pyarrow.parquet as pq

        base = self.root / trading_date
        if instrument_key is not None:
            directories = [self._instrument_dir(trading_date, instrument_key)]
        else:
            directories = sorted(p for p in base.iterdir() if p.is_dir()) if base.exists() else []
        for directory in directories:
            for segment in sorted(directory.glob("part-*.parquet")):
                for row in pq.read_table(segment).to_pylist():
                    if instrument_key is not None and row["instrument_key"] != instrument_key:
                        continue
                    yield row

    def count(self, trading_date: str | None = None) -> int:
        import pyarrow.parquet as pq

        # segment layout is <root>/<date>/<instrument>/part-*.parquet
        if trading_date is not None:
            root = self.root / trading_date
            pattern = "*/part-*.parquet"
        else:
            root = self.root
            pattern = "*/*/part-*.parquet"
        if not root.exists():
            return 0
        return sum(pq.ParquetFile(p).metadata.num_rows for p in sorted(root.glob(pattern)))


class NullTickStore:
    """Counts without writing, so a dry run can never be mistaken for data."""

    def __init__(self) -> None:
        self.n = 0
        self.ticks: list[RawTick] = []

    def append(self, ticks: Iterable[RawTick]) -> int:
        items = list(ticks)
        self.ticks.extend(items)
        self.n += len(items)
        return len(items)

    def read(
        self, trading_date: str, instrument_key: str | None = None
    ) -> Iterator[dict[str, Any]]:
        del trading_date, instrument_key
        return iter(tick_to_row(t) for t in self.ticks)

    def flush(self) -> int:
        return 0

    def close(self) -> None:
        return None

    def partition_stats(self) -> list[dict[str, Any]]:
        return []

    def count(self, trading_date: str | None = None) -> int:
        del trading_date
        return self.n


def read_ticks(
    root: Path | str, trading_date: date | str, instrument_key: str | None = None
) -> tuple[RawTick, ...]:
    d = trading_date.isoformat() if isinstance(trading_date, date) else str(trading_date)
    store = ParquetTickStore(root)
    rows = list(store.read(d, instrument_key))
    rows.sort(key=lambda r: (r["receive_ts"], r["seq"]))
    return tuple(row_to_tick(r) for r in rows)


def dump_payload(payload: dict[str, Any] | None) -> str | None:
    if payload is None:
        return None
    try:
        return json.dumps(payload, default=str, sort_keys=True)
    except TypeError, ValueError:
        return json.dumps({"_unserialisable": repr(payload)})
