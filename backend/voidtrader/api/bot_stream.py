"""The bot API's WebSocket streams, in Alpaca's protocols.

``/api/bot/stream`` — trade updates for the key's account (Alpaca's trading stream)::

    → {"action": "authenticate", "data": {"key_id": "...", "secret_key": "..."}}
    ← {"stream": "authorization", "data": {"action": "authenticate", "status": "authorized"}}
    → {"action": "listen", "data": {"streams": ["trade_updates"]}}
    ← {"stream": "listening", "data": {"streams": ["trade_updates"]}}
    ← {"stream": "trade_updates", "data": {"event": "fill", "order": {...}, ...}}

``/api/bot/v2/{feed}`` (stocks) and ``/api/bot/v1beta3/crypto/{loc}`` — live market data
(Alpaca's market-data stream). Messages are arrays; JSON, or msgpack when the client asks
for it with ``Content-Type: application/msgpack`` (as alpaca-py does)::

    ← [{"T": "success", "msg": "connected"}]
    → {"action": "auth", "key": "...", "secret": "..."}
    ← [{"T": "success", "msg": "authenticated"}]
    → {"action": "subscribe", "quotes": ["AAPL"], "trades": ["AAPL"], "bars": ["AAPL"]}
    ← [{"T": "subscription", "quotes": ["AAPL"], ...}]
    ← [{"T": "q", "S": "AAPL", "bp": ..., "ap": ...}, {"T": "b", "S": "AAPL", ...}]

Bars are closed one-minute bars. Quotes are merged per symbol in 100 ms windows; trades
and bars are never dropped (trades are the latest-trade updates the platform sees).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

import anyio
import msgpack  # type: ignore[import-untyped]
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.api.bot_api import AlpacaError, authenticate, quote_json, trade_json
from voidtrader.api.routes_broker import group_members
from voidtrader.broker.models import Order, OrderStatus
from voidtrader.broker.notify import account_channel
from voidtrader.connect import alpaca, orders
from voidtrader.connect.models import ApiKey
from voidtrader.connect.symbols import alpaca_symbol, is_crypto, resolve
from voidtrader.marketdata import keys
from voidtrader.marketdata.types import Timeframe
from voidtrader.refdata.models import Instrument

log = logging.getLogger(__name__)
router = APIRouter()

AUTH_TIMEOUT = 10.0
FLUSH_INTERVAL = 0.1
KEEPALIVE_INTERVAL = 20.0
MAX_SYMBOLS = 300


def pack(msgs: list[dict[str, Any]]) -> bytes:
    """msgpack, with times as msgpack Timestamps (what Alpaca sends and alpaca-py expects)."""
    out = []
    for m in msgs:
        t = m.get("t")
        if isinstance(t, str):
            ts = datetime.fromisoformat(t.replace("Z", "+00:00"))
            m = {**m, "t": msgpack.Timestamp.from_datetime(ts)}
        out.append(m)
    return bytes(msgpack.packb(out))


async def _receive(ws: WebSocket) -> Any:
    """One client message: JSON text, or a binary frame (msgpack or JSON)."""
    msg = await ws.receive()
    if msg.get("type") == "websocket.disconnect":
        raise WebSocketDisconnect(msg.get("code", 1000))
    if msg.get("text") is not None:
        return json.loads(msg["text"])
    data = msg.get("bytes") or b""
    try:
        return msgpack.unpackb(data)
    except (ValueError, msgpack.ExtraData, msgpack.FormatError, msgpack.StackError):
        return json.loads(data)


async def _check_key(
    maker: async_sessionmaker[AsyncSession], key_id: Any, secret: Any
) -> ApiKey | None:
    if not isinstance(key_id, str) or not isinstance(secret, str):
        return None
    async with maker() as s:
        try:
            return await authenticate(s, key_id, secret)
        except AlpacaError:
            return None


async def _run_loops(*loops: Callable[[], Awaitable[None]]) -> None:
    """Run until any loop ends (client gone, or an error)."""
    async with anyio.create_task_group() as tg:

        async def guarded(loop: Callable[[], Awaitable[None]]) -> None:
            try:
                await loop()
            except (WebSocketDisconnect, ConnectionError):
                pass
            except RuntimeError as exc:  # send after close
                log.debug("bot stream closed: %s", exc)
            finally:
                tg.cancel_scope.cancel()

        for loop in loops:
            tg.start_soon(guarded, loop)


# --------------------------------------------------------------------------- trade updates


class TradeUpdates:
    """Turns the account's order/fill messages into Alpaca trade_updates events."""

    def __init__(
        self, ws: WebSocket, redis: Redis, maker: async_sessionmaker[AsyncSession], key: ApiKey
    ) -> None:
        self.ws, self.redis, self.maker, self.key = ws, redis, maker, key
        self.pubsub = redis.pubsub()
        self.listening = False
        self.fills: dict[str, dict[str, Any]] = {}  # order id → its latest fill, until sent
        self.seen: dict[str, tuple[str, str | None, str | None, str | None]] = {}

    async def event(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        oid = payload.get("id")
        if not isinstance(oid, str):
            return None
        fill = self.fills.pop(oid, None)
        state = (
            str(payload.get("status")),
            payload.get("qty"),
            payload.get("limit_price"),
            payload.get("stop_price"),
        )
        before = self.seen.get(oid)
        self.seen[oid] = state
        if len(self.seen) > 5000:
            self.seen.pop(next(iter(self.seen)))
        status = state[0]
        if fill is not None:
            name = "fill" if status == OrderStatus.FILLED.value else "partial_fill"
        elif before is not None and before[0] == status:
            # Same status: a replace (new quantity/prices) — not a trailing stop's move.
            if status != "new" or before[1:] == state[1:] or payload.get("type") == "trailing_stop":
                return None
            name = "replaced"
        else:
            mapped = {
                "new": "new",
                "canceled": "canceled",
                "expired": "expired",
                "rejected": "rejected",
            }.get(status)
            if mapped is None:  # held, or filled without a fill message
                return None
            name = mapped
        async with self.maker() as s:
            order = await s.get(Order, oid)
            if order is None:
                return None
            legs = await group_members(s, order) if order.order_class.value != "simple" else []
            data: dict[str, Any] = {
                "event": name,
                "order": alpaca.order(order, legs or None),
                "timestamp": alpaca.t(order.updated_at),
            }
            if fill is not None:
                pos = await orders.position_qty(s, order.account_id, order.instrument_id)
                data.update(
                    {
                        "timestamp": fill.get("ts") or data["timestamp"],
                        "price": fill.get("price"),
                        "qty": fill.get("qty"),
                        "execution_id": fill.get("id"),
                        "position_qty": alpaca.s(pos if isinstance(pos, Decimal) else None),
                    }
                )
        return {"stream": "trade_updates", "data": data}

    async def reader(self) -> None:
        while True:
            try:
                msg = await _receive(self.ws)
            except (json.JSONDecodeError, ValueError):
                await self.ws.send_json(
                    {"stream": "error", "data": {"error_message": "invalid JSON"}}
                )
                continue
            if not isinstance(msg, dict) or msg.get("action") != "listen":
                continue
            streams = (msg.get("data") or {}).get("streams") or []
            want = "trade_updates" in streams
            if want and not self.listening:
                await self.pubsub.subscribe(account_channel(self.key.account_id))
            elif not want and self.listening:
                await self.pubsub.unsubscribe(account_channel(self.key.account_id))
            self.listening = want
            await self.ws.send_json(
                {"stream": "listening", "data": {"streams": ["trade_updates"] if want else []}}
            )

    async def listener(self) -> None:
        while True:
            if not self.listening:
                await asyncio.sleep(0.2)
                continue
            msg = await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if not msg or msg.get("type") != "message":
                continue
            try:
                payload = json.loads(msg["data"])
            except (ValueError, TypeError):
                continue
            if payload.get("type") == "fill":
                f = payload.get("fill") or {}
                if isinstance(f.get("order_id"), str):
                    self.fills[f["order_id"]] = f
            elif payload.get("type") == "order":
                out = await self.event(payload.get("order") or {})
                if out is not None:
                    await self.ws.send_json(out)

    async def run(self) -> None:
        try:
            await _run_loops(self.reader, self.listener)
        finally:
            with anyio.CancelScope(shield=True):
                await self.pubsub.aclose()


@router.websocket("/stream")
async def trade_stream(ws: WebSocket) -> None:
    await ws.accept()
    maker = ws.app.state.sessionmaker
    redis: Redis | None = ws.app.state.redis
    try:
        first = await asyncio.wait_for(_receive(ws), AUTH_TIMEOUT)
    except (TimeoutError, ValueError, WebSocketDisconnect):
        await ws.close(4401, "auth required")
        return
    key = None
    if isinstance(first, dict) and first.get("action") in ("authenticate", "auth"):
        inner = first.get("data")
        data: dict[str, Any] = inner if isinstance(inner, dict) else first
        key = await _check_key(
            maker,
            data.get("key_id") or data.get("key"),
            data.get("secret_key") or data.get("secret"),
        )
    status = "authorized" if key is not None else "unauthorized"
    await ws.send_json(
        {"stream": "authorization", "data": {"action": "authenticate", "status": status}}
    )
    if key is None:
        await ws.close(4401, "unauthorized")
        return
    if redis is None:
        await ws.close(1011, "live updates unavailable (no Redis)")
        return
    await TradeUpdates(ws, redis, maker, key).run()


# --------------------------------------------------------------------------- market data

_CHANNELS = ("trades", "quotes", "bars")


class DataStream:
    def __init__(
        self,
        ws: WebSocket,
        redis: Redis,
        maker: async_sessionmaker[AsyncSession],
        crypto: bool,
        packed: bool,
    ) -> None:
        self.ws, self.redis, self.maker, self.crypto, self.packed = ws, redis, maker, crypto, packed
        self.pubsub = redis.pubsub()
        self.subs: dict[str, set[str]] = {c: set() for c in _CHANNELS}  # channel → instrument ids
        self.insts: dict[str, Instrument] = {}
        self.last: dict[str, tuple[Any, Any]] = {}  # id → (quote_ts, trade_ts) already sent
        self.quotes: dict[str, dict[str, Any]] = {}  # pending, merged per symbol
        self.queue: list[dict[str, Any]] = []  # pending trades and bars
        self._quote_channels: set[str] = set()  # Redis channels subscribed
        self._bar_channels: set[str] = set()

    async def send(self, msgs: list[dict[str, Any]]) -> None:
        if self.packed:
            await self.ws.send_bytes(pack(msgs))
        else:
            await self.ws.send_text(json.dumps(msgs))

    def _names(self, channel: str) -> list[str]:
        return sorted(alpaca_symbol(self.insts[i]) for i in self.subs[channel])

    def _ids(self) -> set[str]:
        return set().union(*self.subs.values())

    async def _subscribed(self) -> None:
        msg: dict[str, Any] = {"T": "subscription", **{c: self._names(c) for c in _CHANNELS}}
        msg.update({"updatedBars": [], "dailyBars": []})
        if not self.crypto:
            msg.update({"statuses": [], "lulds": [], "corrections": [], "cancelErrors": []})
        else:
            msg["orderbooks"] = []
        await self.send([msg])

    async def _want(self, ids: set[str]) -> None:
        if not ids:
            return
        pipe = self.redis.pipeline(transaction=False)
        for iid in ids:
            pipe.set(keys.want_key(iid), "1", ex=keys.WANT_TTL_SECONDS)
        pipe.publish(keys.CONTROL_CHANNEL, "reconcile")
        await pipe.execute()

    async def change(self, msg: dict[str, Any], add: bool) -> None:
        resolved: dict[str, set[str]] = {c: set() for c in _CHANNELS}
        async with self.maker() as s:
            for c in _CHANNELS:
                names = msg.get(c) or []
                if not isinstance(names, list):
                    continue
                for name in names[:MAX_SYMBOLS]:
                    if name == "*":
                        await self.send(
                            [{"T": "error", "code": 405, "msg": "* (all symbols) is not supported"}]
                        )
                        continue
                    inst = await resolve(s, str(name))
                    if inst is None or is_crypto(inst) != self.crypto:
                        await self.send(
                            [{"T": "error", "code": 400, "msg": f"unknown symbol {name}"}]
                        )
                        continue
                    self.insts[inst.id] = inst
                    resolved[c].add(inst.id)
        before = self._ids()
        for c in _CHANNELS:
            if add:
                self.subs[c] |= resolved[c]
            else:
                self.subs[c] -= resolved[c]
        if len(self._ids()) > MAX_SYMBOLS:
            for c in _CHANNELS:
                self.subs[c] -= resolved[c]
            await self.send(
                [{"T": "error", "code": 405, "msg": f"symbol limit exceeded (max {MAX_SYMBOLS})"}]
            )
        after = self._ids()
        # Redis channels: quotes/trades come from the quote channel, bars from 1m bars.
        quote_ids = self.subs["quotes"] | self.subs["trades"]
        new_q = quote_ids - self._quote_channels
        gone_q = self._quote_channels - quote_ids
        new_b = self.subs["bars"] - self._bar_channels
        gone_b = self._bar_channels - self.subs["bars"]
        if new_q:
            await self.pubsub.subscribe(*(keys.quote_channel(i) for i in new_q))
        if gone_q:
            await self.pubsub.unsubscribe(*(keys.quote_channel(i) for i in gone_q))
        if new_b:
            await self.pubsub.subscribe(*(keys.bar_channel(i, Timeframe.M1) for i in new_b))
        if gone_b:
            await self.pubsub.unsubscribe(*(keys.bar_channel(i, Timeframe.M1) for i in gone_b))
        self._quote_channels, self._bar_channels = quote_ids, set(self.subs["bars"])
        await self._want(after - before)
        await self._subscribed()

    def on_quote(self, iid: str, snap: dict[str, Any]) -> None:
        inst = self.insts.get(iid)
        if inst is None:
            return
        sym = alpaca_symbol(inst)
        qts, tts = snap.get("quote_ts"), snap.get("trade_ts")
        prev = self.last.get(iid)
        if iid in self.subs["quotes"] and qts and (prev is None or prev[0] != qts):
            self.quotes[iid] = {"T": "q", "S": sym, **quote_json(snap, self.crypto)}
        if iid in self.subs["trades"] and tts and prev is not None and prev[1] != tts:
            self.queue.append({"T": "t", "S": sym, **trade_json(snap, self.crypto)})
        self.last[iid] = (qts, tts)

    def on_bar(self, payload: dict[str, Any]) -> None:
        iid = payload.get("instrument_id")
        if not payload.get("closed") or iid not in self.subs["bars"]:
            return
        b = payload.get("bar") or {}
        self.queue.append(
            {
                "T": "b",
                "S": alpaca_symbol(self.insts[iid]),
                "t": b.get("t"),
                "o": float(b.get("o") or 0),
                "h": float(b.get("h") or 0),
                "l": float(b.get("l") or 0),
                "c": float(b.get("c") or 0),
                "v": float(b.get("v") or 0),
                "n": b.get("n") or 0,
                "vw": None,
            }
        )

    async def reader(self) -> None:
        while True:
            try:
                msg = await _receive(self.ws)
            except (json.JSONDecodeError, ValueError):
                await self.send([{"T": "error", "code": 400, "msg": "invalid syntax"}])
                continue
            action = msg.get("action") if isinstance(msg, dict) else None
            if action in ("subscribe", "unsubscribe"):
                await self.change(msg, action == "subscribe")
            else:
                await self.send([{"T": "error", "code": 400, "msg": "invalid syntax"}])

    async def listener(self) -> None:
        while True:
            msg = await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if not msg or msg.get("type") != "message":
                continue
            channel = str(msg["channel"])
            try:
                payload = json.loads(msg["data"])
            except (ValueError, TypeError):
                continue
            if channel.startswith("md:quote:"):
                self.on_quote(channel.removeprefix("md:quote:"), payload)
            elif channel.startswith("md:bar:"):
                self.on_bar(payload)

    async def flusher(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL)
            if self.quotes or self.queue:
                batch = [*self.queue, *self.quotes.values()]
                self.queue, self.quotes = [], {}
                await self.send(batch)

    async def keepalive(self) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            ids = self._ids()
            if ids:
                pipe = self.redis.pipeline(transaction=False)
                for iid in ids:
                    pipe.set(keys.want_key(iid), "1", ex=keys.WANT_TTL_SECONDS)
                await pipe.execute()

    async def run(self) -> None:
        # Subscribe to something so get_message works before the first real subscription.
        await self.pubsub.subscribe(keys.STATUS_CHANNEL)
        try:
            await _run_loops(self.reader, self.listener, self.flusher, self.keepalive)
        finally:
            with anyio.CancelScope(shield=True):
                await self.pubsub.aclose()


async def _data_stream(ws: WebSocket, crypto: bool) -> None:
    packed = "msgpack" in (ws.headers.get("content-type") or "").lower()
    await ws.accept()

    async def send(msgs: list[dict[str, Any]]) -> None:
        if packed:
            await ws.send_bytes(pack(msgs))
        else:
            await ws.send_text(json.dumps(msgs))

    await send([{"T": "success", "msg": "connected"}])
    maker = ws.app.state.sessionmaker
    try:
        first = await asyncio.wait_for(_receive(ws), AUTH_TIMEOUT)
    except (TimeoutError, ValueError, WebSocketDisconnect):
        await send([{"T": "error", "code": 404, "msg": "auth timeout"}])
        await ws.close()
        return
    key = None
    if isinstance(first, dict) and first.get("action") == "auth":
        key = await _check_key(maker, first.get("key"), first.get("secret"))
    if key is None:
        await send([{"T": "error", "code": 402, "msg": "auth failed"}])
        await ws.close()
        return
    redis: Redis | None = ws.app.state.redis
    if redis is None:
        await send([{"T": "error", "code": 500, "msg": "live data unavailable"}])
        await ws.close()
        return
    await send([{"T": "success", "msg": "authenticated"}])
    await DataStream(ws, redis, maker, crypto, packed).run()


@router.websocket("/v2/{feed}")
async def stock_stream(ws: WebSocket, feed: str) -> None:
    await _data_stream(ws, crypto=False)


@router.websocket("/v1beta3/crypto/{loc}")
async def crypto_stream(ws: WebSocket, loc: str) -> None:
    await _data_stream(ws, crypto=True)
