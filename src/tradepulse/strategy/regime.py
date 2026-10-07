"""5-minute regime classifier. Hard gate for 5-second entries.

Thresholds are UNRESOLVED_RESEARCH_PARAMETER (URP-03..URP-06). While they are
unresolved the classifier returns UNKNOWN rather than guessing, and UNKNOWN blocks
entries exactly as CHOPPY does. That is deliberate: inventing a threshold here would
silently fabricate the regime filter the whole strategy depends on.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from tradepulse.config.schema import RegimeConfig
from tradepulse.domain.enums import Regime
from tradepulse.indicators.stack import IndicatorStack, IndicatorState


@dataclass(slots=True)
class RegimeHistory:
    """Rolling window of regime classifications, used for diagnostics only."""

    window: int = 20
    _regimes: deque[Regime] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.window < 1:
            raise ValueError("history window must be >= 1")
        self._regimes = deque(maxlen=self.window)

    def push(self, regime: Regime) -> None:
        self._regimes.append(regime)

    def trends(self, lookback: int) -> int:
        if lookback <= 0:
            return 0
        return sum(1 for r in list(self._regimes)[-lookback:] if r is Regime.TRENDING)

    def latest(self) -> Regime:
        return self._regimes[-1] if self._regimes else Regime.UNKNOWN


@dataclass(slots=True)
class RegimeClassifier:
    """Classifies TRENDING vs CHOPPY from EMA separation, normalised slope, and cross count.

    Chop detection: the EMA pair flipped relative order more than `max_crosses` times
    within the trailing `chop_window_bars`, which indicates a range rather than a trend.
    """

    config: RegimeConfig
    stack: IndicatorStack
    history: RegimeHistory = field(default_factory=RegimeHistory)

    _last_sign: int = 0
    _flip_indices: list[int] = field(default_factory=list)
    _bars_seen: int = 0

    def __post_init__(self) -> None:
        if self.config.gate != "hard":
            raise ValueError("regime gate must be 'hard' in this engine version")

    @property
    def thresholds_settled(self) -> bool:
        return not (
            self.config.min_separation.is_unresolved()
            or self.config.min_abs_slope.is_unresolved()
            or self.config.max_crosses.is_unresolved()
            or self.config.chop_window_bars.is_unresolved()
        )

    def unfloored_bars(self) -> int:
        return self.stack.bars_seen

    def _recent_flips(self, window: int) -> int:
        if window <= 0 or not self._flip_indices:
            return 0
        cutoff = self._bars_seen - window
        return sum(1 for idx in self._flip_indices if idx >= cutoff)

    def _track_flip(self, state: IndicatorState) -> None:
        if state.ema_fast is None or state.ema_slow is None:
            return
        diff = state.ema_fast - state.ema_slow
        if diff == 0:
            return
        sign = 1 if diff > 0 else -1
        if self._last_sign != 0 and sign != self._last_sign:
            self._flip_indices.append(self._bars_seen)
        self._last_sign = sign

    def classify(self, state: IndicatorState) -> Regime:
        """Fold one completed 5-minute bar's indicator state into a regime."""
        self._bars_seen += 1
        self._track_flip(state)

        if not self.thresholds_settled or not state.ready:
            self.history.push(Regime.UNKNOWN)
            return Regime.UNKNOWN

        separation_norm = state.separation_norm
        slope = state.slope_norm
        if separation_norm is None or slope is None:
            self.history.push(Regime.UNKNOWN)
            return Regime.UNKNOWN

        min_sep = self.config.min_separation.require()
        min_slope = self.config.min_abs_slope.require()
        max_crosses = int(self.config.max_crosses.require())
        window = int(self.config.chop_window_bars.require())

        if self._recent_flips(window) > max_crosses:
            self.history.push(Regime.CHOPPY)
            return Regime.CHOPPY

        trending = separation_norm >= min_sep and abs(slope) >= min_slope
        regime = Regime.TRENDING if trending else Regime.CHOPPY
        self.history.push(regime)
        return regime

    def permits_entry(self, regime: Regime) -> bool:
        """Hard gate. Only an explicitly TRENDING regime allows a 5-second entry."""
        return regime is Regime.TRENDING
