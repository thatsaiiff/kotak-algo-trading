"""R-multiple targets on option premium.

    Entry = 100, SL = 98 -> risk = 2
    1R = 2, 2R = 104, 3R = 106

Three backtest modes: fixed 1:2, fixed 1:3, and trailing-only.
"""

from __future__ import annotations

from dataclasses import dataclass

from tradepulse.config.schema import TargetConfig
from tradepulse.domain.enums import ExitReason
from tradepulse.domain.instruments import target_premium

TRAIL_ONLY = ExitReason.TRAILING_ONLY
TARGET = ExitReason.TARGET


@dataclass(frozen=True, slots=True)
class TargetSpec:
    variant: float | None
    enabled: bool

    def level(self, entry_premium: float, risk: float | None) -> float | None:
        if not self.enabled or self.variant is None or risk is None:
            return None
        return target_premium(entry_premium, risk, self.variant)


def from_config(config: TargetConfig, variant: float | None) -> TargetSpec:
    if variant is None:
        return TargetSpec(variant=None, enabled=not config.trail_only_mode)
    if variant not in config.variants:
        raise ValueError(f"target variant {variant} not in configured variants {config.variants}")
    return TargetSpec(variant=variant, enabled=True)


def target_hit(
    price: float, entry_premium: float, risk: float | None, variant: float | None
) -> bool:
    """Whether the fixed target is reached.

    Direction-agnostic on purpose. The position is ALWAYS a long option: a LONG
    underlying signal buys a CE, a SHORT underlying signal buys a PE. Either way profit
    means the premium rises, so the target is only ever above entry and a hit is always
    price >= target.

    Returns False when risk is unknown rather than assuming a zero-risk trade that
    trivially hits every target.
    """
    level = target_premium(entry_premium, risk, variant) if variant is not None else None
    if level is None:
        return False
    return price >= level


def target_level(entry_premium: float, risk: float | None, variant: float | None) -> float | None:
    if variant is None or risk is None:
        return None
    return target_premium(entry_premium, risk, variant)


def all_variants(config: TargetConfig) -> tuple[TargetSpec, ...]:
    specs = [from_config(config, v) for v in config.variants]
    if config.trail_only_mode:
        specs.append(TargetSpec(variant=None, enabled=True))
    return tuple(specs)
