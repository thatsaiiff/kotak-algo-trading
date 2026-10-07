"""Authentication-step correctness and secret hygiene for the market-data session.

Offline: every SDK interaction is faked. No network, no live credentials.

Background: Kotak's ``totp_login`` is step one of a two-step handshake. The SDK returns
the server's payload rather than raising when ``raise_on_error`` is off, and even a 2xx
can carry an error body with no ``data`` block. The recorder previously ignored the
result of step one and always issued ``totp_validate``, which is how a rejected TOTP
surfaced later as a confusing 10564 instead of a clear failure at the right step.
"""

from __future__ import annotations

from typing import Any

import pytest

from tradepulse.recorder.feed_kotak import (
    AuthenticationFailedError,
    MarketDataFeedSession,
    load_credentials,
    redact,
    summarise_auth_failure,
)

# Synthetic values shaped like the real thing. Nothing here is a live credential.
CONSUMER_KEY = "synthetic-consumer-key"
MOBILE = "+919999999999"
UCC = "SYNTH1"
TOTP = "999999"
MPIN = "999999"

# A token-shaped string, to prove long opaque runs never reach a message.
TOKEN_LIKE = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo"  # 32 chars, base64-ish


class FakeMarketData:
    """Records which authentication steps were attempted and what they returned."""

    def __init__(self, login_result: Any = None, validate_result: Any = None) -> None:
        self.login_result = login_result
        self.validate_result = validate_result
        self.login_calls: list[dict[str, Any]] = []
        self.validate_calls: list[dict[str, Any]] = []

    def totp_login(self, **kwargs: Any) -> Any:
        self.login_calls.append(kwargs)
        if isinstance(self.login_result, BaseException):
            raise self.login_result
        return self.login_result

    def totp_validate(self, **kwargs: Any) -> Any:
        self.validate_calls.append(kwargs)
        if isinstance(self.validate_result, BaseException):
            raise self.validate_result
        return self.validate_result


def ok_login() -> dict[str, Any]:
    return {"data": {"token": TOKEN_LIKE, "sid": "sid-value", "ucc": UCC}}


def ok_validate() -> dict[str, Any]:
    return {"data": {"sid": "sid-value", "ucc": UCC}}


def session() -> MarketDataFeedSession:
    return MarketDataFeedSession(
        {
            "KOTAK_CONSUMER_KEY": CONSUMER_KEY,
            "KOTAK_MOBILE": MOBILE,
            "KOTAK_UCC": UCC,
        },
        lambda: TOTP,
        lambda: MPIN,
    )


# ==========================================================================
# 1. Step ordering: validate must not run unless login succeeded
# ==========================================================================


class TestStepOrdering:
    def test_successful_login_proceeds_to_validate(self) -> None:
        md = FakeMarketData(ok_login(), ok_validate())
        session()._authenticate(md)
        assert len(md.login_calls) == 1
        assert len(md.validate_calls) == 1, "a successful login must be followed by validate"

    def test_successful_login_forwards_credentials_to_login(self) -> None:
        md = FakeMarketData(ok_login(), ok_validate())
        session()._authenticate(md)
        call = md.login_calls[0]
        assert call["mobile_number"] == MOBILE
        assert call["ucc"] == UCC
        assert call["totp"] == TOTP
        assert md.validate_calls[0]["mpin"] == MPIN

    def test_error_payload_from_login_does_not_reach_validate(self) -> None:
        """The SDK returns the error body instead of raising; that must still stop."""
        md = FakeMarketData({"errorCode": "10564", "errorMessage": "Invalid credentials"})
        with pytest.raises(AuthenticationFailedError):
            session()._authenticate(md)
        assert len(md.login_calls) == 1
        assert md.validate_calls == [], "validate must not be sent without a sid and token"

    def test_login_raising_does_not_reach_validate(self) -> None:
        class SdkError(RuntimeError):
            pass

        md = FakeMarketData(SdkError("401 Unauthorized"))
        with pytest.raises(AuthenticationFailedError):
            session()._authenticate(md)
        assert md.validate_calls == [], "validate must not be sent after a raised login"

    def test_two_hundreds_without_a_data_block_is_still_a_failure(self) -> None:
        """A 2xx can carry an error body; ``data`` is the only success signal."""
        md = FakeMarketData({"Error": "Unexpected response format."})
        with pytest.raises(AuthenticationFailedError):
            session()._authenticate(md)
        assert md.validate_calls == []

    def test_non_mapping_login_result_is_a_failure(self) -> None:
        md = FakeMarketData(None)
        with pytest.raises(AuthenticationFailedError):
            session()._authenticate(md)
        assert md.validate_calls == []

    def test_validate_failure_surfaces_as_authentication_error(self) -> None:
        md = FakeMarketData(ok_login(), {"errorCode": "10565", "errorMessage": "Wrong MPIN"})
        with pytest.raises(AuthenticationFailedError, match="totp_validate"):
            session()._authenticate(md)
        assert len(md.validate_calls) == 1

    def test_validate_raising_surfaces_as_authentication_error(self) -> None:
        class SdkError(RuntimeError):
            pass

        md = FakeMarketData(ok_login(), SdkError("401 Unauthorized"))
        with pytest.raises(AuthenticationFailedError, match="totp_validate"):
            session()._authenticate(md)


# ==========================================================================
# 2. Error reporting must be clear but must never carry a secret
# ==========================================================================


