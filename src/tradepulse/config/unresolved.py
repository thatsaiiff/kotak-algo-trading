"""Unresolved research parameter registry.

Every parameter the strategy spec left ambiguous is registered here with a stable
ID. Nothing in the engine may silently default an unresolved value; reading one
without resolving it is possible, but it always travels with its URP id so the
metrics layer and dashboard can report coverage honestly.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum


class URPStatus(StrEnum):
    UNRESOLVED_RESEARCH_PARAMETER = "UNRESOLVED_RESEARCH_PARAMETER"
    CONFIGURABLE_RESEARCH_PARAMETER = "CONFIGURABLE_RESEARCH_PARAMETER"
    RESOLVED = "RESOLVED"


class URPImpact(StrEnum):
    ARCHITECTURE_BLOCKER = "ARCHITECTURE_BLOCKER"
    RESEARCH_PARAMETER = "RESEARCH_PARAMETER"
    EXTERNAL_DATA_DEPENDENCY = "EXTERNAL_DATA_DEPENDENCY"
    ACCOUNT_VERIFICATION = "ACCOUNT_VERIFICATION"
    NONE = "NONE"


@dataclass(frozen=True, slots=True)
class UnresolvedParameter:
    urp_id: str
    name: str
    description: str
    status: URPStatus
    impact: URPImpact
    default: float | None = None
    resolved: bool = False
    resolution_note: str = ""
    affects_structure: bool = False

    def __str__(self) -> str:
        value = "None" if self.default is None else str(self.default)
        return f"{self.urp_id} {self.name}={value} [{self.status}]"


URP_01 = UnresolvedParameter(
    urp_id="URP-01",
    name="atr_period",
    description="ATR lookback for normalised slope. Spec said '14 initially', not confirmed final.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
    default=14.0,
)

URP_02 = UnresolvedParameter(
    urp_id="URP-02",
    name="slope_lookback_N",
    description="N bars ago in (EMA_now - EMA_N_bars_ago) / ATR. Never specified.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
    default=3.0,
)

URP_03 = UnresolvedParameter(
    urp_id="URP-03",
    name="min_ema_separation_atr",
    description="Minimum EMA9/EMA26 separation, ATR-normalised, for TRENDING.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_04 = UnresolvedParameter(
    urp_id="URP-04",
    name="min_abs_slope_norm",
    description="Minimum absolute normalised slope for TRENDING.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_05 = UnresolvedParameter(
    urp_id="URP-05",
    name="max_crosses_in_window",
    description="Repeated EMA cross count indicating chop.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_06 = UnresolvedParameter(
    urp_id="URP-06",
    name="chop_window_bars",
    description="Window in bars over which repeated crosses are counted.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_07 = UnresolvedParameter(
    urp_id="URP-07",
    name="min_separation_at_cross",
    description="Minimum EMA separation at crossover for it to count as clean. Deferred by spec.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_08 = UnresolvedParameter(
    urp_id="URP-08",
    name="tick_size_source",
    description="Tick sizes must come from exchange spec / scrip master, never hard-coded.",
    status=URPStatus.CONFIGURABLE_RESEARCH_PARAMETER,
    impact=URPImpact.EXTERNAL_DATA_DEPENDENCY,
    resolved=True,
    resolution_note="Sourced from OptionContract.tick_size, populated by provider reference data.",
)

URP_09 = UnresolvedParameter(
    urp_id="URP-09",
    name="lot_size_source",
    description="Lot sizes change over time (BANKNIFTY 2024). Must come from reference data.",
    status=URPStatus.CONFIGURABLE_RESEARCH_PARAMETER,
    impact=URPImpact.EXTERNAL_DATA_DEPENDENCY,
    resolved=True,
    resolution_note="Sourced from OptionContract.lot_size.",
)

URP_10 = UnresolvedParameter(
    urp_id="URP-10",
    name="option_sl_premium",
    description="Option premium at which the underlying structural stop would trigger. "
    "Requires real option quotes. No delta estimate permitted.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ARCHITECTURE_BLOCKER,
    affects_structure=True,
    resolution_note="BLOCKER A4. Depends on option dataset availability (blocker A2).",
)

URP_11 = UnresolvedParameter(
    urp_id="URP-11",
    name="wide_candle_threshold",
    description="Threshold above which an option 5s candle uses body midpoint as TSL reference.",
    status=URPStatus.CONFIGURABLE_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
    default=4.0,
    resolved=True,
    resolution_note="RESOLVED: 4.0 in OPTION PREMIUM units, evaluated on option 5s candles.",
)

URP_12 = UnresolvedParameter(
    urp_id="URP-12",
    name="slippage_model",
    description="Slippage applied to market fills. Never specified.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_13 = UnresolvedParameter(
    urp_id="URP-13",
    name="spread_model",
    description="Bid/ask spread cost. Kotak historical candles carry no bid/ask (blocker A3).",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_14 = UnresolvedParameter(
    urp_id="URP-14",
    name="forced_exit_time",
    description="Clock time at which open 0DTE/1DTE positions are force-closed.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
    affects_structure=True,
    resolution_note="Pending exchange/instrument rule verification. Not invented.",
)

URP_15 = UnresolvedParameter(
    urp_id="URP-15",
    name="cost_rates",
    description="Brokerage, STT, exchange txn, GST, SEBI, stamp duty. Deliberately not guessed.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_16 = UnresolvedParameter(
    urp_id="URP-16",
    name="atm_tie_break",
    description="Behaviour when two strikes are equidistant from spot. Raises AmbiguousStrikeError.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_17 = UnresolvedParameter(
    urp_id="URP-17",
    name="banknifty_monthly_preference_fallback",
    description="Condition under which the BANKNIFTY MONTHLY 0DTE preference does not apply.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_18 = UnresolvedParameter(
    urp_id="URP-18",
    name="recross_merge_or_replace",
    description="Whether a new crossover replaces or queues behind an armed signal.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
    resolution_note="Engine currently supersedes; flagged as unconfirmed default.",
)

URP_19 = UnresolvedParameter(
    urp_id="URP-19",
    name="tsl_vs_initial_sl",
    description="Whether the option-premium TSL may sit beyond the initial stop level.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
    affects_structure=True,
    resolution_note="Changes exit precedence. Engine records the situation rather than deciding.",
)

URP_20 = UnresolvedParameter(
    urp_id="URP-20",
    name="target_vs_tsl_interaction",
    description="Whether a TSL hit before target closes the trade and at what R.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.RESEARCH_PARAMETER,
)

URP_21 = UnresolvedParameter(
    urp_id="URP-21",
    name="tsl_ratchet_direction",
    description="RESOLVED. The position is always a long option, so the TSL is always a "
    "rising option-premium stop for both signal directions. The underlying direction "
    "selects only the option type (CE/PE) and the reference field (LOW/HIGH).",
    status=URPStatus.RESOLVED,
    impact=URPImpact.RESEARCH_PARAMETER,
    default=None,
    resolved=True,
    affects_structure=True,
    resolution_note="DECIDED: new_TSL = max(previous_TSL, reference) for BOTH LONG and SHORT. "
    "The earlier SHORT rule of min(previous_TSL, reference) was incoherent in premium space: "
    "it would place the stop below the entry premium and breach it almost immediately, "
    "contradicting 'TSL must never move backwards'. Superseded reading removed.",
)

URP_22 = UnresolvedParameter(
    urp_id="URP-22",
    name="feed_update_frequency",
    description="No update frequency, rate, or latency is published for any SFeed level. "
    "Must be measured empirically on the first live run before candle granularity can "
    "be trusted.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ACCOUNT_VERIFICATION,
    resolution_note="Extends VERIFY-D3. Blocks any claim about true tick granularity.",
)

URP_23 = UnresolvedParameter(
    urp_id="URP-23",
    name="per_trade_quantity_availability",
    description="last_trade_qty exists only on SFeedScripLite (no depth); depth levels "
    "carry only cumulative volume. Docs do not state whether one token subscribed at two "
    "levels counts once or twice against the 3000-token budget.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ACCOUNT_VERIFICATION,
    resolution_note="Not required for this strategy: depth alone gives OHLC and top-of-book.",
)

URP_24 = UnresolvedParameter(
    urp_id="URP-24",
    name="index_feed_timestamp",
    description="SFeedIndex documents only name, last_traded_price and change. Whether index "
    "packets carry a per-update timestamp is unstated, so 5s index candles may have to be "
    "bucketed by arrival time and inherit local-latency error.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ACCOUNT_VERIFICATION,
    affects_structure=True,
    resolution_note="Matters because the 5-second EMA crossover is computed on the index.",
)

URP_25 = UnresolvedParameter(
    urp_id="URP-25",
    name="feed_completeness_guarantee",
    description="No sequence numbers and no documented completeness guarantee. Ticks during a "
    "reconnect are not replayed, and the subscribe-ack window discards in-between ticks by "
    "design. Candle determinism is therefore relative to delivered events, not the tape.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ARCHITECTURE_BLOCKER,
    affects_structure=True,
    resolution_note="Recorder must emit explicit GAP records. Conservative intrabar mode "
    "stays mandatory; silent interpolation is prohibited.",
)

D_04 = UnresolvedParameter(
    urp_id="VERIFY-D4",
    name="static_ip_whitelisting",
    description="RESOLVED from Kotak's published static-IP documentation (effective 1 April "
    "2026). Whitelisting is enforced ONLY on order APIs: place, modify, cancel. Login, "
    "report, portfolio, data APIs and WebSocket streams are explicitly exempt. The "
    "recorder calls no order API, so no static IP is required to record market data.",
    status=URPStatus.RESOLVED,
    impact=URPImpact.ACCOUNT_VERIFICATION,
    resolved=True,
    resolution_note="Source: Kotak-Neo/docs/static-ip-whitelisting.md. Verify at first "
    "connection that (a) the feed connects from a dynamic IP, and (b) stCode 100008 / "
    "stCode 1037 do not appear on data endpoints. Those two error codes are order-only "
    "and must not be seen here; if they are, stop and re-verify.",
)

A_01 = UnresolvedParameter(
    urp_id="BLOCKER-A1",
    name="kotak_historical_interval_floor",
    description="Kotak Neo finest historical interval is 1min; strategy requires 5s signal bars.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ARCHITECTURE_BLOCKER,
    affects_structure=True,
    resolution_note="Requires external 1s/tick source or prospective recording (Path B).",
)

A_02 = UnresolvedParameter(
    urp_id="BLOCKER-A2",
    name="kotak_no_expired_contracts",
    description="Kotak Neo returns no historical data for expired contracts. "
    "0DTE/1DTE instruments are always expired by query time.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ARCHITECTURE_BLOCKER,
    affects_structure=True,
    resolution_note="Structural. External dataset or prospective recording required.",
)

A_03 = UnresolvedParameter(
    urp_id="BLOCKER-A3",
    name="kotak_no_bid_ask_in_history",
    description="Kotak historical candles carry no bid/ask, so spread cost cannot be calibrated.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.EXTERNAL_DATA_DEPENDENCY,
)

A_05 = UnresolvedParameter(
    urp_id="BLOCKER-A5",
    name="option_candles_required_for_trailing",
    description="TSL reads the option's own 5s candles, so option bar data is required for the "
    "trailing logic itself, not only for P&L accounting.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.EXTERNAL_DATA_DEPENDENCY,
    affects_structure=True,
)

D_01 = UnresolvedParameter(
    urp_id="VERIFY-D1",
    name="sensex_availability",
    description="Whether SENSEX (bse_fo) is quotable/tradable on the account.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ACCOUNT_VERIFICATION,
    affects_structure=True,
    resolution_note="SENSEX held at UNKNOWN_PENDING_VERIFICATION. Not treated as tradeable.",
)

D_03 = UnresolvedParameter(
    urp_id="VERIFY-D3",
    name="live_feed_resolution",
    description="Actual WebSocket tick resolution for option contracts. Determines Path B viability.",
    status=URPStatus.UNRESOLVED_RESEARCH_PARAMETER,
    impact=URPImpact.ACCOUNT_VERIFICATION,
    resolution_note="Untested. No Kotak connection attempted.",
)

REGISTRY: tuple[UnresolvedParameter, ...] = (
    URP_01,
    URP_02,
    URP_03,
    URP_04,
    URP_05,
    URP_06,
    URP_07,
    URP_08,
    URP_09,
    URP_10,
    URP_11,
    URP_12,
    URP_13,
    URP_14,
    URP_15,
    URP_16,
    URP_17,
    URP_18,
    URP_19,
    URP_20,
    URP_21,
    URP_22,
    URP_23,
    URP_24,
    URP_25,
    A_01,
    A_02,
    A_03,
    A_05,
    D_01,
    D_03,
    D_04,
)


def all_parameters() -> tuple[UnresolvedParameter, ...]:
    return REGISTRY


def by_id(urp_id: str) -> UnresolvedParameter:
    for p in REGISTRY:
        if p.urp_id == urp_id:
            return p
    raise KeyError(urp_id)


def unresolved() -> tuple[UnresolvedParameter, ...]:
    return tuple(p for p in REGISTRY if not p.resolved)


def by_impact(impact: URPImpact) -> tuple[UnresolvedParameter, ...]:
    return tuple(p for p in REGISTRY if p.impact is impact)


def iter_unresolved_with_defaults() -> Iterator[UnresolvedParameter]:
    return iter(unresolved())


def summary() -> dict[str, int]:
    counts: dict[str, int] = {}
    for p in REGISTRY:
        key = p.impact.value
        counts[key] = counts.get(key, 0) + 1
        counts["total"] = counts.get("total", 0) + 1
        counts["resolved"] = counts.get("resolved", 0) + (1 if p.resolved else 0)
    return counts


def raise_on_architecture_blockers() -> None:
    blockers = [
        p for p in REGISTRY if p.impact is URPImpact.ARCHITECTURE_BLOCKER and not p.resolved
    ]
    if blockers:
        listed = ", ".join(p.urp_id for p in blockers)
        raise ArchitectureBlockerError(
            f"Unresolved architecture blockers present: {listed}. "
            "These constrain what can be backtested, not whether the engine runs."
        )


class ArchitectureBlockerError(RuntimeError):
    """Raised when a run would depend on data known to be unavailable."""
