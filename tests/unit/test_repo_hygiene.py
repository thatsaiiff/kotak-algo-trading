"""No source package may be excluded from git by an ignore rule.

This exists because of a real defect. A bare ``data/`` line in ``.gitignore`` matches
that directory name at *any* depth, so it silently excluded the entire
``src/tradepulse/data/`` package -- the data-provider interface, the Kotak provider,
and the synthetic fixtures that ``tests/conftest.py`` imports. The working tree kept
working because the files were still on disk, so every local check passed and 81 files
committed cleanly while the package was missing from the repository.

GitHub CI caught it on its first run with::

    ModuleNotFoundError: No module named 'tradepulse.data'

Local runs cannot see this class of bug because the files are present on disk whether
or not git tracks them. Only a clean clone reveals it. This test closes the gap by
asserting that every module under ``src/`` is actually trackable.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "tradepulse"


def _is_ignored(path: Path) -> bool:
    """True when git would exclude `path`."""
    result = subprocess.run(
        ["git", "check-ignore", "-q", str(path)],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def _tracked(path: Path) -> bool:
    result = subprocess.run(
        ["git", "ls-files", "--error-unmatch", str(path.relative_to(ROOT))],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


class TestNoPackageIsIgnoredAway:
    def test_tradepulse_exists(self) -> None:
        assert SRC.is_dir(), "src/tradepulse must exist; this test assumes the normal layout"

    @pytest.mark.parametrize(
        "path",
        sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts),
        ids=lambda p: str(p.relative_to(SRC)),
    )
    def test_module_is_not_ignored(self, path: Path) -> None:
        assert not _is_ignored(path), (
            f"{path.relative_to(ROOT)} is excluded by .gitignore. An unanchored directory "
            "rule (e.g. `data/`) matches at any depth and can swallow a package. Anchor "
            "it with a leading slash."
        )

    @pytest.mark.parametrize(
        "path",
        sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts),
        ids=lambda p: str(p.relative_to(SRC)),
    )
    def test_module_is_tracked_by_git(self, path: Path) -> None:
        assert _tracked(path), (
            f"{path.relative_to(ROOT)} exists on disk but is not tracked. It would be "
            "missing from a fresh clone, which is how the missing src/tradepulse/data "
            "package reached CI."
        )

    def test_data_provider_package_is_present_and_tracked(self) -> None:
        """The package that was lost. Asserted explicitly so it cannot regress."""
        for name in ("base.py", "kotak_neo.py", "synthetic.py"):
            path = SRC / "data" / "providers" / name
            assert path.is_file(), f"{path} must exist"
            assert _tracked(path), f"{path} must be tracked"

    def test_ignore_rules_still_exclude_root_runtime_artifacts(self) -> None:
        """The fix must not have weakened the original protection."""
        for name in ("data/recorder.db", "data/raw/x.parquet", "logs/x.log", "artifacts/a"):
            assert _is_ignored(ROOT / name), f"{name} must stay ignored"

    def test_env_example_is_still_publishable(self) -> None:
        assert not _is_ignored(ROOT / ".env.example")


class TestEveryPythonSourceFileIsTracked:
    """Catches the same class of bug anywhere in the importable tree."""

    @pytest.mark.parametrize(
        "path",
        sorted(p for p in (ROOT / "src").rglob("*.py") if "__pycache__" not in p.parts),
        ids=lambda p: str(p.relative_to(ROOT)),
    )
    def test_tracked(self, path: Path) -> None:
        assert _tracked(path), f"{path.relative_to(ROOT)} is on disk but not tracked"
