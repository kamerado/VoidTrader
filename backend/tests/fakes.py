"""Test doubles for market-data sources."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from voidtrader.core.clock import Clock
from voidtrader.marketdata.feed import EventHandler, Feed, StatusHandler
from voidtrader.marketdata.sources import SourceRegistry
from voidtrader.marketdata.sources.base import MarketDataSource
from voidtrader.marketdata.types import Bar, MarketEvent, Timeframe

ALPACA_OFF = "US stock data needs VT_ALPACA_KEY_ID and VT_ALPACA_SECRET_KEY"


class FakeFeed(Feed):
    url = "ws://unused.invalid"

    def subscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]:
        return []

    def unsubscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]:
        return []

    def parse(self, raw: str | bytes) -> list[MarketEvent]:
        return []

    @property
    def desired(self) -> set[str]:
        return set(self._desired)


class FakeSource(MarketDataSource):
    """Serves crypto (COINBASE) with synthetic bars: one per bucket, close = 100 + minute % 7."""

    name = "fake"
    exchanges = frozenset({"COINBASE"})

    def __init__(self, snapshots: list[MarketEvent] | None = None) -> None:
        self.calls: list[tuple[str, Timeframe, datetime, datetime]] = []
        self.snapshots = snapshots or []
        self.feed: FakeFeed | None = None

    def create_feed(
        self, on_event: EventHandler, on_status: StatusHandler, clock: Clock | None = None
    ) -> Feed:
        self.feed = FakeFeed(self.name, on_event, on_status, clock)
        return self.feed

    async def fetch_bars(
        self, symbol: str, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self.calls.append((symbol, tf, start, end))
        bars, ts = [], start
        while ts < end:
            price = Decimal(100 + (int(ts.timestamp()) // 60) % 7)
            bars.append(Bar(ts, price, price + 1, price - 1, price, Decimal("1.5")))
            ts += timedelta(seconds=tf.seconds)
        return bars

    async def fetch_snapshots(self, symbols: Sequence[str]) -> list[MarketEvent]:
        return [e for e in self.snapshots if e.symbol in symbols]


def fake_registry(source: FakeSource | None = None) -> SourceRegistry:
    return SourceRegistry([source or FakeSource()], {"alpaca": ALPACA_OFF})
