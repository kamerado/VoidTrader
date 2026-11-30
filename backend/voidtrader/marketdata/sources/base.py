"""Provider interface: a streaming Feed plus REST history/snapshots."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx

from voidtrader.core.clock import Clock
from voidtrader.marketdata.feed import EventHandler, Feed, StatusHandler
from voidtrader.marketdata.types import Bar, MarketEvent, Timeframe


class SourceUnavailable(Exception):
    """The provider could not serve the request (network, rate limit, bad symbol)."""


def decimal_json(response: httpx.Response) -> Any:
    """Parse JSON keeping every number exact (some providers send prices as JSON numbers)."""
    return json.loads(response.text, parse_float=Decimal)


class MarketDataSource(ABC):
    #: Short id, e.g. "coinbase".
    name: str
    #: Exchange codes (refdata) this source provides data for.
    exchanges: frozenset[str]

    @abstractmethod
    def create_feed(
        self, on_event: EventHandler, on_status: StatusHandler, clock: Clock | None = None
    ) -> Feed: ...

    @abstractmethod
    async def fetch_bars(
        self, symbol: str, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        """Completed bars with ``start <= ts < end``, oldest first."""

    async def fetch_snapshots(self, symbols: Sequence[str]) -> list[MarketEvent]:
        """Initial quote/last trade/reference price, so a symbol shows data before (or
        without) any live update — e.g. stocks while the market is closed."""
        return []

    async def aclose(self) -> None:  # noqa: B027 - optional hook
        pass
