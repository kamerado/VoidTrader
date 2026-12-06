"""Runs one live bot: its process, its market data, its orders and its guardrails.

The strategy's code runs in a child process (``voidtrader.bots.child``) that can only
talk to this host. The host:

* answers the strategy's instrument lookups while it initialises;
* asks the market-data worker to stream the bot's instruments, and turns the worker's bar
  updates into finished bars at exactly the moments the backtester would deliver them
  (``bar_span``: a US-stock daily bar closes at 4pm New York, not at midnight);
* warms the strategy up by replaying recent history through ``on_bar`` (orders ignored),
  so indicators and the strategy's own state are rebuilt after every (re)start;
* places the strategy's orders through the same order system as the API, after the
  guardrail checks, and forwards order updates and fills from the broker;
* watches the loss limits, the strategy's handler times and the process itself, and stops
  the bot when something is wrong.

Positions and open orders always come from the account (the database), never from the
bot's memory, so a restarted bot picks up exactly where the account stands.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import voidtrader.models  # noqa: F401  (every table, so foreign keys resolve)
from voidtrader.api.routes_broker import get_quotes, wait_for_quote
from voidtrader.backtest.engine import US_STOCK_CLASSES, bar_span
from voidtrader.bots import service
from voidtrader.bots.guardrails import (
    MAX_CONSECUTIVE_REJECTIONS,
    Guardrails,
    check_losses,
    check_order,
)
from voidtrader.bots.models import Bot, BotLog, BotOrder, BotPlot, BotRun, BotStatus
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.equity import day_start_baseline, start_of_day
from voidtrader.broker.margin import Leverage, leverage_factor
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    Order,
    OrderClass,
    OrderType,
    Position,
    Side,
    TimeInForce,
)
from voidtrader.broker.notify import account_channel, notify_engine, order_dict, publish_order
from voidtrader.core.clock import Clock
from voidtrader.marketdata import keys
from voidtrader.marketdata.history import HistoryService
from voidtrader.marketdata.types import Timeframe, parse_ts
from voidtrader.markets.calendar import TradingDay
from voidtrader.refdata.models import Instrument, InstrumentStatus

log = logging.getLogger(__name__)

#: Seconds after a bar's close before it is delivered (the worker's last trades of the
#: bar may still be on their way).
BAR_GRACE = 2.0
INIT_TIMEOUT = 60.0
START_TIMEOUT = 300.0  # replaying a long warm-up can take a while
STOP_TIMEOUT = 5.0
WANT_REFRESH = 20.0
HEARTBEAT_EVERY = 10.0
LOSS_CHECK_EVERY = 15.0
SYNC_EVERY = 30.0
PRUNE_EVERY = 600.0
MAX_LOG_RATE = 50  # strategy log lines per second; more are dropped
MAX_PLOT_SERIES = 20


class BotFailed(Exception):
    def __init__(self, message: str, line: int | None = None) -> None:
        super().__init__(message)
        self.line = line


@dataclass(slots=True)
class HostContext:
    """What every bot host shares (one per supervisor)."""

    maker: async_sessionmaker[AsyncSession]
    redis: Redis | None
    clock: Clock
    cfg: BrokerConfig
    history: HistoryService
    closures: list[date] = field(default_factory=list)
    memory_mb: int = 1024
    handler_timeout: float = 30.0
    bot_user: str | None = None
    #: Command that starts a bot process (tests may swap it).
    command: list[str] = field(
        default_factory=lambda: [sys.executable, "-m", "voidtrader.bots.child"]
    )


@dataclass(slots=True)
class _Inst:
    id: str
    symbol: str
    stock: bool
    multiplier: Decimal
    row: Instrument


@dataclass(slots=True)
class _Pending:
    end: datetime
    bar: dict[str, Any]


def _ts(d: datetime) -> str:
    return d.isoformat().replace("+00:00", "Z")


def _price(q: QuoteView | None) -> Decimal | None:
    if q is None:
        return None
    if q.last is not None:
        return q.last
    if q.bid is not None and q.ask is not None:
        return (q.bid + q.ask) / 2
    return q.ask or q.bid


def _child_env(memory_mb: int) -> dict[str, str]:
    """A bare environment: no database URL, API keys or other secrets."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "VT_BOT_MEMORY_MB": str(memory_mb),
        "VT_BOT_MAX_FILES": "64",
        "HOME": tempfile.gettempdir(),
    }
    for name in ("SYSTEMROOT", "TZ", "LANG", "VIRTUAL_ENV"):  # Windows needs SYSTEMROOT
        if name in os.environ:
            env[name] = os.environ[name]
    return env


