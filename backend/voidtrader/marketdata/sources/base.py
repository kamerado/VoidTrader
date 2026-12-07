"""Provider interface: a streaming Feed plus REST history/snapshots."""

from __future__ import annotations

import asyncio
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


#: "Too many requests" answers are retried this many times, waiting 1, 2, 4, 8 s (or what
#: the provider's Retry-After header asks, at most a minute) before giving up.
RETRIES = 4
RETRY_BASE = 1.0


def retry_delay(response: httpx.Response, attempt: int) -> float:
    try:
        asked = float(response.headers.get("Retry-After", ""))
    except ValueError:
        asked = 0.0
    return min(60.0, max(asked, RETRY_BASE * float(2**attempt)))


async def get_json(client: httpx.AsyncClient, url: str, params: Any, label: str) -> Any:
    """GET and parse JSON; rate-limit answers (429) are retried with backoff, every other
    failure becomes ``SourceUnavailable``."""
    for attempt in range(RETRIES + 1):
        try:
            resp = await client.get(url, params=params)
            if resp.status_code == 429 and attempt < RETRIES:
                await asyncio.sleep(retry_delay(resp, attempt))
                continue
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise SourceUnavailable(f"{label}: {exc}") from exc
        return decimal_json(resp)
    raise AssertionError("unreachable")


class MarketDataSource(ABC):
    #: Short id, e.g. "coinbase".
    name: str
    #: Exchange codes (refdata) this source provides data for.
    exchanges: frozenset[str]

    @property
    def cache_key(self) -> str:
        """Names this source's history in on-disk caches; differs from ``name`` when the
        same provider can serve different data (e.g. Alpaca's IEX vs SIP feeds)."""
        return self.name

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
