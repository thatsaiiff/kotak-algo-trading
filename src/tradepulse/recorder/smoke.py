"""Controlled smoke test: a deliberately limited live market-data session.

Market data only. No orders. No order credentials. Nothing here can reach an order
path: the SDK client is wrapped in `MarketDataOnly` before use.

Deliberately narrow by default. The full ATM +/-2 universe is NOT subscribed unless it
is asked for explicitly, because a smoke test exists to prove the plumbing, not to
collect a session's worth of data.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from tradepulse.domain.clock import utc_now
from tradepulse.domain.enums import Underlying, UnderlyingEnablement
from tradepulse.recorder.catalog import RecorderCatalog
from tradepulse.recorder.identity import index_identity
from tradepulse.recorder.models import FeedLevel
from tradepulse.recorder.recorder import Recorder, ShutdownReport
from tradepulse.recorder.store import ParquetTickStore

DEFAULT_DURATION_SECONDS = 300
DEFAULT_UNDERLYINGS: tuple[Underlying, ...] = (Underlying.NIFTY, Underlying.BANKNIFTY)

INDEX_TOKENS: dict[Underlying, tuple[str, str]] = {
    # exchange segment, the index name the feed accepts as a token
    Underlying.NIFTY: ("nse_cm", "Nifty 50"),
    Underlying.BANKNIFTY: ("nse_cm", "Nifty Bank"),
    Underlying.SENSEX: ("bse_cm", "SENSEX"),
}


class SmokeTestRefusedError(RuntimeError):
    """Raised when the smoke test is attempted without explicit confirmation."""


class SmokeConfigurationError(ValueError):
    """Raised for an unusable smoke-test configuration."""


@dataclass(frozen=True, slots=True)
class SmokeConfig:
    """Everything the smoke test needs, and nothing it does not."""

    duration_seconds: int = DEFAULT_DURATION_SECONDS
    underlyings: tuple[Underlying, ...] = DEFAULT_UNDERLYINGS
    include_options: bool = False
    option_underlyings: tuple[Underlying, ...] = ()
    option_expiries: tuple[date, ...] = ()
    option_strikes: tuple[float, ...] = ()
    db_path: Path = Path("data/recorder.db")
    raw_root: Path = Path("data/raw")
    trading_date: date = field(default_factory=date.today)
    confirm_live_connection: bool = False
    flush_every: int = 200
    session_id: str | None = None

    def __post_init__(self) -> None:
        if self.duration_seconds <= 0:
            raise SmokeConfigurationError("duration_seconds must be positive")
        if not self.underlyings:
            raise SmokeConfigurationError("at least one underlying is required")
        if self.include_options:
            if not self.option_underlyings:
                raise SmokeConfigurationError(
                    "include_options requires explicit option_underlyings"
                )
            if not self.option_expiries:
                raise SmokeConfigurationError("include_options requires explicit option_expiries")
            if not self.option_strikes:
                raise SmokeConfigurationError(
                    "include_options requires explicit option_strikes; the ATM +/-2 "
                    "universe is never subscribed implicitly"
                )
        if not self.confirm_live_connection:
            raise SmokeTestRefusedError(
                "refusing to open a network connection without "
                "--confirm-live-connection. The smoke test reaches Kotak's live feed."
            )

    @property
    def effective_session_id(self) -> str:
        return self.session_id or f"smoke-{self.trading_date.isoformat()}-{id(self) & 0xFFFF:04x}"

    def requested_subscription_count(self) -> int:
        """Instruments this configuration would subscribe, for the pre-flight check."""
        n = len(self.underlyings)
        if self.include_options:
            n += (
                len(self.option_underlyings)
                * len(self.option_expiries)
                * len(self.option_strikes)
                * 2
            )
        return n


@dataclass(slots=True)
class SmokePreflight:
    """What the operator is about to do, stated before anything connects."""

    session_id: str
    trading_date: str
    duration_seconds: int
    underlyings: tuple[str, ...]
    include_options: bool
    instruments: tuple[str, ...]
    db_path: str
    raw_root: str
    subscription_count: int

    def render(self) -> str:
        lines = [
            "SMOKE TEST PRE-FLIGHT (market data only, no orders)",
            f"  session          : {self.session_id}",
            f"  trading date     : {self.trading_date}",
            f"  duration         : {self.duration_seconds}s",
            f"  underlyings      : {', '.join(self.underlyings) or '-'}",
            f"  options included : {'yes' if self.include_options else 'no'}",
            f"  instruments      : {len(self.instruments)}",
        ]
        for key in self.instruments:
            lines.append(f"      - {key}")
        lines += [
            f"  sqlite           : {self.db_path}",
            f"  raw parquet      : {self.raw_root}",
            "",
            "Order execution is unreachable from this process.",
            "Proceed?",
        ]
        return "\n".join(lines)


def build_preflight(config: SmokeConfig, instruments: Sequence[str]) -> SmokePreflight:
    return SmokePreflight(
        session_id=config.effective_session_id,
        trading_date=config.trading_date.isoformat(),
        duration_seconds=config.duration_seconds,
        underlyings=tuple(u.value for u in config.underlyings),
        include_options=config.include_options,
        instruments=tuple(instruments),
        db_path=str(config.db_path),
        raw_root=str(config.raw_root),
        subscription_count=config.requested_subscription_count(),
    )


def build_recorder(config: SmokeConfig, session_id: str | None = None) -> Recorder:
    """Create the catalog, store, and recorder, and register the index identities.

    Only identities are registered here. Subscriptions are sent by the session runner
    after the connection is up, so nothing is requested against a socket that is not
    yet open.
    """
    sid = session_id or config.effective_session_id
    catalog = RecorderCatalog.open(config.db_path)
    catalog.start_session(
        sid,
        config.trading_date,
        utc_now(),
        [u.value for u in config.underlyings],
        config_summary(config),
        str(config.raw_root),
    )
    store = ParquetTickStore(config.raw_root, flush_every=config.flush_every)
    recorder = Recorder(
        session_id=sid,
        trading_date=config.trading_date,
        catalog=catalog,
        store=store,
        store_root=str(config.raw_root),
    )
    for underlying in config.underlyings:
        segment, name = INDEX_TOKENS[underlying]
        recorder.register_instrument(index_identity(underlying, segment, name, name))
    return recorder


def config_summary(config: SmokeConfig) -> str:
    import json

    return json.dumps(
        {
            "kind": "smoke",
            "duration_seconds": config.duration_seconds,
            "underlyings": [u.value for u in config.underlyings],
            "include_options": config.include_options,
            "option_underlyings": [u.value for u in config.option_underlyings],
            "option_expiries": [d.isoformat() for d in config.option_expiries],
            "option_strikes": list(config.option_strikes),
            "flush_every": config.flush_every,
        },
        sort_keys=True,
    )


def index_subscription_tokens(config: SmokeConfig) -> list[tuple[str, str]]:
    return [INDEX_TOKENS[u] for u in config.underlyings]


def render_health(recorder: Recorder, now: datetime | None = None) -> str:
    """Live health display.

    Every line is derived from recorded state. Nothing is estimated, and a metric with
    no observation says so rather than showing a zero.
    """
    from tradepulse.recorder.recorder import HealthSnapshot

    now = now or utc_now()
    snap: HealthSnapshot = recorder.health_snapshot()

    lines = [
        "-" * 72,
        f"RECORDER HEALTH  session={snap.session_id}  {now.isoformat(timespec='seconds')}",
        f"  connection      : {snap.connection_state}",
        f"  session open    : {snap.session_open}",
        f"  elapsed         : {_elapsed(recorder.health.started_ts, now)}",
        f"  msgs received   : {snap.messages_received}",
        f"  msgs persisted  : {snap.messages_persisted}",
        f"  duplicates      : {snap.duplicate_messages}",
        f"  malformed       : {snap.malformed_messages}",
        f"  status events   : {snap.status_messages}",
        f"  subs req/ack    : {snap.subscriptions_requested}/{snap.subscriptions_acknowledged}",
        f"  subs streaming  : {snap.subscriptions_streaming}",
        f"  subs missing    : {len(snap.subscriptions_missing)}",
        f"  gaps            : {snap.gap_count} ({snap.total_gap_ms:.0f} ms)",
        f"  reconnects      : {snap.reconnects}  resubscribed: {snap.resubscribed}",
        f"  last message    : {_ts(snap.last_message_ts, 'milliseconds')}",
    ]

    if snap.last_disconnect_ts is not None:
        lines.append(
            f"  last disconnect : {snap.last_disconnect_ts.isoformat(timespec='milliseconds')}"
        )
    if snap.last_reconnect_ts is not None:
        lines.append(
            f"  last reconnect  : {snap.last_reconnect_ts.isoformat(timespec='milliseconds')}"
        )

    if snap.subscriptions_missing:
        lines.append("  MISSING SUBS    : " + ", ".join(snap.subscriptions_missing))
    if snap.open_gap_kinds:
        lines.append("  OPEN GAPS       : " + ", ".join(snap.open_gap_kinds))
    if snap.session_violations:
        lines.append(f"  SESSION VIOL.   : {snap.session_violations} update(s) outside the session")

    if snap.skew_observed:
        lines.append(
            f"  clock skew      : n={snap.skew.count} min={snap.skew.min_ms:.0f}ms "
            f"mean={snap.skew.mean_ms:.0f}ms max={snap.skew.max_ms:.0f}ms"
        )
    else:
        lines.append("  clock skew      : no observation with both timestamps yet")
    lines.append(
        f"  exch-ts coverage: {snap.exchange_ts_coverage * 100:.1f}%   "
        f"absent: {snap.exchange_ts_absent}"
    )

    if snap.ack_latency.count:
        lines.append(
            f"  ack latency     : n={snap.ack_latency.count} "
            f"mean={snap.ack_latency.mean_ms:.0f}ms max={snap.ack_latency.max_ms:.0f}ms"
        )

    lines.append(
        f"  disk            : {snap.partitions_on_disk} partition(s), "
        f"{snap.rows_on_disk} row(s) on disk, {snap.bytes_on_disk / 1024:.1f} KiB"
    )

    lines.append("  latest quotes:")
    if not snap.latest_quotes:
        lines.append("      (none received yet)")
    for key, q in snap.latest_quotes:
        lines.append(
            f"      {key:<36} ltp={_num(q.last_traded_price):<10} "
            f"bid={_num(q.bid):<10} ask={_num(q.ask):<10} spread={_num(q.spread):<8} "
            f"ts_q={q.timestamp_quality}"
        )

    lines.append("  per-instrument  :")
    for key, count in snap.per_instrument:
        lines.append(f"      {key:<36} {count}")
    return "\n".join(lines)


def _ts(value: datetime | None, precision: str) -> str:
    if value is None:
        return "none yet"
    return value.isoformat(timespec=precision)


def _num(value: float | None) -> str:
    return "n/a" if value is None else f"{value:g}"


def _elapsed(started: datetime | None, now: datetime) -> str:
    if started is None:
        return "n/a"
    seconds = (now - started).total_seconds()
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def render_shutdown(report: ShutdownReport) -> str:
    lines = [
        "-" * 68,
        f"SHUTDOWN  session={report.session_id}",
    ]
    for step in report.steps:
        lines.append(f"  {step}")
    lines.append(
        f"  partitions catalog/disk : {report.partitions_expected}/{report.partitions_on_disk}"
    )
    lines.append(f"  rows catalog/disk       : {report.rows_persisted}/{report.rows_on_disk}")
    lines.append(f"  open gaps at exit       : {report.open_gaps_at_exit}")
    if report.verified:
        lines.append("  RESULT: verified")
    else:
        lines.append("  RESULT: PROBLEMS FOUND")
        for problem in report.problems():
            lines.append(f"    - {problem}")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_DURATION_SECONDS",
    "DEFAULT_UNDERLYINGS",
    "FeedLevel",
    "SmokeConfig",
    "SmokeConfigurationError",
    "SmokePreflight",
    "SmokeTestRefusedError",
    "UnderlyingEnablement",
    "build_preflight",
    "build_recorder",
    "index_subscription_tokens",
    "render_health",
    "render_shutdown",
]