class BotHost:
    def __init__(self, bot_id: str, ctx: HostContext) -> None:
        self.bot_id = bot_id
        self.ctx = ctx
        self.proc: asyncio.subprocess.Process | None = None
        self.account_id = ""
        self.run_id = ""  # this run's BotRun row
        self.guard = Guardrails()
        self.insts: dict[str, _Inst] = {}  # symbol -> instrument
        self.by_iid: dict[str, _Inst] = {}
        self.subs: list[tuple[str, Timeframe]] = []
        self.pending: dict[tuple[str, Timeframe], dict[datetime, _Pending]] = {}
        self.emitted: dict[tuple[str, Timeframe], datetime] = {}
        self._sessions: dict[date, TradingDay | None] = {}
        self.extended = False
        self.tags: dict[str, str | None] = {}
        self.sent: dict[str, tuple[str, str]] = {}  # order id -> (status, filled) sent
        self.outstanding: deque[float] = deque()  # when each unanswered message was sent
        self.rejections = 0
        self.peak_pnl: Decimal | None = None
        self.running = False
        self._stop = asyncio.Event()
        self._stop_kind = "user"
        self._stop_reason = ""
        self._stop_line: int | None = None
        self._flatten = False
        self._write_lock = asyncio.Lock()
        self._lines: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._logs: list[BotLog] = []
        self._plots: list[BotPlot] = []
        self._plot_last: dict[str, datetime] = {}
        self._log_second = 0
        self._log_count = 0
        self._dropped = 0
        self._tasks: list[asyncio.Task[Any]] = []
        self._pubsub: Any = None
        self.last_value: acct_svc.AccountValue | None = None

    # ================================================================== control

    def request_stop(
        self, kind: str = "user", reason: str = "", line: int | None = None, flatten: bool = False
    ) -> None:
        """Ask the bot to stop. ``kind``: user | shutdown (platform stopping: leave orders
        working and restart later) | error | limit (a loss limit: close positions)."""
        if self._stop.is_set():
            return
        self._stop_kind, self._stop_reason, self._stop_line = kind, reason, line
        self._flatten = flatten
        self._stop.set()

    def now(self) -> datetime:
        return self.ctx.clock.now()

    def syslog(self, level: str, message: str) -> None:
        self._logs.append(
            BotLog(bot_id=self.bot_id, ts=self.now(), level=level, source="system", message=message)
        )
        log.info("bot %s: %s", self.bot_id, message)

    async def _set(self, **fields: Any) -> Bot | None:
        async with self.ctx.maker() as s:
            bot = await s.get(Bot, self.bot_id)
            if bot is None:
                return None
            for k, v in fields.items():
                setattr(bot, k, v)
            await s.commit()
            return bot

    # ================================================================== lifecycle

    async def run(self, restart: bool = False) -> None:
        """Start the bot and run it until it stops. Never raises."""
        try:
            try:
                await self._start(restart)
                self.running = True
                self._tasks.append(asyncio.create_task(self._timer(), name="bot-timer"))
                await self._wait_stop()
            except BotFailed as exc:
                self.request_stop("error", str(exc), exc.line)
            except asyncio.CancelledError:
                self.request_stop("shutdown")
                raise
            except Exception as exc:
                log.exception("bot %s failed", self.bot_id)
                self.request_stop("error", f"platform error: {exc}")
        finally:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(self._finish())

    async def _wait_stop(self) -> None:
        waiter = asyncio.create_task(self._stop.wait())
        reader = asyncio.create_task(self._pump())
        try:
            done, _ = await asyncio.wait({waiter, reader}, return_when=asyncio.FIRST_COMPLETED)
            if reader in done:
                reader.result()  # raises BotFailed if the process failed
        finally:
            for t in (waiter, reader):
                t.cancel()

    async def _start(self, restart: bool) -> None:
        now = self.now()
        async with self.ctx.maker() as s:
            bot = await s.get(Bot, self.bot_id)
            if bot is None:
                raise BotFailed("bot not found")
            self.account_id = bot.account_id
            self.guard = Guardrails.from_dict(bot.guardrails)
            self.extended = bot.extended_hours
            self.peak_pnl = bot.peak_pnl
            code, class_name, params, warmup = bot.code, bot.class_name, bot.params, bot.warmup_bars
            # A run left open (the bot service died) ended when the bot was last seen.
            for old in (
                await s.execute(
                    select(BotRun).where(BotRun.bot_id == self.bot_id, BotRun.stopped_at.is_(None))
                )
            ).scalars():
                old.stopped_at = max(old.started_at, bot.heartbeat_at or bot.stopped_at or now)
                old.stop_reason = "the bot service stopped unexpectedly"
            run = BotRun(
                bot_id=self.bot_id,
                started_at=now,
                code=code,
                class_name=class_name,
                params=dict(params or {}),
                warmup_bars=warmup,
                extended_hours=bot.extended_hours,
            )
            s.add(run)
            await s.flush()
            self.run_id = run.id
            bot.status = BotStatus.STARTING.value
            bot.started_at, bot.heartbeat_at, bot.stopped_at = now, now, None
            bot.stop_reason, bot.error_line = None, None
            for name, ts in (
                await s.execute(
                    select(BotPlot.name, func.max(BotPlot.ts))
                    .where(BotPlot.bot_id == self.bot_id)
                    .group_by(BotPlot.name)
                )
            ).all():
                self._plot_last[name] = ts
            for oid, tag in (
                await s.execute(
                    select(BotOrder.order_id, BotOrder.tag).where(BotOrder.bot_id == self.bot_id)
                )
            ).all():
                self.tags[oid] = tag
            await s.commit()
        self.syslog("INFO", "Restarting after a platform restart" if restart else "Starting")

        await self._spawn()
        await self._send(
            {
                "t": "init",
                "code": code,
                "class": class_name,
                "params": params,
                "now": _ts(now),
                "headroom": float(self.ctx.cfg.market_buffer_pct) / 100 + 0.007,
                "closures": [d.isoformat() for d in self.ctx.closures],
            },
            expect_done=False,
        )
        ready = await self._until_ready()
        for sym, tf in ready["subs"]:
            self.subs.append((sym, Timeframe(tf)))
        await self._set(symbols=list(self.insts), subscriptions=[list(x) for x in ready["subs"]])

        await self._want()
        if self.ctx.redis is not None:
            await self.ctx.redis.publish(keys.CONTROL_CHANNEL, "reconcile")
            self._pubsub = self.ctx.redis.pubsub()
            channels = [account_channel(self.account_id)]
            channels += [keys.bar_channel(self.insts[s].id, tf) for s, tf in self.subs]
            await self._pubsub.subscribe(*channels)
            self._tasks.append(asyncio.create_task(self._listen(), name="bot-pubsub"))

        bars = await self._warmup(warmup)
        account = await self._account()
        orders = await self._open_orders()
        positions = [
            p for p in (self.last_value.positions if self.last_value else []) if p.position.qty
        ]
        await self._send(
            {
                "t": "start",
                "now": _ts(self.now()),
                "account": account,
                "orders": orders,
                "warmup": bars,
            }
        )
        await self._until_idle(START_TIMEOUT, "the strategy took too long to warm up")
        await self._set(status=BotStatus.RUNNING.value, heartbeat_at=self.now())
        parts = [f"{len(self.subs)} bar subscription{'s' if len(self.subs) != 1 else ''}"]
        parts.append(f"warmed up on {len(bars)} bars")
        if positions or orders:
            parts.append(
                f"found {len(positions)} open position(s) and {len(orders)} working order(s)"
            )
        self.syslog("INFO", "Running: " + ", ".join(parts))

    async def _finish(self) -> None:
        """Stop the process and tasks, then settle orders and status per the stop kind."""
        kind, reason = self._stop_kind, self._stop_reason
        if not self._stop.is_set():
            kind = "shutdown"
        graceful = kind in ("user", "limit") and self.running
        if graceful and kind == "user":
            with contextlib.suppress(Exception):
                await self._set(status=BotStatus.STOPPING.value)
        await self._stop_process(graceful)
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(BaseException):
                await t
        if self._pubsub is not None:
            with contextlib.suppress(Exception):
                await self._pubsub.aclose()
        now = self.now()
        try:
            if kind == "shutdown":
                self.syslog("INFO", "Paused: the bot service is stopping (it restarts with it)")
            elif self.account_id:
                if kind == "limit" or self._flatten:
                    notes = await service.flatten_account(
                        self.ctx.maker,
                        self.ctx.redis,
                        self.ctx.cfg,
                        self.account_id,
                        now,
                        self.bot_id,
                    )
                    self.syslog(
                        "WARNING", "Closing out: " + ("; ".join(notes) or "nothing to close")
                    )
                else:
                    n = await service.cancel_open_orders(
                        self.ctx.maker,
                        self.ctx.redis,
                        self.account_id,
                        now,
                        "canceled: bot stopped",
                    )
                    if n:
                        self.syslog("INFO", f"Canceled {n} working order{'s' if n != 1 else ''}")
            if kind in ("error", "limit"):
                self.syslog("ERROR", f"Stopped: {reason}")
            elif kind == "user":
                self.syslog("INFO", "Stopped" + (f": {reason}" if reason else ""))
        except Exception:
            log.exception("bot %s: cleanup failed", self.bot_id)
        await self._flush_logs()
        with contextlib.suppress(Exception):
            await self._end_run(now, kind, reason)
        if kind == "shutdown":
            return
        with contextlib.suppress(Exception):
            await self._set(
                status=BotStatus.ERROR.value
                if kind in ("error", "limit")
                else BotStatus.STOPPED.value,
                desired="stopped",
                stop_reason=reason or ("Stopped by you" if kind == "user" else None),
                error_line=self._stop_line,
                stopped_at=now,
                heartbeat_at=now,
            )

    async def _end_run(self, now: datetime, kind: str, reason: str | None) -> None:
        if not self.run_id:
            return
        text = {"shutdown": "the bot service stopped", "user": "stopped by you"}.get(kind)
        async with self.ctx.maker() as s:
            run = await s.get(BotRun, self.run_id)
            if run is not None and run.stopped_at is None:
                run.stopped_at = now
                run.stop_reason = (reason or text or kind)[:200]
                await s.commit()

    # ================================================================== the process

    async def _spawn(self) -> None:
        kw: dict[str, Any] = {}
        if (
            sys.platform != "win32"
            and self.ctx.bot_user
            and hasattr(os, "geteuid")
            and os.geteuid() == 0
        ):
            import pwd

            try:
                pw = pwd.getpwnam(self.ctx.bot_user)
                kw.update(user=pw.pw_uid, group=pw.pw_gid, extra_groups=[])
            except KeyError:
                log.warning("bot user %r does not exist; running bots as root", self.ctx.bot_user)
        if sys.platform != "win32":
            kw["start_new_session"] = True
        self.proc = await asyncio.create_subprocess_exec(
            *self.ctx.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(self.ctx.memory_mb),
            cwd=tempfile.gettempdir(),
            limit=2**24,
            **kw,
        )
        self._tasks.append(asyncio.create_task(self._read_stdout(), name="bot-stdout"))
        self._tasks.append(asyncio.create_task(self._read_stderr(), name="bot-stderr"))

    async def _stop_process(self, graceful: bool) -> None:
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        if graceful:
            with contextlib.suppress(Exception):
                await self._send({"t": "stop", "now": _ts(self.now()), "reason": self._stop_reason})
                async with asyncio.timeout(STOP_TIMEOUT):
                    while proc.returncode is None:
                        msg = await self._lines.get()
                        if msg is None:
                            break
                        await self._handle(msg)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        with contextlib.suppress(Exception):
            async with asyncio.timeout(STOP_TIMEOUT):
                await proc.wait()

    async def _send(self, msg: dict[str, Any], expect_done: bool = True) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            return
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
        async with self._write_lock:
            if expect_done:
                self.outstanding.append(time.monotonic())
            try:
                proc.stdin.write(data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the reader notices the exit

    async def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while line := await self.proc.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    await self._lines.put(msg)
        finally:
            await self._lines.put(None)

    async def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        n = 0
        while line := await self.proc.stderr.readline():
            text = line.decode("utf-8", "replace").rstrip()
            if text and n < 200:
                n += 1
                self._logs.append(
                    BotLog(
                        bot_id=self.bot_id,
                        ts=self.now(),
                        level="WARNING",
                        source="bot",
                        message=text[:2000],
                    )
                )

    async def _next(self, timeout: float, what: str) -> dict[str, Any]:
        try:
            async with asyncio.timeout(timeout):
                msg = await self._lines.get()
        except TimeoutError:
            raise BotFailed(what) from None
        if msg is None:
            raise await self._exited()
        return msg

    async def _exited(self) -> BotFailed:
        assert self.proc is not None
        with contextlib.suppress(Exception):
            async with asyncio.timeout(STOP_TIMEOUT):
                await self.proc.wait()
        code = self.proc.returncode
        hint = " (out of memory?)" if code in (-9, 137) else ""
        return BotFailed(f"the bot process exited unexpectedly (exit code {code}){hint}")

    async def _until_ready(self) -> dict[str, Any]:
        while True:
            msg = await self._next(INIT_TIMEOUT, "the strategy took too long to initialise")
            t = msg.get("t")
            if t == "call":
                await self._answer(msg)
            elif t == "ready":
                return msg
            else:
                await self._handle(msg)

    async def _until_idle(self, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while self.outstanding:
            msg = await self._next(max(0.1, deadline - time.monotonic()), what)
            await self._handle(msg)

    async def _pump(self) -> None:
        """Handle the process's messages until it exits."""
        while True:
            msg = await self._lines.get()
            if msg is None:
                if self._stop.is_set():
                    return
                raise await self._exited()
            await self._handle(msg)

    async def _answer(self, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        try:
            if msg.get("op") != "instrument":
                raise ValueError(f"unknown request {msg.get('op')!r}")
            data = await self._lookup(str(msg.get("symbol") or ""), msg.get("exchange"))
            await self._send({"t": "reply", "id": rid, "ok": True, "data": data}, expect_done=False)
        except ValueError as exc:
            await self._send(
                {"t": "reply", "id": rid, "ok": False, "error": str(exc)}, expect_done=False
            )

    async def _lookup(self, symbol: str, exchange: str | None) -> dict[str, Any]:
        async with self.ctx.maker() as s:
            stmt = select(Instrument).where(Instrument.symbol == symbol.strip().upper())
            rows = list((await s.execute(stmt)).scalars())
        if exchange:
            rows = [r for r in rows if r.exchange_code == exchange.upper()]
        if not rows:
            where = f" on {exchange}" if exchange else ""
            raise ValueError(f"unknown instrument {symbol!r}{where}")
        row = sorted(rows, key=lambda r: (r.asset_class not in US_STOCK_CLASSES, r.exchange_code))[
            0
        ]
        if row.status is not InstrumentStatus.ACTIVE:
            raise ValueError(f"{row.symbol} is not tradable")
        inst = _Inst(
            row.id,
            row.symbol,
            row.asset_class in US_STOCK_CLASSES,
            row.multiplier or Decimal(1),
            row,
        )
        self.insts[row.symbol] = inst
        self.by_iid[row.id] = inst
        return {
            "symbol": row.symbol,
            "exchange": row.exchange_code,
            "asset_class": str(row.asset_class),
            "tick_size": str(row.tick_size),
            "lot_size": str(row.lot_size),
            "min_qty": str(row.min_qty),
            "multiplier": str(row.multiplier or 1),
        }

    async def _handle(self, msg: dict[str, Any]) -> None:
        t = msg.get("t")
        if t == "done":
            if self.outstanding:
                self.outstanding.popleft()
        elif t == "submit":
            await self._submit(msg)
        elif t == "cancel":
            await self._cancel(msg)
        elif t == "log":
            self._strategy_log(msg)
        elif t == "plot":
            self._plot(msg)
        elif t == "error":
            raise BotFailed(str(msg.get("message") or "the strategy failed"), msg.get("line"))
        elif t == "call":
            await self._send(
                {
                    "t": "reply",
                    "id": msg.get("id"),
                    "ok": False,
                    "error": "only during initialize()",
                },
                expect_done=False,
            )

    def _strategy_log(self, msg: dict[str, Any]) -> None:
        sec = int(time.monotonic())
        if sec != self._log_second:
            if self._dropped:
                self.syslog(
                    "WARNING", f"{self._dropped} log lines dropped (over {MAX_LOG_RATE} a second)"
                )
            self._log_second, self._log_count, self._dropped = sec, 0, 0
        self._log_count += 1
        if self._log_count > MAX_LOG_RATE:
            self._dropped += 1
            return
        level = str(msg.get("level") or "INFO")[:8]
        try:
            ts = parse_ts(msg["ts"])
        except Exception:
            ts = self.now()
        self._logs.append(
            BotLog(
                bot_id=self.bot_id,
                ts=ts,
                level=level,
                source="bot",
                message=str(msg.get("msg", ""))[:2000],
            )
        )

    def _plot(self, msg: dict[str, Any]) -> None:
        name = str(msg.get("name") or "")[:40]
        try:
            ts, value = parse_ts(msg["ts"]), float(msg["value"])
        except Exception:
            return
        last = self._plot_last.get(name)
        if last is None and len(self._plot_last) >= MAX_PLOT_SERIES:
            return
        if last is not None and ts <= last:
            return  # replayed during warm-up: already stored
        self._plot_last[name] = ts
        self._plots.append(BotPlot(bot_id=self.bot_id, name=name, ts=ts, value=value))

    # ================================================================== market data

    async def _want(self) -> None:
        r = self.ctx.redis
        if r is None:
            return
        pipe = r.pipeline(transaction=False)
        for inst in self.insts.values():
            pipe.set(keys.want_key(inst.id), "bot", ex=keys.WANT_TTL_SECONDS)
        await pipe.execute()

    def _span(self, inst: _Inst, ts: datetime, tf: Timeframe) -> tuple[datetime, datetime] | None:
        return bar_span(ts, tf, inst.stock, self.extended, self._sessions)

    async def _warmup(self, n: int) -> list[dict[str, Any]]:
        """The last ``n`` finished bars of every subscription, in the order the backtester
        would have delivered them."""
        out: list[tuple[datetime, int, dict[str, Any]]] = []
        if n <= 0:
            return []
        now = self.now()
        for sym, tf in self.subs:
            inst = self.insts[sym]
            async with self.ctx.maker() as s:
                row = await s.get(Instrument, inst.id)
                assert row is not None
                res = await self.ctx.history.get_bars(s, row, tf, limit=min(n + 50, 5000))
            for e in res.errors:
                self.syslog("WARNING", f"History for {sym} {tf.value}: {e}")
            kept = []
            for b in res.bars:
                span = self._span(inst, b.ts, tf)
                if span is None or span[1] > now:
                    continue
                kept.append((span[1], b))
            kept = kept[-n:]
            for end, b in kept:
                out.append(
                    (
                        end,
                        tf.seconds,
                        self._bar(sym, tf, b.ts, end, b.open, b.high, b.low, b.close, b.volume),
                    )
                )
            if kept:
                self.emitted[(inst.id, tf)] = kept[-1][1].ts
        out.sort(key=lambda x: (x[0], x[1]))
        return [b for _, _, b in out]

    @staticmethod
    def _bar(
        sym: str,
        tf: Timeframe,
        ts: datetime,
        end: datetime,
        o: Any,
        h: Any,
        lo: Any,
        c: Any,
        v: Any,
    ) -> dict[str, Any]:
        return {
            "symbol": sym,
            "timeframe": tf.value,
            "ts": _ts(ts),
            "end": _ts(end),
            "open": float(o),
            "high": float(h),
            "low": float(lo),
            "close": float(c),
            "volume": float(v),
        }

    def on_bar_update(self, iid: str, tf: Timeframe, raw: dict[str, Any]) -> None:
        """A bar update from the market-data worker (forming or closed)."""
        inst = self.by_iid.get(iid)
        if inst is None or (inst.symbol, tf) not in self.subs:
            return
        ts = parse_ts(raw["t"])
        key = (iid, tf)
        last = self.emitted.get(key)
        if last is not None and ts <= last:
            return
        span = self._span(inst, ts, tf)
        if span is None:
            return
        bar = self._bar(
            inst.symbol, tf, ts, span[1], raw["o"], raw["h"], raw["l"], raw["c"], raw["v"]
        )
        self.pending.setdefault(key, {})[ts] = _Pending(span[1], bar)

    async def check_bars(self, now: datetime) -> int:
        """Deliver every bar whose close (plus a grace period) has passed."""
        due: list[tuple[datetime, int, tuple[str, Timeframe], datetime, _Pending]] = []
        cutoff = now - timedelta(seconds=BAR_GRACE)
        for key, buckets in self.pending.items():
            for ts, p in buckets.items():
                if p.end <= cutoff:
                    due.append((p.end, key[1].seconds, key, ts, p))
        if not due:
            return 0
        due.sort(key=lambda x: (x[0], x[1]))
        for _end, _sec, key, ts, p in due:
            del self.pending[key][ts]
            last = self.emitted.get(key)
            if last is not None and ts <= last:
                continue
            self.emitted[key] = ts
            account = await self._account()
            # Inside on_bar the strategy's clock reads the bar's close, as in a backtest.
            await self._send({"t": "bar", "now": _ts(p.end), "bar": p.bar, "account": account})
        return len(due)

    async def _listen(self) -> None:
        assert self._pubsub is not None
        async for m in self._pubsub.listen():
            if m.get("type") != "message":
                continue
            try:
                data = json.loads(m["data"])
                await self.on_message(m["channel"], data)
            except Exception:
                log.exception("bot %s: bad message on %s", self.bot_id, m.get("channel"))

    async def on_message(self, channel: str, data: dict[str, Any]) -> None:
        kind = data.get("type")
        if kind == "bar" and channel.startswith("md:bar:"):
            self.on_bar_update(data["instrument_id"], Timeframe(data["timeframe"]), data["bar"])
        elif kind == "order":
            await self._forward_order(data["order"])
        elif kind == "fill":
            f = data["fill"]
            if f["instrument_id"] in self.by_iid or f.get("symbol") in self.insts:
                fill = {
                    "symbol": f["symbol"],
                    "side": f["side"],
                    "qty": f["qty"],
                    "price": f["price"],
                    "commission": f.get("commission"),
                    "ts": f["ts"],
                    "order_id": f["order_id"],
                    "realized_pnl": f.get("realized_pnl"),
                }
                await self._send(
                    {
                        "t": "fill",
                        "now": _ts(self.now()),
                        "fill": fill,
                        "account": await self._account(),
                    }
                )
        elif kind in ("account", "margin", "corporate"):
            if data.get("message"):
                self.syslog("WARNING", str(data["message"]))
            await self._send(
                {"t": "account", "now": _ts(self.now()), "account": await self._account()}
            )

    # ================================================================== account & orders

    async def _account(self) -> dict[str, Any]:
        """The account as the strategy sees it: cash, buying power, its positions."""
        async with self.ctx.maker() as s:
            acct = await s.get(Account, self.account_id)
            if acct is None:
                raise BotFailed("the bot's account was deleted")
            held = list(
                (
                    await s.execute(
                        select(Position.instrument_id).where(Position.account_id == acct.id)
                    )
                ).scalars()
            )
            ids = list({*held, *self.by_iid})
            quotes = await get_quotes(self.ctx.redis, ids)
            v = await acct_svc.value_account(
                s, acct, {i: quotes[i] for i in held if i in quotes}, self.ctx.cfg
            )
        self.last_value = v
        positions: dict[str, list[float]] = {}
        other = Decimal(0)
        for pv in v.positions:
            p = pv.position
            if p.qty == 0:
                continue
            inst = self.by_iid.get(p.instrument_id)
            if inst is None:
                other += pv.market_value if pv.market_value is not None else p.cost_basis
            else:
                positions[inst.symbol] = [float(p.qty), float(p.cost_basis)]
        prices = {}
        for inst in self.insts.values():
            px = _price(quotes.get(inst.id))
            if px is not None:
                prices[inst.symbol] = float(px)
        mode = v.risk.mode
        factor = 0.0 if mode is Leverage.CASH else float(leverage_factor(mode, self.ctx.cfg.margin))
        return {
            "cash": float(v.cash),
            "receivable": float(v.receivable),
            "other": float(other),
            "buying_power": float(v.buying_power),
            "bp_factor": factor,
            "positions": positions,
            "prices": prices,
        }

    def _order_msg(self, d: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": d["id"],
            "client_order_id": d["client_order_id"],
            "symbol": d["symbol"],
            "side": d["side"],
            "type": d["type"],
            "qty": d["qty"],
            "limit_price": d.get("limit_price"),
            "stop_price": d.get("stop_price"),
            "status": d["status"],
            "filled_qty": d.get("filled_qty"),
            "avg_price": d.get("avg_fill_price"),
            "reason": d.get("reject_reason"),
            "tag": self.tags.get(d["id"]),
        }

    async def _forward_order(self, d: dict[str, Any]) -> None:
        state = (d["status"], str(d.get("filled_qty")))
        if self.sent.get(d["id"]) == state:
            return
        self.sent[d["id"]] = state
        await self._send({"t": "order", "now": _ts(self.now()), "order": self._order_msg(d)})

    async def _open_orders(self) -> list[dict[str, Any]]:
        async with self.ctx.maker() as s:
            rows = (
                (
                    await s.execute(
                        select(Order)
                        .where(
                            Order.account_id == self.account_id, Order.status.in_(PENDING_STATUSES)
                        )
                        .order_by(Order.created_at)
                    )
                )
                .scalars()
                .all()
            )
            out = []
            for o in rows:
                d = order_dict(o)
                self.sent[o.id] = (d["status"], str(d.get("filled_qty")))
                out.append(self._order_msg(d))
        return out

    async def sync_orders(self, since: datetime) -> None:
        """Re-send orders whose state changed without us hearing (a missed message)."""
        async with self.ctx.maker() as s:
            rows = (
                (
                    await s.execute(
                        select(Order).where(
                            Order.account_id == self.account_id, Order.updated_at >= since
                        )
                    )
                )
                .scalars()
                .all()
            )
            dicts = [order_dict(o) for o in rows]
        for d in dicts:
            if d["id"] in self.sent:
                await self._forward_order(d)

    async def _reject(self, coid: str, spec: dict[str, Any], reason: str) -> None:
        self.rejections += 1
        self.syslog("WARNING", f"Order rejected: {reason}")
        await self._send(
            {
                "t": "order",
                "now": _ts(self.now()),
                "order": {
                    "id": None,
                    "client_order_id": coid,
                    "symbol": spec.get("symbol"),
                    "side": spec.get("side"),
                    "type": spec.get("type"),
                    "qty": spec.get("qty"),
                    "status": "rejected",
                    "filled_qty": "0",
                    "reason": reason,
                },
            }
        )
        self._check_rejections(reason)

    def _check_rejections(self, reason: str | None) -> None:
        if self.rejections >= MAX_CONSECUTIVE_REJECTIONS:
            self.request_stop(
                "error",
                f"{self.rejections} orders in a row were rejected (last: {reason}); "
                "the strategy's logic is probably broken",
            )

    async def _submit(self, msg: dict[str, Any]) -> None:
        coid = str(msg.get("client_order_id") or "")[:64]
        spec = dict(msg.get("spec") or {})
        inst = self.insts.get(str(spec.get("symbol")))
        if inst is None:
            return await self._reject(
                coid, spec, f"{spec.get('symbol')} is not one of the bot's instruments"
            )
        if self._stop.is_set():
            return await self._reject(coid, spec, "the bot is stopping")
        try:
            side, otype = Side(spec["side"]), OrderType(spec["type"])
            qty = Decimal(spec["qty"])
            dec = {
                k: (None if spec.get(k) is None else Decimal(spec[k]))
                for k in (
                    "limit_price",
                    "stop_price",
                    "trail_amount",
                    "trail_percent",
                    "take_profit",
                    "stop_loss",
                )
            }
            tif, oclass = TimeInForce(spec["tif"]), OrderClass(spec["order_class"])
        except (KeyError, ValueError, ArithmeticError) as exc:
            return await self._reject(coid, spec, f"malformed order: {exc}")
        now = self.now()
        redis = self.ctx.redis
        quote = (
            await wait_for_quote(redis, inst.id)
            if otype is OrderType.MARKET
            else (await get_quotes(redis, [inst.id])).get(inst.id)
        )
        async with self.ctx.maker() as s:
            bot = await s.get(Bot, self.bot_id)
            if bot is None or bot.desired != "running":
                return await self._reject(coid, spec, "the bot is being stopped")
            sod = start_of_day(now)
            orders_today = (
                await s.execute(
                    select(func.count())
                    .select_from(BotOrder)
                    .join(Order, Order.id == BotOrder.order_id)
                    .where(
                        BotOrder.bot_id == self.bot_id,
                        Order.created_at >= sod,
                        Order.parent_id.is_(None),
                    )
                )
            ).scalar_one()
            pos = (
                await s.execute(
                    select(Position.qty).where(
                        Position.account_id == self.account_id, Position.instrument_id == inst.id
                    )
                )
            ).scalar_one_or_none() or Decimal(0)
        ref = dec["limit_price"] or dec["stop_price"] or _price(quote)
        equity = float(self.last_value.equity) if self.last_value else 0.0
        notional = after = None
        if ref is not None:
            mult = inst.multiplier
            notional = float(qty * ref * mult)
            new_pos = pos + (qty if side is Side.BUY else -qty)
            if abs(new_pos) > abs(pos):
                after = float(abs(new_pos) * ref * mult)
        if why := check_order(
            self.guard,
            notional=notional,
            position_after=after,
            equity=equity,
            orders_today=orders_today,
        ):
            return await self._reject(coid, spec, f"guardrail: {why}")

        req = oms.OrderRequest(
            account_id=self.account_id,
            instrument_id=inst.id,
            side=side,
            type=otype,
            qty=qty,
            tif=tif,
            limit_price=dec["limit_price"],
            stop_price=dec["stop_price"],
            client_order_id=coid or None,
            source="bot",
            extended_hours=bool(spec.get("extended_hours")),
            trail_amount=dec["trail_amount"],
            trail_percent=dec["trail_percent"],
            order_class=oclass,
            take_profit=dec["take_profit"],
            stop_loss=dec["stop_loss"],
        )
        tag = None if spec.get("tag") is None else str(spec["tag"])[:64]
        async with self.ctx.maker() as s:
            held = list(
                (
                    await s.execute(
                        select(Position.instrument_id).where(Position.account_id == self.account_id)
                    )
                ).scalars()
            )
            try:
                order, _created = await oms.place_order(
                    s, req, quote, now, self.ctx.cfg, await get_quotes(redis, held)
                )
            except oms.NotFound as exc:
                return await self._reject(coid, spec, str(exc))
            except oms.OrderRejected as exc:
                rejected = exc.order
                s.add(BotOrder(order_id=rejected.id, bot_id=self.bot_id, tag=tag))
                await s.commit()
                self.tags[rejected.id] = tag
                await publish_order(redis, rejected)
                self.rejections += 1
                d = order_dict(rejected)
                self.sent[rejected.id] = (d["status"], str(d.get("filled_qty")))
                await self._send({"t": "order", "now": _ts(now), "order": self._order_msg(d)})
                self.syslog("WARNING", f"Order rejected: {rejected.reject_reason}")
                self._check_rejections(rejected.reject_reason)
                return None
            conds = [Order.parent_id == order.id]
            if order.oco_group:
                conds.append(Order.oco_group == order.oco_group)
            legs = list(
                (await s.execute(select(Order).where(or_(*conds), Order.id != order.id))).scalars()
            )
            for o in (order, *legs):
                s.add(BotOrder(order_id=o.id, bot_id=self.bot_id, tag=tag))
                self.tags[o.id] = tag
            await s.commit()
            dicts = [order_dict(o) for o in (order, *legs)]
        self.rejections = 0
        for o in (order, *legs):
            await notify_engine(redis, o.id)
            await publish_order(redis, o)
        for d in dicts:
            await self._forward_order(d)
        return None

    async def _cancel(self, msg: dict[str, Any]) -> None:
        coid = str(msg.get("client_order_id") or "")
        async with self.ctx.maker() as s:
            oid = (
                await s.execute(
                    select(Order.id).where(
                        Order.account_id == self.account_id, Order.client_order_id == coid
                    )
                )
            ).scalar_one_or_none()
            if oid is None:
                return
            try:
                order, changed = await oms.cancel_order(
                    s, self.account_id, oid, self.now(), "canceled by strategy"
                )
            except (oms.OrderNotOpen, oms.NotFound):
                return
            dicts = [order_dict(o) for o in (order, *changed)]
        for o in (order, *changed):
            await notify_engine(self.ctx.redis, o.id)
            await publish_order(self.ctx.redis, o)
        for d in dicts:
            await self._forward_order(d)

    # ================================================================== housekeeping

    async def check_losses(self) -> None:
        async with self.ctx.maker() as s:
            acct = await s.get(Account, self.account_id)
            if acct is None:
                return
            base = await day_start_baseline(s, acct, self.now())
        await self._account()
        v = self.last_value
        if v is None:
            return
        pnl = v.equity - v.capital
        if self.peak_pnl is None or pnl > self.peak_pnl:
            self.peak_pnl = pnl
            await self._set(peak_pnl=pnl)
        day_pnl = None if base is None else float(pnl - (base[0] - base[1]))
        why = check_losses(
            self.guard,
            day_pnl=day_pnl,
            day_start_equity=None if base is None else float(base[0]),
            pnl=float(pnl),
            peak_pnl=float(self.peak_pnl),
            capital=float(v.capital),
        )
        if why:
            self.request_stop("limit", why, flatten=True)

    async def _flush_logs(self) -> None:
        if not (self._logs or self._plots):
            return
        logs, self._logs = self._logs, []
        plots, self._plots = self._plots, []
        async with self.ctx.maker() as s:
            s.add_all(logs)
            s.add_all(plots)
            await s.commit()

    async def _timer(self) -> None:
        last_want = last_beat = last_loss = last_sync = last_prune = time.monotonic()
        sync_from = self.now()
        while True:
            await asyncio.sleep(1.0)
            mono = time.monotonic()
            now = self.now()
            try:
                if self.outstanding and mono - self.outstanding[0] > self.ctx.handler_timeout:
                    self.request_stop(
                        "error",
                        f"the strategy took longer than {self.ctx.handler_timeout:g} s to handle "
                        "an event (an endless loop, or a very slow calculation?)",
                    )
                    return
                await self.check_bars(now)
                if not self.outstanding:
                    prices = {}
                    quotes = await get_quotes(self.ctx.redis, list(self.by_iid))
                    for iid, q in quotes.items():
                        if (px := _price(q)) is not None:
                            prices[self.by_iid[iid].symbol] = float(px)
                    await self._send({"t": "tick", "now": _ts(now), "prices": prices})
                if mono - last_want >= WANT_REFRESH:
                    last_want = mono
                    await self._want()
                if mono - last_loss >= LOSS_CHECK_EVERY:
                    last_loss = mono
                    await self.check_losses()
                if mono - last_sync >= SYNC_EVERY:
                    last_sync = mono
                    await self.sync_orders(sync_from - timedelta(seconds=5))
                    sync_from = now
                if mono - last_beat >= HEARTBEAT_EVERY:
                    last_beat = mono
                    await self._set(heartbeat_at=now)
                await self._flush_logs()
                if mono - last_prune >= PRUNE_EVERY:
                    last_prune = mono
                    async with self.ctx.maker() as s:
                        await service.prune(s, self.bot_id)
            except BotFailed as exc:
                self.request_stop("error", str(exc), exc.line)
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("bot %s: housekeeping failed", self.bot_id)
