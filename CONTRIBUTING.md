# Contributing

## Setup

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

This repository is developed against `uv`; please use it rather than `pip`.

## Running the checks

All four must pass before you open a pull request:

```bash
uv run pytest                    # 475 tests, fully offline
uv run ruff check .
uv run ruff format --check .
uv run mypy                      # strict = true, configured in pyproject.toml
```

`ruff format` is the formatter of record. If it reports a diff:

```bash
uv run ruff format .
```

`mypy` is already strict via `pyproject.toml`; do not add `--strict` on the command
line, as it overrides `no_implicit_reexport` and produces findings unrelated to your
change.

## The test suite is offline

The suite must run **with no credentials and no network**. Every test either fakes the
feed or replays a captured message shape through the real translation code.

If you are testing something that touches the feed adapter, fake at the
`MarketDataFeedSession` boundary rather than calling the SDK:

```python
monkeypatch.setattr(smoke_runner, "MarketDataFeedSession", lambda *a, **k: FakeSession())
```

Live behaviour is verified deliberately and separately with `record-smoke`, not by
committing a test that needs credentials.

## Credentials

**Never commit a credential** — not in source, tests, config, commit messages, PR
descriptions, or chat. See [SECURITY.md](SECURITY.md) in full.

To run the live smoke test, keep your credential file outside the repository:

```bash
uv run --env-file ~/.config/tradepulse.env tradepulse \
  --config-dir config record-smoke \
  --duration 300 --confirm-live-connection
```

TOTP and MPIN are prompted interactively and must never be placed in a file, an
environment variable, or a shell history entry.

## Change policy

### Requires explicit review, do not self-merge

- **Live order execution**, or any change that makes an order reachable. The market-data
  boundary is deliberate; weakening it is a design decision, not a refactor.
- **Changes to strategy behaviour** — indicators, regime gating, entry/exit rules, stop
  logic, sizing, R-multiples. These invalidate recorded results and backtests.
- **Changes to raw storage or the data model.** Captured ticks are the source of truth;
  reshaping them retroactively invalidates the dataset.
- **Changes to data provenance.** Never relax the rule that only genuinely observed
  market data reaches storage, and never weaken the `source=SYNTHETIC` stamping.

### Normally fine in a pull request

- Tests, including new edge cases.
- Recorder reliability, gap handling, recovery, and health reporting.
- Documentation, and the offline diagnostic commands.
- Performance work that does not change recorded values.

### Preservation rules

- `DESIGN.md` is an append-only record. Add a new section for new decisions; do not
  rewrite the decision log or the strategy specification.
- The unresolved-parameter register (`tradepulse unresolved`) is the place for research
  parameters that are not yet decided. Do not resolve one silently.
- If a value is genuinely unavailable, record it as `UNRESOLVED` with the nulls set
  explicitly and the exclusion reported. **Never fabricate a value to make output look
  complete.**

## Reporting problems

Bugs are welcome as issues. Security problems must **not** be filed publicly — follow the
private reporting path in [SECURITY.md](SECURITY.md).