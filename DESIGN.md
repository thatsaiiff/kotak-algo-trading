# Kotak Algo Trading — Design & Architecture

Status: **DESIGN ONLY. NO IMPLEMENTATION.**
Mode: research / backtesting / paper-trading. No live order execution. No real money.
Rule: no fabricated market data. No parameter optimisation.

Revision 2 — incorporates approved storage decisions, ₹4 threshold interpretation,
SENSEX pending-verification state, and a verified investigation into Kotak Neo's
actual historical data capability.

> **Status note.** The "DESIGN ONLY" line above describes the original Checkpoint 1
> document and is retained as written. Implementation has since progressed: the engine,
> the live market-data recorder, and the Parquet + SQLite capture store are built and
> verified against the live feed. See sections 13–17 for the implementation records, and
> [README.md](README.md) for current status. **Live order execution remains disabled.**
> The decision log and strategy specification below are historical and unchanged.

---

## 0. Decision log

| # | Decision | Status | Notes |
|---|---|---|---|
| A | Repository | APPROVED | Fresh build in `~/kotak-algo-trading`. No code copied from `career-ops`. |
| B1 | Engine runtime | APPROVED | Python |
| B2 | Dashboard runtime | APPROVED | Next.js + React + Tailwind |
| S1 | Trade/signal storage | APPROVED | SQLite, WAL mode |
| S2 | Market dataset storage | APPROVED | Parquet |
| S3 | Analytical queries | APPROVED | DuckDB over Parquet |
| S4 | Postgres/Neon | DEFERRED | Repository interfaces kept clean for later. Not used initially. |
| U1 | ₹4 large-candle threshold | **RESOLVED** | Option premium, not index points. See §5.3. |
| U2 | Forced exit time | OPEN | Deliberately unresolved. See §8 config. |
| U3 | SENSEX | **UNKNOWN_PENDING_VERIFICATION** | Not assumed available. See §3.2. |
| U4 | First validation window | APPROVED | 10–20 trading days, single underlying |
| U5 | Expand to 6–12 months | DEFERRED | After engine validation |
| U6 | Data purchase | NOT APPROVED | Investigation only. Buy nothing yet. |
| — | Kotak Neo connection | NOT ATTEMPTED | No credentials used, no API call made. Documentation read only. |

### 0.1 Blocking finding from the data investigation

Kotak Neo's historical API **cannot supply the data this strategy requires**, for two independent
reasons documented in §9. Both are verified against Kotak's own published documentation, not assumed.
This is recorded as blocker **A1** and **A2**. It does not prevent writing the engine; it does
determine that no historical backtest can be run until an external dataset is chosen.

---

## 1. Proposed Python project structure

```
kotak-algo-trading/
├── pyproject.toml                  # uv-managed, src layout
├── uv.lock
├── README.md
├── .env.example                    # no secrets committed
├── config/
│   ├── strategy.yaml               # all tunables + UNRESOLVED markers
│   ├── costs.yaml                  # fields only, no guessed rates
│   ├── data_sources.yaml           # provider bindings (live disabled)
│   └── underlyings.yaml            # NIFTY/BANKNIFTY/SENSEX enablement state
├── src/tradepulse/
│   ├── __init__.py
│   ├── config/
│   │   ├── schema.py               # pydantic models
│   │   ├── loader.py               # yaml -> typed config
│   │   └── unresolved.py           # UNRESOLVED_RESEARCH_PARAMETER enforcement
│   ├── domain/
│   │   ├── enums.py                # Direction, Regime, ExitReason, SignalStatus, DataQuality
│   │   ├── candles.py              # Bar, Tick, BarSeries (immutable, tz-aware IST)
│   │   ├── instruments.py          # OptionContract, Underlying, expiry resolution
│   │   ├── signals.py
│   │   └── trades.py
│   ├── indicators/
│   │   ├── ema.py                  # streaming; lookahead impossible by construction
│   │   ├── atr.py                  # Wilder ATR-14
│   │   ├── slope.py                # (EMA_t - EMA_{t-N}) / ATR
│   │   ├── separation.py
│   │   └── intersection.py         # linear-interp cross price within a bar
│   ├── strategy/
│   │   ├── regime.py               # 5-min TRENDING/CHOPPY (hard gate)
│   │   ├── signal.py               # 5-sec clean crossover
│   │   ├── arming.py               # 60s window, first touch, same-bar exclusion
│   │   ├── stops.py                # underlying structural SL ± tick buffer
│   │   ├── trailing.py             # option-premium TSL, monotonic, body-mid rule
│   │   ├── candle_exit.py          # opposite-colour consecutive counter
│   │   ├── targets.py              # 1:2 / 1:3 on option premium
│   │   └── machine.py              # state machine (§5)
│   ├── data/
│   │   ├── providers/
│   │   │   ├── base.py             # DataProvider Protocol (§7)
│   │   │   ├── historical_file.py  # Parquet reader; refuses to synthesise
│   │   │   ├── kotak_neo_historical.py  # read-only; 1min floor; not wired yet
│   │   │   ├── synthetic.py        # unit tests only; stamps source=SYNTHETIC
│   │   │   └── kotak_neo_live.py   # STUB -> raise NotImplementedError
│   │   ├── repository.py           # Parquet-backed dataset store
│   │   ├── duckdb_analytics.py     # read-only analytical queries
│   │   ├── normalizer.py           # dedupe, gap detect, session filter
│   │   ├── resampler.py            # 1s/tick -> 5s -> 5m
│   │   └── calendar.py             # IST sessions, holidays, expiry resolution
│   ├── backtest/
│   │   ├── clock.py                # simulated time, no wall clock
│   │   ├── events.py               # event types + priority (§6)
│   │   ├── queue.py                # deterministic total order
│   │   ├── engine.py
│   │   ├── fills.py                # market fill + slippage + costs
│   │   ├── ambiguity.py            # OHLC-only conflict detection
│   │   ├── replay.py
│   │   └── metrics.py              # every dashboard number, from trades only
│   ├── execution/
│   │   ├── base.py                 # BrokerAdapter Protocol
│   │   ├── paper.py
│   │   └── kotak.py                # STUB -> raise NotImplementedError
│   ├── storage/
│   │   ├── db.py                   # SQLite, WAL, migrations
│   │   └── repositories/
│   │       ├── trades.py
│   │       ├── signals.py
│   │       ├── runs.py
│   │       └── equity.py
│   ├── analysis/
│   │   ├── diagnostics.py
│   │   └── attribution.py
│   └── cli.py                      # backtest|replay|paper|metrics|validate-data
├── scripts/
│   ├── validate_data.py
│   └── import_parquet.py
├── tests/
│   ├── unit/ contract/ golden/ property/
├── data/
│   ├── raw/                        # gitignored, immutable source files
│   ├── curated/                    # Parquet, partitioned by underlying/date/interval
│   └── reference/                  # calendars, contract metadata
└── artifacts/                      # gitignored; runs, reports
```

Intent (not installed): `pydantic`, `numpy`, `pyarrow`, `polars`, `duckdb`, `pytest`, `hypothesis`,
`typer`. `asyncpg` and `websockets` deferred — not needed until paper trading.

### 1.1 Storage topology

| Layer | Technology | Contents | Rationale |
|---|---|---|---|
| Trade store | SQLite (WAL) | runs, signals, trades, configs, unresolved marks, equity | Single-writer, zero-setup, transactional, trivially reproducible |
| Dataset store | Parquet | all tick/1s/5s bars, partitioned `underlying=/date=/interval=` | Columnar, compressed, DuckDB-native, immutable |
| Analytics | DuckDB | read-only queries over Parquet + attach SQLite | Zero-ETL; `ATTACH` both stores and join in one query |

Migration path to Postgres is preserved: `storage/repositories/` is the only module that knows
SQLite exists. Nothing in `strategy/`, `backtest/`, or `analysis/` issues SQL.

---

## 2. Proposed Next.js dashboard structure

Read-only. Never computes a strategy metric.

```
web/
├── package.json  next.config.mjs  tsconfig.json  postcss.config.mjs
├── src/
│   ├── app/
│   │   ├── layout.tsx              # dark terminal theme shell
│   │   ├── globals.css
│   │   ├── page.tsx                # Overview — 8 top cards
│   │   ├── equity/page.tsx
│   │   ├── trades/page.tsx
│   │   ├── trades/[id]/page.tsx    # single-trade drilldown
│   │   ├── diagnostics/page.tsx
│   │   ├── data-quality/page.tsx   # unresolved marks, ambiguous bars, coverage
│   │   └── replay/page.tsx
│   ├── components/
│   │   ├── cards/                  # TotalTrades, WinRate, ProfitFactor, NetPnL,
│   │   │                           # AvgR, MaxDD, Expectancy, Streak
│   │   ├── charts/                 # EquityCurve, DailyPnl, RDistribution, Drawdown,
│   │   │                           # MfeMae, ExitReasonBreakdown
│   │   ├── charts/brewer.ts        # underlying / 0DTE-vs-1DTE / time-of-day / 1:2-vs-1:3
│   │   ├── tables/TradeTable.tsx
│   │   └── ui/
│   ├── lib/
│   │   ├── api.ts                  # typed metrics client
│   │   ├── format.ts
│   │   └── theme.ts
│   └── types/
└── tests/
```

**Anti-fabrication contract**
- Dashboard reads only the Python metrics API, which derives only from persisted `trades`/`signals`.
- No client-side aggregation of raw bars into strategy metrics.
- Every card shows `source` + `as_of_run_id`.
- Unavailable metric renders an explicit **"insufficient data"** state — never `0`, never an estimate.
- Runs containing `source=SYNTHETIC` are rejected by the metrics layer.

---

## 3. Data models / entities

Timestamps: UTC stored, IST presented. `Asia/Kolkata`.

### 3.1 `OptionContract`
`contract_id`, `exchange` (NFO/BFO), `symbol`, `underlying`, `strike`, `option_type` (CE/PE),
`expiry`, `expiry_kind` (WEEKLY|MONTHLY), `tick_size`, `lot_size`, `instrument_token`, `source`, `verified_at`.

`tick_size` and `lot_size` always come from exchange spec or the provider's scrip master. Never hard-coded.

### 3.2 `UnderlyingConfig` (from `config/underlyings.yaml`)
`underlying`, `enabled` (ENABLED|DISABLED|UNKNOWN_PENDING_VERIFICATION),
`exchange_segment`, `data_verified_at`, `notes`.

```
NIFTY      = ENABLED
BANKNIFTY  = ENABLED
SENSEX     = UNKNOWN_PENDING_VERIFICATION
```

The engine treats `UNKNOWN_PENDING_VERIFICATION` as **not tradeable** and will not emit signals for it.
Flipping SENSEX to ENABLED requires evidence from the account (item D1).

### 3.3 `Tick`
`ts`, `instrument`, `last`, `bid`, `ask`, `qty`, `seq`, `source`.

