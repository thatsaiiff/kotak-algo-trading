"""Recorder orchestration.

Transport-agnostic: the core is driven by normalised FeedMessage objects, so it runs
identically against the live SFeed adapter or a scripted offline source. No network
call exists anywhere in this module, and no order API is referenced.

Strategy rules are untouched here. This is capture only.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime

from tradepulse.domain.clock import session_date, to_utc, utc_now
from tradepulse.recorder import gaps as gapmod
from tradepulse.recorder.atm import AtmRoller, ChainSnapshot
from tradepulse.recorder.catalog import RecorderCatalog
from tradepulse.recorder.gaps import GapTracker, StaleInstrumentDetector
from tradepulse.recorder.identity import InstrumentIdentity
from tradepulse.recorder.lifecycle import SessionLifecycle, SubscriptionLifecycle
from tradepulse.recorder.models import (
    DepthRow,
    FeedLevel,
    FeedMessage,
    GapKind,
    GapRecord,
    RawTick,
    RecorderHealth,
    RecorderSource,
    StatusEvent,
    SubscriptionRecord,
    TimestampQuality,
)
from tradepulse.recorder.status import SessionStatusTracker
from tradepulse.recorder.store import TickStore, dump_payload

ACCEPTED_LEVELS = (FeedLevel.TOUCHLINE, FeedLevel.DEPTH, FeedLevel.FULL_DEPTH, FeedLevel.INDEX)

# Malformed-packet diagnostics are kept in memory for post-mortem only. A live run can
# reject thousands of packets, so the sample is bounded; RecorderHealth.malformed_messages
# remains the authoritative count.
MALFORMED_DIAGNOSTIC_LIMIT = 200


class OutOfOrderTickError(ValueError):
    """Raised when a tick arrives before an earlier one for the same instrument."""


@dataclass(frozen=True, slots=True)
class ReconnectPlan:
    """Outcome of a reconnect: what to re-subscribe and what was permanently lost."""

    session_id: str
    disconnected_at: datetime
    reconnected_at: datetime
    gap_id: str
    duration_ms: float
    resubscribe: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LatestQuote:
    """Most recent price observation per instrument, for the live display."""

    instrument_key: str
    last_traded_price: float | None
    bid: float | None
    ask: float | None
    receive_ts: datetime
    exchange_ts: datetime | None
    timestamp_quality: TimestampQuality

    @property
    def spread(self) -> float | None:
        if self.bid is None or self.ask is None:
            return None
        return self.ask - self.bid


@dataclass(frozen=True, slots=True)
class SkewStats:
    count: int
    min_ms: float | None
    mean_ms: float | None
    max_ms: float | None


@dataclass(frozen=True, slots=True)
class HealthSnapshot:
    """Typed view of recorder health, for display and assertions.

    `health_metrics()` returns the dict that gets persisted; this is what the live
    display reads, so the UI never has to index an untyped mapping.
    """

    session_id: str
    connection_state: str
    session_open: bool
    session_violations: int
    messages_received: int
    messages_persisted: int
    duplicate_messages: int
    malformed_messages: int
    status_messages: int
    reconnects: int
    connects: int
    disconnects: int
    resubscribed: int
    subscription_acks: int
    subscription_ack_timeouts: int
    subscriptions_requested: int
    subscriptions_acknowledged: int
    subscriptions_streaming: int
    subscriptions_missing: tuple[str, ...]
    gap_count: int
    total_gap_ms: float
    open_gap_kinds: tuple[str, ...]
    last_message_ts: datetime | None
    last_disconnect_ts: datetime | None
    last_reconnect_ts: datetime | None
    exchange_ts_coverage: float
    exchange_ts_absent: int
    skew: SkewStats
    ack_latency: SkewStats
    per_instrument: tuple[tuple[str, int], ...]
    latest_quotes: tuple[tuple[str, LatestQuote], ...]
    partitions_on_disk: int
    rows_on_disk: int
    bytes_on_disk: int

    @property
    def skew_observed(self) -> bool:
        return self.skew.count > 0


@dataclass(frozen=True, slots=True)
class ShutdownReport:
    """Evidence that a clean shutdown completed every promised step."""

    session_id: str
    steps: tuple[str, ...]
    open_gaps_at_exit: int
    partitions_expected: int
    partitions_on_disk: int
    rows_persisted: int
    rows_on_disk: int
    committed: bool

    @property
    def verified(self) -> bool:
        return (
            self.open_gaps_at_exit == 0
            and self.partitions_expected == self.partitions_on_disk
            and self.rows_persisted == self.rows_on_disk
            and self.committed
        )

    def problems(self) -> tuple[str, ...]:
        out: list[str] = []
        if self.open_gaps_at_exit:
            out.append(f"{self.open_gaps_at_exit} gap(s) still open at exit")
        if self.partitions_expected != self.partitions_on_disk:
            out.append(
                f"partition count mismatch: catalog={self.partitions_expected} "
                f"disk={self.partitions_on_disk}"
            )
        if self.rows_persisted != self.rows_on_disk:
            out.append(
                f"row count mismatch: catalog={self.rows_persisted} disk={self.rows_on_disk}"
            )
        if not self.committed:
            out.append("sqlite was not committed")
        return tuple(out)


@dataclass(slots=True)
class PendingSubscription:
    instrument_key: str
    exchange_segment: str
    level: FeedLevel
    requested_ts: datetime
    reason: str = "PRE_OPEN"


@dataclass(slots=True)
class Recorder:
    """Captures raw market-data updates and the evidence of what was missed."""

    session_id: str
    trading_date: date
    catalog: RecorderCatalog
    store: TickStore
    store_root: str

    identities: dict[str, InstrumentIdentity] = field(default_factory=dict)
    atm: AtmRoller | None = None
    status: SessionStatusTracker | None = None
    gaps: GapTracker | None = None
    stale: StaleInstrumentDetector = field(
        default_factory=lambda: StaleInstrumentDetector(stale_after_seconds=120)
    )
    health: RecorderHealth = field(default_factory=RecorderHealth)

    pending: dict[str, PendingSubscription] = field(default_factory=dict)
    active: dict[str, FeedLevel] = field(default_factory=dict)
    subscribed: set[str] = field(default_factory=set)
    pending_ticks: list[RawTick] = field(default_factory=list)
    malformed_payloads: list[dict[str, object]] = field(default_factory=list)
    malformed_dropped: int = 0

    session_state: SessionLifecycle | None = None
    subscription_state: SubscriptionLifecycle | None = None
    connection_state: str = "disconnected"
    latest_quotes: dict[str, LatestQuote] = field(default_factory=dict)
    resubscribe_count: int = 0
    shutdown_report: ShutdownReport | None = None

    _seq: dict[str, int] = field(default_factory=dict)
    _requested_ts: dict[str, datetime] = field(default_factory=dict)
    _ack_reason: dict[str, str] = field(default_factory=dict)
    _dedupe: dict[tuple[str, str, str], bool] = field(default_factory=dict)
    _disconnect_ts: datetime | None = None
    _closed: bool = False
    allow_index_ticks: bool = True

    def __post_init__(self) -> None:
        self.atm = AtmRoller(session_id=self.session_id)
        self.status = SessionStatusTracker(session_id=self.session_id)
        self.gaps = GapTracker(session_id=self.session_id)
        self.session_state = SessionLifecycle(status=self.status, gaps=self.gaps)
        self.subscription_state = SubscriptionLifecycle(gaps=self.gaps)

    # -- setup ------------------------------------------------------------

    def register_instrument(self, identity: InstrumentIdentity) -> None:
        self.identities[identity.instrument_key] = identity
        assert self.atm is not None
        self.atm.register(identity)
        row = {
            "instrument_key": identity.instrument_key,
            "exchange_segment": identity.exchange_segment,
            "instrument_token": identity.instrument_token,
            "trading_symbol": identity.trading_symbol,
            "underlying": identity.underlying.value if identity.underlying else None,
            "kind": identity.kind,
            "expiry": identity.expiry.isoformat() if identity.expiry else None,
            "dte_at_listing": identity.dte_on(self.trading_date),
            "expiry_kind": identity.expiry_kind.value if identity.expiry_kind else None,
            "strike": identity.strike,
            "option_type": identity.option_type.value if identity.option_type else None,
            "tick_size": identity.tick_size,
            "lot_size": identity.lot_size,
            "precision": identity.precision,
            "metadata_source": identity.source,
            "first_seen_ts": utc_now().isoformat(),
        }
        self.catalog.upsert_contract(row)

    def request_subscription(
        self,
        instrument_key: str,
        level: FeedLevel,
        reason: str = "PRE_OPEN",
        ts: datetime | None = None,
    ) -> PendingSubscription:
        identity = self.identities[instrument_key]
        now = ts or self._now()
        pending = PendingSubscription(
            instrument_key=instrument_key,
            exchange_segment=identity.exchange_segment,
            level=level,
            requested_ts=now,
            reason=reason,
        )
        self.pending[instrument_key] = pending
        self.active[instrument_key] = level
        self._requested_ts[instrument_key] = now
        self.stale.expect(instrument_key, now)
        if self.subscription_state is not None:
            self.subscription_state.request(instrument_key)
        self.catalog.record_subscription(
            SubscriptionRecord(
                subscription_id=f"{self.session_id}:{instrument_key}",
                session_id=self.session_id,
                instrument_key=instrument_key,
                exchange_segment=identity.exchange_segment,
                level=level,
                requested_ts=now,
                acknowledged_ts=None,
                reason=reason,
            )
        )
        return pending

    def subscription_frame_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self.pending))

    def on_acknowledged(
        self,
        instrument_keys: Iterable[str],
        ts: datetime | None = None,
        reason: str = "ACK",
    ) -> None:
        now = ts or self._now()
        for key in instrument_keys:
            self.pending.pop(key, None)
            self.catalog.acknowledge(key, now)
            self.subscribed.add(key)
            if self.subscription_state is not None:
                self.subscription_state.acknowledge(key, now)
            assert self.gaps is not None
            closed = self.gaps.close(GapKind.SUBSCRIPTION_ACK_WINDOW, now, key)
            if closed is not None:
                self.catalog.record_gap(closed)
            requested = self._requested_ts.get(key, now)
            self.health.observe_ack((now - requested).total_seconds() * 1000.0)
            self._ack_reason[key] = reason
        if not self.pending:
            self.connection_state = "connected"

    def on_ack_timeout(self, instrument_keys: Iterable[str], ts: datetime | None = None) -> None:
        """An unacknowledged subscription means data for that instrument was withheld."""
        now = ts or self._now()
        for key in instrument_keys:
            self.pending.pop(key, None)
            assert self.gaps is not None
            opened = self.gaps.open(
                GapKind.SUBSCRIPTION_ACK_WINDOW,
                now,
                key,
                self.identities[key].exchange_segment if key in self.identities else None,
                "subscribe acknowledgement not received; feed withholds messages until it lands",
            )
            self.catalog.record_gap(opened)
            if self.subscription_state is not None:
                missing = self.subscription_state.declare_missing(
                    key,
                    now,
                    "subscription was never acknowledged; the feed withholds messages "
                    "for this instrument until an ack arrives",
                )
                self.catalog.record_gap(missing)
            self.health.observe_ack_timeout()

    # -- lifecycle --------------------------------------------------------

    def on_connected(self, ts: datetime | None = None) -> None:
        now = ts or self._now()
        self.connection_state = "connected"
        self.health.observe_connect(now)

    def on_disconnect(self, ts: datetime | None = None, scope: str = "all") -> GapRecord:
        """Record an outage.

        The gap is written immediately, before anything else, so a crash mid-outage
        still leaves evidence that data is missing. The affected subscription scope is
        recorded on the gap and in health.
        """
        now = ts or self._now()
        self._disconnect_ts = now
        self.connection_state = "disconnected"
        affected = tuple(sorted(self.active))
        detail = (
            f"connection lost, scope={scope}, affected_subscriptions={len(affected)}"
            + (f" [{scope}]" if scope != "all" else "")
            + "; the feed does not replay missed ticks"
        )
        assert self.gaps is not None
        gap = self.gaps.open(GapKind.CONNECTION_LOST, now, None, detail=detail)
        self.catalog.record_gap(gap)
        self.health.observe_disconnect(now, len(affected))
        return gap

    def on_reconnect(self, ts: datetime | None = None) -> ReconnectPlan:
        """Close the outage and queue re-subscription of everything that was live.

        Nothing is backfilled. The interval between the disconnect and this call stays
        missing permanently, recorded as a closed RECONNECT_WINDOW.
        """
        now = ts or self._now()
        assert self.gaps is not None
        start = self._disconnect_ts or now
        window = gapmod.connection_gap(self.session_id, start, now)
        self.catalog.record_gap(window)

        closed = self.gaps.close(GapKind.CONNECTION_LOST, now)
        if closed is not None:
            # same gap_id, so this replaces the open row rather than duplicating it
            self.catalog.record_gap(closed)

        resubscribe = tuple(sorted(self.active))
        for key in resubscribe:
            self.subscribed.discard(key)
            self.pending.pop(key, None)
            assert self.subscription_state is not None
            self.subscription_state.acknowledged.discard(key)
            self.subscription_state.streaming.discard(key)
            self.catalog.unsubscribe(key, start)
            self.stale.expect(key, now)

        self._dedupe.clear()
        self._disconnect_ts = None
        self.connection_state = "reconnecting"
        self.resubscribe_count += 1
        self.health.observe_reconnect(now, len(resubscribe))
        self.health.observe_reconnect_gap(plan_ms := (now - start).total_seconds() * 1000.0)
        del plan_ms
        plan = ReconnectPlan(
            session_id=self.session_id,
            disconnected_at=start,
            reconnected_at=now,
            gap_id=window.gap_id,
            duration_ms=(now - start).total_seconds() * 1000.0,
            resubscribe=resubscribe,
        )
        self.catalog.record_reconnect(plan)
        return plan

    def on_resubscribed(self, instrument_keys: Iterable[str], ts: datetime | None = None) -> None:
        """Re-subscribe after a reconnect.

        This records that the request was *sent*. It deliberately does not stamp an
        acknowledgement: the ack has not arrived yet, and claiming otherwise would
        assert coverage that was never confirmed. `on_acknowledged` closes the loop when
        the feed actually acknowledges.
        """
        now = ts or self._now()
        for key in instrument_keys:
            level = self.active.get(key, FeedLevel.TOUCHLINE)
            self.request_subscription(key, level, reason="RECONNECT", ts=now)
        self.connection_state = "awaiting-ack"

    def on_session_start(self, ts: datetime | None = None) -> None:
        now = ts or self._now()
        self.health.started_ts = now

    def finish(self, ts: datetime | None = None) -> None:
        if self._closed:
            return
        now = ts or self._now()
        assert self.gaps is not None
        for gap in self.gaps.open_gaps():
            self.catalog.record_gap(gap)
        self.store.flush()
        self.catalog.record_health(self.session_id, now, self.health_metrics())
        self.catalog.end_session(self.session_id, now)
        self._closed = True

    # -- message handling -------------------------------------------------

    def _malformed(self, reason: str, msg: FeedMessage) -> None:
        """Record why a packet was dropped, keeping enough shape to diagnose it.

        A reason alone is not actionable: it cannot say which message class, token or
        subscribe-name arrived, which is exactly what the index-token mismatch turned
        on. The list is bounded so a long session cannot grow it without limit; the
        full count stays in the health counter either way.
        """
        self.health.observe_malformed()
        if len(self.malformed_payloads) >= MALFORMED_DIAGNOSTIC_LIMIT:
            self.malformed_dropped += 1
            return
        self.malformed_payloads.append(
            {
                "reason": reason,
                "ts": msg.receive_ts,
                "message_type": msg.message_type,
                "level": msg.level.value,
                "exchange_segment": msg.exchange_segment,
                "instrument_token": msg.instrument_token,
                "instrument_name": msg.instrument_name,
                "trading_symbol": msg.trading_symbol,
                "registered_keys": sorted(self.identities),
            }
        )

    def on_message(self, msg: FeedMessage) -> RawTick | None:
        self.health.observe_message(
            (msg.instrument_token and self._key_for(msg)) or None, msg.receive_ts
        )

        if msg.is_status:
            self._handle_status(msg)
            return None
        if msg.level is FeedLevel.CAS:
            self._malformed("closing-auction packet is not a price tick", msg)
            return None
        return self._handle_tick(msg)

    def _handle_status(self, msg: FeedMessage) -> None:
        assert self.status is not None
        event = self.status.record(
            msg.receive_ts,
            msg.exchange_segment,
            int(msg.status_code or 0),
            str(msg.raw_payload.get("status", "")) if msg.raw_payload else "",
        )
        self.catalog.record_status(event)
        self.health.status_messages += 1
        if self.session_state is not None:
            self.session_state.on_status(event)
        self._flush_gap_queue()
        if event.is_continuous_trading_close:
            self.catalog.record_forced_exit(
                self.session_id, event.ts, self.status.last_tradable_tick_ts
            )

    def _handle_tick(self, msg: FeedMessage) -> RawTick | None:
        if msg.last_traded_price is None:
            self._malformed("no LTP", msg)
            return None
        if msg.level is FeedLevel.INDEX and not self.allow_index_ticks:
            return None

        key = self._key_for(msg)
        identity = self.identities.get(key)
        if identity is None:
            # An index is subscribed by name but streams under the numeric token, so
            # "segment|token" never matches a name-keyed identity. The wire's
            # instrument_name is the subscribe-name; trading_symbol is the server's
            # canonical symbol and may differ from it, so both are tried.
            segment = msg.exchange_segment
            for candidate in (msg.instrument_name, msg.trading_symbol):
                if not candidate:
                    continue
                identity = self.identities.get(f"{segment}|{candidate}")
                if identity is not None:
                    break
        if identity is None:
            self._malformed(f"no registered identity for {key}", msg)
            return None

        # Store under the registered identity's key, not the message-derived one. An
        # index is subscribed by name but streams under a numeric token, so key would
        # be "nse_cm|4186839668" while every subscription row says "nse_cm|Nifty 50";
        # keying ticks by the token form would leave them matching no subscription.
        key = identity.instrument_key

        # An index packet may carry no exchange timestamp, in which case arrival time is
        # the only thing that distinguishes one update from the next. Keying on
        # (instrument, type, None) would collapse a busy index stream into one tick.
        # Deduplicate on the content of an update, not merely on its timestamp. The
        # feed can legitimately deliver several changes carrying one exchange
        # timestamp, so a pure (instrument, type, ts) key would discard real quotes.
        observed = epoch_key(msg.last_trade_time) or epoch_key(msg.last_update_time)
        fingerprint = msg_fingerprint(msg)
        dedupe_key = (
            key,
            msg.message_type,
            f"{observed or epoch_key(msg.receive_ts)}:{fingerprint}",
        )
        if dedupe_key in self._dedupe:
            self.health.observe_duplicate()
            return None
        self._dedupe[dedupe_key] = True
        if len(self._dedupe) > 200_000:
            self._dedupe.clear()

        exchange_ts, quality = resolve_exchange_ts(msg)
        skew_ms: float | None = None
        if exchange_ts is not None and quality is not TimestampQuality.EXCHANGE_ZERO_SENTINEL:
            skew_ms = (to_utc(msg.receive_ts) - to_utc(exchange_ts)).total_seconds() * 1000.0
            self.health.observe_skew(skew_ms)
        else:
            self.health.observe_absent_exchange_ts()

        best_bid, bid_qty = _top(msg.depth_rows, side="buy")
        best_ask, ask_qty = _top(msg.depth_rows, side="sell")

        seq = self._seq.get(key, 0) + 1
        self._seq[key] = seq

        tick = RawTick(
            receive_ts=to_utc(msg.receive_ts),
            instrument_key=key,
            exchange_segment=msg.exchange_segment,
            instrument_token=msg.instrument_token or "",
            level=msg.level,
            message_type=msg.message_type,
            source=RecorderSource.KOTAK_SFEED,
            trading_symbol=msg.trading_symbol or identity.trading_symbol,
            underlying=identity.underlying.value if identity.underlying else None,
            contract_id=identity.instrument_key if identity.is_option else None,
            expiry=identity.expiry,
            dte=identity.dte_on(self.trading_date),
            expiry_kind=identity.expiry_kind.value if identity.expiry_kind else None,
            strike=identity.strike,
            option_type=identity.option_type.value if identity.option_type else None,
            last_traded_price=msg.last_traded_price,
            bid=best_bid,
            ask=best_ask,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
            depth_levels=len(msg.depth_rows) or None,
            volume_traded_today=msg.volume_traded_today,
            last_trade_qty=msg.last_trade_qty,
            open_interest=msg.open_interest,
            total_buy_quantity=msg.total_buy_quantity,
            total_sell_quantity=msg.total_sell_quantity,
            market_lot=msg.market_lot,
            precision=msg.precision,
            exchange_ts=exchange_ts,
            timestamp_quality=quality,
            timestamp_skew_ms=skew_ms,
            trading_date=session_date(msg.receive_ts),
            seq=seq,
            raw_payload=dump_payload(msg.raw_payload),
        )
        # A tradable update while the exchange says the session is closed means the
        # recorder and the exchange disagree. Recorded rather than silently accepted.
        if self.session_state is not None:
            violation = self.session_state.note_tradable_update(msg.receive_ts, key)
            if violation is not None:
                self.catalog.record_gap(violation)

        if self.subscription_state is not None:
            self.subscription_state.observe_update(key, msg.receive_ts)
        self._flush_gap_queue()

        self.latest_quotes[key] = LatestQuote(
            instrument_key=key,
            last_traded_price=tick.last_traded_price,
            bid=tick.bid,
            ask=tick.ask,
            receive_ts=tick.receive_ts,
            exchange_ts=tick.exchange_ts,
            timestamp_quality=tick.timestamp_quality,
        )
        self.pending_ticks.append(tick)
        self.stale.observe(key, msg.receive_ts)
        assert self.status is not None
        self.status.observe_tradable_tick(to_utc(exchange_ts) if exchange_ts else msg.receive_ts)
        return tick

    def persist(self, batch_size: int = 1000) -> int:
        """Flush buffered ticks to the store and register the partitions."""
        if not self.pending_ticks:
            return 0
        batch = self.pending_ticks[:batch_size]
        del self.pending_ticks[:batch_size]
        n = self.store.append(batch)
        for _ in range(n):
            self.health.observe_persisted()
        self.register_partitions()
        return n

    def register_partitions(self) -> int:
        """Flush the buffer, then record what is actually on disk.

        Flushing first matters: partition_stats reads the files, so registering before
        a flush would under-report coverage and hide data that is only still buffered.
        """
        stats_fn = getattr(self.store, "partition_stats", None)
        if stats_fn is None:
            return 0
        self.store.flush()
        stats = stats_fn()
        n = 0
        for entry in stats:
            ident = self.identities.get(entry.get("instrument_key") or "")
            underlying = ident.underlying.value if ident and ident.underlying else "UNKNOWN"
            self.catalog.record_partition(
                partition_path=entry["partition_path"],
                session_id=self.session_id,
                trading_date=self.trading_date.isoformat(),
                underlying=underlying,
                instrument_key=ident.instrument_key if ident else "UNKNOWN",
                row_count=entry["rows"],
                first_ts=entry["first_ts"],
                last_ts=entry["last_ts"],
                byte_size=entry["byte_size"],
            )
            n += 1
        return n

    def apply_chain(self, snapshot: ChainSnapshot) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Fold an option-chain snapshot. Returns (subscribe, unsubscribe) token keys."""
        assert self.atm is not None
        transition, to_add, to_remove = self.atm.apply(snapshot)
        if transition is not None:
            self.catalog.record_atm(transition)
        return to_add, to_remove

    def sweep_stale(self, now: datetime | None = None) -> tuple[str, ...]:
        now = now or self._now()
        stale = self.stale.stale(now, self.subscribed)
        assert self.gaps is not None
        for key in stale:
            opened = self.gaps.open(
                GapKind.INSTRUMENT_STALE,
                now,
                key,
                self.identities[key].exchange_segment if key in self.identities else None,
                "instrument stopped sending updates while the session was open",
            )
            self.catalog.record_gap(opened)
        return stale

    # -- reporting --------------------------------------------------------

    def _flush_gap_queue(self) -> None:
        """Write any gaps queued by the lifecycles."""
        tracker = self.gaps
        if tracker is None:
            return
        for gap in tracker.drain_recorded():
            self.catalog.record_gap(gap)

    def shutdown(
        self, ts: datetime | None = None, *, close_connection: bool = True
    ) -> ShutdownReport:
        """Clean shutdown in the documented order.

        1. stop subscriptions      2. close connection      3. close open gaps
        4. flush parquet           5. commit sqlite         6. write session health
        7. verify partition counts 8. report

        Any open gap is closed explicitly at the current time rather than left dangling,
        so a restart never has to guess whether it was still in an outage.
        """
        now = ts or self._now()
        steps: list[str] = []

        for key in sorted(self.active):
            self.catalog.unsubscribe(key, now)
            self.pending.pop(key, None)
            self.active.pop(key, None)
        steps.append("subscriptions_stopped")

        self.connection_state = "closed"
        steps.append("connection_closed")

        tracker = self.gaps
        still_open = 0
        if tracker is not None:
            for gap in list(tracker.open_gaps()):
                closed = tracker.close(gap.kind, now, gap.instrument_key)
                if closed is not None:
                    self.catalog.record_gap(closed)
                    self.health.observe_gap(closed.duration_ms)
            still_open = len(tracker.open_gaps())
        steps.append(f"gaps_closed:{still_open}")

        rows = self.persist()
        steps.append(f"parquet_flushed:{rows}")

        self.register_partitions()
        steps.append("partitions_registered")

        metrics = self.health_metrics()
        metrics["rows_written"] = rows
        self.catalog.record_health(self.session_id, now, metrics)
        steps.append("health_recorded")

        expected_partitions = len(self.catalog.partitions(self.session_id))
        disk = self._disk_counts(now)
        report = ShutdownReport(
            session_id=self.session_id,
            steps=tuple(steps),
            open_gaps_at_exit=still_open,
            partitions_expected=expected_partitions,
            partitions_on_disk=disk[0],
            rows_persisted=self.catalog.total_rows(self.session_id),
            rows_on_disk=disk[1],
            committed=False,
        )
        self.catalog.end_session(self.session_id, now)
        self.catalog.commit()
        steps.append("sqlite_committed")

        final = ShutdownReport(
            session_id=self.session_id,
            steps=(*steps, "partition_counts_verified"),
            open_gaps_at_exit=still_open,
            partitions_expected=report.partitions_expected,
            partitions_on_disk=report.partitions_on_disk,
            rows_persisted=report.rows_persisted,
            rows_on_disk=report.rows_on_disk,
            committed=True,
        )
        self.shutdown_report = final
        self._closed = True
        del close_connection
        return final

    def _disk_counts(self, now: datetime) -> tuple[int, int]:
        """Partitions and rows actually present on disk for this trading date."""
        count_fn = getattr(self.store, "count", None)
        stats_fn = getattr(self.store, "partition_stats", None)
        if count_fn is None or stats_fn is None:
            return (0, 0)
        del now
        try:
            rows = int(count_fn(self.trading_date.isoformat()))
            partitions = len(
                [p for p in stats_fn() if p["trading_date"] == self.trading_date.isoformat()]
            )
        except Exception:  # verification must never crash shutdown
            return (0, 0)
        return (partitions, rows)

    def health_snapshot(self) -> HealthSnapshot:
        """Typed health view for the live display. No untyped indexing."""
        partitions = 0
        rows = 0
        bytes_on_disk = 0
        try:
            stats_fn = getattr(self.store, "partition_stats", None)
            if stats_fn is not None:
                for entry in stats_fn():
                    if entry["trading_date"] == self.trading_date.isoformat():
                        partitions += 1
                        bytes_on_disk += int(entry["byte_size"])
            count_fn = getattr(self.store, "count", None)
            if count_fn is not None:
                rows = int(count_fn(self.trading_date.isoformat()))
        except Exception:
            partitions = rows = bytes_on_disk = 0

        session = self.session_state
        subs = self.subscription_state
        gaps = self.gaps
        skew = self.health.skew_stats()
        ack = self.health.ack_latency_stats()
        return HealthSnapshot(
            session_id=self.session_id,
            connection_state=self.connection_state,
            session_open=session.is_open if session else False,
            session_violations=session.violations if session else 0,
            messages_received=self.health.messages_received,
            messages_persisted=self.health.messages_persisted,
            duplicate_messages=self.health.duplicate_messages,
            malformed_messages=self.health.malformed_messages,
            status_messages=self.health.status_messages,
            reconnects=self.health.reconnects,
            connects=self.health.connects,
            disconnects=self.health.disconnects,
            resubscribed=self.health.resubscribed,
            subscription_acks=self.health.subscription_acks,
            subscription_ack_timeouts=self.health.subscription_ack_timeouts,
            subscriptions_requested=len(subs.requested) if subs else 0,
            subscriptions_acknowledged=len(subs.acknowledged) if subs else 0,
            subscriptions_streaming=len(subs.streaming) if subs else 0,
            subscriptions_missing=tuple(sorted(subs.missing)) if subs else (),
            gap_count=len(gaps.all_gaps()) if gaps else 0,
            total_gap_ms=gaps.total_gap_ms() if gaps else 0.0,
            open_gap_kinds=tuple(sorted({str(g.kind) for g in gaps.open_gaps()})) if gaps else (),
            last_message_ts=self.health.last_message_ts,
            last_disconnect_ts=self.health.last_disconnect_ts,
            last_reconnect_ts=self.health.last_reconnect_ts,
            exchange_ts_coverage=self.health.exchange_ts_coverage(),
            exchange_ts_absent=self.health.exchange_ts_absent,
            skew=SkewStats(
                count=int(skew["count"] or 0),
                min_ms=skew["min_ms"],
                mean_ms=skew["mean_ms"],
                max_ms=skew["max_ms"],
            ),
            ack_latency=SkewStats(
                count=int(ack["count"] or 0),
                min_ms=ack["min_ms"],
                mean_ms=ack["mean_ms"],
                max_ms=ack["max_ms"],
            ),
            per_instrument=tuple(sorted(self.health.per_instrument_counts.items())),
            latest_quotes=tuple(sorted(self.latest_quotes.items())),
            partitions_on_disk=partitions,
            rows_on_disk=rows,
            bytes_on_disk=bytes_on_disk,
        )

    def health_metrics(self) -> dict[str, object]:
        metrics: dict[str, object] = {
            "messages_received": self.health.messages_received,
            "messages_persisted": self.health.messages_persisted,
            "duplicate_messages": self.health.duplicate_messages,
            "malformed_messages": self.health.malformed_messages,
            "status_messages": self.health.status_messages,
            "reconnects": self.health.reconnects,
            "subscription_acks": self.health.subscription_acks,
            "subscription_ack_timeouts": self.health.subscription_ack_timeouts,
            "exchange_ts_coverage": self.health.exchange_ts_coverage(),
            "timestamp_skew": self.health.skew_stats(),
            "per_instrument": dict(self.health.per_instrument_counts),
        }
        metrics["connection_state"] = self.connection_state
        metrics["resubscribe_count"] = self.resubscribe_count
        metrics["ack_latency"] = self.health.ack_latency_stats()
        metrics["uptime_ms"] = (
            self.health.uptime_ms(self.health.last_message_ts)
            if self.health.last_message_ts and self.health.started_ts
            else None
        )
        metrics["latest_quotes"] = {
            k: {
                "ltp": v.last_traded_price,
                "bid": v.bid,
                "ask": v.ask,
                "spread": v.spread,
                "receive_ts": v.receive_ts.isoformat(),
                "exchange_ts": v.exchange_ts.isoformat() if v.exchange_ts else None,
                "timestamp_quality": str(v.timestamp_quality),
            }
            for k, v in sorted(self.latest_quotes.items())
        }
        if self.session_state is not None:
            metrics["session_open"] = self.session_state.is_open
            metrics["session_violations"] = self.session_state.violations
        if self.subscription_state is not None:
            metrics["subscriptions_requested"] = len(self.subscription_state.requested)
            metrics["subscriptions_acknowledged"] = len(self.subscription_state.acknowledged)
            metrics["subscriptions_streaming"] = len(self.subscription_state.streaming)
            metrics["subscriptions_missing"] = sorted(self.subscription_state.missing)
        if self.gaps is not None:
            metrics["gap_count"] = len(self.gaps.all_gaps())
            metrics["total_gap_ms"] = self.gaps.total_gap_ms()
            metrics["open_gap_kinds"] = sorted({str(g.kind) for g in self.gaps.open_gaps()})
        if self.status is not None:
            metrics["continuous_trading_close_ts"] = (
                self.status.continuous_close_ts.isoformat()
                if self.status.continuous_close_ts
                else None
            )
            metrics["close_signal_lag_ms"] = self.status.close_signal_lag_ms()
        return metrics

    def stored_ticks(self) -> int:
        return self.catalog.total_rows(self.session_id)

    def recorded_gaps(self) -> tuple[GapRecord, ...]:
        tracker = self.gaps
        assert tracker is not None
        return tracker.all_gaps()

    def statuses(self) -> tuple[StatusEvent, ...]:
        assert self.status is not None
        return tuple(self.status.events)

    def _key_for(self, msg: FeedMessage) -> str:
        return f"{msg.exchange_segment}|{msg.instrument_token}"

    def _now(self) -> datetime:
        return utc_now()

    def buffered(self) -> int:
        return len(self.pending_ticks)


