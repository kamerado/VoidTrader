"""The bot supervisor (``voidtrader bots``): keeps the bots that should run, running.

The API only records what the user wants (``Bot.desired``) and pokes the supervisor over
Redis; the supervisor starts and stops the bot hosts to match. It also re-checks every few
seconds, so a missed message only delays things. When the supervisor starts — after a
deploy, a crash or a reboot — it restarts every bot that should be running; each one
warms up again and picks up its positions and orders from its account.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from typing import Any

from sqlalchemy import select

from voidtrader.bots import service
from voidtrader.bots.host import BotHost, HostContext
from voidtrader.bots.models import Bot

log = logging.getLogger(__name__)

POLL_SECONDS = 5.0
#: A bot that ends within this many seconds of starting while it should still run (the
#: platform failed, e.g. the database is down) is retried after a growing pause.
QUICK_EXIT = 60.0
MAX_BACKOFF = 300.0


class Supervisor:
    def __init__(self, ctx: HostContext, max_running: int = 10) -> None:
        self.ctx = ctx
        self.max_running = max_running
        self.hosts: dict[str, tuple[BotHost, asyncio.Task[None]]] = {}
        self._first = True
        self._lock = asyncio.Lock()
        self._backoff: dict[str, tuple[float, float]] = {}  # bot id -> (retry at, pause)

    async def run(self) -> None:
        log.info("bot supervisor started")
        tasks = [asyncio.create_task(self._poll(), name="bots-poll")]
        if self.ctx.redis is not None:
            tasks.append(asyncio.create_task(self._control(), name="bots-control"))
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            await self.shutdown()

    async def _poll(self) -> None:
        while True:
            try:
                await self.reconcile()
            except Exception:
                log.exception("bot reconcile failed")
            await asyncio.sleep(POLL_SECONDS)

    async def _control(self) -> None:
        assert self.ctx.redis is not None
        pubsub = self.ctx.redis.pubsub()
        await pubsub.subscribe(service.CONTROL_CHANNEL)
        try:
            async for m in pubsub.listen():
                if m.get("type") == "message":
                    try:
                        await self.reconcile()
                    except Exception:
                        log.exception("bot reconcile failed")
        finally:
            with contextlib.suppress(Exception):
                await pubsub.aclose()

    async def reconcile(self) -> None:
        """Start bots that should run and stop those that shouldn't."""
        async with self._lock:
            async with self.ctx.maker() as s:
                rows = (await s.execute(select(Bot.id, Bot.desired))).all()
            desired = {bot_id: want for bot_id, want in rows}
            for bot_id, (host, _task) in list(self.hosts.items()):
                if desired.get(bot_id) != "running":
                    host.request_stop("user")
            restart = self._first
            self._first = False
            for bot_id, want in desired.items():
                if want != "running" or bot_id in self.hosts:
                    continue
                retry_at, _pause = self._backoff.get(bot_id, (0.0, 0.0))
                if time.monotonic() < retry_at:
                    continue
                if len(self.hosts) >= self.max_running:
                    log.warning(
                        "not starting bot %s: %d bots already running", bot_id, self.max_running
                    )
                    continue
                self.start(bot_id, restart=restart)

    def start(self, bot_id: str, restart: bool = False) -> BotHost:
        host = BotHost(bot_id, self.ctx)
        task = asyncio.create_task(host.run(restart=restart), name=f"bot-{bot_id}")
        self.hosts[bot_id] = (host, task)
        started = time.monotonic()

        def done(_task: asyncio.Task[None]) -> None:
            if self.hosts.get(bot_id, (None,))[0] is host:
                del self.hosts[bot_id]
            now = time.monotonic()
            if now - started < QUICK_EXIT:
                pause = min(
                    max(self._backoff.get(bot_id, (0.0, 0.0))[1] * 2, POLL_SECONDS), MAX_BACKOFF
                )
                self._backoff[bot_id] = (now + pause, pause)
            else:
                self._backoff.pop(bot_id, None)

        task.add_done_callback(done)
        return host

    async def shutdown(self) -> None:
        """The platform is stopping: pause every bot (they restart with the supervisor)."""
        items = list(self.hosts.values())
        for host, _ in items:
            host.request_stop("shutdown")
        for _, task in items:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(task), timeout=10)


async def run_supervisor(settings: Any) -> int:
    """Entry point for ``voidtrader bots``."""
    from redis.asyncio import Redis

    from voidtrader.broker.config import BrokerConfig
    from voidtrader.core.clock import LiveClock
    from voidtrader.db import make_engine, make_sessionmaker
    from voidtrader.marketdata.history import HistoryService
    from voidtrader.marketdata.sources import build_registry
    from voidtrader.markets import calendar

    calendar.configure(settings.extra_closure_dates)
    if not settings.redis_url:
        log.error("VT_REDIS_URL is required for the bot supervisor")
        return 2
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    registry = build_registry(settings)
    clock = LiveClock()
    ctx = HostContext(
        maker=make_sessionmaker(engine),
        redis=redis,
        clock=clock,
        cfg=BrokerConfig.from_settings(settings),
        history=HistoryService(registry, clock),
        closures=settings.extra_closure_dates,
        memory_mb=settings.bot_memory_mb,
        handler_timeout=settings.bot_handler_timeout,
        bot_user=settings.bot_user or None,
    )
    main = asyncio.current_task()
    if main is not None and sys.platform != "win32":
        import signal

        # docker stop: pause the bots cleanly (they restart with the supervisor).
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main.cancel)
    try:
        await Supervisor(ctx, settings.bots_max_running).run()
    except asyncio.CancelledError:
        log.info("bot supervisor stopped")
    finally:
        await registry.aclose()
        await redis.aclose()
        await engine.dispose()
    return 0