### 3.4 `Bar`
`ts`, `instrument`, `underlying`, `interval` (5s|5m), `open`, `high`, `low`, `close`, `volume`,
`oi` (nullable — Kotak does not populate it in Phase 1),
`source` (TICK_DERIVED|SECOND_DERIVED|FEED_NATIVE|VENDOR), `quality_flags`, `is_complete`.

### 3.5 `Signal`
`signal_id`, `underlying`, `direction`, `cross_ts`, `cross_bar_ts`, `intersection_price`,
`frozen_at_ts`, `armed_until_ts`, `status`
(ARMED|FIRED|EXPIRED|SUPERSEDED|CANCELLED|BLOCKED_REGIME|INVALID_DATA|UNDERLYING_DISABLED),
`reject_reason`, `regime_at_signal`, `ema9`, `ema26`, `slope_norm`, `separation`,
`bars_after_cross`, `created_at`.

### 3.6 `Trade`
`trade_id`, `run_id`, `signal_id`, `contract_id`, `underlying`, `expiry`, `dte`, `expiry_kind`,
`direction`, `side` (BUY),
`entry_ts`, `entry_premium`, `entry_bid`, `entry_ask`, `entry_slippage`, `entry_fill_assumption`,
`underlying_sl_price`, `option_sl_premium` (NULL + reason if undeterminable),
`risk_per_unit` (1R), `initial_tsl`, `final_tsl`,
`tsl_reference_basis` (OPTION_CANDLE_LOW | OPTION_BODY_MID),
`exit_ts`, `exit_premium`, `exit_reason`, `r_multiple`, `r_definition`,
`pnl_gross`, `costs_total`, `pnl_net`,
`mfe_points`, `mae_points`, `mfe_r`, `mae_r`,
`target_r_variant`, `opposite_candle_count_at_exit`, `retest_delay_sec`, `bars_held`,
`regime_at_signal`, `data_quality` (RESOLVED|UNRESOLVED_OPTION_DATA|AMBIGUOUS_BAR),
`ambiguous_fill_conflicts`.

Invariants enforced by tests:
- `r_multiple IS NULL` whenever `risk_per_unit IS NULL`.
- `option_sl_premium IS NULL` ⇒ no delta estimate was ever applied.
- Trades with NULL R are **excluded from R aggregates and that exclusion is reported**, never hidden.

### 3.7 `Run`
`run_id`, `config_hash`, `git_sha`, `mode` (BACKTEST|PAPER|REPLAY),
`data_hash`, `started_at`, `ended_at`, `engine_version`,
`unresolved_params_used` (JSON), `costs_configured` (bool), `notes`.

### 3.8 `EquityPoint`, `UnresolvedMark`
`EquityPoint`: `run_id`, `ts`, `equity`, `cumulative_r`, `drawdown`, `open_position`.
`UnresolvedMark`: `kind`, `ref_id`, `reason`, `created_at`, `resolved_at`.

---

## 4. Underlying / contract selection

```
1. Filter underlyings to those with enabled != UNKNOWN_PENDING_VERIFICATION
2. Compute 5-min regime per underlying; drop CHOPPY (hard gate)
3. Compute 5-sec crossover per surviving underlying
4. Global one-position rule: if any position is open, ignore all new signals
5. Preference: BANKNIFTY + MONTHLY expiry + 0DTE, when such a contract exists and qualifies
6. Otherwise: evaluate remaining qualifying NIFTY / BANKNIFTY / SENSEX opportunities
7. Signal on one underlying never creates a position in another
```

Rule 5's fallback condition is **URP-17**, still unresolved. Recorded, not guessed.

Option choice at actual entry time:
- ATM only. CE for a LONG underlying signal, PE for SHORT.
- Strike = nearest valid strike to spot at entry; tie-break = **URP-16**, unresolved.
- DTE ∈ {0, 1}. Weekly expiry where applicable, monthly where applicable.
- Market entry.

---

## 5. Strategy state machine

### 5.1 Topology

Signal observation is per-underlying. `position_open` is **global**.

```
                 (5m bar close)
        IDLE ─────────────────────► REGIME_EVAL
         ▲                              │
         │                    CHOPPY ───┴──► BLOCKED_REGIME ──► IDLE
         │                              │ TRENDING
         │                              ▼
         │                        ARMED  (intersection price frozen,
         │                               armed_until = cross_ts + 60s)
         │                              │
         │            ┌─────────────────┼──────────────────┐
         │            │                 │                  │
         │   first touch strictly   armed_until        new 5s CROSS
         │   after cross bar close  elapsed             → SUPERSEDED
         │            │                 │                  │
         │            ▼                 ▼                  ▼
         │         ENTERING          EXPIRED          (back to ARMED)
         │            │
         │   option premium SL known?
         │      ├─ no ──► DATA_UNRESOLVED (no position; recorded, not fabricated)
         │      └─ yes
         │            ▼
         │          IN_POSITION ◄──────────────────┐
         │            │                             │
         │   per completed option 5s bar:         │
         │     1. update TSL (monotonic)           │
         │     2. update opposite-candle counter   │
         │     3. evaluate barriers                │
         │     4. check forced exit                │
         │            │                             │
         │   EXITING (reason persisted) ───────────┘
         │            ▼
         └──── COOLDOWN ──► IDLE
```

`UNDERLYING_DISABLED` is a terminal reject state for SENSEX until D1 is verified.

### 5.2 Signal sub-machine (5-second, on underlying)
`NONE → CROSS_DETECTED → ARMED → FIRED | EXPIRED | SUPERSEDED | BLOCKED_REGIME | UNDERLYING_DISABLED`

- Clean crossover = sign change of (EMA9 − EMA26) across a **completed** bar boundary.
  Not detected intrabar.
- `intersection_price` = linear interpolation of the two EMA series across the crossover bar, solved
  for equality. Frozen at signal time. **Never recomputed.**
- `armed_until = cross_ts + 60s`.
- First touch must occur **strictly after** the crossover bar closes. Same-bar touch is rejected by
  construction, per your instruction.
- First touch only; later touches ignored.
- Re-cross before touch ⇒ prior signal `SUPERSEDED` (merge-vs-replace is **URP-18**).
- 5-min regime is a hard gate. CHOPPY ⇒ no arming at all.

### 5.3 Trailing sub-machine — **CHANGED IN THIS REVISION**

The ₹4 threshold is now **option premium**, evaluated on the **option's own 5-second candles**.
This is a structural change, not a constant change.

```
candidate_reference (from OPTION 5s candle):
    range = high − low
    if range > WIDE_CANDLE_THRESHOLD (₹4, configurable):
        reference = (open + close) / 2          # body midpoint
        basis      = OPTION_BODY_MID
    else:
        reference = candle.low   if LONG
                  = candle.high  if SHORT
        basis      = OPTION_CANDLE_LOW / _HIGH

monotonic constraint:
    LONG : new_tsl = max(previous_tsl, reference)
    SHORT: new_tsl = min(previous_tsl, reference)
```

Consequences worth stating explicitly:

1. The TSL now lives in **option premium space**, the same space as R. TSL and R are directly
   comparable, which they were not when TSL was an index level.
2. The engine must read **option 5-second candles**, not just underlying ones, to trail a position.
   Option bar data is therefore required for the trailing logic itself — not only for P&L accounting.
   This escalates the option data dependency in §9.
3. `basis` is persisted per trade so you can later separate "exited because the option made a ₹5 move"
   from "exited because the underlying moved".
4. The initial SL remains an **underlying** structural level (prev underlying 5s low − 4 ticks). It and
   the TSL are therefore in different spaces at entry. Both are recorded. The gap is resolved only when
   real option data supplies the actual premium that the underlying SL corresponds to. No delta estimate.

---

## 6. Backtest event model

### Event types
`MARKET_OPEN`, `BAR_CLOSED(underlying|option)`, `TICK`, `SIGNAL_CROSS`, `SIGNAL_ARMED`, `FIRST_TOUCH`,
`ORDER_INTENT`, `FILL`, `BARRIER_HIT`, `POSITION_CLOSED`, `SESSION_CLOSE`, `HEARTBEAT`.

### Determinism
- Single priority queue. Total order = `(ts, priority, underlying_rank, seq)`.
- Configurable priority, defaulting to the conservative reading:
  `SESSION_CLOSE(0) > BAR_CLOSED(10) > BARRIER_HIT(20) > FIRST_TOUCH(30) > FILL(40) > TICK(90)`
- The priority table is hashed into `Run.config_hash`, so a result can always be traced to the ordering
  rules that produced it.
- No wall-clock reads in the engine. `clock.py` advances only from events.
- **No-lookahead**: every strategy call receives a view truncated at the current event ts. A property
  test asserts that perturbing any future bar cannot change a past decision.

### Tick mode (preferred)
Order established by real ticks. Barrier trigger = first tick at-or-through the level. Fill = that tick
± slippage.

### OHLC-only / bar mode (fallback, degraded)
- Tag the bar `quality_flags += AMBIGUOUS_INTRABAR`.
- If a bar's range touches both a barrier and a target, increment `ambiguous_fill_conflicts`.
- `conservative_intrabar_mode` (default **true**): barrier assumed hit first, at the barrier price.
- Optimistic mode requires an explicit flag and produces a **separate run**. Runs are never merged.
- Affected trades are recorded with `data_quality=AMBIGUOUS_BAR`; the dashboard reports their share.

This is precisely why §9's data resolution matters. The engine is honest either way.

### Cost application
Per side: `brokerage`, `stt`, `exchange_txn`, `gst`, `sebi`, `stamp_duty`, `spread_cost`, `slippage`.
Rates unset by default. A run with unset costs records `costs_configured=false` and the dashboard labels
P&L **"gross of costs"** so it cannot be mistaken for net.

---

## 7. Data-provider interface

```python
class DataProvider(Protocol):
    name: str

    def capabilities(
        self,
    ) -> Capabilities: ...  # min/max resolution, has_bid_ask, has_expired_contracts
    def sessions(self, start, end) -> list[Session]: ...
    def expiry_calendar(self, underlying, start, end) -> list[ExpiryDay]: ...
    def instruments(self, underlying, expiries) -> list[OptionContract]: ...
    def ticks(self, instrument, start, end) -> Iterator[Tick]: ...  # preferred
    def bars(self, instrument, interval, start, end) -> Iterator[Bar]: ...  # fallback
```

`Capabilities` is the important addition in this revision. Each provider must declare honestly
whether it can return sub-minute data and whether it can return **expired** contracts. The engine
refuses to start a run whose requirements exceed a provider's declared capabilities, rather than
discovering the gap halfway through.

