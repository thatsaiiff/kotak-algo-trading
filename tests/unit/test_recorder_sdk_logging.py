"""SDK log suppression must happen before the lazy SDK import.

Offline: no Kotak API call and no WebSocket connection is made anywhere in this file.
The SDK is imported in a subprocess rooted in a temporary directory so the assertions
about ``logs/neo-api-client.log`` are hermetic.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tradepulse.recorder.feed_kotak import (
    SDK_LOG_FILE_ENV,
    MarketDataFeedSession,
    configure_sdk_logging,
)

ROOT = Path(__file__).resolve().parents[2]

CONSUMER_KEY = "synthetic-consumer-key"


def _is_ignored(path: Path) -> bool:
    """True when git would exclude `path`."""
    return (
        subprocess.run(
            ["git", "check-ignore", "-q", str(path)],
            cwd=ROOT,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def session() -> MarketDataFeedSession:
    return MarketDataFeedSession(
        {
            "KOTAK_CONSUMER_KEY": CONSUMER_KEY,
            "KOTAK_MOBILE": "+919999999999",
            "KOTAK_UCC": "SYNTH1",
        },
        lambda: "999999",
        lambda: "999999",
    )


# ==========================================================================
# 1. The switch itself
# ==========================================================================


class TestConfigureSdkLogging:
    def test_defaults_to_disabled(self) -> None:
        env: dict[str, str] = {}
        assert configure_sdk_logging(env) == "false"
        assert env[SDK_LOG_FILE_ENV] == "false"

    def test_disabled_by_default_when_touching_the_real_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(SDK_LOG_FILE_ENV, raising=False)
        assert configure_sdk_logging() == "false"
        assert os.environ[SDK_LOG_FILE_ENV] == "false"

    def test_a_deliberate_opt_in_is_respected(self) -> None:
        """An operator who asked for the file log keeps it; we never overwrite."""
        env = {SDK_LOG_FILE_ENV: "true"}
        assert configure_sdk_logging(env) == "true"
        assert env[SDK_LOG_FILE_ENV] == "true"

    def test_any_existing_value_is_left_untouched(self) -> None:
        env = {SDK_LOG_FILE_ENV: "anything-else"}
        assert configure_sdk_logging(env) == "anything-else"
        assert env[SDK_LOG_FILE_ENV] == "anything-else"

    def test_is_idempotent(self) -> None:
        env: dict[str, str] = {}
        first = configure_sdk_logging(env)
        second = configure_sdk_logging(env)
        assert first == second == "false"
        assert list(env) == [SDK_LOG_FILE_ENV]

    def test_touches_no_other_variable(self) -> None:
        env: dict[str, str] = {"UNRELATED": "keep-me"}
        configure_sdk_logging(env)
        assert env["UNRELATED"] == "keep-me"


# ==========================================================================
# 2. Ordering: the switch is set before the lazy SDK import
# ==========================================================================


class TestOrderingBeforeImport:
    @staticmethod
    def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub out the only step that would talk to Kotak.

        ``_build_client`` is still executed for real -- including the lazy SDK import and
        client construction -- but authentication is replaced so no HTTP request is ever
        issued and no credential is ever sent anywhere.
        """

        def stop(*args: object, **kwargs: object) -> None:
            raise AssertionError("no authentication may be attempted in this test")

        monkeypatch.setattr(MarketDataFeedSession, "_authenticate", stop)

    def test_environment_is_configured_before_the_sdk_is_imported(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A meta-path finder records the environment at the instant the import starts.

        That is the real question: the SDK attaches its file handler inside
        ``neo_api_client.logger`` at import time, so a value set afterwards is too late.
        """
        monkeypatch.delenv(SDK_LOG_FILE_ENV, raising=False)
        monkeypatch.delitem(sys.modules, "neo_api_client", raising=False)
        monkeypatch.chdir(tmp_path)
        self._no_network(monkeypatch)

        seen: list[str | None] = []

        class Recorder:
            def find_spec(self, name: str, path: object = None, target: object = None) -> None:
                if name == "neo_api_client":
                    seen.append(os.environ.get(SDK_LOG_FILE_ENV))
                return None  # defer to the real import machinery

        finder = Recorder()
        monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])

        with pytest.raises(AssertionError):
            session()._build_client()  # reaches the stub, never the network

        assert seen, "the SDK import was never attempted, so ordering is unproven"
        assert seen[0] == "false", "the SDK import began before logging was configured"

    def test_switch_survives_a_deliberate_opt_in_through_build(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(SDK_LOG_FILE_ENV, "true")
        monkeypatch.delitem(sys.modules, "neo_api_client", raising=False)
        monkeypatch.chdir(tmp_path)
        self._no_network(monkeypatch)

        with pytest.raises(AssertionError):
            session()._build_client()
        assert os.environ[SDK_LOG_FILE_ENV] == "true"


# ==========================================================================
# 3. The recorder cannot recreate the credential log
# ==========================================================================


def _run_in_tmp(tmp_path: Path, body: str) -> bool:
    """Run `body` in a fresh interpreter rooted at tmp_path; report if the log appeared."""
    script = textwrap.dedent(body)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"probe failed: {result.stderr[-800:]}"
    return (tmp_path / "logs" / "neo-api-client.log").exists()


class TestRecorderDoesNotRecreateTheLog:
    def test_positive_control_the_sdk_would_create_the_log(self, tmp_path: Path) -> None:
        """Guards against a vacuous test: without the switch the file really appears."""
        assert _run_in_tmp(
            tmp_path,
            """
            import os
            os.environ.pop("NEO_LOG_FILE_ENABLED", None)
            os.environ["NEO_LOG_LEVEL"] = "NOLOG"   # console only; file left at defaults
            import neo_api_client
            """,
        ), "SDK no longer writes a log file, so the mitigation is untestable"

    def test_recorder_initialisation_creates_no_log(self, tmp_path: Path) -> None:
        assert not _run_in_tmp(
            tmp_path,
            """
            import os
            os.environ.pop("NEO_LOG_FILE_ENABLED", None)
            os.environ["NEO_LOG_LEVEL"] = "NOLOG"
            from tradepulse.recorder.feed_kotak import configure_sdk_logging
            configure_sdk_logging()
            import neo_api_client
            """,
        ), "recorder configuration must stop the SDK writing its request-body log"

    def test_configure_is_what_prevents_it(self, tmp_path: Path) -> None:
        """Same interpreter, same SDK import, switch absent: file comes back."""
        assert _run_in_tmp(
            tmp_path,
            """
            import os
            os.environ.pop("NEO_LOG_FILE_ENABLED", None)
            os.environ["NEO_LOG_LEVEL"] = "NOLOG"
            import neo_api_client
            """,
        )

    def test_recorder_path_leaves_no_logs_directory(self, tmp_path: Path) -> None:
        _run_in_tmp(
            tmp_path,
            """
            import os
            os.environ.pop("NEO_LOG_FILE_ENABLED", None)
            os.environ["NEO_LOG_LEVEL"] = "NOLOG"
            from tradepulse.recorder.feed_kotak import configure_sdk_logging
            configure_sdk_logging()
            import neo_api_client
            """,
        )
        assert not (tmp_path / "logs").exists()


# ==========================================================================
# 4. Ignore rules stay in place
# ==========================================================================


class TestIgnoreRules:
    """Asserted by behaviour, not by matching a literal line.

    An earlier version compared against the literal text `logs/`, which quietly
    pinned the *unanchored* form. That unanchored form also matched
    `src/tradepulse/data/` and cost the repository its whole data-provider package.
    Asking git whether a path is ignored survives the rule being re-anchored.
    """

    @pytest.mark.parametrize(
        "path",
        ["logs/neo-api-client.log", "stray.log", "src/tradepulse/logs/x.log"],
    )
    def test_log_paths_are_still_ignored(self, path: str) -> None:
        probe = ROOT / path
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("probe", encoding="utf-8")
        try:
            assert _is_ignored(probe), f"{path} must stay ignored"
        finally:
            probe.unlink(missing_ok=True)
            for parent in (probe.parent, *probe.parents):
                if parent == ROOT or not parent.is_dir():
                    continue
                if not any(parent.iterdir()):
                    parent.rmdir()
