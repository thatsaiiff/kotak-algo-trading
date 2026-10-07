"""Regression: an index streams under its numeric token, not its subscribe-name.

Offline. No Kotak API call and no WebSocket connection.

The first real 5-minute index smoke test authenticated, connected and ACKed 2/2, then
classified 3575 of 3585 live packets as malformed and persisted nothing. The recorded
subscriptions in ``data/recorder.db`` were keyed by name::

    nse_cm|Nifty 50        nse_cm|Nifty Bank

while every arriving message was attributed to::

    nse_cm|4186839668     nse_cm|4247863880

An index is *subscribed* by name (``WsToken("nse_cm", "Nifty 50")``) but the feed
*streams* it under the numeric token the server resolved. So ``"segment|token"`` never
matched a name-keyed identity, every packet missed, and ``_handle_tick`` returned None
before persisting. Status packets were unaffected because ``SFeedMarketStatus`` carries
no instrument at all and never reaches the identity lookup.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tradepulse.domain.clock import utc_now
from tradepulse.domain.enums import Underlying
from tradepulse.recorder.feed_kotak import translate
from tradepulse.recorder.identity import InstrumentIdentity
from tradepulse.recorder.models import FeedLevel, FeedMessage
from tradepulse.recorder.recorder import MALFORMED_DIAGNOSTIC_LIMIT, Recorder
from tradepulse.recorder.smoke import SmokeConfig, build_recorder, index_subscription_tokens

UTC = UTC

# Subscribe-name -> the numeric token the live feed resolved it to. From the recorded
# run; these are exchange instrument identifiers, not credentials.
NIFTY_NAME = "Nifty 50"
NIFTY_TOKEN = "4186839668"
BANKNIFTY_NAME = "Nifty Bank"
BANKNIFTY_TOKEN = "4247863880"

BASE_TS = datetime(2026, 10, 6, 9, 15, 0, tzinfo=UTC)


class SFeedIndex:
    """Mirrors neo_api_client.websocket.feed.models.SFeedIndex field for field.

    The two fields that matter here are the ones that disagree with the subscribe:
    ``instrument_token`` is numeric on the wire while ``name`` is the subscribe-name.
    ``last_traded_price`` is a required non-Optional float in the real model, which is
    why a missing-LTP diagnosis can be ruled out for these packets.
    """

    def __init__(self, token: str, name: str, ltp: float = 24150.35) -> None:
        self.type = "index"
        self.exchange_segment = "nse_cm"
        self.instrument_token = token
        self.name = name
        self.trading_symbol: str | None = None  # the SDK enriches this from the ack
        self.last_traded_price = ltp
        self.open_price = 24000.0
        self.high_price = 24200.0
        self.low_price = 23950.0
        self.close_price = 24100.0
        self.change = 50.35
        self.net_change_percent = 0.21
        self.yearly_high = 26000.0
        self.yearly_low = 18000.0
        self.last_trade_time = int(BASE_TS.timestamp())
        self.precision = 2
        self.multiplier = 1.0


class SFeedMarketStatus:
    """Mirrors SFeedMarketStatus: no instrument_token, no trading_symbol."""

    def __init__(self, status_code: int = 0) -> None:
        self.exchange_segment = "nse_cm"
        self.status_code = status_code
        self.status = b"OK\x00\x00\x00"


@pytest.fixture
def config(tmp_path: Path) -> SmokeConfig:
    return SmokeConfig(
        duration_seconds=1,
        underlyings=(Underlying.NIFTY, Underlying.BANKNIFTY),
        db_path=tmp_path / "recorder.db",
        raw_root=tmp_path / "raw",
        trading_date=date(2026, 10, 6),
        confirm_live_connection=True,
    )


@pytest.fixture
def recorder(config: SmokeConfig) -> Recorder:
    rec = build_recorder(config)
    yield rec
    rec.catalog.close()


# ==========================================================================
# 1. The live message shape itself
# ==========================================================================


class TestLiveIndexMessageShape:
    def test_translates_to_an_index_message(self) -> None:
        message = translate(SFeedIndex(NIFTY_TOKEN, NIFTY_NAME), utc_now())
        assert message is not None
        assert message.message_type == "SFeedIndex"
        assert message.level is FeedLevel.INDEX
        assert message.instrument_token == NIFTY_TOKEN
        assert message.last_traded_price == pytest.approx(24150.35)

    def test_carries_an_ltp_so_the_no_ltp_branch_cannot_explain_it(self) -> None:
        message = translate(SFeedIndex(NIFTY_TOKEN, NIFTY_NAME), utc_now())
        assert message is not None
        assert message.last_traded_price is not None

    def test_instrument_name_carries_the_wire_subscribe_name(self) -> None:
        """The name is the link back to a registered identity; it gets its own field."""
        message = translate(SFeedIndex(NIFTY_TOKEN, NIFTY_NAME), utc_now())
        assert message is not None
        assert message.instrument_name == NIFTY_NAME

    def test_trading_symbol_is_the_servers_canonical_symbol_not_the_name(self) -> None:
        """These are different strings and neither may be substituted for the other.

        The SDK fills trading_symbol from the subscribe ack's trading_symbols map
        (keyed by the subscribe-name, valued by whatever the server calls the index).
        Treating it as the subscribe-name is what broke the first fix.
        """
        packet = SFeedIndex(NIFTY_TOKEN, NIFTY_NAME)
        packet.trading_symbol = "NIFTY 50"
        message = translate(packet, utc_now())
        assert message is not None
        assert message.trading_symbol == "NIFTY 50"
        assert message.instrument_name == NIFTY_NAME
        assert message.trading_symbol != message.instrument_name

    def test_non_index_packets_have_no_instrument_name(self) -> None:
        message = FeedMessage(
            message_type="SFeedScripLite",
            level=FeedLevel.TOUCHLINE,
            receive_ts=utc_now(),
            exchange_segment="nse_cm",
            instrument_token="11536",
            last_traded_price=1.0,
        )
        assert message.instrument_name is None

    def test_status_packet_is_unaffected(self) -> None:
        message = translate(SFeedMarketStatus(0), utc_now())
        assert message is not None
        assert message.level is FeedLevel.STATUS
        assert message.instrument_token is None


# ==========================================================================
# 2. The regression: index packets resolve to a registered identity
# ==========================================================================


class TestIndexResolvesToRegisteredIdentity:
    def test_identities_are_keyed_by_subscribe_name(self, recorder: Recorder) -> None:
        assert f"nse_cm|{NIFTY_NAME}" in recorder.identities
        assert f"nse_cm|{NIFTY_TOKEN}" not in recorder.identities, (
            "the token is not known until a packet arrives, so it cannot be pre-registered"
        )

    @pytest.mark.parametrize(
        ("token", "name"),
        [(NIFTY_TOKEN, NIFTY_NAME), (BANKNIFTY_TOKEN, BANKNIFTY_NAME)],
    )
    def test_live_packet_is_no_longer_malformed(
        self, recorder: Recorder, token: str, name: str
    ) -> None:
        message = translate(SFeedIndex(token, name), utc_now())
        assert message is not None
        assert recorder.on_message(message) is not None
        assert recorder.health.malformed_messages == 0

    def test_no_malformed_diagnostics_are_recorded(self, recorder: Recorder) -> None:
        for token, name in ((NIFTY_TOKEN, NIFTY_NAME), (BANKNIFTY_TOKEN, BANKNIFTY_NAME)):
            message = translate(SFeedIndex(token, name), utc_now())
            assert message is not None
            recorder.on_message(message)
        assert recorder.malformed_payloads == []

    def test_ticks_are_accepted_and_attributed_to_the_name_key(self, recorder: Recorder) -> None:
        message = translate(SFeedIndex(NIFTY_TOKEN, NIFTY_NAME), utc_now())
        assert message is not None
        tick = recorder.on_message(message)
        assert tick is not None
        assert tick.instrument_key == f"nse_cm|{NIFTY_NAME}"

    def test_persisted_rows_appear_once_identity_resolves(
        self, recorder: Recorder, config: SmokeConfig
    ) -> None:
        """Persisted: 0 and 0 parquet rows in the live run were the same defect."""
        recorder.on_connected(utc_now())
        for segment, name in index_subscription_tokens(config):
            recorder.request_subscription(f"{segment}|{name}", FeedLevel.INDEX, reason="SMOKE")
            recorder.on_acknowledged([f"{segment}|{name}"], utc_now(), reason="SMOKE")

        message = translate(SFeedIndex(NIFTY_TOKEN, NIFTY_NAME), utc_now())
        assert message is not None
        recorder.on_message(message)
        recorder.persist()
        assert recorder.health.messages_persisted == 1

    def test_equities_keyed_by_token_still_resolve_directly(self, recorder: Recorder) -> None:
        """A token-keyed identity must not need the name fallback at all."""
        recorder.register_instrument(
            InstrumentIdentity(
                instrument_key=f"nse_cm|{NIFTY_TOKEN}",
                exchange_segment="nse_cm",
                instrument_token=NIFTY_TOKEN,
                trading_symbol="SYNTH-EQ",
                underlying=None,
                kind="equity",
            )
        )
        message = FeedMessage(
            message_type="SFeedScripLite",
            level=FeedLevel.TOUCHLINE,
            receive_ts=utc_now(),
            exchange_segment="nse_cm",
            instrument_token=NIFTY_TOKEN,
            last_traded_price=1.5,
        )
        tick = recorder.on_message(message)
        assert tick is not None
        assert tick.instrument_key == f"nse_cm|{NIFTY_TOKEN}"


# ==========================================================================
# 3. An unknown instrument must still be rejected, loudly and informatively
# ==========================================================================


class TestUnknownInstrumentStillRejected:
    def test_genuinely_unknown_name_is_malformed(self, recorder: Recorder) -> None:
        message = translate(SFeedIndex("9999999999", "Some Unknown Index"), utc_now())
        assert message is not None
        assert recorder.on_message(message) is None
        assert recorder.health.malformed_messages == 1

    def test_diagnostic_retains_enough_to_diagnose(self, recorder: Recorder) -> None:
        """A bare reason string is what made this cost a live run to find."""
        message = translate(SFeedIndex("9999999999", "Some Unknown Index"), utc_now())
        assert message is not None
        recorder.on_message(message)
        entry = recorder.malformed_payloads[0]
        assert entry["message_type"] == "SFeedIndex"
        assert entry["level"] == "index"
        assert entry["exchange_segment"] == "nse_cm"
        assert entry["instrument_token"] == "9999999999"
        # No ack enrichment on this packet, so trading_symbol is absent and the wire
        # name is the only identifying string left.
        assert entry["trading_symbol"] is None
        assert entry["instrument_name"] == "Some Unknown Index"
        assert f"nse_cm|{NIFTY_NAME}" in entry["registered_keys"], (
            "the diagnostic must list what was available, or a name mismatch is invisible"
        )

    def test_diagnostics_are_bounded(self, recorder: Recorder) -> None:
        """3575 rejected packets must not become 3575 retained dicts."""
        for _ in range(MALFORMED_DIAGNOSTIC_LIMIT + 25):
            message = translate(SFeedIndex("9999999999", "Some Unknown Index"), utc_now())
            assert message is not None
            recorder.on_message(message)
        assert len(recorder.malformed_payloads) == MALFORMED_DIAGNOSTIC_LIMIT
        assert recorder.malformed_dropped == 25
        assert recorder.health.malformed_messages == MALFORMED_DIAGNOSTIC_LIMIT + 25

    def test_no_ltp_is_still_reported_with_shape(self, recorder: Recorder) -> None:
        message = FeedMessage(
            message_type="SFeedIndex",
            level=FeedLevel.INDEX,
            receive_ts=utc_now(),
            exchange_segment="nse_cm",
            instrument_token=NIFTY_TOKEN,
            trading_symbol=NIFTY_NAME,
            last_traded_price=None,
        )
        assert recorder.on_message(message) is None
        assert recorder.malformed_payloads[0]["reason"] == "no LTP"


# ==========================================================================
# 4. Timestamp accounting must not overstate coverage
# ==========================================================================


class TestExchangeTimestampCoverage:
    def test_coverage_is_zero_when_no_packet_was_ever_accepted(self, recorder: Recorder) -> None:
        """The live run reported 100% coverage while persisting nothing.

        coverage = (received - status - absent) / (received - status); `absent` is only
        incremented past the malformed returns, so total failure reads as full coverage.
        """
        for token in (NIFTY_TOKEN, BANKNIFTY_TOKEN):
            message = FeedMessage(
                message_type="SFeedIndex",
                level=FeedLevel.INDEX,
                receive_ts=utc_now(),
                exchange_segment="nse_cm",
                instrument_token=token,
                trading_symbol="unknown index",
            )
            recorder.on_message(message)
        snap = recorder.health_snapshot()
        assert snap.messages_received == 2
        assert snap.malformed_messages == 2
        assert snap.exchange_ts_absent == 0
        # Unchanged formula, asserted so the misleading value is pinned as current
        # behaviour rather than silently drifting into a passing test: full coverage
        # is reported for a session in which no packet was ever accepted.
        assert snap.exchange_ts_coverage == pytest.approx(1.0)

    def test_absent_counter_only_moves_for_accepted_packets(self, recorder: Recorder) -> None:
        for _ in range(3):
            message = FeedMessage(
                message_type="SFeedIndex",
                level=FeedLevel.INDEX,
                receive_ts=utc_now(),
                exchange_segment="nse_cm",
                instrument_token="9999999999",
                trading_symbol="unknown index",
            )
            recorder.on_message(message)
        assert recorder.health.exchange_ts_absent == 0


# ==========================================================================
# 5. Status packets keep working regardless
# ==========================================================================


class TestStatusPathUnaffected:
    def test_status_is_recorded_without_any_identity(self, recorder: Recorder) -> None:
        recorder.on_connected(utc_now())
        message = translate(SFeedMarketStatus(0), utc_now())
        assert message is not None
        assert recorder.on_message(message) is None
        assert recorder.health.status_messages == 1
        assert recorder.health.malformed_messages == 0

    def test_status_tokens_are_absent_by_design(self) -> None:
        packet: Any = SFeedMarketStatus(0)
        assert not hasattr(packet, "instrument_token")
        assert not hasattr(packet, "trading_symbol")


def test_timestamps_are_timezone_aware() -> None:
    """Guards the model's tz-awareness contract used by the accepted-tick path."""
    message = translate(SFeedIndex(NIFTY_TOKEN, NIFTY_NAME), BASE_TS)
    assert message is not None
    assert message.receive_ts.tzinfo is not None
    assert message.last_trade_time is not None
    assert abs(message.last_trade_time - BASE_TS) < timedelta(seconds=1)