| Provider | Purpose | Status |
|---|---|---|
| `historical_file` | Backtests over Parquet | Needed first |
| `kotak_neo_historical` | Read-only, 1-minute floor, no expired contracts | Not wired; see §9.6 |
| `kotak_neo_live` | Paper trading + future live | **Stub: `raise NotImplementedError`** |
| `synthetic` | Unit tests only | Every record stamped `source=SYNTHETIC`; runs containing them are rejected by metrics |

`historical_file` refuses to start if a requested `(instrument, interval, date)` has no file and logs an
`UnresolvedMark`. Silent gaps are how fabricated results get born.

---

## 8. Configuration schema

### 8.1 `config/strategy.yaml`
```yaml
schema_version: 2
meta:
  optimise: false
  description: "Original spec strategy, measured untuned."

timeframes:
  regime_tf: 5m
  signal_tf: 5s

indicators:
  ema_fast: 9
  ema_slow: 26
  atr_period: {value: 14, status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-01}
  slope_lookback_N: {value: 3, status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-02}

regime:
  min_ema_separation_atr: {status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-03}
  min_abs_slope_norm:     {status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-04}
  max_crosses_in_window:   {status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-05}
  chop_window_bars:        {status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-06}
  gate: hard

signal:
  require_completed_bar: true
  intersection_method: linear_interpolation
  freeze_intersection: true
  arm_window_sec: 60
  allow_same_bar_touch: false
  recross_invalidates: true
  min_separation_at_cross: {status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-07}

stops:
  sl_buffer_ticks: 4
  sl_basis: underlying_5s_candle
  tick_size_source: exchange_spec

trailing:
  start_immediately: true
  monotonic: true
  candle_basis: option_5s_candle          # CHANGED — see §5.3
  unit: option_premium                    # CHANGED — resolved from URP-11
  wide_candle_threshold: {value: 4.0, status: CONFIGURABLE_RESEARCH_PARAMETER, urp: URP-11}
  wide_candle_ref: body_midpoint

candle_exit:
  opposite_candles_to_exit: 2
  evaluate_on: close
  reset_on_same_colour: true
  candle_basis: option_5s_candle

targets:
  variants: [2.0, 3.0]
  trail_only_mode: true
  optimise: false

execution:
  fill: market
  slippage_ticks: {status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-12}
  allow_multiple_positions: false
  position_scope: global

forced_exit:
  enabled: true
  time: UNRESOLVED_RESEARCH_PARAMETER      # URP-14 — not invented
  no_hold_past_expiry_window: true

option_selection:
  moneyness: ATM
  strike_rule: nearest_valid
  strike_resolved_at: actual_entry_time
  allowed_dte: [0, 1]
  prefer: {underlying: BANKNIFTY, expiry_kind: MONTHLY, dte: 0}
  on_equidistant_strike: {status: UNRESOLVED_RESEARCH_PARAMETER, urp: URP-16}

unresolved_policy:
  mode: record_and_flag
  block_run: false
```

### 8.2 `config/costs.yaml`
Fields only, rates `null` + `status: UNRESOLVED_RESEARCH_PARAMETER` (URP-15):
`brokerage_per_order`, `brokerage_cap`, `stt_sell_rate`, `stt_buy_rate`, `exchange_txn_rate`,
`gst_rate`, `sebi_rate`, `stamp_duty_rate`, `spread_model` (URP-13), `slippage_model` (URP-12).

### 8.3 `config/underlyings.yaml`
```yaml
NIFTY:     {enabled: ENABLED, exchange_segment: nse_fo, data_verified_at: null}
BANKNIFTY: {enabled: ENABLED, exchange_segment: nse_fo, data_verified_at: null}
SENSEX:    {enabled: UNKNOWN_PENDING_VERIFICATION, exchange_segment: bse_fo,
            data_verified_at: null, note: "Verify against account before enabling."}
```

### 8.4 `config/data_sources.yaml`
```yaml
historical:
  provider: historical_file
  root: data/curated
live:
  enabled: false
  credentials_env: null     # names only, never values
```

---

## 9. Historical data investigation

Answers to your nine questions. Kotak Neo facts below were read from Kotak's own published
documentation (`Kotak-Neo/Kotak-neo-python` and `Kotak-Neo/Kotak-Neo` docs). **No API call was made and
no credentials were used.**

### 9.1 What historical index data we need
- Instruments: NIFTY 50, BANKNIFTY (NSE); SENSEX (BSE, pending verification).
- **5-second resolution** for the underlying, because the signal and the retest logic are defined on
  5-second bars. 1-second is sufficient and preferable to raw ticks (§9.3).
- Fields: `ts`, `last`, and `bid`/`ask` where available.
- Note worth flagging: NIFTY, BANKNIFTY and SENSEX are **indices**, not traded instruments. Their price
  series is a computed value, not a trade print. Any vendor's "index tick" data is a derived feed. If
  you want a genuinely traded proxy for regime and signal generation, index **futures** are tradable and
  are also available on NSE/BSE. This is a design question, not a data question — flagged, not decided.

### 9.2 What historical option data we need
Per underlying per expiry day:
- The ATM strike resolved at entry time, plus the strike ladder around it (±6 recommended) so
  "nearest valid" is reproducible.
- 5-second candles — now **required for the trailing logic itself** (§5.3), not only for P&L.
- Full session coverage 09:15 → forced-exit time, because a 0DTE decaying toward zero is the dominant
  tail risk.
- Bid/ask if obtainable, for the spread model.
- Contract metadata: expiry date, expiry kind, strike, CE/PE, tick size, lot size, instrument token.

**Volume-control recommendation:** request ATM only, optionally ±2 strikes. Roughly 6 contracts/day
across three underlyings versus ~150 for a full chain — typically an order of magnitude cheaper, and it
covers every trade this strategy can take. Full chain only if a liquidity/spread filter is added later.

### 9.3 Required resolution

| Layer | Required | Acceptable fallback | Unusable |
|---|---|---|---|
| Underlying signal/regime | 1s or tick | 5s | 1min — **cannot detect 5s EMA crossovers** |
| Option premium / TSL | 1s or tick | 5s | daily |
| Contract metadata | any | — | — |

Kotak's finest interval is **1 minute**, which is below the usable floor for the signal layer. A 5-second
EMA9/26 crossover cannot be reconstructed from 1-minute bars — it is a different signal, not a
degraded version of this one.

### 9.4 Required fields
`ts` (ISO 8601, IST), `open`, `high`, `low`, `close`, `volume`, plus `bid`/`ask` if available.
Reference data separately: `strike`, `option_type`, `expiry`, `expiry_kind`, `tick_size`, `lot_size`,
`instrument_token`, `exchange`.

### 9.5 Required expiry / strike metadata
- Trading holidays for NSE and BSE.
- Expiry calendar including holiday-shifted weekly and monthly expiries.
- **Historical strike-step per expiry** — NIFTY has changed increment over time (50 → 100). Hard-coding
  today's increment breaks older data.
- **Lot-size history** — BANKNIFTY lot size changed in 2024. Position-level P&L depends on it.

### 9.6 Whether Kotak Neo provides sufficient historical resolution — **NO**

Verified from Kotak's documentation:

| Property | Kotak Neo reality | Consequence |
|---|---|---|
| Finest interval | `1min` (options: `1min,3min,5min,10min,15min,30min,60min,D,W`) | **No 5s, no ticks.** Signal layer unusable historically |
| Range limit | 30 days per request at 1min | Manageable, but irrelevant given the floor |
| Expired contracts | "Only **active** contracts with a valid neo symbol return historical data — expired or delisted instruments will not." | **Fatal for 0DTE/1DTE.** An expired option can never be queried |
| Bid/ask | Not present in candle rows | Spread model cannot be calibrated from Kotak history |
| OI | "Phase 1: not yet populated" | Minor loss |
| Auth | Consumer key only, no TOTP needed | Fine |
| Segments | `nse_cm`, `nse_fo`, `bse_cm`, `bse_fo` | Covers all three underlyings |

**The second row is the hard blocker.** Your strategy trades 0DTE and 1DTE options only. Those contracts
cease to be active the same day they expire, so Kotak's historical endpoint can never return them. This
is not a tuning problem or a subscription problem — it is a structural consequence of trading same-day
expiry instruments. The same limitation is documented across other Indian broker APIs.

There is also a documentation inconsistency worth noting: Kotak's support FAQ page states historical data
is "unavailable at the moment" for the platform, while the developer docs describe a working endpoint.
Both point the same direction for us regardless, since the endpoint is 1-minute floor and active-contracts
only.

### 9.7 Whether an external dataset is necessary — **YES**

Kotak Neo cannot be the historical source for this strategy. Two viable paths:

**Path A — external historical vendor.** Buy 1-second or tick data for option contracts covering expiry
days. Required, costs money, not yet approved. This is the only path that yields a real historical backtest.

**Path B — prospective recording (free, starts now).** Kotak's live WebSocket feed and quotes API
*do* serve active 0DTE contracts during market hours on expiry day. A recorder subscribed before open
captures exactly the ATM contracts this strategy trades, at whatever resolution the feed provides.
There is no substitute for history, but this builds a genuine dataset going forward with no purchase,
and it validates the live-feed path the paper trader needs anyway. The first validation window is only
10–20 days, so Path B could plausibly satisfy it within a few weeks.

**Recommendation:** implement the engine against Path B's data format now, and evaluate Path A vendors in
parallel. Do not block engine development on a purchase decision.

### 9.8 Minimum dataset for the first 10–20 day validation

Smallest dataset that genuinely exercises the strategy:

| Item | Value | Rationale |
|---|---|---|
| Underlying | BANKNIFTY only | Preferred underlying; one code path; SENSEX unverifiable, NIFTY adds little for validation |
| Expiry type | 0DTE expiry days only | The harder case; validates the decay tail |
| Contracts | ATM CE + ATM PE per day | LONG needs CE, SHORT needs PE; both paths exercised |
| Days | 15–20 consecutive expiry days | Covers varied intraday behaviour |
| Underlying res | 5s (or 1s) | Signal + regime |
| Option res | 5s (or 1s) | TSL, R, P&L, MFE/MAE |
| Reference | expiry calendar, strike ladder, lot size, tick size | Strike resolution + P&L scaling |
| Excluded | NIFTY, SENSEX, 1DTE, monthly | Added after core validates |

This yields roughly 30–40 contract-days. It will produce a small sample — expect tens of trades, not
hundreds. Enough to prove the engine, **not** enough to judge the strategy. That distinction must be
printed on the dashboard whenever the sample size is below a configured threshold.

### 9.9 Estimated data volume

Underlying bars: 09:15–15:30 = 375 minutes = **4,500 five-second bars per underlying per day**.

