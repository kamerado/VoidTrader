"""Reconnecting WebSocket feed shared by every streaming provider.

A Feed owns one connection. The worker tells it which symbols it wants with
``set_symbols``; the feed (re)subscribes to match, reconnects with exponential backoff
and jitter when the connection drops, and reports its state so consumers can mark data
stale instead of trusting frozen prices.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from voidtrader.core.clock import Clock, LiveClock
from voidtrader.marketdata.types import FeedState, FeedStatus, MarketEvent

log = logging.getLogger(__name__)

type EventHandler = Callable[[str, MarketEvent], Awaitable[None]]
type StatusHandler = Callable[[FeedStatus], Awaitable[None]]


class FeedError(Exception):
    """Provider-reported failure that should drop and retry the connection."""


class FatalFeedError(FeedError):
    """Failure that retrying will not fix (bad credentials). The feed stops."""


def backoff_delay(attempt: int, base: float = 0.5, cap: float = 60.0) -> float:
    """Exponential backoff with 'equal jitter': half fixed, half random."""
    delay = min(cap, base * 2.0**attempt)
    return delay / 2 + random.uniform(0, delay / 2)


class Feed(ABC):
    def __init__(
        self,
        source: str,
        on_event: EventHandler,
        on_status: StatusHandler,
        clock: Clock | None = None,
    ) -> None:
        self.source = source
        self._on_event = on_event
        self._on_status = on_status
        self._clock = clock or LiveClock()
        self._desired: set[str] = set()
        self._subscribed: set[str] = set()
        self._changed = asyncio.Event()
        self.state = FeedState.IDLE
        self.messages = 0

    # ------------------------------------------------------------------ subclass hooks

    @property
    @abstractmethod
    def url(self) -> str: ...

    async def authenticate(self, ws: ClientConnection) -> None:  # noqa: B027 - optional hook
        """Called right after connecting. Raise FatalFeedError on rejected credentials."""

    @abstractmethod
    def subscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]: ...

    @abstractmethod
    def unsubscribe_messages(self, symbols: Sequence[str]) -> list[dict[str, Any]]: ...

    @abstractmethod
    def parse(self, raw: str | bytes) -> list[MarketEvent]:
        """Turn one WS message into events. Raise FeedError for provider errors."""

    # ------------------------------------------------------------------ public API

    def set_symbols(self, symbols: set[str]) -> None:
        if symbols != self._desired:
            self._desired = set(symbols)
            self._changed.set()

    @property
    def subscribed(self) -> frozenset[str]:
        return frozenset(self._subscribed)

    async def run(self) -> None:
        """Run forever (until cancelled or a fatal error)."""
        attempt = 0
        while True:
            if not self._desired:
                await self._set_state(FeedState.IDLE)
                self._changed.clear()
                await self._changed.wait()
                continue
            await self._set_state(FeedState.CONNECTING)
            try:
                async with connect(
                    self.url, open_timeout=15, ping_interval=20, ping_timeout=20, max_size=2**23
                ) as ws:
                    await self.authenticate(ws)
                    self._subscribed = set()
                    await self._set_state(FeedState.CONNECTED)
                    attempt = 0
                    await self._pump(ws)
            except FatalFeedError as exc:
                log.error("%s feed stopped: %s", self.source, exc)
                await self._set_state(FeedState.DISABLED, str(exc))
                return
            except (OSError, TimeoutError, WebSocketException, FeedError) as exc:
                log.warning("%s feed disconnected: %s", self.source, exc)
                await self._set_state(FeedState.DISCONNECTED, str(exc) or type(exc).__name__)
            self._subscribed = set()
            delay = backoff_delay(attempt)
            attempt += 1
            log.info("%s feed reconnecting in %.1fs", self.source, delay)
            await asyncio.sleep(delay)

    # ------------------------------------------------------------------ internals

    async def _set_state(self, state: FeedState, detail: str | None = None) -> None:
        if state == self.state and detail is None:
            return
        self.state = state
        await self._on_status(FeedStatus(self.source, state, self._clock.now(), detail))

    async def _pump(self, ws: ClientConnection) -> None:
        async def reader() -> None:
            async for raw in ws:
                self.messages += 1
                try:
                    events = self.parse(raw)
                except FeedError:
                    raise
                except Exception:
                    log.exception("%s: failed to parse message %.200r", self.source, raw)
                    continue
                for event in events:
                    await self._on_event(self.source, event)
            raise FeedError("connection closed by server")

        async def syncer() -> None:
            self._changed.set()  # (re)subscribe to everything on a fresh connection
            while True:
                await self._changed.wait()
                self._changed.clear()
                await self._sync(ws)

        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(reader())
                tg.create_task(syncer())
        except BaseExceptionGroup as group:
            # Surface the first real error so run() can classify it (retry vs fatal).
            raise group.exceptions[0] from None

    async def _sync(self, ws: ClientConnection) -> None:
        add = sorted(self._desired - self._subscribed)
        remove = sorted(self._subscribed - self._desired)
        if remove:
            for msg in self.unsubscribe_messages(remove):
                await ws.send(json.dumps(msg))
            self._subscribed -= set(remove)
        if add:
            for msg in self.subscribe_messages(add):
                await ws.send(json.dumps(msg))
            self._subscribed |= set(add)
        if add or remove:
            log.info(
                "%s: +%d -%d symbols (now %d)",
                self.source,
                len(add),
                len(remove),
                len(self._subscribed),
            )
