"""Alpaca Market Data: US stocks & ETFs. Needs a (free) Alpaca account's API key.

Feeds: ``iex`` (free; one exchange, ~2-3% of volume — see docs/02-market-data.md) or
``sip`` (paid; consolidated NBBO across all exchanges).

Streaming: wss://stream.data.alpaca.markets/v2/{feed} — trades ("t") and quotes ("q").
History:   GET /v2/stocks/{symbol}/bars.  Snapshots: GET /v2/stocks/snapshots.
Alpaca sends prices as JSON *numbers*; we parse them straight into Decimal.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from websockets.asyncio.client import ClientConnection

from voidtrader import __version__
from voidtrader.core.clock import Clock
from voidtrader.core.money import to_decimal
from voidtrader.marketdata.feed import EventHandler, FatalFeedError, Feed, FeedError, StatusHandler
from voidtrader.marketdata.sources.base import (
    MarketDataSource,
    SourceUnavailable,
    get_json,
)
from voidtrader.marketdata.types import (
    Bar,
    MarketEvent,
    Quote,
    Reference,
    Timeframe,
    Trade,
    bucket_start,
    parse_ts,
)

log = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")
#: Free plans may query the consolidated (SIP) feed for anything older than 15 minutes.
SIP_DELAY = timedelta(minutes=16)

STREAM_URL = "wss://stream.data.alpaca.markets/v2"
DATA_URL = "https://data.alpaca.markets"
US_EXCHANGES = frozenset({"XNAS", "XNYS", "XASE", "ARCX", "BATS", "IEXG"})
_TIMEFRAME = {
    Timeframe.M1: "1Min",
    Timeframe.M5: "5Min",
    Timeframe.M15: "15Min",
    Timeframe.H1: "1Hour",
    Timeframe.D1: "1Day",
}
# Auth/limit errors that reconnecting won't fix.
_FATAL_CODES = {401, 402, 403, 404, 409}


def _dec(value: Any) -> Decimal:
    return to_decimal(value if isinstance(value, Decimal | int | str) else str(value))


def _quote(symbol: str, ts: str, bp: Any, bs: Any, ap: Any, size_a: Any) -> Quote:
    """A zero price means "no quote on that side" (e.g. no sellers on IEX after hours)."""
    bid, ask = _dec(bp), _dec(ap)
    return Quote(
        symbol,
        parse_ts(ts),
        bid=bid if bid > 0 else None,
        bid_size=_dec(bs) if bid > 0 else None,
        ask=ask if ask > 0 else None,
        ask_size=_dec(size_a) if ask > 0 else None,
    )


def parse_item(item: dict[str, Any]) -> list[MarketEvent]:
    kind = item.get("T")
    if kind == "t":
        return [
            Trade(
                item["S"],
                parse_ts(item["t"]),
                _dec(item["p"]),
                _dec(item["s"]),
                trade_id=str(item.get("i")),
            )
        ]
    if kind == "q":
        return [_quote(item["S"], item["t"], item["bp"], item["bs"], item["ap"], item["as"])]
    if kind == "error":
        code = int(item.get("code", 0))
        msg = f"alpaca error {code}: {item.get('msg')}"
        raise FatalFeedError(msg) if code in _FATAL_CODES else FeedError(msg)
    return []  # success / subscription acks


def parse_stream_message(raw: str | bytes) -> list[MarketEvent]:
    events: list[MarketEvent] = []
    for item in json.loads(raw, parse_float=Decimal):
        events.extend(parse_item(item))
    return events


class AlpacaFeed(Feed):
    def __init__(
        self,
        url: str,
        key_id: str,
        secret: str,
        on_event: EventHandler,
        on_status: StatusHandler,
        clock: Clock | None = None,
    ) -> None:
        super().__init__("alpaca", on_event, on_status, clock)
        self._url, self._key_id, self._secret = url, key_id, secret

    @property
    def url(self) -> str:
        return self._url

    async def authenticate(self, ws: ClientConnection) -> None:
        await ws.recv()  # [{"T":"success","msg":"connected"}]
        await ws.send(json.dumps({"action": "auth", "key": self._key_id, "secret": self._secret}))
        reply = json.loads(await ws.recv())
        for item in reply:
            if item.get("T") == "error":
                parse_item(item)  # raises
            if item.get("T") == "success" and item.get("msg") == "authenticated":
                return
        raise FeedError(f"unexpected auth reply: {reply!r}")

    def subscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]:
        return [{"action": "subscribe", "trades": list(symbols), "quotes": list(symbols)}]

    def unsubscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]:
        return [{"action": "unsubscribe", "trades": list(symbols), "quotes": list(symbols)}]

    def parse(self, raw: str | bytes) -> list[MarketEvent]:
        return parse_stream_message(raw)


def parse_bars(rows: list[dict[str, Any]]) -> list[Bar]:
    return [
        Bar(
            parse_ts(r["t"]),
            _dec(r["o"]),
            _dec(r["h"]),
            _dec(r["l"]),
            _dec(r["c"]),
            _dec(r["v"]),
            int(r["n"]) if r.get("n") is not None else None,
        )
        for r in rows
    ]


def parse_snapshots(data: dict[str, Any]) -> list[MarketEvent]:
    events: list[MarketEvent] = []
    for symbol, snap in data.items():
        if not snap:
            continue
        if q := snap.get("latestQuote"):
            events.append(_quote(symbol, q["t"], q["bp"], q["bs"], q["ap"], q["as"]))
        if t := snap.get("latestTrade"):
            events.append(
                Trade(
                    symbol,
                    parse_ts(t["t"]),
                    _dec(t["p"]),
                    _dec(t["s"]),
                    trade_id=str(t.get("i")),
                    snapshot=True,
                )
            )
        if prev := snap.get("prevDailyBar"):
            events.append(Reference(symbol, parse_ts(prev["t"]), _dec(prev["c"]), "prev_close"))
    return events


class AlpacaSource(MarketDataSource):
    name = "alpaca"
    exchanges = US_EXCHANGES

    def __init__(
        self,
        key_id: str,
        secret: str,
        feed: str = "iex",
        stream_url: str = STREAM_URL,
        data_url: str = DATA_URL,
        client: httpx.AsyncClient | None = None,
        history_feed: str | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.feed = feed
        #: Feed for historical bars. "sip" on a free plan: the whole market's trades (real
        #: volume, history from 2016) for everything older than 15 minutes; the most
        #: recent bars still come from ``feed``.
        self.history_feed = history_feed or feed
        self._now = now or (lambda: datetime.now(UTC))
        self._key_id, self._secret = key_id, secret
        self.stream_url = f"{stream_url.rstrip('/')}/{feed}"
        self.data_url = data_url.rstrip("/")
        self._client = client or httpx.AsyncClient(
            timeout=20,
            headers={
                "User-Agent": f"VoidTrader/{__version__}",
                "APCA-API-KEY-ID": key_id,
                "APCA-API-SECRET-KEY": secret,
            },
        )

    def create_feed(
        self, on_event: EventHandler, on_status: StatusHandler, clock: Clock | None = None
    ) -> Feed:
        return AlpacaFeed(self.stream_url, self._key_id, self._secret, on_event, on_status, clock)

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        return await get_json(self._client, self.data_url + path, params, f"alpaca {path}")

    @property
    def cache_key(self) -> str:
        return self.name if self.history_feed == "iex" else f"{self.name}-{self.history_feed}"

    async def fetch_bars(
        self, symbol: str, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        if self.history_feed == self.feed:
            return await self._bars(symbol, tf, start, end, self.feed)
        # Bars that ended more than SIP_DELAY ago from the history feed, the rest from the
        # live feed (so a bar is never stored half-built from delayed data).
        cutoff = max(start, bucket_start(self._now() - SIP_DELAY, tf, NEW_YORK))
        if cutoff <= start:
            return await self._bars(symbol, tf, start, end, self.feed)
        try:
            old = await self._bars(symbol, tf, start, min(end, cutoff), self.history_feed)
        except SourceUnavailable as exc:
            if "403" not in str(exc):
                raise
            log.warning(
                "Alpaca refused %s history (%s); using the %s feed for history from now on",
                self.history_feed, exc, self.feed,
            )  # fmt: skip
            self.history_feed = self.feed
            return await self._bars(symbol, tf, start, end, self.feed)
        if end <= cutoff:
            return old
        return old + await self._bars(symbol, tf, cutoff, end, self.feed)

    async def _bars(
        self, symbol: str, tf: Timeframe, start: datetime, end: datetime, feed: str
    ) -> list[Bar]:
        bars: list[Bar] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {
                "timeframe": _TIMEFRAME[tf],
                "start": start.isoformat(),
                "end": end.isoformat(),
                "limit": 10000,
                "feed": feed,
                # Split-adjusted, like most charting platforms: no cliff on split days.
                # (Dividends aren't adjusted: the chart shows the prices that traded.)
                "adjustment": "split",
                "sort": "asc",
            }
            if token:
                params["page_token"] = token
            data = await self._get(f"/v2/stocks/{symbol}/bars", params)
            bars.extend(b for b in parse_bars(data.get("bars") or []) if start <= b.ts < end)
            token = data.get("next_page_token")
            if not token:
                return bars

    async def fetch_snapshots(self, symbols: Sequence[str]) -> list[MarketEvent]:
        events: list[MarketEvent] = []
        for i in range(0, len(symbols), 100):
            chunk = ",".join(symbols[i : i + 100])
            data = await self._get("/v2/stocks/snapshots", {"symbols": chunk, "feed": self.feed})
            events.extend(parse_snapshots(data))
        return events

    async def aclose(self) -> None:
        await self._client.aclose()