| Dataset | Rows | Parquet (est.) |
|---|---|---|
| Underlying 5s, 1 underlying, 20 days | 90,000 | ~3 MB |
| Underlying 5s, 3 underlyings, 20 days | 270,000 | ~8 MB |
| Underlying 5s, 3 underlyings, 6–12 months | 2.5M–5M | ~80–160 MB |
| Option **5s bars**, ATM CE+PE, 1 underlying, 20 days | 900,000 | ~25 MB |
| Option **5s bars**, 3 underlyings, 6–12 months | 27M–54M | ~0.8–1.6 GB |
| Option **ticks**, ATM CE+PE, 1 underlying, 20 days | 4M–8M | ~150–350 MB |
| Option **ticks**, 3 underlyings, 6–12 months | 120M–270M | ~5–12 GB |

Assumptions stated so you can challenge them: option tick counts estimated at 100k–500k per contract per
expiry day (BANKNIFTY 0DTE is the most active; NIFTY less so, SENSEX much less). Parquet with Snappy at
roughly 40 bytes/row for bars, 45 for ticks. **These are estimates, not measurements** — the first
real import will produce actual figures and should be compared against them.

Practical conclusion: **the underlying side is trivial in volume and can be sourced from almost anywhere.
The cost and the difficulty are entirely in the option data.** Buying 6–12 months of full option chains
would be expensive and wasteful; ATM-only narrows it by roughly an order of magnitude.

---

## 10. Unresolved items, categorised

### A. Architecture blockers

| ID | Item | Impact |
|---|---|---|
| **A1** | Kotak's finest historical interval is 1 minute; strategy requires 5s | Signal layer cannot be backtested from Kotak history |
| **A2** | Kotak returns no data for **expired** contracts | **0DTE/1DTE cannot be backtested from Kotak history at all.** Structural, not fixable by subscription |
| **A3** | No bid/ask in historical candles | Spread model (URP-13) cannot be calibrated from Kotak |
| **A4** | Option premium SL mapping needs real option quotes (URP-10) | Downstream of A2. Without it, `option_sl_premium` and R stay NULL and trades are excluded from R aggregates |
| **A5** | TSL now reads **option** 5s candles (§5.3) | Option bar data required for trailing logic itself, not just P&L. Escalates option-data dependency |

A1+A2 together mean **no historical backtest is possible without an external dataset** (§9.7 Path A) or
prospective recording (Path B).

### B. Research parameters — configurable, deferrable

These do not block implementation. The engine records them, reports coverage, and measures the untuned
strategy first.

`URP-01` ATR period · `URP-02` slope lookback N · `URP-03` min EMA separation · `URP-04` min normalised
slope · `URP-05` repeated-cross chop count · `URP-06` chop window · `URP-07` min separation at cross ·
`URP-12` slippage · `URP-13` spread model · `URP-14` forced-exit time · `URP-15` cost rates ·
`URP-16` equidistant-strike tie-break · `URP-17` BANKNIFTY-monthly fallback · `URP-18` re-cross
merge-vs-replace · `URP-19` TSL vs initial-SL interaction · `URP-20` target vs TSL interaction

`URP-11` is **resolved** — option premium, option candles (§5.3). Retained as a configurable knob, not
an open question.

Two of these are more than a constant and are worth your attention when convenient:
- **URP-14** (forced exit) changes engine structure — it is a scheduled exit event, not a threshold.
- **URP-19** (can the TSL sit beyond the initial SL?) changes exit precedence. Currently unspecified;
  the engine records the situation rather than deciding it.

### C. External-data dependencies

| ID | Need | Notes |
|---|---|---|
| **C1** | 1s/tick **option** data for 0DTE/1DTE ATM contracts, expiry days | The dominant cost. Kotak cannot supply (§9.6) |
| **C2** | 1s/tick **underlying** 5s data | Cheap; many sources; Kotak 1min is insufficient but a vendor's 1s is not |
| **C3** | Historical contract metadata for **expired** contracts: strike ladder, lot-size history, tick size | Brokers' scrip masters only list active contracts. Must come from a reference dataset |
| **C4** | NSE/BSE holiday + shifted-expiry calendars | Public sources; low risk |
| **C5** | Path B feasibility: Kotak live WebSocket resolution for option contracts on expiry day | Determines whether free prospective recording is viable. **Untested — no connection attempted** |

### D. Account / API verification items

| ID | Question | Blocks |
|---|---|---|
| **D1** | Is SENSEX (`bse_fo`) tradable and quotable on your account? | `SENSEX = UNKNOWN_PENDING_VERIFICATION` |
| **D2** | Does your consumer key have historical-data entitlement at all, given the support-page/docs contradiction? | Whether Path A can use Kotak as a partial source |
| **D3** | What is the WebSocket feed's actual tick resolution for option contracts? | C5, Path B viability |
| **D4** | Static-IP whitelisting requirement for your account | Paper trading later, live much later |
| **D5** | Rate limits for historical and quote endpoints | Download throughput for any bulk import |
| **D6** | Confirm BSE SENSEX weekly/monthly expiry structure and lot size | SENSEX enablement |

None of D1–D6 require placing an order. All require only read-only market-data or reference calls.

---

## 11. Recommended test sequence

**Stage 0 — foundation (no strategy)**
1. Config schema loads; every unresolved param detected and enumerated.
2. `Capabilities` contract test: a run whose requirements exceed provider capabilities is refused
   *before* it starts.
3. Parquet reader + resampler against tiny fixtures; rejects missing files; never synthesises.

**Stage 1 — indicators (no lookahead)**
4. EMA/ATR vs hand-computed reference vectors.
5. Property test: appending future data cannot alter any earlier indicator value. *The single most
   important test in the project.*
6. Intersection price against an analytic case with a known interior crossing point.

**Stage 2 — state machine in isolation**
7. Table-driven tests on synthetic bars (only place synthesis is allowed): arming, same-bar rejection,
   first-touch-only, 60s expiry, re-cross supersede.
8. TSL monotonicity property test — no bar sequence can move the TSL backwards.
9. Body-midpoint path: option candle with range > 4 uses `(open+close)/2`; range ≤ 4 uses low/high.
10. Opposite-candle counter including reset.
11. Gate test: CHOPPY regime never opens a position; SENSEX never signals while
    `UNKNOWN_PENDING_VERIFICATION`.

**Stage 3 — event engine**
12. Determinism: same input → identical run record, 100 repetitions.
13. Priority table: same-ts events resolve in configured order.
14. Ambiguity detection: a bar touching barrier and target is flagged; conservative vs optimistic give
    differently-labelled results.

**Stage 4 — golden backtest**
15. A hand-simulated session replayed end-to-end, every intermediate value asserted.
16. Metric invariants: Σ daily P&L == total; equity curve == cumulative trades; win_rate × n == wins.

**Stage 5 — data integration**
17. First real historical run on the §9.8 window.
18. Data-quality report: % ambiguous bars, % trades with unresolved option SL, coverage per underlying.

**Stage 6 — paper trading**
19. PAPER mode against a live feed; assert no broker call object is ever constructed.

**Stage 7 — dashboard**
20. Every card cross-checked against a direct SQL query. Zero tolerance.

**Stage 8 — Kotak execution adapter** — only after all of the above is verified and approved.

---

## 12. Answers to your three questions

### Which blockers remain?

Five in category A. Two of them — **A1** and **A2** — are structural and cannot be engineered away:

- Kotak's historical floor is 1 minute; you need 5 seconds.
- Kotak serves only *active* contracts, so a 0DTE option that expired can never be retrieved. **Your
  strategy trades nothing but expiring contracts.** This is why an external dataset is unavoidable.

A3 (no bid/ask), A4 (option SL mapping) and A5 (TSL now needs option candles) are consequences of the
same gap rather than independent problems. A5 is a direct result of the ₹4 decision in this revision —
option bar data became mandatory for trailing, not just accounting.

None of these block writing the engine. They block running a *trustworthy* historical backtest.

### Which can be deferred?

- **All of category B.** The entire point of the register is to measure the untuned strategy first. Every
  parameter gets recorded as unresolved, coverage gets reported, and nothing is optimised yet. I'd
  suggest settling only **URP-14** (forced exit) before the first real run, because it is a structural
  event rather than a threshold, and it directly governs 0DTE tail risk.
- **Category C1/C2** — defer the purchase decision. Path B (§9.7) can build a genuine dataset for free
  from today onward and would satisfy the 10–20 day validation window within a few weeks.
- **Category D** — D1–D6 need only read-only reference and market-data calls. No orders involved. D1
  (SENSEX) is the one worth doing early since it determines whether a third underlying exists at all.

### What is the exact first implementation checkpoint?

**Checkpoint 1 — Engine core with no market data.**

Scope:
1. `domain/`, `indicators/` — EMA, ATR, slope, separation, interpolation. Pure functions, no I/O.
2. `config/` — schema, loader, unresolved-parameter registry and enforcement.
3. `strategy/` — the full state machine including arming, stops, the revised option-premium trailing
   logic, candle exit, targets, forced-exit placeholder.
4. `storage/` — SQLite WAL schema, migrations, repositories for runs/signals/trades/unresolved marks.
5. `backtest/` — clock, event types, priority queue, ambiguity detection, conservative intrabar mode.
6. `data/providers/base.py` — the Protocol and `Capabilities` dataclass. No concrete provider yet.
7. Tests for Stages 0–4 above, using synthetic fixtures **only inside unit tests**, stamped
   `source=SYNTHETIC`, with a test asserting the metrics layer refuses any run containing them.

Explicitly **out** of scope for Checkpoint 1: any Kotak connection, any real dataset, any Parquet import,
any dashboard, any order path. `execution/kotak.py` stays a stub that raises.

Exit criteria: all Stage 0–4 tests green; no-lookahead property test passing; TSL monotonicity proven;
a golden hand-simulated session replayed end-to-end with every intermediate value asserted; SQLite
round-trip verified; zero network calls in the entire test suite.

That checkpoint is fully buildable today with no external dependency and no purchase decision. It also
happens to be the part of the system where a correctness bug would be most expensive and most invisible,
which is why it goes first and gets tested hardest.

**Nothing has been implemented. Awaiting your approval of Checkpoint 1.**
---

## 13. Checkpoint 1 — implementation record

Engine foundation implemented and tested. Offline only: no Kotak connection, no
recorder, no orders, no real data, no dashboard.

### 13.1 Corrections made during implementation

Four defects surfaced from tests and were fixed rather than papered over.

**C1 — crossover detection was structurally broken.** `IndicatorStack.update` assigned
`prev_fast`/`prev_slow` *after* folding the bar, so both sides of the comparison were the
current bar. `pending_crossover()` could never fire. Fixed by capturing the previous
values before the update.

**C2 — TSL evaluation was circular.** The trailing stop was updated from a bar and then
tested against that same bar. For a LONG the reference is the candle's own low, so the
bar always breached the level it had just set, making the opposite-candle rule
unreachable. Corrected ordering in `StrategyMachine.on_option_5s_bar`:

1. Evaluate exits against the TSL established from *previous* completed bars
2. Observe the candle colour for the opposite-candle counter
3. Evaluate the fixed target
4. Only then ratchet the TSL from this bar, for the next bar

