"""WebSocket stream for the UI (and external bots): live quotes, bars and feed status.

Protocol (JSON messages):
  client → {"action": "auth", "key": "<api key>"}             (must be first, within 10 s)
  client → {"action": "subscribe", "instruments": [id, ...]}   quotes
  client → {"action": "unsubscribe", "instruments": [id, ...]}
  client → {"action": "subscribe_bars", "instrument_id": id, "timeframe": "1m"}
  client → {"action": "unsubscribe_bars", "instrument_id": id, "timeframe": "1m"}
  client → {"action": "subscribe_account", "account_id": id}   orders, fills, balance changes
  client → {"action": "unsubscribe_account", "account_id": id}
  server → {"type": "auth", "ok": true}
  server → {"type": "quote", ...snapshot} | {"type": "bar", ...} | {"type": "status", ...}
  server → {"type": "error", "error": "..."}

The key travels in the first message rather than the URL, so it never lands in logs.
Updates are conflated: within each 100 ms window only the latest message per quote/bar
is sent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from redis.asyncio.client import PubSub

from voidtrader.api.routes_marketdata import read_statuses
from voidtrader.broker.notify import account_channel
from voidtrader.core.config import Settings
from voidtrader.marketdata import keys
from voidtrader.marketdata.types import Timeframe

log = logging.getLogger(__name__)
router = APIRouter()

AUTH_TIMEOUT = 10.0
FLUSH_INTERVAL = 0.1
KEEPALIVE_INTERVAL = 20.0
MAX_SUBSCRIPTIONS = 300
CLOSE_UNAUTHORIZED = 4401


class StreamSession:
    def __init__(self, ws: WebSocket, redis: Redis) -> None:
        self.ws = ws
        self.redis = redis
        self.pubsub: PubSub = redis.pubsub()
        self.quotes: set[str] = set()
        self.bars: set[tuple[str, Timeframe]] = set()
        self.accounts: set[str] = set()
        self._seq = 0
        self.pending: dict[str, str] = {}

    # ------------------------------------------------------------------ helpers

    def _ids(self) -> set[str]:
        return self.quotes | {iid for iid, _ in self.bars}

    async def _want(self, ids: set[str]) -> None:
        if not ids:
            return
        pipe = self.redis.pipeline(transaction=False)
        for iid in ids:
            pipe.set(keys.want_key(iid), "1", ex=keys.WANT_TTL_SECONDS)
        pipe.publish(keys.CONTROL_CHANNEL, "reconcile")
        await pipe.execute()

    async def _error(self, message: str) -> None:
        await self.ws.send_json({"type": "error", "error": message})

    @staticmethod
    def _id_list(value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [v for v in value if isinstance(v, str) and 0 < len(v) <= 64]

    # ------------------------------------------------------------------ commands

    async def handle(self, msg: Any) -> None:
        if not isinstance(msg, dict):
            await self._error("messages must be JSON objects")
            return
        action = msg.get("action")
        if action == "subscribe":
            new = set(self._id_list(msg.get("instruments"))) - self.quotes
            if len(self._ids() | new) > MAX_SUBSCRIPTIONS:
                await self._error(f"too many subscriptions (max {MAX_SUBSCRIPTIONS})")
                return
            if not new:
                return
            await self.pubsub.subscribe(*(keys.quote_channel(i) for i in new))
            self.quotes |= new
            await self._want(new)
            snaps = await self.redis.mget([keys.snapshot_key(i) for i in new])
            for raw in snaps:
                if raw:
                    await self.ws.send_text(str(raw))
        elif action == "unsubscribe":
            gone = set(self._id_list(msg.get("instruments"))) & self.quotes
            if gone:
                await self.pubsub.unsubscribe(*(keys.quote_channel(i) for i in gone))
                self.quotes -= gone
        elif action in ("subscribe_bars", "unsubscribe_bars"):
            iid = msg.get("instrument_id")
            try:
                tf = Timeframe(str(msg.get("timeframe")))
            except ValueError:
                await self._error("invalid timeframe")
                return
            if not isinstance(iid, str) or not 0 < len(iid) <= 64:
                await self._error("invalid instrument_id")
                return
            key = (iid, tf)
            if action == "subscribe_bars" and key not in self.bars:
                if len(self._ids() | {iid}) > MAX_SUBSCRIPTIONS:
                    await self._error(f"too many subscriptions (max {MAX_SUBSCRIPTIONS})")
                    return
                await self.pubsub.subscribe(keys.bar_channel(iid, tf))
                self.bars.add(key)
                await self._want({iid})
            elif action == "unsubscribe_bars" and key in self.bars:
                await self.pubsub.unsubscribe(keys.bar_channel(iid, tf))
                self.bars.discard(key)
        elif action in ("subscribe_account", "unsubscribe_account"):
            acct = msg.get("account_id")
            if not isinstance(acct, str) or not 0 < len(acct) <= 64:
                await self._error("invalid account_id")
                return
            if action == "subscribe_account" and acct not in self.accounts:
                await self.pubsub.subscribe(account_channel(acct))
                self.accounts.add(acct)
            elif action == "unsubscribe_account" and acct in self.accounts:
                await self.pubsub.unsubscribe(account_channel(acct))
                self.accounts.discard(acct)
        elif action == "ping":
            await self.ws.send_json({"type": "pong"})
        else:
            await self._error(f"unknown action {action!r}")

    # ------------------------------------------------------------------ loops

    async def _reader(self) -> None:
        while True:
            try:
                msg = await self.ws.receive_json()
            except (json.JSONDecodeError, ValueError):
                await self._error("invalid JSON")
                continue
            await self.handle(msg)

    def _conflation_key(self, channel: str, data: str) -> str:
        if channel.startswith("acct:"):
            # Order/fill updates are never merged: every state change is delivered.
            self._seq += 1
            return f"{channel}|{self._seq}"
        if channel.startswith("md:bar:"):
            # One slot per bar (by start time): updates to the same bar collapse, but a
            # closed bar is never dropped in favour of the next one.
            try:
                return f"{channel}|{json.loads(data)['bar']['t']}"
            except (ValueError, KeyError, TypeError):
                return channel
        return channel

    async def _listener(self) -> None:
        while True:
            msg = await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if msg and msg.get("type") == "message":
                self.enqueue(str(msg["channel"]), str(msg["data"]))

    def enqueue(self, channel: str, data: str) -> None:
        """Queue for the next flush; replaces any unsent message in the same slot."""
        self.pending[self._conflation_key(channel, data)] = data

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL)
            if self.pending:
                batch, self.pending = self.pending, {}
                for data in batch.values():
                    await self.ws.send_text(data)

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            pipe = self.redis.pipeline(transaction=False)
            for iid in self._ids():
                pipe.set(keys.want_key(iid), "1", ex=keys.WANT_TTL_SECONDS)
            await pipe.execute()

    async def run(self) -> None:
        await self.pubsub.subscribe(keys.STATUS_CHANNEL)
        for data in (await read_statuses(self.redis)).values():
            await self.ws.send_json({"type": "status", **data})
        # anyio (Starlette's concurrency layer) rather than asyncio.TaskGroup, so that
        # cancellation from the server on disconnect is handled cleanly.
        try:
            async with anyio.create_task_group() as tg:

                async def guarded(loop: Callable[[], Awaitable[None]]) -> None:
                    try:
                        await loop()
                    except (WebSocketDisconnect, ConnectionError):
                        pass  # client went away
                    except RuntimeError as exc:  # send after close
                        log.debug("stream closed: %s", exc)
                    finally:
                        tg.cancel_scope.cancel()  # one loop ending ends the session

                for loop in (self._reader, self._listener, self._flusher, self._keepalive):
                    tg.start_soon(guarded, loop)
        finally:
            with anyio.CancelScope(shield=True):
                await self.pubsub.aclose()


@router.websocket("/stream")
async def stream(ws: WebSocket) -> None:
    await ws.accept()
    settings: Settings = ws.app.state.settings
    redis: Redis | None = ws.app.state.redis
    try:
        first = await asyncio.wait_for(ws.receive_json(), AUTH_TIMEOUT)
    except (TimeoutError, json.JSONDecodeError, ValueError, WebSocketDisconnect):
        await ws.close(CLOSE_UNAUTHORIZED, "auth required")
        return
    key = first.get("key") if isinstance(first, dict) else None
    expected = settings.api_key.get_secret_value()
    if (
        not isinstance(first, dict)
        or first.get("action") != "auth"
        or not isinstance(key, str)
        or not secrets.compare_digest(key.encode(), expected.encode())
    ):
        await ws.send_json({"type": "error", "error": "unauthorized"})
        await ws.close(CLOSE_UNAUTHORIZED, "unauthorized")
        return
    if redis is None:
        await ws.send_json({"type": "error", "error": "live data unavailable (no Redis)"})
        await ws.close(1011)
        return
    await ws.send_json({"type": "auth", "ok": True})
    await StreamSession(ws, redis).run()