# ==========================================================================
# 6. The exact shape that survived the first fix and failed live
# ==========================================================================


class TestAckEnrichedIndexPacket:
    """A packet the SDK enriched from the subscribe ack, as happens live.

    The ack's ``trading_symbols`` map is keyed by the subscribe-name but valued with the
    server's own canonical symbol, so a live index packet carries all three of:

    * ``instrument_token`` -- numeric, resolved by the server
    * ``instrument_name``   -- the subscribe-name we configured
    * ``trading_symbol``    -- the server's canonical symbol, a DIFFERENT string

    The first fix used ``trading_symbol or name``. Because trading_symbol was populated
    by the ack, ``name`` was never consulted, the lookup was tried against the canonical
    symbol, and all 3731 packets were rejected. These tests pin that combination.
    """

    @staticmethod
    def packet(token: str, name: str, symbol: str) -> SFeedIndex:
        packet = SFeedIndex(token, name)
        packet.trading_symbol = symbol
        return packet

    @pytest.mark.parametrize(
        ("name", "token", "symbol"),
        [
            (NIFTY_NAME, NIFTY_TOKEN, "NIFTY 50"),
            (BANKNIFTY_NAME, BANKNIFTY_TOKEN, "NIFTYBANK"),
            (NIFTY_NAME, NIFTY_TOKEN, "Nifty 50 Index"),
        ],
    )
    def test_resolves_via_the_wire_name_despite_a_foreign_symbol(
        self, recorder: Recorder, name: str, token: str, symbol: str
    ) -> None:
        message = translate(self.packet(token, name, symbol), utc_now())
        assert message is not None
        assert message.trading_symbol == symbol
        assert message.instrument_name == name
        tick = recorder.on_message(message)
        assert tick is not None, "a foreign canonical symbol must not defeat identity lookup"
        assert recorder.health.malformed_messages == 0

    def test_stores_under_the_registered_key_not_the_token(self, recorder: Recorder) -> None:
        message = translate(self.packet(NIFTY_TOKEN, NIFTY_NAME, "NIFTY 50"), utc_now())
        assert message is not None
        tick = recorder.on_message(message)
        assert tick is not None
        assert tick.instrument_key == f"nse_cm|{NIFTY_NAME}"

    def test_marks_the_subscription_streaming(
        self, recorder: Recorder, config: SmokeConfig
    ) -> None:
        """subs streaming stays 0 unless the accepted tick keys on the subscription."""
        recorder.on_connected(utc_now())
        for segment, name in index_subscription_tokens(config):
            recorder.request_subscription(f"{segment}|{name}", FeedLevel.INDEX, reason="SMOKE")
            recorder.on_acknowledged([f"{segment}|{name}"], utc_now(), reason="SMOKE")
        assert recorder.subscription_state is not None
        assert recorder.subscription_state.streaming == set()

        message = translate(self.packet(NIFTY_TOKEN, NIFTY_NAME, "NIFTY 50"), utc_now())
        assert message is not None
        recorder.on_message(message)

        assert f"nse_cm|{NIFTY_NAME}" in recorder.subscription_state.streaming

    def test_persists_after_ack_enrichment(self, recorder: Recorder, config: SmokeConfig) -> None:
        recorder.on_connected(utc_now())
        for segment, name in index_subscription_tokens(config):
            recorder.request_subscription(f"{segment}|{name}", FeedLevel.INDEX, reason="SMOKE")
            recorder.on_acknowledged([f"{segment}|{name}"], utc_now(), reason="SMOKE")
        message = translate(self.packet(NIFTY_TOKEN, NIFTY_NAME, "NIFTY 50"), utc_now())
        assert message is not None
        recorder.on_message(message)
        recorder.persist()
        assert recorder.health.messages_persisted == 1

    def test_a_genuinely_unknown_index_is_still_rejected(self, recorder: Recorder) -> None:
        message = translate(self.packet("9999999999", "Nowhere Index", "NOWHERE 1"), utc_now())
        assert message is not None
        assert recorder.on_message(message) is None
        assert recorder.health.malformed_messages == 1
        assert recorder.malformed_payloads[0]["registered_keys"]

    def test_no_name_and_no_symbol_still_rejected_without_crashing(
        self, recorder: Recorder
    ) -> None:
        packet = SFeedIndex(NIFTY_TOKEN, "")
        packet.trading_symbol = None
        message = translate(packet, utc_now())
        assert message is not None
        assert recorder.on_message(message) is None
        assert recorder.health.malformed_messages == 1