**C3 — stop and target must be direction-agnostic.** The position is *always* a long
option (a LONG underlying signal buys a CE, a SHORT signal buys a PE), so profit always
means the premium rises. `target_hit` and the initial-stop check no longer branch on
direction: the target sits above entry and the stop below it for both directions. The
underlying `Direction` still selects the TSL *reference candle* and the option type.

**C4 — the SHORT trailing constraint contradicts the long-option position.** The spec
states `SHORT: new_TSL = min(previous_TSL, reference)` with the previous candle **high**
as the reference. In option-premium space a `min` ratchet drives the stop *below* the
entry premium and it is breached almost immediately, which also contradicts "TSL must
never move backwards." Registered as **URP-21**. The engine implements the spec
literally and flags the conflict rather than silently choosing. Awaiting your decision:
keep `min`, or use `max` for both directions.

### 13.2 Consequence worth noting

For a LONG, TSL is the previous candle's low. A market that keeps making lower lows
therefore exits on the trailing stop during the *first* red candle, and the
two-consecutive-red-candle rule only fires in a rising-lows structure. Both behaviours are
pinned by tests in `tests/unit/test_state_machine.py`. This is a property of the
specified strategy, not an implementation artefact.

### 13.3 Verification

```
145 tests passed
ruff check     : All checks passed
ruff format    : clean
mypy --strict  : no issues in 35 source files
```

Highest-value tests:
- `tests/property/test_no_lookahead.py::test_indicator_stack_prefix_is_stable`
- `tests/property/test_no_lookahead.py::test_tsl_monotonic_under_adversarial_ordering`
- `tests/golden/test_session_replay.py::TestLongSessionHandComputed`
- `tests/unit/test_infrastructure.py::test_engine_sources_contain_no_network_imports`

### 13.4 Still blocked

`tradepulse blockers` exits non-zero: `URP-10, BLOCKER-A1, BLOCKER-A2`. The engine runs,
but no trustworthy historical backtest is possible until an option dataset exists via
Path B (recording) or Path A (purchase).

### 13.5 Open for decision before Checkpoint 2

1. **URP-21** — the SHORT trailing constraint conflict. Structural.
2. **URP-14** — forced-exit time. Structural; governs 0DTE tail risk.
3. **VERIFY-D1** — SENSEX availability on the account.
4. **VERIFY-D3** — live feed resolution, which determines whether Path B is viable.
5. Recorder scope: confirm the ATM ±2-strike recommendation, or require a wider ladder.

---

## 14. Decisions resolved after Checkpoint 1

### 14.1 URP-21 — RESOLVED

The SHORT trailing rule is corrected. The position is **always long the option
premium**, so the TSL is **always a rising option-premium stop**.

| Signal | Bought | TSL reference | Ratchet |
|---|---|---|---|
| LONG underlying | CE | previous completed 5s candle **LOW** | `max(previous_TSL, reference)` |
| SHORT underlying | PE | previous completed 5s candle **HIGH** | `max(previous_TSL, reference)` |

The underlying direction determines CE vs PE and LOW vs HIGH. It determines nothing
about the ratchet direction. The superseded `min(...)` reading has been removed from the
code, the registry, and the configuration.

Consequences, both pinned by tests:

- Stop and target checks in the engine are now **direction-agnostic**. The initial stop
  is `price <= option_sl_premium` and the TSL is `price <= TSL`, for both directions.
- **A SHORT now has a very tight stop.** Its reference is the previous candle's *high*,
  which sits at the top of the prior bar. Only a candle trading entirely above that high
  survives, i.e. a gap up. In continuous trading a SHORT exits on the next bar.
  This is a direct consequence of the corrected rule on a long-option position, not an
  implementation artefact. Test:
  `tests/golden/test_session_replay.py::TestShortSessionHandComputed::test_short_exits_on_the_next_bar_without_a_gap_up`
- By the same argument, the two-opposite-candle rule is largely unreachable for SHORT.

Both points are worth revisiting before any result is read as a strategy verdict.

### 14.2 Opposite-candle rule — unchanged

The TSL and opposite-candle exits remain **independent mechanisms**. A LONG can exit on
the first red candle if the TSL is hit; the two-consecutive-red rule only applies when
the TSL has not already closed the position. Inverse logic for SHORT. No change made.

### 14.3 Forced exit — configurable, scheduled

`forced_exit.enabled = true`, `forced_exit.time = UNRESOLVED_RESEARCH_PARAMETER`. No
time invented. Evaluated as a first-class scheduled event:

- `EventType.FORCED_EXIT` with priority 5, ahead of `BAR_CLOSED` (10), so a 0DTE
  position closes before the bar that would otherwise hold it past the cutoff.
- `EventQueue.schedule_forced_exit(at)` is a **no-op when `at is None`**, so an unset
  cutoff can never be mistaken for a configured one.

See §15.9 — the feed appears to offer a better answer to URP-14 than a clock time.

### 14.4 Recorder scope — approved

ATM ±2 strikes, both option types: **10 contracts per underlying** plus the underlying
index. Three underlyings gives 33 subscriptions, far inside the documented 3000-token
budget. ATM is re-resolved dynamically and never assumed fixed for the day. SENSEX is
excluded until VERIFY-D1 is answered.

---

## 15. Feed capability investigation

Source: Kotak's own documentation in the official `Kotak-Neo/Kotak-neo-python`
repository (`docs/guides/websocket.md`, `docs/functions/websocket/market_feed.md`,
`docs/functions/market_data/*.md`, `docs/guides/MIGRATION.md`), read at the `main`
branch. **No credentials were used and no connection was attempted.**

The live feed is **SFeed**, endpoint `wss://sfeed.kotaksecurities.com/apifeed`
(auto-resolved per account). The legacy callback WebSocket was **removed in v2.2.0**
and now raises `NotImplementedError`. Control plane is JSON text frames; the data plane
is binary little-endian packed frames, decoded by the SDK into typed Pydantic models.

### 15.1 What the feed provides

| Level | Method | Message | Contents |
|---|---|---|---|
| Mini touch line | `subscribe_scrips_lite` | `SFeedScripLite` | LTP, `last_trade_time`, **`last_trade_qty`**, close, change, market lot, precision |
| Touch line | `subscribe_scrips` | `SFeedScrip` | LTP, OHLC, avg price, net change, total buy/sell qty, `volume_traded_today`, OI, circuits, yearly hi/lo, traded value, `market_lot`, `precision`, `last_trade_time`, `last_update_time`, depth rows |
| Depth | `subscribe_depth` | `SFeedScrip` + `buy`/`sell` | Top 8 levels, each with price, quantity, order count |
| Full depth | `subscribe_full_depth` | `SFeedScrip` + `buy`/`sell` | Top 16 levels |
| Index | `subscribe_index` | `SFeedIndex` | `name`, `last_traded_price`, `change` |
| Market status | `subscribe_exchange` | `SFeedMarketStatus` | `status_code` (1–12), static status text |

Every subscribe is **batched into a single frame** (`inputtoken` as a comma-separated
list). A one-shot `snapshot(tokens, intent=...)` is also available.

### 15.2 Tick granularity — NOT DOCUMENTED

**No update frequency, rate, or latency figure is published for any level.** The docs
describe what each packet contains, never how often they arrive. The feed is
event-driven on exchange activity rather than time-sampled, and the distinction between
`last_trade_time` and `last_update_time` implies packets can arrive on quote change as
well as on trade — but neither is stated.

This is the single largest unknown for the recorder. It must be measured empirically on
the first live run, and until then `VERIFY-D3` stays open. Recorded as **URP-22**.

### 15.3 LTP at event level — YES

`last_traded_price` is present on `SFeedScripLite`, `SFeedScrip`, and `SFeedIndex`.
Per-trade quantity is available **only** on `SFeedScripLite` via `last_trade_qty`.
`SFeedScrip` carries cumulative `volume_traded_today` instead.

**No single level provides both per-trade quantity and bid/ask.** The recorder must
choose:

- `subscribe_depth` alone — LTP + top-of-book + 8 levels, but cumulative volume only.
- `subscribe_scrips_lite` **and** `subscribe_depth` for the same token — per-trade size
  and depth, but the documentation does not state whether one token subscribed at two
  levels counts once or twice against the 3000 budget.

For this strategy the first option is sufficient: candles need OHLC from LTP, and the
spread model (URP-13) needs top-of-book. Per-trade size is a refinement, not a
requirement. Recorded as **URP-23**.

### 15.4 Bid/ask — YES, on demand

Available only via `subscribe_depth` / `subscribe_full_depth`. `SFeedScrip.buy` and
`.sell` are lists of `DepthLevel(price, quantity, orders)`. Prices are pre-scaled by the
per-exchange divider before delivery.

This resolves the *data availability* half of URP-13. The *rate* to charge remains
unresolved and must not be guessed.

### 15.5 Volume / traded quantity — YES

`volume_traded_today` (cumulative), `total_buy_quantity`, `total_sell_quantity`,
`total_traded_value` on `SFeedScrip`; `last_trade_qty` (per-trade) on `SFeedScripLite`;
`open_interest` on `SFeedScrip`.

Note the contrast with the **historical** API, which does not populate OI at all
("Phase 1"). The live feed does carry OI. That asymmetry is worth recording in every
stored tick.

### 15.6 Instrument metadata — YES

Full contract metadata is available and is **not** limited to active contracts at query
time, because it comes from a scrip-master CSV that is refreshed daily:

- `scrip_master(exchange_segment)` returns dated CSV URLs per segment
  (`nse_cm`, `nse_fo`, `bse_cm`, `bse_fo`, ...). The folder is date-stamped and file
  naming varies by segment and version, so the exact filename must be resolved from the
  response rather than hard-coded.
- `search_scrip(exchange_segment, symbol, expiry, option_type, strike_price)` returns
  `pSymbol` (instrument token), `pTrdSymbol`, `pOptionType`, `dStrikePrice`,
  `pExpiryDate`, `dTickSize`, `lLotSize`, `pPrecision`, `pISIN`.
- `expiries(exchange, underlying, instrument_type)` returns ISO expiry dates ascending.
- `option_chain(exchange, underlying, expiry, count)` returns per-strike quotes **with a
  server-computed `moneyness` of ATM / ITM / OTM**, plus `common_data.mktLot`,
  `expiryDt`, and each instrument's `neoSymbol`.

The scrip-master CSV is cached on disk for the calendar day (`~/.kotak_neo/scrip_cache`).
`scrip_master`, `search_scrip`, `expiries`, `quotes` and `historical_data` all require
only the `consumer_key` — no completed TOTP session. That makes pre-open metadata setup
cheap and repeatable.

**The `moneyness` field is the key to dynamic ATM rolling**: the exchange-side chain
already labels which strike is ATM, so ATM resolution does not have to be reimplemented
locally or assumed fixed.

### 15.7 Index feeds — YES, for all three

