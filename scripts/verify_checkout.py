"""Verify the Git checkout contains everything the application needs.

This exists because of a real repository-integrity failure. A bare ``data/`` rule in
``.gitignore`` matches that directory name at any depth, so it silently excluded
``src/tradepulse/data/`` -- the provider Protocol, the Kotak provider, and the
synthetic fixtures ``tests/conftest.py`` imports. Five modules were present in the
developer's working tree but absent from every commit, so pytest passed locally and CI
failed on a clean checkout with ``ModuleNotFoundError: No module named
'tradepulse.data'``.

Two separate assertions are needed, and only together do they prevent a repeat:

1. **Consequence** -- every required module is present in ``git ls-tree HEAD``, i.e. in
   what a fresh clone actually receives.
2. **Cause** -- no required source path matches an ignore rule.

Assertion 1 alone is not enough to catch a regression *before* it happens. Gitignore
does not untrack files that are already committed, so re-adding a broad ``data/`` rule
would leave the committed tree intact and only break the *next* newly created file in
that directory. Assertion 2 is what makes the mistake visible immediately.

Run it directly (``python scripts/verify_checkout.py``) or via ``tests/unit/
test_repo_hygiene.py``. Standard library only, no absolute-path assumptions, and
portable across macOS and Linux.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = "src/tradepulse"

# The importable sub-packages the application and its test suite depend on. Each must
# carry an ``__init__.py`` in the committed tree. `data` is listed explicitly because it
# is the package that was lost; the derived check below covers everything else.
REQUIRED_PACKAGES = (
    "backtest",
    "config",
    "data",
    "data/providers",
    "domain",
    "execution",
    "indicators",
    "recorder",
    "resample",
    "storage",
    "strategy",
)

# The exact modules the historical incident removed. Asserted separately from the
# package list so a failure names the real regression rather than a generic count.
HISTORICALLY_LOST_MODULES = (
    "src/tradepulse/data/__init__.py",
    "src/tradepulse/data/providers/__init__.py",
    "src/tradepulse/data/providers/base.py",
    "src/tradepulse/data/providers/kotak_neo.py",
    "src/tradepulse/data/providers/synthetic.py",
)

# Files the suite or the build needs but which live outside src/.
REQUIRED_TEST_FILES = (
    "tests/__init__.py",
    "tests/conftest.py",
    "tests/unit/__init__.py",
    "tests/property/__init__.py",
    "tests/golden/__init__.py",
    "tests/unit/test_repo_hygiene.py",
)

REQUIRED_CONFIG_TEMPLATES = (
    "config/strategy.yaml",
    "config/costs.yaml",
    "config/underlyings.yaml",
    "config/data_sources.yaml",
)

REQUIRED_PROJECT_FILES = ("pyproject.toml", "uv.lock", ".python-version", ".gitignore")

REQUIRED_DOCS = ("README.md", "SECURITY.md", "CONTRIBUTING.md", "DESIGN.md", "LICENSE")

# Must stay publishable: variable names only, empty values.
REQUIRED_EXAMPLE_FILES = (".env.example",)


def _git(*args: str, root: Path = ROOT) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def committed_paths(root: Path = ROOT) -> set[str]:
    """Every path in the committed tree -- exactly what a fresh clone receives.

    Deliberately uses ``ls-tree HEAD`` rather than ``ls-files``: the index reflects the
    developer's staged state, the commit is what everyone else gets.
    """
    return set(_git("ls-tree", "-r", "HEAD", "--name-only", root=root).split())


def is_ignored(path: str, root: Path = ROOT) -> bool:
    """True when an ignore rule matches `path`.

    ``--no-index`` is essential. Without it git skips paths that are already tracked,
    so it would report a source package as *not* ignored and the regression below could
    never be detected in advance: restoring a broad ``data/`` rule leaves the committed
    tree intact, and the rule stays invisible until a new file is created underneath it.
    With ``--no-index`` git evaluates the rules against the path directly, so the cause
    is reported the moment it exists.
    """
    return (
        subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", path],
            cwd=root,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


#: Trees whose Python files must be committed. ``src/`` is the application, ``tests/``
#: matters because an ignored test file silently reduces coverage while CI stays green,
#: and ``scripts/`` holds the tooling CI itself depends on.
CHECKED_TREES = ("src", "scripts", "tests")


def source_modules_on_disk(root: Path = ROOT) -> list[str]:
    """Every ``.py`` file under the checked trees, relative to the repository root.

    Derived from the filesystem rather than a hardcoded list, so adding a module or a
    whole new package needs no change here.
    """
    found: list[str] = []
    for tree in CHECKED_TREES:
        base = root / tree
        if not base.is_dir():
            continue
        found += [
            str(p.relative_to(root)) for p in base.rglob("*.py") if "__pycache__" not in p.parts
        ]
    return sorted(found)


def check(root: Path = ROOT) -> list[str]:
    """Return a list of integrity problems. Empty means the checkout is sound."""
    problems: list[str] = []
    try:
        committed = committed_paths(root)
    except RuntimeError as exc:
        return [f"cannot inspect the committed tree: {exc}"]

    # 1. Every required sub-package is importable from a clean clone.
    for package in REQUIRED_PACKAGES:
        init = f"{PACKAGE_ROOT}/{package}/__init__.py"
        if init not in committed:
            problems.append(f"missing from the committed tree: {init}")

    # 2. The modules lost in the historical incident, named explicitly.
    for module in HISTORICALLY_LOST_MODULES:
        if module not in committed:
            problems.append(
                f"REGRESSION: {module} is absent from the committed tree. A broad "
                "ignore rule (e.g. an unanchored `data/`) is excluding a source package."
            )

    # 3. Every module present on disk must also be committed, so a file that exists for
    #    the developer but is invisible to everyone else cannot pass unnoticed.
    for module in source_modules_on_disk(root):
        if module not in committed:
            problems.append(f"present on disk but not committed (ignored away?): {module}")

    # 4. The cause, checked separately. Gitignore does not untrack what is already
    #    committed, so an over-broad rule would otherwise stay invisible until a new
    #    file was added under it.
    for module in source_modules_on_disk(root):
        if is_ignored(module, root):
            problems.append(
                f"required source module is matched by an ignore rule: {module}. "
                "Anchor directory rules with a leading slash (e.g. `/data/`)."
            )

    # 5. Everything outside src/ that the build, suite, or repository needs.
    required = (
        *REQUIRED_TEST_FILES,
        *REQUIRED_CONFIG_TEMPLATES,
        *REQUIRED_PROJECT_FILES,
        *REQUIRED_DOCS,
        *REQUIRED_EXAMPLE_FILES,
    )
    for path in required:
        if path not in committed:
            problems.append(f"missing from the committed tree: {path}")

    # 6. .env.example must remain publishable; it is the credential-name template.
    for path in REQUIRED_EXAMPLE_FILES:
        if is_ignored(path, root):
            problems.append(f"{path} must stay trackable (it holds variable names only)")

    # 7. Root runtime artifacts must stay out of the repository.
    for path in ("data/recorder.db", "data/raw/sample.parquet", "logs/x.log", "artifacts/x"):
        if not is_ignored(path, root):
            problems.append(f"runtime artifact is not ignored: {path}")

    return problems


def main() -> int:
    problems = check()
    if problems:
        print(f"checkout integrity FAILED ({len(problems)} problem(s)):")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    committed = committed_paths()
    modules = source_modules_on_disk()
    print(
        f"checkout integrity OK: {len(modules)} source modules, "
        f"{len(REQUIRED_PACKAGES)} packages, {len(committed)} committed paths verified"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
