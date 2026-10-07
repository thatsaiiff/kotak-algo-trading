"""YAML configuration loading and validation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
from datetime import time
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from tradepulse.config.schema import (
    AppConfig,
    CandleExitConfig,
    CostConfig,
    DataSourcesConfig,
    ExecutionConfig,
    ForcedExitConfig,
    IndicatorConfig,
    OptionSelectionConfig,
    Param,
    RegimeConfig,
    SignalConfig,
    StopConfig,
    StrategyConfig,
    TargetConfig,
    TrailingConfig,
    UnderlyingConfig,
)
from tradepulse.domain.enums import Interval, Underlying, UnderlyingEnablement


class ConfigError(ValueError):
    """Raised when configuration is missing, malformed, or self-inconsistent."""


def _param(node: Mapping[str, Any] | None, default: Param) -> Param:
    if node is None:
        return default
    if not isinstance(node, Mapping):
        raise ConfigError(f"expected a mapping for a parameter, got {type(node).__name__}")
    value = node.get("value")
    urp = node.get("urp")
    status = node.get("status")
    if value is None and urp is None:
        raise ConfigError("parameter node requires at least one of 'value' or 'urp'")
    if value is not None and not isinstance(value, int | float):
        raise ConfigError(f"parameter value must be numeric, got {value!r}")
    if value is not None and urp is None:
        raise ConfigError(f"parameter with value {value!r} must declare 'urp'")
    return Param(value=float(value) if value is not None else None, urp=urp, status=status)


def _section(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    node = raw.get(key) or {}
    if not isinstance(node, Mapping):
        raise ConfigError(f"section '{key}' must be a mapping")
    return node


def _interval(node: Mapping[str, Any], key: str, default: Interval) -> Interval:
    value = node.get(key, default.value)
    try:
        return Interval(value)
    except ValueError as exc:
        raise ConfigError(f"{key}: unknown interval '{value}'") from exc


def _parse_time(value: Any, key: str) -> time | None:
    if value is None:
        return None
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        try:
            parts = [int(p) for p in value.split(":")]
        except ValueError as exc:
            raise ConfigError(f"{key}: cannot parse time '{value}'") from exc
        if len(parts) == 2:
            return time(parts[0], parts[1])
        if len(parts) == 3:
            return time(parts[0], parts[1], parts[2])
    raise ConfigError(f"{key}: cannot parse time from {value!r}")


def load_strategy(path: Path) -> StrategyConfig:
    raw = _read_yaml(path)
    meta = _section(raw, "meta")
    if meta.get("optimise") is not False:
        raise ConfigError("meta.optimise must be explicitly false")

    tf = _section(raw, "timeframes")
    ind = _section(raw, "indicators")
    reg = _section(raw, "regime")
    sig = _section(raw, "signal")
    stops = _section(raw, "stops")
    trail = _section(raw, "trailing")
    cexit = _section(raw, "candle_exit")
    tgt = _section(raw, "targets")
    ex = _section(raw, "execution")
    fe = _section(raw, "forced_exit")
    optsel = _section(raw, "option_selection")

    if tgt.get("optimise") is not False:
        raise ConfigError("targets.optimise must be explicitly false")

    variants = tgt.get("variants", [2.0, 3.0])
    if not isinstance(variants, list) or any(not isinstance(v, int | float) for v in variants):
        raise ConfigError("targets.variants must be a list of numbers")
    if any(float(v) <= 0 for v in variants):
        raise ConfigError("targets.variants must be positive")

    arm_window = sig.get("arm_window_sec", 60)
    if not isinstance(arm_window, int) or arm_window <= 0:
        raise ConfigError("signal.arm_window_sec must be a positive integer")

    allowed_dte = optsel.get("allowed_dte", [0, 1])
    if not isinstance(allowed_dte, list) or any(
        not isinstance(d, int) or d < 0 for d in allowed_dte
    ):
        raise ConfigError("option_selection.allowed_dte must be a list of non-negative integers")

    return StrategyConfig(
        schema_version=int(raw.get("schema_version", 2)),
        optimise=False,
        regime_tf=_interval(tf, "regime_tf", Interval.MINUTES_5),
        signal_tf=_interval(tf, "signal_tf", Interval.SECONDS_5),
        indicators=IndicatorConfig(
            ema_fast=int(ind.get("ema_fast", 9)),
            ema_slow=int(ind.get("ema_slow", 26)),
            atr_period=_param(ind.get("atr_period"), Param.configurable(14.0, "URP-01")),
            slope_lookback=_param(ind.get("slope_lookback"), Param.configurable(3.0, "URP-02")),
        ),
        regime=RegimeConfig(
            min_separation=_param(reg.get("min_separation"), Param.unresolved("URP-03")),
            min_abs_slope=_param(reg.get("min_abs_slope"), Param.unresolved("URP-04")),
            max_crosses=_param(reg.get("max_crosses"), Param.unresolved("URP-05")),
            chop_window_bars=_param(reg.get("chop_window_bars"), Param.unresolved("URP-06")),
            gate=str(reg.get("gate", "hard")),
        ),
        signal=SignalConfig(
            require_completed_bar=bool(sig.get("require_completed_bar", True)),
            intersection_method=str(sig.get("intersection_method", "linear_interpolation")),
            freeze_intersection=bool(sig.get("freeze_intersection", True)),
            arm_window_sec=arm_window,
            allow_same_bar_touch=bool(sig.get("allow_same_bar_touch", False)),
            recross_invalidates=bool(sig.get("recross_invalidates", True)),
            min_separation_at_cross=_param(
                sig.get("min_separation_at_cross"), Param.unresolved("URP-07")
            ),
        ),
        stops=StopConfig(
            sl_buffer_ticks=int(stops.get("sl_buffer_ticks", 4)),
            sl_basis=str(stops.get("sl_basis", "underlying_5s_candle")),
            tick_size_source=str(stops.get("tick_size_source", "exchange_spec")),
        ),
        trailing=TrailingConfig(
            start_immediately=bool(trail.get("start_immediately", True)),
            monotonic=bool(trail.get("monotonic", True)),
            candle_basis=str(trail.get("candle_basis", "option_5s_candle")),
            unit=str(trail.get("unit", "option_premium")),
            wide_candle_threshold=_param(
                trail.get("wide_candle_threshold"), Param.configurable(4.0, "URP-11")
            ),
            wide_candle_ref=str(trail.get("wide_candle_ref", "body_midpoint")),
        ),
        candle_exit=CandleExitConfig(
            opposite_candles_to_exit=int(cexit.get("opposite_candles_to_exit", 2)),
            evaluate_on=str(cexit.get("evaluate_on", "close")),
            reset_on_same_colour=bool(cexit.get("reset_on_same_colour", True)),
            candle_basis=str(cexit.get("candle_basis", "option_5s_candle")),
        ),
        targets=TargetConfig(
            variants=tuple(float(v) for v in variants),
            trail_only_mode=bool(tgt.get("trail_only_mode", True)),
            optimise=False,
        ),
        execution=ExecutionConfig(
            fill=str(ex.get("fill", "market")),
            slippage_ticks=_param(ex.get("slippage_ticks"), Param.unresolved("URP-12")),
            allow_multiple_positions=bool(ex.get("allow_multiple_positions", False)),
            position_scope=str(ex.get("position_scope", "global")),
        ),
        forced_exit=ForcedExitConfig(
            enabled=bool(fe.get("enabled", True)),
            at=_parse_time(fe.get("at"), "forced_exit.at"),
            urp=str(fe.get("urp", "URP-14")),
        ),
        option_selection=OptionSelectionConfig(
            moneyness=str(optsel.get("moneyness", "ATM")),
            strike_rule=str(optsel.get("strike_rule", "nearest_valid")),
            strike_resolved_at=str(optsel.get("strike_resolved_at", "actual_entry_time")),
            allowed_dte=tuple(int(d) for d in allowed_dte),
            prefer_underlying=Underlying(optsel.get("prefer_underlying", "BANKNIFTY")),
            prefer_expiry_kind=str(optsel.get("prefer_expiry_kind", "MONTHLY")),
            prefer_dte=int(optsel.get("prefer_dte", 0)),
            tie_break=optsel.get("tie_break"),
            tie_break_urp=str(optsel.get("tie_break_urp", "URP-16")),
            fallback_urp=str(optsel.get("fallback_urp", "URP-17")),
        ),
    )


def load_costs(path: Path) -> CostConfig:
    raw = _read_yaml(path)
    known = {
        "brokerage_per_order",
        "brokerage_cap",
        "stt_buy_rate",
        "stt_sell_rate",
        "exchange_txn_rate",
        "gst_rate",
        "sebi_rate",
        "stamp_duty_rate",
        "spread_model",
        "slippage_model",
    }
    for key, node in raw.items():
        if key in known:
            _param(node if isinstance(node, Mapping) else None, Param.unresolved("URP-15"))
    return CostConfig(
        brokerage_per_order=_param(raw.get("brokerage_per_order"), Param.unresolved("URP-15")),
        brokerage_cap=_param(raw.get("brokerage_cap"), Param.unresolved("URP-15")),
        stt_buy_rate=_param(raw.get("stt_buy_rate"), Param.unresolved("URP-15")),
        stt_sell_rate=_param(raw.get("stt_sell_rate"), Param.unresolved("URP-15")),
        exchange_txn_rate=_param(raw.get("exchange_txn_rate"), Param.unresolved("URP-15")),
        gst_rate=_param(raw.get("gst_rate"), Param.unresolved("URP-15")),
        sebi_rate=_param(raw.get("sebi_rate"), Param.unresolved("URP-15")),
        stamp_duty_rate=_param(raw.get("stamp_duty_rate"), Param.unresolved("URP-15")),
        spread_model=_param(raw.get("spread_model"), Param.unresolved("URP-13")),
        slippage_model=_param(raw.get("slippage_model"), Param.unresolved("URP-12")),
    )


def load_underlyings(path: Path) -> tuple[UnderlyingConfig, ...]:
    raw = _read_yaml(path)
    out: list[UnderlyingConfig] = []
    for name, node in raw.items():
        if name == "note":
            continue
        try:
            underlying = Underlying(name)
        except ValueError as exc:
            raise ConfigError(f"unknown underlying '{name}' in underlyings config") from exc
        if not isinstance(node, Mapping):
            raise ConfigError(f"underlyings.{name} must be a mapping")
        try:
            enabled = UnderlyingEnablement(node.get("enabled", "UNKNOWN_PENDING_VERIFICATION"))
        except ValueError as exc:
            raise ConfigError(f"underlyings.{name}.enabled is invalid") from exc
        out.append(
            UnderlyingConfig(
                underlying=underlying,
                enabled=enabled,
                exchange_segment=str(node.get("exchange_segment", "")),
                data_verified_at=node.get("data_verified_at"),
                note=str(node.get("note", "")).strip(),
            )
        )
    if not out:
        raise ConfigError("underlyings config is empty")
    return tuple(out)


def load_data_sources(path: Path) -> DataSourcesConfig:
    raw = _read_yaml(path)
    hist = _section(raw, "historical")
    live = _section(raw, "live")
    return DataSourcesConfig(
        historical_provider=str(hist.get("provider", "historical_file")),
        root=str(hist.get("root", "data/curated")),
        live_enabled=bool(live.get("enabled", False)),
        credentials_env=live.get("credentials_env"),
    )


def load_app_config(config_dir: Path) -> AppConfig:
    strategy = load_strategy(config_dir / "strategy.yaml")
    costs = load_costs(config_dir / "costs.yaml")
    underlyings = load_underlyings(config_dir / "underlyings.yaml")
    data_sources = load_data_sources(config_dir / "data_sources.yaml")
    strategy = replace(strategy, underlyings=underlyings)
    return AppConfig(
        strategy=strategy, costs=costs, data_sources=data_sources, underlyings=underlyings
    )


def config_hash(cfg: AppConfig) -> str:
    """Stable hash of configuration, recorded on every run for auditability."""
    payload = {
        "strategy": _to_jsonable(cfg.strategy),
        "costs": _to_jsonable(cfg.costs),
        "data_sources": _to_jsonable(cfg.data_sources),
        "underlyings": _to_jsonable(cfg.underlyings),
    }
    blob = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def _to_jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _to_jsonable(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, tuple | list):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, time):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    return obj


def _read_yaml(path: Path) -> Mapping[str, Any]:
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, Mapping):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    return loaded


DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"


def load_default() -> AppConfig:
    return load_app_config(DEFAULT_CONFIG_DIR)