The documentation gives index names directly as subscribe tokens:

```
WsToken("nse_cm",  "Nifty 50")
WsToken("nse_cm",  "Nifty Bank")
WsToken("bse_cm",  "SENSEX")
```

So all three required underlyings have a live index feed. Indices are the one exception
to the trading-symbol mapping: they are subscribed by name, and the ack map is keyed by
name while streamed messages carry the resolved numeric token. The SDK reconciles this
automatically, but a recorder must store the numeric token it actually receives.

Two caveats:

- Indices are **not traded instruments**; their price is computed. This is not a defect
  for our purposes — the strategy spec uses the index for regime and signal — but the
  recorded series is a derived feed, and that should be stamped in the dataset metadata.
- `SFeedIndex` exposes only `name`, `last_traded_price`, and `change`. Whether the index
  packets carry a per-update timestamp is **not documented**. Without it, 5-second
  candles on the index have to be bucketed by **arrival time** rather than exchange
  time, which introduces local-latency error. Recorded as **URP-24**. This one matters:
  the 5-second EMA crossover depends on it.

### 15.8 Option feeds for 0DTE / 1DTE — YES, while the contract is alive

`nse_fo` and `bse_fo` tokens are supported at every level, and the documented option
chain example subscribes a contiguous batch of `nse_fo` tokens. 0DTE and 1DTE contracts
are ordinary tokens and stream normally **on their trading day**.

This confirms Path B is viable, and simultaneously confirms its cost: because a 0DTE
contract is never queryable afterwards, a missed session is **permanently lost**. There
is no backfill.

### 15.9 Deterministic 5-second OHLC — PARTIALLY

**Can be constructed**, from LTP plus `last_trade_time`, bucketed into 5-second windows
in IST. Multiple trades inside one window give an exact OHLC rather than an assumption.

**But determinism is relative to what the feed delivers, not to the exchange tape.**
Three documented behaviours break completeness:

1. **No replay after reconnect.** The client auto-reconnects with re-authentication and
   re-subscription (`max_reconnect_attempts=5`, `reconnect_delay=5s`,
   `ping_interval=20s`). Ticks during an outage are gone, permanently, with no gap
   markers from the server.
2. **The subscribe-acknowledgement window discards ticks by design.** Until the
   `trading_symbol` ack arrives (control frame, message code 1109;
   `ack_wait_timeout` default 5.0s), messages are withheld and the client keeps **only
   the latest message per `(instrument, level)`** — in-between ticks are discarded on
   purpose. `trading_symbol` is `None` for any unresolved token.
3. **No sequence numbers and no stated completeness guarantee.** A malformed frame is
   non-fatal (reported via `on_error`, stream continues), but nothing documents whether
   every exchange trade is forwarded.

**Therefore the engine's conservative intrabar mode stays mandatory**, and a recorder
that silently interpolated these gaps would manufacture the exact failure mode this
project exists to avoid. Recorded as **URP-25**.

### 15.10 Reconnects, subscription limits, rate limits

| Control | Value | Assessment for the recorder |
|---|---|---|
| Subscription cap | **3000 input tokens**, running total across all levels; over-limit request raises `SubscriptionError` and **sends nothing** | Not a constraint. ATM±2 needs 33. Even ±6 with both expiries stays far below |
| Already-subscribed tokens | Do not count again | Re-subscribe is safe |
| REST ceiling | **25 requests/second**; `429` carries `Retry-After` / `X-RateLimit-*`, surfaced by the SDK as `rateLimit` | Applies to `quotes`, `option_chain`, `expiries`, `search_scrip`, `scrip_master`, `historical_data`. Not to WebSocket streaming |
| Optional client rate limiter | Off by default; `enable_rate_limiting=True` raises `TimeoutError` when no token is free in time | Leave off; the recorder is streaming-first, metadata-second |
| Reconnect | Automatic, re-auth + re-subscribe; 5 attempts, 5s apart, 20s ping | **Silent data loss window.** Must be recorded as a gap |
| Unsubscribe | Frees budget; connection stays open | Use for rollover cleanup |

The `SubscriptionError` behaviour is worth internalising: the cap is enforced
all-or-nothing, so a naive ATM-rollover loop that accumulates tokens could raise and
subscribe nothing at all.

### 15.11 Expiry and contract rollover

Nothing in the documentation describes automatic rollover. Rollover must be engineered:

- **During the day.** ATM is re-resolved from `option_chain`'s server-side `moneyness`.
  On a move to a new nearest strike, subscribe the new five-strike window and
  unsubscribe the old, watching the 3000 cap. Old contracts must stay subscribed until
  the open position is flat or its data window is complete — a trade in a contract that
  has just been unsubscribed would lose its TSL feed.
- **At expiry.** A 0DTE contract dies at its own expiry. The recorder needs a
  pre-open routine that rebuilds the token set for the day's 0DTE, and a rollover routine
  before the current one goes stale.
- **Session phases are available and authoritative.** `SFeedMarketStatus.status_code`
  exposes the full lifecycle:

  | Code | Meaning |
  |---|---|
  | 1 | Market open |
  | 4 | Pre-open ended, normal market open |
  | 6 | Closing session started |
  | 8 | **Continuous trading closed, closing auction starting soon** |
  | 10 / 12 | CAS started / ended |

  **Code 8 is a far better answer to URP-14 than a guessed clock time.** A forced exit
  driven by `BCAST_CTS_CLOSE_FOR_CAS` would key off the exchange's own continuous-trading
  close rather than an invented time, and would adapt per instrument. Proposing this as
  the URP-14 resolution. It still needs confirmation of when the event actually arrives
  relative to the last tradable tick, which is an empirical question.

  Note also `SFeedCasChange` (message code 104), delivered alongside `subscribe_scrips`
  and `subscribe_depth` during the closing auction with `ref_price`,
  `imbalance_qty`, `imbalance_qty_at_market`. Irrelevant to continuous trading, but the
  recorder must recognise and label it rather than treat it as a price tick.

### 15.12 Remaining blockers after the investigation

| ID | Item | Status |
|---|---|---|
| **BLOCKER-A1** | 1-minute historical floor | **Unchanged.** No historical backtest of the 5-second signal is possible from Kotak. Path B is unaffected — it needs no history |
| **BLOCKER-A2** | No historical data for expired contracts | **Unchanged and now sharper.** Confirmed twice over: the historical API refuses expired instruments, and the live feed only ever carried them on the day. Every missed expiry day is gone permanently |
| **URP-10 / A4** | Option SL premium mapping | **Progressed.** The live feed provides real option LTP and depth, so `option_sl_premium` becomes observable from recorded data. It remains NULL until a recording exists |
| **URP-13** | Spread cost model | **Progressed.** Top-of-book is available from `subscribe_depth`. The charge still must come from a verified schedule, not a guess |
| **VERIFY-D3** | Feed resolution | **Still open.** No frequency is documented. Must be measured on the first live run |
| **VERIFY-D1** | SENSEX | **Still open.** The *index* feed is documented (`bse_cm|SENSEX`); `bse_fo` SENSEX *option* entitlement is account-specific and unverified |
| **VERIFY-D4** | Static IP whitelisting | **Still open.** Not mentioned anywhere in the SFeed guide |
| **URP-14** | Forced exit time | **New proposal available:** drive from `status_code == 8` instead of a clock time (§15.11) |

**Path B is confirmed viable and, because of BLOCKER-A2, urgent.** Every trading day not
recorded is a day that cannot be recovered at any price. Nothing about the investigation
reduces A1 or A2; both are properties of what Kotak retains, not of what it serves.

### 15.13 Proposed recorder architecture

Not built. Recorded here so the shape is agreed before code.

```
pre_open(trading_date)
  1. scrip_master(nse_fo, bse_fo) -> date-stamped CSVs, cached daily
  2. expiries(underlying) -> today's 0DTE and tomorrow's 1DTE, for NIFTY and BANKNIFTY
     (SENSEX excluded pending VERIFY-D1)
  3. option_chain(underlying, expiry, count) -> server-side `moneyness` identifies ATM
  4. search_scrip -> instrument_token, tick_size, lot_size, precision per contract
  5. subscribe_index for all three indices
  6. subscribe_depth for ATM +/- 2, CE and PE, for both 0DTE and 1DTE
  7. subscribe_exchange for session lifecycle
  8. record a coverage manifest: every token subscribed, with its metadata

session
  9.  stream SFeed messages into a per-token ordered buffer
  10. persist each update with a local receive timestamp AND the feed's
      last_trade_time / last_update_time, so arrival-time bias stays measurable
  11. on disconnect/reconnect: open an explicit GAP record with cause and duration.
      Never interpolate
  12. on ack timeout: record a GAP for the affected tokens
  13. recognise SFeedCasChange (104) and SFeedMarketStatus and store them as events,
      not ticks
  14. on SFeedMarketStatus code 4: session is live, start the ATM roll monitor

atm_roll
  15. poll option_chain periodically; when the ATM strike changes, subscribe the new
      window before unsubscribing the old, respecting the 3000 cap
  16. keep the previous window subscribed until any open position in it is flat

close
  17. on status_code 8: stop treating new ticks as tradable, emit the forced-exit
      candidate event, flush and fsync
  18. write the day's coverage summary: bars produced, gaps, missing intervals

storage
  19. raw updates -> Parquet, partitioned by
      underlying / trading_date / instrument_token
  20. 5s and 5m candles derived offline from the raw store by the existing resampler,
      never computed live. Raw is the source of truth; derived data is reproducible
  21. DuckDB over the Parquet tree for analysis; SQLite for run/trade metadata
```

Two design commitments worth stating explicitly:

- **The recorder writes raw updates only.** Candle aggregation stays in the existing
  resampler, so a change to the bucketing rule never requires re-recording.
- **Gaps are first-class records.** Given BLOCKER-A2, an unnoticed gap is a permanently
  destroyed day. The recorder must be able to prove what it captured and admit what it
  missed.

### 15.4 Changes required to DESIGN.md

Applied in this revision: §14.1 URP-21 resolved and its consequences recorded; §14.2
opposite-candle rule confirmed unchanged; §14.3 forced exit made a scheduled event;
§14.4 recorder scope set to ATM±2; `config/data_sources.yaml` rewritten with the
subscription plan, required fields, metadata list, and integrity requirements; four new
registry entries URP-22 to URP-25; §15 added in full.

---

## 16. Checkpoint 2 — Live market-data recorder

Implemented. Offline-verified. **No live connection has been made and no credentials
were requested or used.** The Kotak SDK is imported only inside functions in
`recorder/feed_kotak.py`; a test asserts that.

### 16.1 Architecture