def resolve_exchange_ts(msg: FeedMessage) -> tuple[datetime | None, TimestampQuality]:
    """Pick the exchange timestamp and label its quality.

    An index packet may carry no timestamp at all, in which case the arrival time is
    the only reference and is labelled ABSENT. Arrival time is never passed off as
    exchange time.
    """
    if msg.last_trade_time is None and msg.last_update_time is None:
        return None, TimestampQuality.ABSENT
    ts = msg.last_trade_time or msg.last_update_time
    if ts is not None and ts.timestamp() <= 0:
        return None, TimestampQuality.EXCHANGE_ZERO_SENTINEL
    return to_utc(ts) if ts else None, TimestampQuality.EXCHANGE_PRECISE


def msg_fingerprint(msg: FeedMessage) -> str:
    """Content fingerprint of a market-data update, used for duplicate detection."""
    rows = ";".join(
        f"{r.side[0]}{r.price:.4f}x{r.quantity:g}"
        for r in sorted(msg.depth_rows, key=lambda x: x.price)
    )
    return (
        f"{msg.last_traded_price}|{rows}|{msg.volume_traded_today}|{msg.last_trade_qty}"
        f"|{msg.open_interest}|{msg.total_buy_quantity}|{msg.total_sell_quantity}"
    )


def epoch_key(ts: datetime | None) -> int | None:
    if ts is None:
        return None
    return int(ts.timestamp() * 1000)


def _top(rows: Iterable[DepthRow], side: str) -> tuple[float | None, float | None]:
    """Best price on the requested side. Best bid is the highest, best ask the lowest."""
    candidates = [r for r in rows if r.side == side and r.price is not None]
    if not candidates:
        return None, None
    best = (
        max(candidates, key=lambda r: r.price)
        if side == "buy"
        else min(candidates, key=lambda r: r.price)
    )
    return float(best.price), float(best.quantity or 0.0)


def iter_records(catalog: RecorderCatalog, session_id: str) -> Iterator[dict[str, object]]:
    yield from catalog.subscriptions(session_id)
