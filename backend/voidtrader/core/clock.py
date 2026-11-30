"""Clocks. All trading logic asks a ``Clock`` for the time instead of calling ``datetime.now``.

``LiveClock`` is wall-clock time for live paper trading; ``SimClock`` is driven by the
backtester so the exact same logic can replay history deterministically.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable


def ensure_utc(dt: datetime) -> datetime:
    """Return ``dt`` converted to UTC. Naive datetimes are rejected: their timezone is unknown."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("naive datetime; attach a timezone before use")
    return dt.astimezone(UTC)


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware, in UTC."""
        ...


class LiveClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class SimClock:
    """Manually advanced clock. Time can only move forward, like the real thing."""

    def __init__(self, start: datetime) -> None:
        self._now = ensure_utc(start)

    def now(self) -> datetime:
        return self._now

    def set(self, dt: datetime) -> None:
        dt = ensure_utc(dt)
        if dt < self._now:
            raise ValueError(f"SimClock cannot go backwards ({dt} < {self._now})")
        self._now = dt

    def advance(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError("cannot advance by a negative duration")
        self._now += delta