```
                 ┌───────────────────────────┐
   feed (async)  │ recorder/feed_kotak.py    │  only file importing the SDK
                 │  SDK model -> FeedMessage │  imports are function-local
                 └─────────────┬─────────────┘
                               │ normalised, transport-agnostic
                 ┌─────────────▼─────────────┐
   sync, offline │ recorder/recorder.py      │  dedupe, gaps, ATM, status, health
   testable      │  Recorder.on_message()    │
                 └──┬────────┬────────┬───────┘
                    │        │        │
        ┌───────────▼──┐  ┌──▼──────────────┐  ┌──────────────────┐
        │ RawTick      │  │ GapTracker      │  │ AtmRoller        │
        │ (append-only)│  │ SessionStatus   │  │ StaleDetector    │
        └──────┬───────┘  └──────┬──────────┘  └────────┬─────────┘
               │                 │                      │
    ┌──────────▼──────┐  ┌───────▼─────────┐   ┌────────▼────────┐
    │ ParquetTickStore│  │ RecorderCatalog │   │ OptionChain     │
    │ raw/*.parquet   │  │ SQLite (WAL)    │   │ (server moneyness)│
    │ SOURCE OF TRUTH │  │ coverage/index  │   └─────────────────┘
    └──────────┬──────┘  └─────────────────┘
               │
    ┌──────────▼──────────────────────────────────────────┐
    │ resample/buckets.py   1s / 5s / 1m / 5m derived     │
    │ DerivedBar + coverage status; strategy consumes this │
    └─────────────────────────────────────────────────────┘
```

The recorder core is deliberately synchronous and transport-agnostic. Tests drive
`Recorder.on_message()` directly with synthetic messages; no socket exists anywhere in
the tested path. The async loop is confined to the adapter.

### 16.2 Raw data is the source of truth

Raw updates are written to Parquet. **5-second candles are never the primary dataset.**
Candles are derived on demand by `resample/`, so a change to the bucketing rule never
requires re-recording.

Storage layout:

```
data/raw/<trading_date>/<exchange_segment>_<token>/
    part-000000.parquet
    part-000001.parquet      # one immutable segment per flush
```

**Segments, not a single file, and this is a correctness requirement.** Parquet has no
append primitive: `pq.ParquetWriter` opened over an existing path silently *overwrites*
it. A first implementation that held one writer per instrument would therefore destroy
everything captured before any restart. Each flush writes a new immutable segment and
segment numbering is derived from the files already on disk, so a restart continues the
sequence instead of clobbering it. Readers glob the whole directory, so a day is always
readable regardless of how many flushes produced it.

36 raw columns, covering everything required:

| Group | Columns |
|---|---|
| Timing | `receive_ts`, `receive_ts_epoch_us`, `exchange_ts`, `exchange_ts_epoch_us`, `timestamp_quality`, `timestamp_skew_ms` |
| Identity | `instrument_key`, `exchange_segment`, `instrument_token`, `trading_symbol`, `underlying`, `contract_id` |
| Contract | `expiry`, `dte`, `expiry_kind`, `strike`, `option_type` |
| Prices | `last_traded_price`, `bid`, `ask`, `bid_qty`, `ask_qty`, `depth_levels` |
| Quantity | `volume_traded_today`, `last_trade_qty`, `open_interest`, `total_buy_quantity`, `total_sell_quantity` |
| Reference | `market_lot`, `precision` |
| Provenance | `level`, `message_type`, `source`, `trading_date`, `seq`, `raw_payload` |

`raw_payload` preserves the original SDK message as JSON for forensics. It is NULL when
absent — never an empty object standing in for missing data.

Contract identity comes from the option chain / scrip master, never from parsing the
trading symbol. `option_identity()` **raises** when expiry, strike, option type, tick
size or lot size is missing, rather than filling the hole.

### 16.3 Subscription logic

| Level | Method | Applied to |
|---|---|---|
| Index | `subscribe_index` | NIFTY, BANKNIFTY (SENSEX pending VERIFY-D1) |
| Depth | `subscribe_depth` | ATM±2, CE + PE, 0DTE and 1DTE |
| Status | `subscribe_exchange` | session lifecycle |

Scope: **ATM±2 → 10 contracts per underlying per expiry**, both option types, plus the
index. Two underlyings × two expiries × 5 strikes × 2 types + 2 indices = 42 tokens,
against a documented cap of 3000. The cap is not a constraint.

`SubscriptionError` is all-or-nothing: a request over the limit sends *nothing*. The
adapter therefore refuses to configure a budget above 3000 rather than discovering the
limit at runtime.

Flow per instrument: `request_subscription` → write the row → send the frame →
`on_acknowledged` (records the ack, closes any ack-window gap) or `on_ack_timeout`
(persists a `SUBSCRIPTION_ACK_WINDOW` gap).

### 16.4 Gap handling

Seven gap kinds, all persisted as first-class rows with start, end, scope, duration and
reason:

| Kind | Trigger |
|---|---|
| `CONNECTION_LOST` | socket drop |
| `RECONNECT_WINDOW` | the whole outage, start to reconnect |
| `SUBSCRIPTION_ACK_WINDOW` | ack not received inside the timeout; the feed withholds messages until it lands |
| `SUBSCRIPTION_MISSING` | subscribed but never acknowledged |
| `INSTRUMENT_STALE` | subscribed and silent beyond the threshold |
| `SESSION_NOT_OPEN` | ticks outside the continuous session |

Gaps are written the moment they open, not at session end, so a crash mid-outage does
not erase the evidence. A `NULL` instrument key means session-wide.

An instrument that was acknowledged but has **never** sent anything counts as stale once
the threshold elapses. Silence for a whole session is a gap, not an absence of data.

Reconnect sequence, in order, with no backfill:

1. `on_disconnect` → open + persist `CONNECTION_LOST`, count the reconnect
2. `on_reconnect` → persist `RECONNECT_WINDOW` covering the full outage, clear the
   subscribed set and the dedupe cache, mark prior subscriptions unsubscribed
3. caller re-subscribes; acks are recorded again
4. recording resumes

**Nothing is ever interpolated across an outage.**

### 16.5 ATM rolling

ATM is taken from the exchange's own `moneyness` label on the option chain. It is never
computed locally from spot.

- Each (underlying, expiry) tracks its own ATM independently.
- On a move, a transition row is written: `ROLL_FORWARD`, `ROLL_BACK` or
  `FIRST_RESOLUTION`, with the old and new strike and the token deltas.
- The delta is computed against **everything currently known** for that (underlying,
  expiry). Tokens still inside the new window stay subscribed; only tokens whose strike
  leaves the window are removed.
- A chain with no ATM label raises `MissingAtmLabelError`. Two strikes labelled ATM raise
  `AmbiguousAtmError`. Neither is resolved by guessing.
- Re-registering an identity with different metadata raises
  `ContractIdentityMutationError`. **Recorded contract identity is immutable**: a roll
  adds and removes subscriptions and never rewrites history.

### 16.6 Reconstructing 5-second candles

```python
ticks = read_ticks("data/raw", "2026-01-05", "nse_cm|idx-nifty")
bars = resample(ticks, "5s")  # buckets that contain ticks
dense = resample_dense(ticks, "5s", start=..., end=..., gaps=...)
```

Bucketing uses `receive_ts`, because that is the only clock available for an index.

Each `DerivedBar` carries a coverage status:

| Status | Meaning |
|---|---|
| `COMPLETE` | all 5 sub-seconds had a tick |
| `PARTIAL` | some did |
| `GAP` | a recorded gap overlaps the bucket |
| `UNKNOWN` | no ticks and no gap explains it |

**A gap never becomes a flat candle.** `resample` omits empty buckets entirely;
`resample_dense` emits them with NULL prices so the hole is visible rather than inferred.
`to_strategy_bar()` raises `EmptyBucketError` on a price-less bucket, so a gap cannot
reach the strategy as a fabricated bar.

### 16.7 5-second index requirement

The index feed documents no per-update exchange timestamp, so the recorder stores the
local receive time, the feed time when present, and explicit quality metadata:

- `timestamp_quality` ∈ `EXCHANGE_PRECISE` / `EXCHANGE_ZERO_SENTINEL` /
  `EXCHANGE_COARSE` / `ABSENT`
- `timestamp_skew_ms` = receive − exchange, populated only when both exist
- `exchange_ts_coverage()` and `skew_stats()` report the distribution

Arrival time is never presented as exchange time. When quality is `ABSENT`, the skew is
`NULL` rather than `0`.

This also fixed a subtle bug: with no exchange timestamp, a naive dedupe key of
`(instrument, type, None)` collapses an entire index session into a single tick. The key
now falls back to arrival time.

### 16.8 Forced exit

`SFeedMarketStatus.status_code == 8` (`BCAST_CTS_CLOSE_FOR_CAS`) is captured as the
continuous-trading-close signal. The recorder stores the **exact** status timestamp, the
status event verbatim, and separately the last observed tradable tick, then reports
`close_signal_lag_ms`. It does **not** assume those two timestamps are equal — the lag is
a measurement, and a forced-exit policy will have to account for it.

What the strategy *does* at the close stays configurable. The recorder only reports.

### 16.9 Recorder health

`RecorderHealth` and `health_metrics()` expose: messages received, persisted, duplicates,
malformed, status events, reconnects, subscription acks and ack-timeouts, gap count and
total gap duration, per-instrument message counts, exchange-timestamp coverage, skew
statistics, ack-latency statistics, the continuous-close timestamp and its lag. Snapshots
are persisted to `recorder_health` on `finish()`.

### 16.10 Offline audit

```
uv run tradepulse --config-dir config verify-data --date 2026-01-05 \
    --db data/recorder.db --raw data/raw
```

Prints tick and instrument counts, every gap with duration and scope, and per-instrument
5-second completeness. It states plainly that a low completeness ratio means the recorded
day is missing data and must not be treated as a full session.

### 16.11 Database schema

`recorder_sessions`, `recorder_subscriptions`, `recorder_contracts`,
`recorder_gaps`, `recorder_atm_transitions`, `recorder_status_events`,
`recorder_partitions`, `recorder_health`. Layered onto the existing trade schema in one
database file, so a recorded dataset and any trades derived from it stay auditable
together. `schema_version` never moves backwards.

### 16.12 Unresolved issues after Checkpoint 2