class TestErrorsCarryNoSecrets:
    def test_login_error_names_the_failing_step(self) -> None:
        md = FakeMarketData({"errorCode": "10564", "errorMessage": "User not found"})
        with pytest.raises(AuthenticationFailedError, match="totp_login"):
            session()._authenticate(md)

    def test_error_message_does_not_echo_credential_values(self) -> None:
        md = FakeMarketData({"errorCode": "10564", "errorMessage": "User not found"})
        with pytest.raises(AuthenticationFailedError) as caught:
            session()._authenticate(md)
        message = str(caught.value)
        for secret in (CONSUMER_KEY, MOBILE, UCC, TOTP, MPIN):
            assert secret not in message, f"{secret!r} leaked into the error message"

    def test_message_redacts_digits_that_look_like_a_mobile_or_ucc(self) -> None:
        md = FakeMarketData({"errorMessage": f"no user for {MOBILE} / 12345678"})
        with pytest.raises(AuthenticationFailedError) as caught:
            session()._authenticate(md)
        message = str(caught.value)
        assert MOBILE not in message
        assert "12345678" not in message
        assert "<redacted>" in message

    def test_message_redacts_long_opaque_runs(self) -> None:
        md = FakeMarketData({"errorMessage": f"token {TOKEN_LIKE} rejected"})
        with pytest.raises(AuthenticationFailedError) as caught:
            session()._authenticate(md)
        assert TOKEN_LIKE not in str(caught.value)

    def test_success_payload_tokens_are_never_read_into_the_summary(self) -> None:
        """A failing validate must not surface the token/sid issued at login."""
        md = FakeMarketData(ok_login(), {"errorCode": "10565", "errorMessage": "Wrong MPIN"})
        with pytest.raises(AuthenticationFailedError) as caught:
            session()._authenticate(md)
        message = str(caught.value)
        assert TOKEN_LIKE not in message
        assert "sid-value" not in message

    def test_chained_sdk_exception_is_suppressed(self) -> None:
        """ApiException.__str__ embeds the raw HTTP body; keep it out of tracebacks."""

        class ApiError(RuntimeError):
            def __str__(self) -> str:
                return f"HTTP response body: {{'echo': '{UCC}'}}"

        md = FakeMarketData(ApiError("boom"))
        with pytest.raises(AuthenticationFailedError) as caught:
            session()._authenticate(md)
        assert caught.value.__cause__ is None
        assert UCC not in str(caught.value)


class TestRedactionHelper:
    def test_redacts_mobile_and_token_runs(self) -> None:
        out = redact(f"user {MOBILE} token {TOKEN_LIKE}")
        assert MOBILE not in out
        assert TOKEN_LIKE not in out

    def test_keeps_ordinary_diagnostic_text_readable(self) -> None:
        assert redact("User not found for given ucc") == "User not found for given ucc"

    def test_truncates_long_input(self) -> None:
        # Wordy diagnostic text with no credential-shaped run, so only the cap applies.
        assert len(redact("invalid credential " * 100)) == 200

    def test_summarise_reports_a_raised_cause_by_type_only(self) -> None:
        text = summarise_auth_failure("totp_login", None, cause=ValueError("secret body"))
        assert text == "totp_login raised ValueError"
        assert "secret body" not in text

    def test_summarise_ignores_a_non_mapping_payload(self) -> None:
        assert summarise_auth_failure("totp_login", "nope") == (
            "totp_login returned no usable session data"
        )

    def test_summarise_reports_a_missing_data_block(self) -> None:
        assert "no session data" in summarise_auth_failure("totp_login", {})


# ==========================================================================
# 3. Loader contract: values pass through verbatim
# ==========================================================================


class TestLoaderContract:
    """Credential values are forwarded exactly as supplied.

    Quote stripping and whitespace trimming were considered and deliberately NOT added:
    the UCC that produced error 10564 was confirmed clean on the wire (5 characters, no
    leading or trailing whitespace, no surrounding quotes), so there is no evidence of
    pollution to defend against. Silently rewriting a credential would risk corrupting a
    legitimate value. These tests pin that decision so it is revisited deliberately if a
    malformed value is ever actually observed.
    """

    def test_values_are_passed_through_verbatim(self) -> None:
        raw = {
            "KOTAK_CONSUMER_KEY": CONSUMER_KEY,
            "KOTAK_MOBILE": MOBILE,
            "KOTAK_UCC": UCC,
        }
        assert load_credentials(raw) == raw

    def test_loader_does_not_strip_whitespace(self) -> None:
        raw = {
            "KOTAK_CONSUMER_KEY": CONSUMER_KEY,
            "KOTAK_MOBILE": MOBILE,
            "KOTAK_UCC": f" {UCC} ",
        }
        assert load_credentials(raw)["KOTAK_UCC"] == f" {UCC} "

    def test_loader_does_not_strip_surrounding_quotes(self) -> None:
        quoted = f'"{UCC}"'
        raw = {
            "KOTAK_CONSUMER_KEY": CONSUMER_KEY,
            "KOTAK_MOBILE": MOBILE,
            "KOTAK_UCC": quoted,
        }
        assert load_credentials(raw)["KOTAK_UCC"] == quoted

    def test_missing_variable_names_are_reported_without_values(self) -> None:
        from tradepulse.recorder.feed_kotak import CredentialMissingError

        with pytest.raises(CredentialMissingError) as caught:
            load_credentials({"KOTAK_CONSUMER_KEY": CONSUMER_KEY})
        message = str(caught.value)
        assert "KOTAK_MOBILE" in message
        assert "KOTAK_UCC" in message
        assert CONSUMER_KEY not in message
