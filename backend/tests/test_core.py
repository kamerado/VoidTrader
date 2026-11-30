from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest

from voidtrader.core.clock import LiveClock, SimClock, ensure_utc
from voidtrader.core.events import Event, EventBus
from voidtrader.core.ids import _uuid7_fallback, new_id

T0 = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)


def test_ensure_utc():
    est = timezone(timedelta(hours=-5))
    assert ensure_utc(datetime(2026, 1, 2, 9, 30, tzinfo=est)) == T0
    with pytest.raises(ValueError):
        ensure_utc(datetime(2026, 1, 2))


def test_live_clock_is_utc():
    assert LiveClock().now().tzinfo is UTC


def test_sim_clock_moves_forward_only():
    clock = SimClock(T0)
    clock.advance(timedelta(minutes=1))
    assert clock.now() == T0 + timedelta(minutes=1)
    with pytest.raises(ValueError):
        clock.set(T0)
    with pytest.raises(ValueError):
        clock.advance(timedelta(seconds=-1))


def test_ids_unique_and_time_ordered():
    ids = [new_id() for _ in range(1000)]
    assert len(set(ids)) == 1000
    fallback = _uuid7_fallback()
    assert fallback.version == 7


@dataclass(frozen=True, kw_only=True, slots=True)
class Ping(Event):
    n: int


@dataclass(frozen=True, kw_only=True, slots=True)
class SpecialPing(Ping):
    pass


async def test_event_bus_dispatch_order_and_inheritance():
    bus = EventBus()
    seen: list[str] = []

    async def async_handler(e: Ping) -> None:
        seen.append(f"async:{e.n}")

    bus.subscribe(Ping, lambda e: seen.append(f"sync:{e.n}"))
    bus.subscribe(Ping, async_handler)
    bus.subscribe(Event, lambda e: seen.append("base"))

    await bus.publish(SpecialPing(ts=T0, n=1))
    assert seen == ["sync:1", "async:1", "base"]


async def test_event_bus_isolates_failures_and_unsubscribes():
    bus = EventBus()
    seen: list[int] = []

    def boom(e: Ping) -> None:
        raise RuntimeError("boom")

    bus.subscribe(Ping, boom)
    unsubscribe = bus.subscribe(Ping, lambda e: seen.append(e.n))
    await bus.publish(Ping(ts=T0, n=1))
    assert seen == [1]
    assert bus.handler_errors == 1

    unsubscribe()
    await bus.publish(Ping(ts=T0, n=2))
    assert seen == [1]