| ID | Item | Note |
|---|---|---|
| **BLOCKER-A2** | No history for expired contracts | Unchanged, and now demonstrable: a 0DTE contract is streamable on its day and **permanently gone after**. Every unrecorded expiry day is unrecoverable at any price. This is why the recorder is urgent |
| **URP-10** | Option SL premium mapping | `option_sl_premium` becomes observable from recorded option LTP, but stays NULL until a recording exists |
| **URP-13** | Spread cost model | Top-of-book now captured, so the data exists. The charge still must come from a verified schedule, never a guess |
| **URP-22** | Feed update frequency | Still unmeasured. Only the first live run can answer it |
| **URP-24** | Index feed timestamp | Now *handled* rather than solved: recorded as `ABSENT` with measured skew. Whether it biases the 5-second crossover remains open until a live run |
| **URP-25** | Feed completeness | Structurally confirmed. Gaps are recorded; completeness relative to the exchange tape is not knowable |
| **VERIFY-D1** | SENSEX | Index feed documented (`bse_cm|SENSEX`); `bse_fo` option entitlement unverified. SENSEX excluded from the subscription plan |
| **VERIFY-D4** | Static IP whitelisting | Not mentioned anywhere in the SFeed guide. Must be confirmed before the first live attempt |
| — | `SUBSCRIPTION_MISSING` and `SESSION_NOT_OPEN` | Declared in the enum and rendered by the CLI, but no emitter exists yet. They need the live session lifecycle wired up |
| — | Reconnect ack window in the adapter | `KotakSFeedSession` reconnection is handled by the SDK's auto-reconnect. The recorder's gap bookkeeping is complete, but the adapter does not yet surface the disconnect/reconnect boundary as callbacks, so `on_disconnect`/`on_reconnect` are not yet wired to it |
| — | Tick-order within a flush | Ticks are persisted in receive order per instrument via `seq`. Cross-instrument ordering within a single flush relies on arrival order, which the feed does not guarantee. Matters only for same-millisecond cross-contract sequencing |

The last three are the honest gaps between "implemented and tested" and "ready for its
first live run". None is a design flaw; all three should close before recording starts.

---

## 17. Checkpoint 2.1 — Live-feed hardening and smoke-test readiness

Implemented and verified offline. **No live connection has been made.** No credentials
were requested or used. Strategy rules untouched.

### 17.1 VERIFY-D4 — RESOLVED (and it materially helps)

Read from Kotak's own documentation, `Kotak-Neo/docs/static-ip-whitelisting.md`
(effective 1 April 2026, SEBI retail algo circular).

> "IP validation is enforced **only on order APIs**." — APIs *with* validation: Place
> Order, Modify Order, Cancel Order. APIs *without*: login, report, portfolio, **data
> APIs, and WebSocket streams**.

**A static IP is not required to record market data.** The recorder calls no order API,
so it is out of scope of the requirement entirely. This removes a blocker that would
otherwise have forced the recorder onto a VPS.

What to verify at the first connection:

1. The SFeed WebSocket connects from an ordinary dynamic IP.
2. Neither `stCode 100008` (`unauthorized`, non-whitelisted IP) nor `stCode 1037`
   (`session ip doesnt match with reqest ip`) appears on any data endpoint. Both are
   documented as order-only. If either appears, stop and re-verify rather than working
   around it.
3. Whether the account's data entitlement needs anything beyond TOTP + MPIN. The SFeed
   guide requires `totp_login` + `totp_validate` before `create_websocket()`, so MPIN is
   needed for the live feed. That is a login credential, not an order credential.

### 17.2 Disconnect / reconnect lifecycle

Now driven by real recorder state, with offline tests for the whole sequence.

On disconnect (`Recorder.on_disconnect(ts, scope)`):

- `CONNECTION_LOST` gap opened **and persisted immediately** — before anything else, so
  a crash mid-outage still leaves the evidence
- disconnect timestamp recorded (`health.last_disconnect_ts`)
- affected subscription scope captured in the gap detail (`affected_subscriptions=N`)
- connection state set to `disconnected`, health counters updated
- nothing fabricated: the pending buffer is untouched

On reconnect (`Recorder.on_reconnect(ts) -> ReconnectPlan`):

- reconnect timestamp recorded
- a `RECONNECT_WINDOW` gap covering the full outage, with duration
- the open `CONNECTION_LOST` row is **closed and replaced** by id, not duplicated
- every previously-live subscription is marked unsubscribed, cleared from `subscribed`,
  and returned in `ReconnectPlan.resubscribe`
- dedupe cache cleared — identical data after a reconnect is genuinely new
- health updated (`resubscribe_count`, `resubscribed`, `total_reconnect_gap_ms`)
- the plan is persisted to `recorder_reconnects`

Re-subscription (`on_resubscribed`) records that the request was **sent** and nothing
more. It deliberately does not stamp an acknowledgement, because the ack has not
arrived; claiming otherwise would assert coverage that was never confirmed. The state
moves to `awaiting-ack`, and `on_acknowledged` is the only thing that marks it live. An
earlier version stamped the ack eagerly and the tests caught it.

The missed interval stays a permanent gap. Nothing is backfilled.

### 17.3 Session lifecycle — both gap kinds now have emitters

`SESSION_NOT_OPEN` and `SUBSCRIPTION_MISSING` were previously enum members with no
producer. Both are now emitted from observed state:

| Gap | Emitted when | Closed when |
|---|---|---|
| `SESSION_NOT_OPEN` | A tradable update arrives while the exchange has not broadcast `BCAST_OPEN_MESSAGE`, or after `status_code == 8` | The next open broadcast |
| `SUBSCRIPTION_MISSING` | A subscription was requested and never acknowledged — the feed withholds messages until an ack lands | An update is actually observed for that instrument |

`SubscriptionLifecycle` additionally exposes `never_acknowledged()` and `pending()`
(requested+acked but not yet proven live), both derived from state rather than labels.

`SESSION_NOT_OPEN` is grounded in the exchange's own broadcasts, not a wall clock, so it
cannot drift with machine time.

### 17.4 Safety boundary

Three independent layers, all testable offline:

1. **`MarketDataOnly` allowlist proxy.** The SDK client legitimately exposes
   `place_order`, `modify_order`, `cancel_order`, `positions`, `holdings`,
   `order_history` and the order WebSocket. The recorder seals the client behind an
   allowlist of 11 market-data operations; every other attribute raises
   `OrderSurfaceBlockedError`. Refusals are counted *and* collected as distinct
   attributes for audit.
2. **`__getattribute__` guard.** `__slots__` members are real attributes, so
   `__getattr__` alone would have left the wrapped client readable by name. The proxy
   now blocks underscore access entirely; internals use `object.__getattribute__`.
   `__dir__` exposes only the allowlist.
3. **Static dependency-graph audit.** An AST scan over every module in `recorder/` and
   `resample/` asserts: no import of `tradepulse.execution`, `.strategy`, `.backtest` or
   `.indicators`; no reference to any of the 17 order symbols; and no SDK import at
   module scope anywhere except `feed_kotak.py`.

Plus `assert_no_order_surface()` applied to the smoke runner and the recorder itself at
construction.

### 17.5 `record-smoke` — controlled live market-data test

```
tradepulse record-smoke --duration 300 --confirm-live-connection
```

| Property | Behaviour |
|---|---|
| Scope | Two index feeds (NIFTY, BANKNIFTY) by default |
| Options | Off by default; require explicit `--option-underlying`, `--expiry` and `--strike` |
| Confirmation | `--confirm-live-connection` is mandatory; without it the run is refused with exit 2 |
| Credentials | Consumer key, mobile, UCC from the environment; TOTP and MPIN prompted interactively, never read from disk or logged |
| Duration | Bounded, default 300s; automatic shutdown |
| Preflight | Prints every instrument, the paths, and states plainly that order execution is unreachable |
| Shutdown | Unsubscribe → close → close gaps → flush Parquet → commit SQLite → health record → verify partition counts → report |

The ATM ±2 universe is **never** subscribed implicitly. An attempt to enable options
without an explicit strike list is refused, with the reason stated.

Exit codes: `0` verified, `1` failure, `2` configuration refused, `3` shutdown
verification problems, `4` recovery problems.

### 17.6 Live health display

Every line derived from `HealthSnapshot`, a typed view replacing untyped dict indexing.
Covers connection state, session state, elapsed, received, persisted, duplicates,
malformed, status events, subscription req/ack/streaming/missing, gaps, reconnect counts,
last message / disconnect / reconnect timestamps, clock skew, exchange-timestamp
coverage, ack latency, disk usage, latest LTP with bid/ask/spread per instrument, and
per-instrument counts.

Two deliberate non-inventions:

- clock skew reads *"no observation with both timestamps yet"* rather than showing `0`
- latest quotes reads *"(none received yet)"* rather than showing nothing

### 17.7 Shutdown and recovery

`Recorder.shutdown()` returns a `ShutdownReport` carrying the step list and a
`verified` flag. Verification compares catalog against disk for both partition count and
row count. Any gap still open is closed explicitly at exit, so a restart never has to
guess whether it was still in an outage.

`tradepulse recover` inspects state after an abnormal termination: session presence,
whether it ended cleanly, open gaps with kinds, and a per-instrument catalog-versus-disk
comparison. Gaps are reported as **permanent loss** and are never filled or cleared.

### 17.8 Bugs found and fixed during 2.1

| Bug | Impact |
|---|---|
| `shutdown` doubled the pending buffer | Every unflushed tick was written twice. Caught by an assertion on persisted row count |
| `MarketDataOnly` left the wrapped client readable via its slot | The safety boundary was decorative. Caught by a test probing the private attribute |
| `on_resubscribed` stamped an ack before it arrived, then the new request wiped it | Subscriptions were recorded as live without any confirmation |
| `catalog.acknowledge` overwrote the request `reason` | Lost the RECONNECT provenance on every reconnect |
| `ParquetTickStore.count()` globbed the wrong depth | Row verification silently returned 0 for all dates, so shutdown verification would have been meaningless |
| Dedupe keyed on timestamp only | Multiple quote changes sharing one exchange timestamp were discarded as duplicates |
| `RecorderCatalog.close()` was not idempotent | Explicit closes in tests broke fixture teardown |

### 17.9 Remaining blockers and open items

| ID | Status |
|---|---|
| **BLOCKER-A1** | Kotak's 1-minute historical floor. Unchanged. Only live recording can supply 5-second bars |
| **BLOCKER-A2** | No history for expired contracts. Unchanged. **A 0DTE day not recorded is gone permanently** |
| **URP-25** | Feed completeness. Structurally unfixable; gaps are recorded instead |
| **URP-10** | Option SL premium. Observable from recorded data; still NULL until a recording exists |
| **URP-22** | Feed update frequency. Still unmeasured; only a live run can answer it |
| **URP-24** | Index feed timestamp. Handled by recording `ABSENT` plus measured skew; the residual bias on the 5-second crossover is unquantified |
| **VERIFY-D1** | SENSEX `bse_fo` entitlement. Index feed is documented; option entitlement unverified. Excluded from the smoke test |
| — | Smoke test has never been executed against the live feed. Every code path is unit-tested against a fake socket and synthetic messages; the real handshake, ack framing and rate behaviour are unverified |
| — | The SDK is not yet a declared dependency. It is imported lazily inside `feed_kotak.py`, so the live run needs `pip install kotakneoapi` and a `py.typed`-less package tolerated by mypy |
| — | Session-wide `SUBSCRIPTION_MISSING` sweep (a request that is acked but never streams within a threshold) is state-derived and testable, but the periodic sweep that would drive it in a long session is not wired |
