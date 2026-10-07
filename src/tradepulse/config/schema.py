"""Typed configuration schema.

Configuration is validated on load. Unresolved research parameters are represented by
a dedicated type so an unresolved value can never be confused with a resolved one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time

from tradepulse.config.unresolved import UnresolvedParameter, by_id
from tradepulse.domain.enums import Interval, Underlying, UnderlyingEnablement


@dataclass(frozen=True, slots=True)
class Param:
    """A strategy parameter that may be unresolved.

    `urp` is mandatory when the value is not settled. `value` may be None, which means
    "no value may be assumed". Callers that need a number must handle None explicitly.
    """

    value: float | None
    urp: str | None = None
    status: str | None = None

    def __post_init__(self) -> None:
        if self.value is not None and self.urp is None and self.status is None:
            raise ValueError("a Param with a value must declare its URP id or a status")

    @classmethod
    def resolved(cls, value: float, urp: str | None = None) -> Param:
        return cls(value=value, urp=urp, status="RESOLVED")

    @classmethod
    def unresolved(cls, urp: str) -> Param:
        return cls(value=None, urp=urp, status="UNRESOLVED_RESEARCH_PARAMETER")

    @classmethod
    def configurable(cls, value: float, urp: str) -> Param:
        return cls(value=value, urp=urp, status="CONFIGURABLE_RESEARCH_PARAMETER")

    def is_unresolved(self) -> bool:
        return self.status == "UNRESOLVED_RESEARCH_PARAMETER" or self.value is None

    def require(self) -> float:
        if self.value is None:
            raise ValueError(
                f"parameter {self.urp} is an unresolved research parameter and has no value; "
                "refusing to invent one"
            )
        return self.value

    def or_default(self, fallback: float) -> float:
        return fallback if self.value is None else self.value


@dataclass(frozen=True, slots=True)
class IndicatorConfig:
    ema_fast: int = 9
    ema_slow: int = 26
    atr_period: Param = field(default_factory=lambda: Param.configurable(14.0, "URP-01"))
    slope_lookback: Param = field(default_factory=lambda: Param.configurable(3.0, "URP-02"))


@dataclass(frozen=True, slots=True)
class RegimeConfig:
    min_separation: Param = field(default_factory=lambda: Param.unresolved("URP-03"))
    min_abs_slope: Param = field(default_factory=lambda: Param.unresolved("URP-04"))
    max_crosses: Param = field(default_factory=lambda: Param.unresolved("URP-05"))
    chop_window_bars: Param = field(default_factory=lambda: Param.unresolved("URP-06"))
    gate: str = "hard"


@dataclass(frozen=True, slots=True)
class SignalConfig:
    require_completed_bar: bool = True
    intersection_method: str = "linear_interpolation"
    freeze_intersection: bool = True
    arm_window_sec: int = 60
    allow_same_bar_touch: bool = False
    recross_invalidates: bool = True
    min_separation_at_cross: Param = field(default_factory=lambda: Param.unresolved("URP-07"))


@dataclass(frozen=True, slots=True)
class StopConfig:
    sl_buffer_ticks: int = 4
    sl_basis: str = "underlying_5s_candle"
    tick_size_source: str = "exchange_spec"


@dataclass(frozen=True, slots=True)
class TrailingConfig:
    start_immediately: bool = True
    monotonic: bool = True
    candle_basis: str = "option_5s_candle"
    unit: str = "option_premium"
    wide_candle_threshold: Param = field(default_factory=lambda: Param.configurable(4.0, "URP-11"))
    wide_candle_ref: str = "body_midpoint"


@dataclass(frozen=True, slots=True)
class CandleExitConfig:
    opposite_candles_to_exit: int = 2
    evaluate_on: str = "close"
    reset_on_same_colour: bool = True
    candle_basis: str = "option_5s_candle"


@dataclass(frozen=True, slots=True)
class TargetConfig:
    variants: tuple[float, ...] = (2.0, 3.0)
    trail_only_mode: bool = True
    optimise: bool = False


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    fill: str = "market"
    slippage_ticks: Param = field(default_factory=lambda: Param.unresolved("URP-12"))
    allow_multiple_positions: bool = False
    position_scope: str = "global"


@dataclass(frozen=True, slots=True)
class ForcedExitConfig:
    enabled: bool = True
    at: time | None = None
    urp: str = "URP-14"

    def is_settled(self) -> bool:
        return self.at is not None

    def require_time(self) -> time:
        if self.at is None:
            raise ValueError(
                f"{self.urp} forced_exit.at is UNRESOLVED_RESEARCH_PARAMETER; "
                "no forced-exit time may be invented"
            )
        return self.at


@dataclass(frozen=True, slots=True)
class OptionSelectionConfig:
    moneyness: str = "ATM"
    strike_rule: str = "nearest_valid"
    strike_resolved_at: str = "actual_entry_time"
    allowed_dte: tuple[int, ...] = (0, 1)
    prefer_underlying: Underlying = Underlying.BANKNIFTY
    prefer_expiry_kind: str = "MONTHLY"
    prefer_dte: int = 0
    tie_break: str | None = None
    tie_break_urp: str = "URP-16"
    fallback_urp: str = "URP-17"


@dataclass(frozen=True, slots=True)
class UnderlyingConfig:
    underlying: Underlying
    enabled: UnderlyingEnablement
    exchange_segment: str
    data_verified_at: str | None = None
    note: str = ""

    def is_tradeable(self) -> bool:
        return self.enabled is UnderlyingEnablement.ENABLED


@dataclass(frozen=True, slots=True)
class StrategyConfig:
    schema_version: int = 2
    optimise: bool = False
    regime_tf: Interval = Interval.MINUTES_5
    signal_tf: Interval = Interval.SECONDS_5
    indicators: IndicatorConfig = field(default_factory=IndicatorConfig)
    regime: RegimeConfig = field(default_factory=RegimeConfig)
    signal: SignalConfig = field(default_factory=SignalConfig)
    stops: StopConfig = field(default_factory=StopConfig)
    trailing: TrailingConfig = field(default_factory=TrailingConfig)
    candle_exit: CandleExitConfig = field(default_factory=CandleExitConfig)
    targets: TargetConfig = field(default_factory=TargetConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    forced_exit: ForcedExitConfig = field(default_factory=ForcedExitConfig)
    option_selection: OptionSelectionConfig = field(default_factory=OptionSelectionConfig)
    underlyings: tuple[UnderlyingConfig, ...] = ()

    def __post_init__(self) -> None:
        if self.optimise:
            raise ValueError("meta.optimise must be false; parameter optimisation is out of scope")

    def underlying_config(self, underlying: Underlying) -> UnderlyingConfig | None:
        for u in self.underlyings:
            if u.underlying is underlying:
                return u
        return None

    def tradeable_underlyings(self) -> tuple[Underlying, ...]:
        return tuple(u.underlying for u in self.underlyings if u.is_tradeable())

    def all_unresolved_urps(self) -> tuple[str, ...]:
        params: list[Param] = [
            self.indicators.atr_period,
            self.indicators.slope_lookback,
            self.regime.min_separation,
            self.regime.min_abs_slope,
            self.regime.max_crosses,
            self.regime.chop_window_bars,
            self.signal.min_separation_at_cross,
            self.trailing.wide_candle_threshold,
            self.execution.slippage_ticks,
        ]
        seen: list[str] = []
        for p in params:
            if p.urp and p.is_unresolved() and p.urp not in seen:
                seen.append(p.urp)
        if not self.forced_exit.is_settled() and self.forced_exit.urp not in seen:
            seen.append(self.forced_exit.urp)
        return tuple(seen)


@dataclass(frozen=True, slots=True)
class CostConfig:
    """Fields only. Rates are deliberately not guessed (URP-15)."""

    brokerage_per_order: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    brokerage_cap: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    stt_buy_rate: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    stt_sell_rate: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    exchange_txn_rate: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    gst_rate: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    sebi_rate: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    stamp_duty_rate: Param = field(default_factory=lambda: Param.unresolved("URP-15"))
    spread_model: Param = field(default_factory=lambda: Param.unresolved("URP-13"))
    slippage_model: Param = field(default_factory=lambda: Param.unresolved("URP-12"))

    def is_configured(self) -> bool:
        return all(not p.is_unresolved() for p in self.rates)

    @property
    def rates(self) -> tuple[Param, ...]:
        return (
            self.brokerage_per_order,
            self.brokerage_cap,
            self.stt_buy_rate,
            self.stt_sell_rate,
            self.exchange_txn_rate,
            self.gst_rate,
            self.sebi_rate,
            self.stamp_duty_rate,
        )

    def unresolved_ids(self) -> tuple[str, ...]:
        ids = {p.urp for p in (*self.rates, self.spread_model, self.slippage_model) if p.urp}
        return tuple(sorted(i for i in ids if i))


@dataclass(frozen=True, slots=True)
class DataSourcesConfig:
    historical_provider: str = "historical_file"
    root: str = "data/curated"
    live_enabled: bool = False
    credentials_env: str | None = None


@dataclass(frozen=True, slots=True)
class AppConfig:
    strategy: StrategyConfig
    costs: CostConfig
    data_sources: DataSourcesConfig
    underlyings: tuple[UnderlyingConfig, ...]

    def all_unresolved(self) -> tuple[UnresolvedParameter, ...]:
        ids = set(self.strategy.all_unresolved_urps()) | set(self.costs.unresolved_ids())
        out: list[UnresolvedParameter] = []
        for urp_id in sorted(ids):
            try:
                out.append(by_id(urp_id))
            except KeyError:
                continue
        return tuple(out)
