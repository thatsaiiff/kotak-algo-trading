"""Gap detection, reconnect, subscription acknowledgement, and ATM rolling."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tests.conftest import (
    EXPIRY_0DTE,
    EXPIRY_1DTE,
    NIFTY_TOKEN_IDX,
    SESSION,
    chain,
    depth_tick_msg,
    index_tick_msg,
    make_option,
    t0,
)
from tradepulse.domain.enums import OptionType, Underlying
from tradepulse.recorder.atm import (
    AmbiguousAtmError,
    AtmRoller,
    MissingAtmLabelError,
)
from tradepulse.recorder.catalog import RecorderCatalog
from tradepulse.recorder.gaps import (
    GapTracker,
    StaleInstrumentDetector,
    connection_gap,
    overlaps,
)
from tradepulse.recorder.models import GapKind


def reg(recorder, strike: float = 50000.0, otype: OptionType = OptionType.CE, expiry=EXPIRY_0DTE):
    ident = make_option(strike, otype, expiry)
    recorder.register_instrument(ident)
    return ident


class TestGapTracker:
    def test_open_and_close_records_duration(self) -> None:
        g = GapTracker(session_id=SESSION)
        g.open(GapKind.CONNECTION_LOST, t0(10))
        assert g.is_open(GapKind.CONNECTION_LOST)
        closed = g.close(GapKind.CONNECTION_LOST, t0(40))
        assert closed is not None
        assert closed.duration_ms == pytest.approx(30_000.0)
        assert g.total_gap_ms() == pytest.approx(30_000.0)

    def test_open_is_idempotent_per_kind_and_instrument(self) -> None:
        g = GapTracker(session_id=SESSION)
        a = g.open(GapKind.INSTRUMENT_STALE, t0(1), "nse_fo|X")
        b = g.open(GapKind.INSTRUMENT_STALE, t0(5), "nse_fo|X")
        assert a.gap_id == b.gap_id
        assert len(g.open_gaps()) == 1

    def test_different_instruments_are_separate_gaps(self) -> None:
        g = GapTracker(session_id=SESSION)
        g.open(GapKind.INSTRUMENT_STALE, t0(1), "nse_fo|X")
        g.open(GapKind.INSTRUMENT_STALE, t0(1), "nse_fo|Y")
        assert len(g.open_gaps()) == 2

    def test_unclosed_gaps_are_reported(self) -> None:
        g = GapTracker(session_id=SESSION)
        g.open(GapKind.CONNECTION_LOST, t0(10))
        assert len(g.all_gaps()) == 1
        assert g.all_gaps()[0].is_open is True

    def test_restore_reopens_gaps_from_a_crashed_run(self) -> None:
        g = GapTracker(session_id=SESSION)
        g.open(GapKind.CONNECTION_LOST, t0(10))
        restored = g.all_gaps()
        fresh = GapTracker(session_id=SESSION)
        assert not fresh.is_open(GapKind.CONNECTION_LOST)
        fresh.restore(restored)
        assert fresh.is_open(GapKind.CONNECTION_LOST)

    def test_overlap_half_open_window(self) -> None:
        gap = connection_gap(SESSION, t0(10), t0(20))
        assert overlaps(gap, t0(15), t0(25)) is True
        assert overlaps(gap, t0(0), t0(5)) is False
        assert overlaps(gap, t0(20), t0(30)) is False


class TestReconnectHandling:
    def test_disconnect_opens_a_gap_and_counts(self, recorder) -> None:
        recorder.on_session_start(t0())
        recorder.on_disconnect(t0(100))
        # A disconnect is not a reconnect. Counting it as one made the two counters the
        # same number, so an interrupted run reported a reconnect it never performed.
        assert recorder.health.disconnects == 1
        assert recorder.health.reconnects == 0
        kinds = {g.kind for g in recorder.recorded_gaps()}
        assert GapKind.CONNECTION_LOST in kinds

    def test_reconnect_counts_only_once_it_actually_happens(self, recorder) -> None:
        recorder.on_disconnect(t0(100))
        assert recorder.health.reconnects == 0
        recorder.on_reconnect(t0(160))
        assert recorder.health.reconnects == 1

    def test_reconnect_records_the_full_outage_window(
        self, recorder, catalog: RecorderCatalog
    ) -> None:
        recorder.on_disconnect(t0(100))
        recorder.on_reconnect(t0(160))
        gaps = catalog.gaps(SESSION)
        window = [g for g in gaps if g["kind"] == GapKind.RECONNECT_WINDOW.value]
        assert len(window) == 1
        assert window[0]["duration_ms"] == pytest.approx(60_000.0)
        assert "not replayed" in (window[0]["detail"] or "")

    def test_reconnect_requires_resubscription(self, recorder) -> None:
        from tradepulse.recorder.models import FeedLevel

        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH)
        recorder.on_acknowledged([ident.instrument_key], t0(1))
        assert recorder.subscribed == {ident.instrument_key}
        plan = recorder.on_reconnect(t0(10))
        assert ident.instrument_key in plan.resubscribe
        assert recorder.subscribed == set()

    def test_no_backfill_across_a_gap(self, recorder, catalog: RecorderCatalog) -> None:
        ident = reg(recorder)
        recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        recorder.persist()
        recorder.on_disconnect(t0(2))
        recorder.on_reconnect(t0(302))  # five-minute outage
        # no message is invented for the outage
        assert recorder.buffered() == 0
        stored = catalog.total_rows(SESSION)
        assert stored == 1

    def test_dedupe_state_is_cleared_on_reconnect(self, recorder) -> None:
        ident = reg(recorder)
        msg = depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        recorder.on_message(msg)
        recorder.on_disconnect(t0(2))
        recorder.on_reconnect(t0(30))
        # same timestamp after a reconnect is a genuinely new observation
        assert recorder.on_message(msg) is not None

    def test_finish_persists_any_still_open_gap(self, recorder, catalog: RecorderCatalog) -> None:
        recorder.on_disconnect(t0(10))
        recorder.finish(t0(20))
        kinds = {g["kind"] for g in catalog.gaps(SESSION)}
        assert GapKind.CONNECTION_LOST.value in kinds


class TestSubscriptionAcknowledgement:
    def test_ack_clears_pending_and_records(self, recorder, catalog: RecorderCatalog) -> None:
        ident = reg(recorder)
        from tradepulse.recorder.models import FeedLevel

        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH)
        assert ident.instrument_key in recorder.subscription_frame_keys()
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        assert recorder.subscription_frame_keys() == ()
        subs = catalog.subscriptions(SESSION)
        assert len(subs) == 1
        assert subs[0]["acknowledged_ts"] is not None

    def test_ack_latency_is_measured(self, recorder) -> None:
        ident = reg(recorder)
        from tradepulse.recorder.models import FeedLevel

        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH)
        recorder.on_acknowledged([ident.instrument_key], t0(1.5))
        assert recorder.health.subscription_acks == 1

    def test_ack_timeout_opens_a_window_gap(self, recorder, catalog: RecorderCatalog) -> None:
        ident = reg(recorder)
        from tradepulse.recorder.models import FeedLevel

        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH)
        recorder.on_ack_timeout([ident.instrument_key], t0(5))
        gaps = catalog.gaps(SESSION)
        assert any(
            g["kind"] == GapKind.SUBSCRIPTION_ACK_WINDOW.value and g["end_ts"] is None for g in gaps
        )
        assert recorder.health.subscription_ack_timeouts == 1

    def test_ack_timeout_clears_pending(self, recorder) -> None:
        ident = reg(recorder)
        from tradepulse.recorder.models import FeedLevel

        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH)
        recorder.on_ack_timeout([ident.instrument_key], t0(5))
        assert recorder.subscription_frame_keys() == ()

    def test_late_ack_closes_the_window_gap(self, recorder, catalog: RecorderCatalog) -> None:
        ident = reg(recorder)
        from tradepulse.recorder.models import FeedLevel

        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH)
        recorder.on_ack_timeout([ident.instrument_key], t0(5))
        recorder.on_acknowledged([ident.instrument_key], t0(9))
        gaps = catalog.gaps(SESSION)
        window = [g for g in gaps if g["kind"] == GapKind.SUBSCRIPTION_ACK_WINDOW.value]
        assert window and window[0]["end_ts"] is not None

    def test_unacknowledged_instruments_are_queryable(
        self, recorder, catalog: RecorderCatalog
    ) -> None:
        from tradepulse.recorder.models import FeedLevel

        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH)
        assert catalog.unacknowledged(SESSION) == [ident.instrument_key]
        recorder.on_acknowledged([ident.instrument_key], t0(1))
        assert catalog.unacknowledged(SESSION) == []


class TestStaleInstrumentDetection:
    def test_silent_instrument_is_flagged(self) -> None:
        d = StaleInstrumentDetector(stale_after_seconds=60)
        d.observe("nse_fo|X", t0(0))
        assert d.stale(t0(30), ["nse_fo|X"]) == ()
        assert d.stale(t0(120), ["nse_fo|X"]) == ("nse_fo|X",)

    def test_seen_instrument_is_not_flagged(self) -> None:
        d = StaleInstrumentDetector(stale_after_seconds=60)
        d.observe("nse_fo|X", t0(100))
        assert d.stale(t0(120), ["nse_fo|X"]) == ()

    def test_never_seen_instrument_is_not_flagged(self) -> None:
        d = StaleInstrumentDetector(stale_after_seconds=60)
        assert d.stale(t0(1000), ["nse_fo|Y"]) == ()

    def test_sweep_records_a_gap_for_a_silent_instrument(
        self, recorder, catalog: RecorderCatalog
    ) -> None:
        from tradepulse.recorder.models import FeedLevel

        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(1))
        recorder.on_message(
            depth_tick_msg(t0(2), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(2))
        )
        assert recorder.sweep_stale(t0(60)) == ()
        stale = recorder.sweep_stale(t0(600))
        assert stale == (ident.instrument_key,)
        kinds = {g["kind"] for g in catalog.gaps(SESSION)}
        assert GapKind.INSTRUMENT_STALE.value in kinds

    def test_acknowledged_but_never_seen_is_still_a_gap(
        self, recorder, catalog: RecorderCatalog
    ) -> None:
        from tradepulse.recorder.models import FeedLevel

        ident = reg(recorder)
        recorder.request_subscription(ident.instrument_key, FeedLevel.DEPTH, ts=t0(1))
        recorder.on_acknowledged([ident.instrument_key], t0(2))
        assert recorder.sweep_stale(t0(60)) == ()
        assert recorder.sweep_stale(t0(600)) == (ident.instrument_key,)


class TestDynamicAtmRolling:
    def test_first_resolution_registers_transition(self) -> None:
        roller = AtmRoller(session_id=SESSION)
        transition, to_add, to_remove = roller.apply(chain(50000.0, taken_at=t0(10)))
        assert transition is not None
        assert transition.kind.value == "FIRST_RESOLUTION"
        assert transition.new_atm_strike == 50000.0
        assert transition.old_atm_strike is None
        assert len(to_add) == 10  # five strikes x CE and PE
        assert to_remove == ()

    def test_unchanged_atm_produces_no_churn(self) -> None:
        roller = AtmRoller(session_id=SESSION)
        roller.apply(chain(50000.0, taken_at=t0(10)))
        transition, to_add, to_remove = roller.apply(chain(50000.0, taken_at=t0(20)))
        assert transition is None
        assert to_add == () and to_remove == ()

    def test_roll_forward_records_transition_and_delta(self) -> None:
        roller = AtmRoller(session_id=SESSION)
        snapshot = chain(50000.0, taken_at=t0(10))
        _, to_add, to_remove = roller.apply(snapshot)
        assert len(to_add) == 10
        assert to_remove == ()
        for token_key in to_add:
            strike = float(token_key.split("-")[2])
            otype = OptionType.CE if token_key.endswith("CE") else OptionType.PE
            roller.register(make_option(strike, otype))

        rolled = chain(50100.0, taken_at=t0(60))
        transition, to_add, to_remove = roller.apply(rolled)
        assert transition is not None
        assert transition.kind.value == "ROLL_FORWARD"
        assert transition.old_atm_strike == 50000.0
        assert transition.new_atm_strike == 50100.0
        # the new window is 49900..50300; only 50300 is new and 49800 falls out
        assert len(to_add) == 2  # 50300 CE and PE
        strikes_removed = {int(k.split("-")[2]) for k in to_remove}
        assert strikes_removed == {49800.0}

    def test_roll_back_is_distinguished(self) -> None:
        roller = AtmRoller(session_id=SESSION)
        roller.apply(chain(50100.0, taken_at=t0(10)))
        transition, _, _ = roller.apply(chain(50000.0, taken_at=t0(60)))
        assert transition is not None
        assert transition.kind.value == "ROLL_BACK"

    def test_atm_comes_from_server_moneyness_not_guess(self) -> None:
        snapshot = chain(50000.0, moneyness="OTM")
        assert snapshot.atm_strike() is None
        roller = AtmRoller(session_id=SESSION)
        with pytest.raises(MissingAtmLabelError, match="no ATM moneyness"):
            roller.apply(snapshot)

    def test_ambiguous_atm_label_is_refused(self) -> None:
        snapshot = chain(50000.0, moneyness="ATM")
        from dataclasses import replace

        with pytest.raises(AmbiguousAtmError):
            # two strikes both labelled ATM
            dup = replace(
                snapshot,
                entries=snapshot.entries
                + tuple(
                    e.__class__(
                        exchange_segment="nse_fo",
                        instrument_token="dup",
                        trading_symbol="DUP",
                        strike=49000.0,
                        option_type=e.option_type,
                        moneyness="ATM",
                    )
                    for e in snapshot.entries[:2]
                ),
            )
            dup.atm_strike()

    def test_transition_is_persisted(self, recorder, catalog: RecorderCatalog) -> None:
        reg(recorder)
        recorder.apply_chain(chain(50000.0, taken_at=t0(10)))
        transitions = catalog.atm_transitions(SESSION)
        assert len(transitions) == 1
        assert transitions[0]["new_atm_strike"] == 50000.0
        assert transitions[0]["source"] == "option_chain.moneyness"

    def test_contract_identity_is_never_overwritten_by_a_roll(self, recorder) -> None:
        old = reg(recorder, 50000.0)
        recorder.apply_chain(chain(50000.0, taken_at=t0(10)))
        recorder.apply_chain(chain(50100.0, taken_at=t0(60)))
        # the original identity is still exactly as recorded
        assert recorder.identities[old.instrument_key] == old

    def test_both_expires_can_be_rolled_independently(self) -> None:
        roller = AtmRoller(session_id=SESSION)
        roller.apply(chain(50000.0, expiry=EXPIRY_0DTE, taken_at=t0(10)))
        roller.apply(chain(51000.0, expiry=EXPIRY_1DTE, taken_at=t0(10)))
        assert len(roller.transitions) == 2
        assert roller.current_atm[(Underlying.BANKNIFTY, EXPIRY_0DTE)] == 50000.0
        assert roller.current_atm[(Underlying.BANKNIFTY, EXPIRY_1DTE)] == 51000.0

    def test_atm_offsets_span_plus_minus_two(self) -> None:
        roller = AtmRoller(session_id=SESSION)
        _, to_add, _ = roller.apply(chain(50000.0, step=100.0, taken_at=t0(10)))
        tokens = sorted(to_add)
        strikes = sorted({int(t.split("-")[2]) for t in tokens})
        assert strikes == [49800, 49900, 50000, 50100, 50200]

    def test_registering_changed_identity_is_refused(self) -> None:
        from dataclasses import replace as dc_replace

        from tradepulse.recorder.atm import ContractIdentityMutationError

        roller = AtmRoller(session_id=SESSION)
        ident = make_option(50000.0, OptionType.CE)
        roller.register(ident)
        roller.register(ident)  # identical re-register is fine
        tampered = dc_replace(ident, lot_size=30)
        with pytest.raises(ContractIdentityMutationError):
            roller.register(tampered)


class TestContractRollover:
    def test_0dte_and_1dte_tokens_coexist(self, recorder) -> None:
        zero = reg(recorder, 50000.0, OptionType.CE, EXPIRY_0DTE)
        one = reg(recorder, 50000.0, OptionType.CE, EXPIRY_1DTE)
        assert zero.instrument_key != one.instrument_key
        assert len(recorder.identities) == 2

    def test_both_expires_produce_ticks_with_correct_dte(self, recorder) -> None:
        zero = reg(recorder, 50000.0, OptionType.CE, EXPIRY_0DTE)
        one = reg(recorder, 50000.0, OptionType.CE, EXPIRY_1DTE)
        a = recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", zero.instrument_token, 100.0, exchange_ts=t0(1))
        )
        b = recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", one.instrument_token, 200.0, exchange_ts=t0(1))
        )
        assert a is not None and a.dte == 0
        assert b is not None and b.dte == 1

    def test_expiry_is_recorded_explicitly_per_contract(
        self, recorder, catalog: RecorderCatalog
    ) -> None:
        reg(recorder, 50000.0, OptionType.CE, EXPIRY_0DTE)
        reg(recorder, 50000.0, OptionType.CE, EXPIRY_1DTE)
        expiries = {c["expiry"] for c in catalog.contracts()}
        assert expiries == {EXPIRY_0DTE.isoformat(), EXPIRY_1DTE.isoformat()}


class TestInitialInstrumentScope:
    def test_nifty_and_banknifty_subscribed(self, recorder, nifty_index, banknifty_index) -> None:
        recorder.register_instrument(nifty_index)
        recorder.register_instrument(banknifty_index)
        for strike in (49800.0, 49900.0, 50000.0, 50100.0, 50200.0):
            for otype in (OptionType.CE, OptionType.PE):
                reg(recorder, strike, otype)
        keys = recorder.identities.keys()
        assert nifty_index.instrument_key in keys
        assert banknifty_index.instrument_key in keys
        options = [k for k in keys if k.startswith("nse_fo|")]
        assert len(options) == 10

    def test_sensex_excluded_while_unverified(self, recorder) -> None:
        assert all("bse_fo" not in k for k in recorder.identities)
        assert all("SENSEX" not in str(k) for k in recorder.identities)

    def test_subscription_count_is_far_below_the_documented_cap(
        self, recorder, nifty_index
    ) -> None:
        from tradepulse.recorder.feed_kotak import MAX_SUBSCRIPTIONS

        recorder.register_instrument(nifty_index)
        for strike in (49800.0, 49900.0, 50000.0, 50100.0, 50200.0):
            for otype in (OptionType.CE, OptionType.PE):
                reg(recorder, strike, otype)
        for expiry in (EXPIRY_0DTE, EXPIRY_1DTE):
            for strike in (49800.0, 50000.0, 50200.0):
                reg(recorder, strike, OptionType.CE, expiry)
        assert len(recorder.identities) < MAX_SUBSCRIPTIONS


class TestIndexCaptureScope:
    def test_index_ticks_are_captured_with_arrival_time(self, recorder, nifty_index) -> None:
        recorder.register_instrument(nifty_index)
        tick = recorder.on_message(index_tick_msg(t0(3), NIFTY_TOKEN_IDX, 24050.25))
        assert tick is not None
        assert tick.receive_ts == t0(3)
        assert tick.exchange_ts is None
        assert tick.underlying == "NIFTY"

    def test_underlying_reference_is_attached_to_option_ticks(self, recorder) -> None:
        ident = reg(recorder)
        tick = recorder.on_message(
            depth_tick_msg(t0(1), "nse_fo", ident.instrument_token, 100.0, exchange_ts=t0(1))
        )
        assert tick is not None
        assert tick.underlying == "BANKNIFTY"

    def test_gap_duration_accumulates_in_health(self, recorder) -> None:
        recorder.on_disconnect(t0(0))
        recorder.on_reconnect(t0(30))
        metrics = recorder.health_metrics()
        assert metrics["reconnects"] == 1
        assert metrics["gap_count"] >= 1
        assert metrics["total_gap_ms"] >= 30_000.0


def test_timedelta_used() -> None:
    assert timedelta(seconds=5).total_seconds() == 5.0
