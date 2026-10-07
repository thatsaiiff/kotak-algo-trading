"""Event model and deterministic ordering.

Total order is (ts, priority, underlying_rank, seq). The priority table is part of the
run configuration so any result can be traced to the ordering rules that produced it.

Default table is the conservative reading: when a single bar's range touches both a
barrier and a target, the barrier is assumed to have been hit first. Nothing here
guesses an intrabar sequence that the data cannot establish.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from tradepulse.domain.candles import Bar, Tick
from tradepulse.domain.clock import to_utc
from tradepulse.domain.enums import ExitReason, Interval


class EventType(StrEnum):
    MARKET_OPEN = "MARKET_OPEN"
    MARKET_CLOSE = "MARKET_CLOSE"
    BAR_CLOSED = "BAR_CLOSED"
    TICK = "TICK"
    SIGNAL_CROSS = "SIGNAL_CROSS"
    SIGNAL_ARMED = "SIGNAL_ARMED"
    FIRST_TOUCH = "FIRST_TOUCH"
    ORDER_INTENT = "ORDER_INTENT"
    FILL = "FILL"
    BARRIER_HIT = "BARRIER_HIT"
    POSITION_CLOSED = "POSITION_CLOSED"
    FORCED_EXIT = "FORCED_EXIT"
    HEARTBEAT = "HEARTBEAT"


DEFAULT_PRIORITIES: dict[EventType, int] = {
    EventType.MARKET_CLOSE: 0,
    EventType.FORCED_EXIT: 5,
    EventType.BAR_CLOSED: 10,
    EventType.BARRIER_HIT: 20,
    EventType.FIRST_TOUCH: 30,
    EventType.FILL: 40,
    EventType.SIGNAL_CROSS: 50,
    EventType.SIGNAL_ARMED: 55,
    EventType.ORDER_INTENT: 60,
    EventType.POSITION_CLOSED: 70,
    EventType.TICK: 90,
    EventType.MARKET_OPEN: 95,
    EventType.HEARTBEAT: 99,
}


@dataclass(frozen=True, slots=True)
class Event:
    ts: datetime
    type: EventType
    underlying_rank: int = 0
    seq: int = 0
    payload: object | None = None

    def __post_init__(self) -> None:
        if self.ts.tzinfo is None:
            raise ValueError("Event.ts must be tz-aware")


@dataclass(frozen=True, slots=True)
class BarEvent(Event):
    bar: Bar | None = None


@dataclass(frozen=True, slots=True)
class TickEvent(Event):
    tick: Tick | None = None


@dataclass(frozen=True, slots=True)
class ExitEvent(Event):
    reason: ExitReason = ExitReason.NONE
    price: float | None = None


def sort_key(event: Event, priorities: dict[EventType, int]) -> tuple[datetime, int, int, int]:
    return (
        to_utc(event.ts),
        priorities.get(event.type, 50),
        event.underlying_rank,
        event.seq,
    )


class EventQueue:
    """Deterministic event queue. Ties break on a documented total order."""

    def __init__(self, priorities: dict[EventType, int] | None = None) -> None:
        self.priorities = dict(priorities or DEFAULT_PRIORITIES)
        self._events: list[Event] = []
        self._seq = 0

    def push(self, event: Event) -> None:
        self._events.append(event)

    def emit(
        self,
        ts: datetime,
        type_: EventType,
        payload: object | None = None,
        underlying_rank: int = 0,
    ) -> Event:
        event = Event(
            ts=ts, type=type_, underlying_rank=underlying_rank, seq=self._seq, payload=payload
        )
        self._seq += 1
        self._events.append(event)
        return event

    def emit_bar(self, bar: Bar, interval: Interval) -> Event:
        return self.emit(bar.ts, EventType.BAR_CLOSED, payload=(bar, interval))

    def schedule_forced_exit(
        self, at: datetime | None, payload: object | None = None
    ) -> Event | None:
        """Insert the forced-exit event as a first-class scheduled event.

        Inactive until URP-14 supplies a time: passing None is a no-op rather than a
        default, so an unset cutoff can never be mistaken for a configured one.

        FORCED_EXIT carries priority 5, ahead of BAR_CLOSED, so a 0DTE position is
        closed before the bar that would otherwise keep it open past the cutoff.
        """
        if at is None:
            return None
        return self.emit(at, EventType.FORCED_EXIT, payload=payload)

    def schedule_market_close(self, at: datetime, payload: object | None = None) -> Event:
        return self.emit(at, EventType.MARKET_CLOSE, payload=payload)

    def push_many(self, events: list[Event]) -> None:
        self._events.extend(events)

    def __len__(self) -> int:
        return len(self._events)

    def drain(self) -> list[Event]:
        """Return all events in deterministic order. Stable and repeatable."""
        ordered = sorted(self._events, key=lambda e: sort_key(e, self.priorities))
        return ordered

    def pop(self) -> Event | None:
        if not self._events:
            return None
        best = min(self._events, key=lambda e: sort_key(e, self.priorities))
        self._events.remove(best)
        return best

    def priorities_hash_input(self) -> dict[str, int]:
        return {k.value: v for k, v in sorted(self.priorities.items(), key=lambda kv: kv[0].value)}


@dataclass(slots=True)
class IntrabarConflict:
    """A bar whose range touches both a barrier and a target. Order is unknowable."""

    bar_ts: datetime
    instrument: str
    barrier_price: float
    target_price: float
    direction: str
    resolved_as: str
    assumption: str


@dataclass(slots=True)
class AmbiguityReport:
    conflicts: list[IntrabarConflict] = field(default_factory=list)
    ambiguous_bars: int = 0
    total_bars: int = 0

    @property
    def conflict_count(self) -> int:
        return len(self.conflicts)

    @property
    def ambiguous_fraction(self) -> float:
        if self.total_bars == 0:
            return 0.0
        return self.ambiguous_bars / self.total_bars

    def record(self, conflict: IntrabarConflict) -> None:
        self.conflicts.append(conflict)


def detect_intrabar_conflict(
    bar: Bar,
    barrier_price: float,
    target_price: float,
    direction: str,
    conservative: bool = True,
) -> IntrabarConflict | None:
    """Flag a bar that spans both a barrier and a target.

    Returns None when only one level is touched, or when the levels are not both
    inside the bar's range. Never invents an ordering: it records the conflict and
    names the assumption that was applied.
    """
    if not (bar.low <= barrier_price <= bar.high):
        return None
    if not (bar.low <= target_price <= bar.high):
        return None
    resolved = "BARRIER" if conservative else "TARGET"
    assumption = "CONSERVATIVE_BARRIER_FIRST" if conservative else "OPTIMISTIC_TARGET_FIRST"
    return IntrabarConflict(
        bar_ts=bar.ts,
        instrument=bar.instrument,
        barrier_price=barrier_price,
        target_price=target_price,
        direction=direction,
        resolved_as=resolved,
        assumption=assumption,
    )
