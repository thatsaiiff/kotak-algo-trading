"""The Git checkout must contain every module the application and suite need.

Offline. No Kotak connection, no credentials, no network.

These tests exist because of a real repository-integrity failure. A bare ``data/`` rule
in ``.gitignore`` matches that directory name at *any* depth, so it silently excluded
``src/tradepulse/data/`` -- the provider Protocol, the Kotak provider, and the synthetic
fixtures that ``tests/conftest.py`` imports. Five modules were present in the developer's
working tree but absent from every commit. All 475 tests passed locally; CI failed on a
clean checkout with ``ModuleNotFoundError: No module named 'tradepulse.data'``.

The checks below read the **committed tree** (``git ls-tree HEAD``), not the filesystem,
so they describe what a fresh clone receives. See ``scripts/verify_checkout.py`` for the
same logic invoked as a standalone CI step.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts.verify_checkout import (
    HISTORICALLY_LOST_MODULES,
    REQUIRED_CONFIG_TEMPLATES,
    REQUIRED_DOCS,
    REQUIRED_EXAMPLE_FILES,
    REQUIRED_PACKAGES,
    REQUIRED_PROJECT_FILES,
    REQUIRED_TEST_FILES,
    check,
    committed_paths,
    is_ignored,
    source_modules_on_disk,
)

ROOT = Path(__file__).resolve().parents[2]


class TestCheckoutIsSound:
    def test_no_integrity_problems(self) -> None:
        """The whole check in one assertion; the tests below localise any failure."""
        assert check(ROOT) == []

    def test_git_tree_is_readable(self) -> None:
        paths = committed_paths(ROOT)
        assert paths, "the committed tree must not be empty"
        assert "pyproject.toml" in paths


class TestHistoricallyLostPackageIsPresent:
    """Regression coverage for the exact incident, against repository-visible state."""

    @pytest.mark.parametrize("module", HISTORICALLY_LOST_MODULES, ids=lambda m: m)
    def test_module_is_in_the_committed_tree(self, module: str) -> None:
        assert module in committed_paths(ROOT), (
            f"{module} is absent from the committed tree. A broad ignore rule (e.g. an "
            "unanchored `data/`) is excluding a source package, so every fresh clone is "
            "broken while local runs still pass."
        )

    def test_data_provider_package_imports_present(self) -> None:
        """The package that was lost, asserted by import path rather than filename."""
        import tradepulse.data.providers.base
        import tradepulse.data.providers.kotak_neo
        import tradepulse.data.providers.synthetic  # noqa: F401

    @pytest.mark.parametrize("package", REQUIRED_PACKAGES)
    def test_package_has_a_tracked_init(self, package: str) -> None:
        init = f"src/tradepulse/{package}/__init__.py"
        assert init in committed_paths(ROOT), f"{init} must be committed to be importable"


class TestSourceModulesAreTrackedAndUnignored:
    @pytest.mark.parametrize("module", source_modules_on_disk(ROOT), ids=lambda m: m)
    def test_module_is_committed(self, module: str) -> None:
        assert module in committed_paths(ROOT), (
            f"{module} is on disk but not committed, so it is missing from every clone"
        )

    @pytest.mark.parametrize("module", source_modules_on_disk(ROOT), ids=lambda m: m)
    def test_module_is_not_ignored(self, module: str) -> None:
        """The *cause*, checked separately.

        Gitignore does not untrack what is already committed, so re-adding a broad
        ``data/`` rule would leave the committed tree intact and only break the next
        file created underneath it. This assertion is what makes the mistake visible
        before it does damage.
        """
        assert not is_ignored(module, ROOT), (
            f"{module} matches an ignore rule. A newly created file here would be "
            "silently excluded from every commit. Anchor directory rules with a "
            "leading slash, e.g. `/data/` instead of `data/`."
        )


class TestNoIgnoreRuleAccidentallyMatchesASourceDirectory:
    """Reproduces the historical failure mode by asking git, not by parsing .gitignore.

    Re-implementing gitignore matching in a test would be brittle. Instead a probe file
    is written into the directory that was previously swallowed and git is asked
    directly whether it would track it. A bare ``data/`` rule would report the probe as
    ignored; the anchored ``/data/`` rule does not.
    """

    @pytest.mark.parametrize(
        "directory",
        ["src/tradepulse/data", "src/tradepulse/data/providers"],
        ids=lambda d: d,
    )
    def test_git_would_track_a_new_file_in_this_directory(self, directory: str) -> None:
        probe = ROOT / directory / "_ignore_probe_.py"
        assert probe.parent.is_dir(), f"{directory} must exist"
        try:
            probe.write_text("probe\n", encoding="utf-8")
            assert not is_ignored(str(probe.relative_to(ROOT)), ROOT), (
                f"git would refuse to track a new file in {directory}. A broad ignore "
                "rule such as an unanchored `data/` matches at any depth and would "
                "exclude this source package. Anchor it: `/data/`."
            )
            result = subprocess.run(
                ["git", "status", "--porcelain", "--", str(probe.relative_to(ROOT))],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.stdout.strip() != "", (
                f"git does not report {directory}/_ignore_probe_.py as a new file, "
                "so it would never be added to a commit"
            )
        finally:
            probe.unlink(missing_ok=True)

    def test_root_data_directory_is_still_ignored(self) -> None:
        """The protection the anchoring is supposed to keep."""
        assert is_ignored("data/recorder.db", ROOT)
        assert is_ignored("data/raw/anything.parquet", ROOT)


class TestSupportingFilesAreCommitted:
    @pytest.mark.parametrize(
        "path",
        (
            *REQUIRED_TEST_FILES,
            *REQUIRED_CONFIG_TEMPLATES,
            *REQUIRED_PROJECT_FILES,
            *REQUIRED_DOCS,
            *REQUIRED_EXAMPLE_FILES,
        ),
        ids=lambda p: p,
    )
    def test_present_in_committed_tree(self, path: str) -> None:
        assert path in committed_paths(ROOT), f"{path} must be committed"

    def test_env_example_is_trackable(self) -> None:
        """The credential-name template must stay publishable."""
        assert not is_ignored(".env.example", ROOT)

    @pytest.mark.parametrize(
        "path",
        [
            "data/recorder.db",
            "data/raw/sample.parquet",
            "logs/x.log",
            "artifacts/x",
            "nohup.out",
            "stray.db",
            "local.env",
        ],
        ids=lambda p: p,
    )
    def test_runtime_and_credential_artifacts_stay_ignored(self, path: str) -> None:
        assert is_ignored(path, ROOT), f"{path} must stay ignored"
