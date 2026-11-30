"""Coinbase Exchange: free, public, real-time crypto data (no API key).

Streaming (wss://ws-feed.exchange.coinbase.com):
  - ``ticker``  → best bid/ask (Quote) and 24h open (Reference). Sent on every match.
  - ``matches`` → every trade (Trade). Used for bar volume, because ``ticker`` can batch
    cascading matches and would undercount volume.
History: REST ``/products/{id}/candles`` (max 300 candles per request).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import httpx

from voidtrader import __version__
from voidtrader.core.clock import Clock
from voidtrader.core.money import to_decimal
from voidtrader.marketdata.feed import EventHandler, Feed, FeedError, StatusHandler
from voidtrader.marketdata.sources.base import MarketDataSource, SourceUnavailable, decimal_json
from voidtrader.marketdata.types import (
    Bar,
    MarketEvent,
    Quote,
    Reference,
    Timeframe,
    Trade,
    dec_or_none,
    parse_ts,
)

log = logging.getLogger(__name__)

WS_URL = "wss://ws-feed.exchange.coinbase.com"
REST_URL = "https://api.exchange.coinbase.com"
CHANNELS = ["ticker", "matches"]
MAX_CANDLES = 300
_GRANULARITY = {
    Timeframe.M1: 60,
    Timeframe.M5: 300,
    Timeframe.M15: 900,
    Timeframe.H1: 3600,
    Timeframe.D1: 86400,
}


def parse_message(msg: dict[str, Any]) -> list[MarketEvent]:
    kind = msg.get("type")
    symbol = str(msg.get("product_id", ""))
    if kind == "ticker":
        if "time" not in msg:
            return []
        ts = parse_ts(msg["time"])
        events: list[MarketEvent] = [
            Quote(
                symbol,
                ts,
                bid=dec_or_none(msg.get("best_bid")),
                bid_size=dec_or_none(msg.get("best_bid_size")),
                ask=dec_or_none(msg.get("best_ask")),
                ask_size=dec_or_none(msg.get("best_ask_size")),
            )
        ]
        open_24h = dec_or_none(msg.get("open_24h"))
        if open_24h:
            events.append(Reference(symbol, ts, open_24h, "open_24h"))
        return events
    if kind in ("match", "last_match"):
        return [
            Trade(
                symbol,
                parse_ts(msg["time"]),
                to_decimal(msg["price"]),
                to_decimal(msg["size"]),
                trade_id=str(msg.get("trade_id")),
                snapshot=kind == "last_match",
            )
        ]
    if kind == "error":
        reason = f"{msg.get('message')}: {msg.get('reason')}"
        # A bad product id is not worth dropping the connection for.
        if "product" in reason.lower():
            log.warning("coinbase rejected subscription: %s", reason)
            return []
        raise FeedError(f"coinbase error {reason}")
    return []  # subscriptions ack, heartbeats, etc.


class CoinbaseFeed(Feed):
    def __init__(
        self, url: str, on_event: EventHandler, on_status: StatusHandler, clock: Clock | None = None
    ) -> None:
        super().__init__("coinbase", on_event, on_status, clock)
        self._url = url

    @property
    def url(self) -> str:
        return self._url

    def subscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]:
        return [{"type": "subscribe", "product_ids": list(symbols), "channels": CHANNELS}]

    def unsubscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]:
        return [{"type": "unsubscribe", "product_ids": list(symbols), "channels": CHANNELS}]

    def parse(self, raw: str | bytes) -> list[MarketEvent]:
        return parse_message(json.loads(raw))


def parse_candles(rows: list[list[Any]], start: datetime, end: datetime) -> list[Bar]:
    """Coinbase rows are ``[time, low, high, open, close, volume]``, newest first."""
    bars = []
    for row in rows:
        ts = datetime.fromtimestamp(int(row[0]), tz=start.tzinfo)
        if start <= ts < end:
            low, high, open_, close, volume = (to_decimal(x) for x in row[1:6])
            bars.append(Bar(ts, open_, high, low, close, volume))
    bars.sort(key=lambda b: b.ts)
    return bars


class CoinbaseSource(MarketDataSource):
    name = "coinbase"
    exchanges = frozenset({"COINBASE"})

    def __init__(
        self,
        ws_url: str = WS_URL,
        rest_url: str = REST_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.ws_url = ws_url
        self.rest_url = rest_url.rstrip("/")
        self._client = client or httpx.AsyncClient(
            timeout=20, headers={"User-Agent": f"VoidTrader/{__version__}"}
        )
        self._rate = asyncio.Semaphore(5)  # public REST limit is ~10 req/s

    def create_feed(
        self, on_event: EventHandler, on_status: StatusHandler, clock: Clock | None = None
    ) -> Feed:
        return CoinbaseFeed(self.ws_url, on_event, on_status, clock)

    async def _get(self, path: str, params: dict[str, str | int] | None = None) -> Any:
        async with self._rate:
            try:
                resp = await self._client.get(self.rest_url + path, params=params)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise SourceUnavailable(f"coinbase {path}: {exc}") from exc
            return decimal_json(resp)

    async def fetch_bars(
        self, symbol: str, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        gran = _GRANULARITY[tf]
        window = timedelta(seconds=gran * MAX_CANDLES)
        bars: list[Bar] = []
        cursor = start
        while cursor < end:
            chunk_end = min(end, cursor + window)
            rows = await self._get(
                f"/products/{symbol}/candles",
                {"granularity": gran, "start": cursor.isoformat(), "end": chunk_end.isoformat()},
            )
            bars.extend(parse_candles(rows, cursor, chunk_end))
            cursor = chunk_end
        return bars

    async def aclose(self) -> None:
        await self._client.aclose()
