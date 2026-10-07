# TradePulse

Algorithmic trading research engine for Indian markets, built against the Kotak Neo
API.

**Strategy v0.1 — EMA regime gate + 5-second crossover/retest, ATM 0DTE/1DTE options.**

> **Status: active research checkpoint. Not production. Not investment advice.**
>
> The live system is **market-data capture only**. It authenticates against Kotak,
> subscribes to market-data feeds, and writes raw ticks to local storage. **It cannot
> place an order** — see [Safety boundaries](#safety-boundaries).

---

## What this is, today

TradePulse exists because of a hard data constraint, not a preference.

Kotak Neo serves 1-minute bars at best and returns **nothing for expired contracts**.
The strategy trades 0DTE/1DTE options, which are expired by definition once you want to
research them. A 5-second EMA crossover cannot be reconstructed from 1-minute bars.

So the approved path is **record live data from today onward** and build the dataset
first. That recorder now works: live authentication, WebSocket subscription, and
Parquet persistence have all been validated against the real feed.

| Capability | State |
|---|---|
| Strategy / backtest engine | Implemented, fully tested offline |
| Live Kotak authentication (TOTP + MPIN) | **Working**, verified against the live API |
| Live market-data recorder (index feeds) | **Working**, verified against the live feed |
| Raw tick storage (Parquet + SQLite) | **Working** |
| Market-data-only safety boundary | Enforced by an allowlist proxy + static tests |
| Options recording | Not started — see [Roadmap](#roadmap) |
| Paper trading | Blocked on options data |
| **Live order execution** | **Not implemented and not enabled** |

---

## Safety boundaries

The recorder is structurally incapable of trading. This is not a configuration flag.

| Boundary | How it is enforced |
|---|---|
| No order path from the recorder | `MarketDataOnly` allowlist proxy wraps the SDK client; every order verb raises `OrderSurfaceBlockedError` and the attempt is recorded |
| No order path from the engine | Static AST scan asserts no engine module imports `execution`, `storage`, or a network library |
| No live execution adapter | `KotakExecutionAdapter.can_place_orders = False`; every method raises `NotImplementedError` |
| No fabricated data | No synthetic feed values reach storage; synthetic fixtures are confined to tests and stamped `source=SYNTHETIC` |

**No order can be placed by this repository in its current state.** Enabling live
execution would be a deliberate, separately-reviewed change — see
[CONTRIBUTING.md](CONTRIBUTING.md).

---

## Architecture

```
tradepulse/
├── config/                     YAML: strategy, costs, underlyings, data_sources
├── src/tradepulse/
│   ├── domain/                 enums, clock, candles, instruments, signals, trades
│   ├── indicators/             EMA, ATR, normalised slope, separation, crossover
│   ├── strategy/               regime, signal, stops, targets, machine
│   ├── backtest/               events, deterministic queue, ambiguity detection
│   ├── resample/               raw updates -> 1s/5s/1m/5m derived candles
│   ├── recorder/               live capture: feed adapter, catalog, gaps, recovery
│   ├── storage/                SQLite (WAL) schema and repositories
│   ├── data/providers/         Protocol, Capabilities, Kotak adapter, fixtures
│   ├── execution/              BrokerAdapter protocol + disabled stubs
│   ├── config/                 schema, loader, unresolved registry
│   └── cli.py                  command-line entry point
└── tests/
    ├── unit/  property/  golden/
```

### The two-layer store

Raw capture and derived research data are kept strictly separate, because derived
candles must never be mistaken for source data.

| Layer | Format | Contents |
|---|---|---|
| Raw | Parquet, partitioned by `date/segment_instrument` | One row per accepted tick, append-only |
| Catalog | SQLite (WAL) | Sessions, subscriptions, instruments, gaps, status events, health, partition manifests |

Derived candles are computed **from** the raw layer and are never primary. `verify-data`
audits a recorded trading date and reports partition and row-count agreement between the
two.

### Why recording is the critical path

Every backtest question — spread cost, fill realism, intrabar sequence, option premium
at the moment the underlying stop would trigger — needs data that Kotak's history API
does not provide. The recorder exists to manufacture that data going forward.

---

## Two values that are never conflated

| Quantity | Source | Recorded as |
|---|---|---|
| Underlying structural stop | Previous completed **underlying** 5s candle low − 4 ticks (long) / high + 4 ticks (short) | `underlying_stop_level`, `stop_trigger_source = UNDERLYING_STRUCTURAL` |
| Option premium | Actual traded instrument | `option_entry_price`, `option_exit_price`, `option_R_multiple` |

The option premium at which the underlying stop would trigger is `option_sl_premium`. It
requires real option quotes (**URP-10 / BLOCKER-A4**). When unavailable the trade is
recorded as `UNRESOLVED_OPTION_DATA` with `option_sl_premium = NULL`,
`risk_per_unit = NULL`, and `option_R_multiple = NULL`. It is excluded from R
aggregates, and the exclusion is reported, never hidden.

**No delta conversion and no synthetic option stop price exist anywhere in this code.**

---

## Install

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Credentials

**Credentials are never stored in this repository.** They are read from your local
environment at run time.

Create a file **outside** the repository:

```bash
umask 077
mkdir -p ~/.config
printf 'KOTAK_CONSUMER_KEY=<your consumer key>\nKOTAK_MOBILE=+91XXXXXXXXXX\nKOTAK_UCC=<your ucc>\n' \
  > ~/.config/tradepulse.env
chmod 600 ~/.config/tradepulse.env
```

`.env.example` documents the variable names only. `.gitignore` blocks `.env`, `*.env`,
and `tradepulse.env`, so an accidental local env file cannot be committed.

TOTP and MPIN are **never** read from the environment or a file. They are prompted
interactively at run time so they stay out of every file, log, and shell history.

See [SECURITY.md](SECURITY.md) before contributing.

## Commands

Offline diagnostics — no credentials, no network:

```bash
uv run tradepulse --config-dir config doctor        # environment checks
uv run tradepulse --config-dir config config        # effective configuration
uv run tradepulse --config-dir config unresolved    # unresolved research parameters
uv run tradepulse --config-dir config capabilities  # provider capability report
uv run tradepulse --config-dir config blockers      # exits non-zero while blockers stand
uv run tradepulse recorder-schema                   # raw capture schema
```

Live market-data capture — requires credentials and explicit confirmation:

```bash
uv run --env-file ~/.config/tradepulse.env tradepulse \
  --config-dir config record-smoke \
  --duration 300 --confirm-live-connection
```

`--confirm-live-connection` is mandatory and refuses to run without it. It opens a
**market-data-only** connection.

Post-run inspection:

```bash
uv run tradepulse verify-data --date 2026-10-06   # audit a recorded trading date
uv run tradepulse recover                          # inspect state after abnormal exit
```

## Tests

```bash
uv run pytest                    # 475 tests
uv run ruff check .
uv run ruff format --check .
uv run mypy                      # strict = true in pyproject
```

The suite runs **fully offline** — no credentials, no network, no real market data. Live
behaviour is covered by replaying captured message shapes through the real translation
and recording code.

| Area | Tests |
|---|---|
| `tests/unit` | 450 |
| `tests/property` | 10 |
| `tests/golden` | 15 |

Highest-value tests:

- `tests/property/test_no_lookahead.py::test_indicator_stack_prefix_is_stable` — appending
  future data cannot change any earlier indicator value.
- `tests/property/test_no_lookahead.py::test_tsl_monotonic_under_adversarial_ordering` — no
  bar sequence moves the trailing stop backwards.
- `tests/golden/test_session_replay.py::TestLongSessionHandComputed` — a full session with
  every TSL, fill price, and R value derived by hand in the docstring.
- `tests/unit/test_infrastructure.py::test_engine_sources_contain_no_network_imports` —
  static proof the engine has no network dependency.
- `tests/unit/test_recorder_index_tokens.py` — live index message shapes, including the
  subscribe-name vs numeric-token mismatch that broke early capture.

---

## Roadmap

1. **Options recording** — capture the option chain feed. This is the current blocker for
   every backtest that needs a real option premium.
2. **Backtest on real captured data** — replay recorded sessions through the engine.
3. **Dashboard** — inspect captured data, coverage, and session health.
4. **Paper trading** — requires options data and a decision on the data source.
5. **Live order execution** — a separate, explicitly-reviewed milestone with a
   deliberately different safety posture.

---

## Known limitations

- **The recorder is only validated on index feeds.** Option and equity market-picture
  feeds are implemented in the adapter but have never run against live data.
- **`RESULT: verified` is not a proof of life.** It currently checks internal bookkeeping
  consistency, not that data was captured. A session that received nothing can report
  `verified`. Judge a run by `msgs persisted` and `subs streaming` in the health block.
- **`exchange timestamp coverage` is only meaningful for accepted ticks.** Rejected
  packets are excluded from its numerator and denominator.
- Recording outside market hours yields almost no index data — Kotak publishes only the
  closing print to a new subscription after the close.

---

## Further reading

- [DESIGN.md](DESIGN.md) — architecture, data investigation, decision log, and the
  unresolved-parameter register.
- [SECURITY.md](SECURITY.md) — credential handling and reporting vulnerabilities.
- [CONTRIBUTING.md](CONTRIBUTING.md) — setup, checks, and change policy.