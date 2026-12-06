"""Live bots (Phase 6a): guardrails, the bot process, the host, the supervisor and the API."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from datetime import timedelta
from decimal import Decimal

import fakeredis
import pytest
from sqlalchemy import select

from tests.broker_helpers import CFG, T0, Env
from tests.fakes import fake_registry
from voidtrader.bots.guardrails import GuardrailError, Guardrails, check_losses, check_order
from voidtrader.bots.host import BotHost, HostContext
from voidtrader.bots.models import Bot, BotLog, BotOrder, BotPlot, BotRun
from voidtrader.bots.supervisor import Supervisor
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker.models import Order, OrderStatus
from voidtrader.core.clock import SimClock
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.marketdata import keys
from voidtrader.marketdata.history import HistoryService
from voidtrader.marketdata.types import Timeframe
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

D = Decimal

BUYER = """
from voidtrader.sdk import Strategy


class Buyer(Strategy):
    symbol: str = "BTC-USD"
    qty: float = 0.01
    limit: float = 0.0
    crash: bool = False
    spin: bool = False

    def initialize(self):
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, "1m")
        self.seen = 0

    def on_start(self):
        pos = self.portfolio.position(self.sym)
        print(f"start seen={self.seen} pos={pos.qty} open={len(self._broker.open_orders())}")

    def on_bar(self, bar):
        self.seen += 1
        self.plot("close", bar.close)
        if self.is_warming_up:
            self.orders.buy(self.sym, self.qty)  # ignored while warming up
            return
        if self.crash:
            1 / 0
        while self.spin:
            pass
        self.log.info(f"bar {bar.close}")
        if self.portfolio.position(self.sym).is_flat and not self._broker.open_orders():
            if self.limit:
                self.orders.buy(self.sym, self.qty, limit=self.limit, tag="dip")
            else:
                self.orders.buy(self.sym, self.qty, tag="entry")

    def on_fill(self, fill):
        self.log.info(f"filled {fill.qty} @ {fill.price}")

    def on_order(self, order):
        self.log.info(f"order {order.status} {order.reason or ''}".strip())
"""


# --------------------------------------------------------------------------- guardrails


def test_guardrails_parse_and_validate():
    g = Guardrails.from_dict({"max_order_value": "5000", "max_daily_loss_pct": None})
    assert g.max_order_value == 5000 and g.max_daily_loss_pct is None
    assert g.max_orders_per_day == 200  # defaults stay
    with pytest.raises(GuardrailError, match="unknown"):
        Guardrails.from_dict({"max_leverage": 2})
    with pytest.raises(GuardrailError, match="positive"):
        Guardrails.from_dict({"max_order_value": -1})
    with pytest.raises(GuardrailError, match="percentage"):
        Guardrails.from_dict({"max_drawdown_pct": 150})
    assert Guardrails.from_dict(g.to_dict()) == g


def test_check_order_limits():
    g = Guardrails(max_order_value=1000, max_position_pct=50, max_orders_per_day=3)
    ok = {"notional": 500.0, "position_after": 500.0, "equity": 10_000.0, "orders_today": 0}
    assert check_order(g, **ok) is None
    assert "daily order limit" in check_order(g, **{**ok, "orders_today": 3})
    assert "over the limit" in check_order(g, **{**ok, "notional": 1500.0})
    assert "60.0% of equity" in check_order(g, **{**ok, "position_after": 6000.0})
    # No price to judge by: those checks are skipped, not failed.
    assert check_order(g, **{**ok, "notional": None, "position_after": None}) is None


def test_check_loss_limits():
    g = Guardrails(max_daily_loss_pct=5, max_drawdown_pct=20)
    base = {"day_start_equity": 100_000.0, "pnl": 0.0, "peak_pnl": 0.0, "capital": 100_000.0}
    assert check_losses(g, day_pnl=-4_000.0, **base) is None
    assert "daily loss limit" in check_losses(g, day_pnl=-5_000.0, **base)
    dd = {**base, "pnl": -5_000.0, "peak_pnl": 16_000.0}  # 21% of capital below the best
    assert "drawdown limit" in check_losses(g, day_pnl=None, **dd)
    off = Guardrails(max_daily_loss_pct=None, max_drawdown_pct=None)
    assert check_losses(off, day_pnl=-90_000.0, **dd) is None


# --------------------------------------------------------------------------- the bot process


def _line(proc: subprocess.Popen, want: str) -> dict:
    while True:
        raw = proc.stdout.readline()
        assert raw, proc.stderr.read()
        msg = json.loads(raw)
        if msg["t"] == want:
            return msg


def _send(proc: subprocess.Popen, msg: dict) -> None:
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()


def _bar(close: float, minute: int) -> dict:
    ts = T0 + timedelta(minutes=minute)
    return {
        "symbol": "BTC-USD",
        "timeframe": "1m",
        "ts": ts.isoformat(),
        "end": (ts + timedelta(minutes=1)).isoformat(),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1.0,
    }


def test_child_protocol_round_trip():
    """The bot process: initialise (with a lookup), warm up without trading, then trade."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "voidtrader.bots.child"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        _send(
            proc, {"t": "init", "code": BUYER, "class": None, "params": {}, "now": T0.isoformat()}
        )
        call = _line(proc, "call")
        assert call["op"] == "instrument" and call["symbol"] == "BTC-USD"
        info = {"symbol": "BTC-USD", "exchange": "COINBASE", "asset_class": "crypto",
                "tick_size": "0.01", "lot_size": "0.00000001", "min_qty": "0.00000001",
                "multiplier": "1"}  # fmt: skip
        _send(proc, {"t": "reply", "id": call["id"], "ok": True, "data": info})
        ready = _line(proc, "ready")
        assert ready["subs"] == [["BTC-USD", "1m"]]
        account = {"cash": 1000, "buying_power": 1000, "positions": {}, "prices": {}}
        warm = [_bar(100 + i, i) for i in range(3)]
        _send(proc, {"t": "start", "now": T0.isoformat(), "account": account, "warmup": warm})
        log = _line(proc, "log")  # print() → the log
        assert log["msg"] == "start seen=3 pos=0.0 open=0", log
        _line(proc, "done")
        _send(proc, {"t": "bar", "now": T0.isoformat(), "bar": _bar(110, 5), "account": account})
        sub = _line(proc, "submit")  # warm-up orders were dropped: this is the first
        assert sub["spec"]["side"] == "buy" and sub["spec"]["tag"] == "entry"
        assert sub["spec"]["qty"] == "0.01"
        _send(proc, {"t": "stop", "now": T0.isoformat()})
        _line(proc, "done")
        assert proc.wait(10) == 0
    finally:
        proc.kill()


# --------------------------------------------------------------------------- the host


@pytest.fixture
async def env(tmp_path):
    """Like the shared ``env`` fixture, but on a database file: the bot host and the test
    use the database at the same time, and in-memory SQLite shares one connection between
    sessions (one session's rollback would undo another's writes)."""
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'bots.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = make_sessionmaker(engine)
    async with maker() as s:
        await seed(s, "fixture")
        account = await acct_svc.create_account(s, "Test", D(100_000), T0)
    yield Env(maker, fakeredis.FakeAsyncRedis(decode_responses=True), SimClock(T0), account)
    await engine.dispose()


async def _wait(cond, timeout: float = 30.0, every: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := await cond():
            return result
        await asyncio.sleep(every)
    raise AssertionError("timed out")


def _ctx(env, **kw) -> HostContext:
    return HostContext(
        maker=env.maker,
        redis=env.redis,
        clock=env.clock,
        cfg=CFG,
        history=HistoryService(fake_registry(), env.clock),
        memory_mb=0,
        **kw,
    )


async def _bot(env, params=None, guardrails=None, warmup=5) -> str:
    async with env.maker() as s:
        bot = Bot(
            name="Test bot",
            code=BUYER,
            class_name="Buyer",
            params=params or {},
            account_id=env.account.id,
            guardrails=guardrails or {},
            warmup_bars=warmup,
            extended_hours=False,
            desired="running",
            status="stopped",
            symbols=[],
            subscriptions=[],
        )
        s.add(bot)
        await s.commit()
        return bot.id


async def _quote(env, inst, bid="100", ask="100.1"):
    snap = {
        "bid": bid,
        "ask": ask,
        "last": bid,
        "quote_ts": (T0 - timedelta(seconds=1)).isoformat(),
    }
    await env.redis.set(keys.snapshot_key(inst.id), json.dumps(snap))
    env.set_quote(inst, bid, ask)


async def _get(env, bot_id) -> Bot:
    async with env.maker() as s:
        return await s.get(Bot, bot_id)


async def _logs(env, bot_id) -> list[str]:
    async with env.maker() as s:
        rows = (
            await s.execute(select(BotLog).where(BotLog.bot_id == bot_id).order_by(BotLog.id))
        ).scalars()
        return [r.message for r in rows]


async def _has_log(env, bot_id, text):
    async def cond():
        return any(text in m for m in await _logs(env, bot_id))

    try:
        return await _wait(cond)
    except AssertionError:
        raise AssertionError(f"no log {text!r} in {await _logs(env, bot_id)}") from None


async def _status(env, bot_id, status):
    async def cond():
        return (await _get(env, bot_id)).status == status

    await _wait(cond)


async def _orders(env) -> list[Order]:
    async with env.maker() as s:
        return list(
            (await s.execute(select(Order).where(Order.account_id == env.account.id))).scalars()
        )


def _live_bar(host: BotHost, inst, minute: int, close: str = "105") -> None:
    ts = (T0 + timedelta(minutes=minute)).isoformat()
    host.on_bar_update(
        inst.id, Timeframe.M1, {"t": ts, "o": close, "h": close, "l": close, "c": close, "v": "2"}
    )


async def test_host_warms_up_trades_and_forwards_fills(env):
    btc = await env.inst("BTC-USD")
    await _quote(env, btc)
    bot_id = await _bot(env)
    host = BotHost(bot_id, _ctx(env))
    task = asyncio.create_task(host.run())
    try:
        await _status(env, bot_id, "running")
        await _has_log(env, bot_id, "start seen=5 pos=0.0 open=0")  # warmed up on 5 bars
        bot = await _get(env, bot_id)
        assert bot.symbols == ["BTC-USD"] and bot.subscriptions == [["BTC-USD", "1m"]]
        assert await env.redis.get(keys.want_key(btc.id)) == "bot"  # asked for live data

        # A bar that is still forming isn't delivered; once it has closed, it is.
        _live_bar(host, btc, 0)
        assert await host.check_bars(T0 + timedelta(seconds=30)) == 0
        assert await host.check_bars(T0 + timedelta(seconds=63)) == 1
        orders = await _wait(lambda: _orders(env))
        order = orders[0]
        assert order.source == "bot" and order.qty == D("0.01")
        async with env.maker() as s:
            assert (await s.get(BotOrder, order.id)).tag == "entry"

        # The fill engine fills it; the bot hears about it through the account channel.
        env.engine.on_order_notice(order.id)
        await env.drain()
        await _has_log(env, bot_id, "filled 0.01 @ 100.1")
        await _has_log(env, bot_id, "order filled")

        # The same bar again (a late duplicate) is ignored; the next one finds a position.
        _live_bar(host, btc, 0)
        assert await host.check_bars(T0 + timedelta(seconds=70)) == 0
        _live_bar(host, btc, 1, "106")
        assert await host.check_bars(T0 + timedelta(seconds=125)) == 1
        await _has_log(env, bot_id, "bar 106.0")
        assert len(await _orders(env)) == 1  # already long: no new order

        async with env.maker() as s:
            plots = list(
                (await s.execute(select(BotPlot).where(BotPlot.bot_id == bot_id))).scalars()
            )
        assert len(plots) >= 6  # 5 warm-up closes + live ones

        host.request_stop("user")
        await asyncio.wait_for(task, 20)
        bot = await _get(env, bot_id)
        assert bot.status == "stopped" and bot.desired == "stopped"
        assert bot.stop_reason == "Stopped by you"
    finally:
        task.cancel()


async def test_guardrail_rejects_orders(env):
    btc = await env.inst("BTC-USD")
    await _quote(env, btc)
    bot_id = await _bot(env, guardrails={"max_order_value": 0.5})
    host = BotHost(bot_id, _ctx(env))
    task = asyncio.create_task(host.run())
    try:
        await _status(env, bot_id, "running")
        _live_bar(host, btc, 0)
        await host.check_bars(T0 + timedelta(minutes=2))
        await _has_log(env, bot_id, "order rejected guardrail: order value 1.00 is over the limit")
        assert await _orders(env) == []  # never reached the broker
    finally:
        host.request_stop("user")
        await asyncio.wait_for(task, 20)


async def test_strategy_error_stops_the_bot(env):
    btc = await env.inst("BTC-USD")
    await _quote(env, btc)
    bot_id = await _bot(env, params={"crash": True})
    host = BotHost(bot_id, _ctx(env))
    task = asyncio.create_task(host.run())
    await _status(env, bot_id, "running")  # warm-up doesn't crash (it returns early)
    _live_bar(host, btc, 0)
    await host.check_bars(T0 + timedelta(minutes=2))
    await asyncio.wait_for(task, 20)
    bot = await _get(env, bot_id)
    assert bot.status == "error" and bot.desired == "stopped"
    assert "ZeroDivisionError" in bot.stop_reason
    assert bot.error_line == BUYER.splitlines().index("            1 / 0") + 1


async def test_bad_symbol_fails_at_start(env):
    bot_id = await _bot(env, params={"symbol": "NOPE"})
    await BotHost(bot_id, _ctx(env)).run()
    bot = await _get(env, bot_id)
    assert bot.status == "error" and "unknown instrument 'NOPE'" in bot.stop_reason


async def test_endless_handler_is_killed(env):
    btc = await env.inst("BTC-USD")
    await _quote(env, btc)
    bot_id = await _bot(env, params={"spin": True})
    host = BotHost(bot_id, _ctx(env, handler_timeout=1.0))
    task = asyncio.create_task(host.run())
    await _status(env, bot_id, "running")
    _live_bar(host, btc, 0)
    await host.check_bars(T0 + timedelta(minutes=2))
    await asyncio.wait_for(task, 20)
    bot = await _get(env, bot_id)
    assert bot.status == "error" and "took longer than 1 s" in bot.stop_reason
    assert host.proc.returncode is not None


async def test_restart_reconciles_orders_and_stop_cancels_them(env):
    btc = await env.inst("BTC-USD")
    await _quote(env, btc)
    bot_id = await _bot(env, params={"limit": 90.0})
    host = BotHost(bot_id, _ctx(env))
    task = asyncio.create_task(host.run())
    await _status(env, bot_id, "running")
    _live_bar(host, btc, 0)
    await host.check_bars(T0 + timedelta(minutes=2))
    orders = await _wait(lambda: _orders(env))
    assert orders[0].status is OrderStatus.NEW and orders[0].limit_price == D(90)

    # The platform stops (deploy, reboot): the bot pauses, its order keeps working.
    host.request_stop("shutdown")
    await asyncio.wait_for(task, 20)
    assert (await _orders(env))[0].status is OrderStatus.NEW
    assert (await _get(env, bot_id)).desired == "running"

    # Back up: the new process warms up and sees the order it placed before.
    host = BotHost(bot_id, _ctx(env))
    task = asyncio.create_task(host.run(restart=True))
    await _status(env, bot_id, "running")
    await _has_log(env, bot_id, "start seen=5 pos=0.0 open=1")
    assert "Restarting after a platform restart" in await _logs(env, bot_id)

    # Stopping the bot cancels its working orders.
    host.request_stop("user")
    await asyncio.wait_for(task, 20)
    assert (await _orders(env))[0].status is OrderStatus.CANCELED
    assert "Canceled 1 working order" in await _logs(env, bot_id)

    # Each run is recorded with the code it ran, for the consistency check.
    async with env.maker() as s:
        runs = list(
            (
                await s.execute(select(BotRun).where(BotRun.bot_id == bot_id).order_by(BotRun.id))
            ).scalars()
        )
    assert len(runs) == 2 and all(r.stopped_at is not None for r in runs)
    assert {r.stop_reason for r in runs} == {"the bot service stopped", "stopped by you"}
    assert runs[0].code == BUYER and runs[0].params == {"limit": 90.0} and runs[0].warmup_bars == 5


async def test_supervisor_follows_desired_state(env):
    btc = await env.inst("BTC-USD")
    await _quote(env, btc)
    bot_id = await _bot(env)
    sup = Supervisor(_ctx(env))
    await sup.reconcile()
    assert bot_id in sup.hosts
    await _status(env, bot_id, "running")
    async with env.maker() as s:
        (await s.get(Bot, bot_id)).desired = "stopped"
        await s.commit()
    await sup.reconcile()
    await _status(env, bot_id, "stopped")
    await _wait(lambda: asyncio.sleep(0, result=bot_id not in sup.hosts))


# --------------------------------------------------------------------------- API


async def _strategy(client) -> str:
    r = await client.post("/api/v1/strategies", json={"name": "Buyer", "code": BUYER})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_api_create_start_stop_delete(client):
    sid = await _strategy(client)
    body = {
        "name": "BTC buyer",
        "strategy_id": sid,
        "params": {"qty": 0.02},
        "new_account": {"cash": 5000},
        "guardrails": {"max_order_value": 1000},
    }
    r = await client.post("/api/v1/bots", json=body)
    assert r.status_code == 201, r.text
    bot = r.json()
    assert bot["status"] == "stopped" and bot["params"] == {"qty": 0.02}
    assert bot["account_name"] == "Bot: BTC buyer" and D(bot["equity"]) == 5000
    assert bot["guardrails"]["max_order_value"] == 1000
    assert bot["guardrails"]["max_daily_loss_pct"] == 5.0  # default kept

    r = await client.post(f"/api/v1/bots/{bot['id']}/start")
    assert r.json()["desired"] == "running" and r.json()["status"] == "starting"
    # One running bot per account.
    other = {**body, "account_id": bot["account_id"], "new_account": None}
    r = await client.post("/api/v1/bots", json=other)
    assert r.status_code == 409 and "already running" in r.json()["detail"]
    r = await client.patch(f"/api/v1/bots/{bot['id']}", json={"params": {"qty": 1}})
    assert r.status_code == 409
    r = await client.patch(f"/api/v1/bots/{bot['id']}", json={"name": "Renamed"})
    assert r.json()["name"] == "Renamed"

    r = await client.post(f"/api/v1/bots/{bot['id']}/stop", json={"flatten": True})
    assert r.json()["desired"] == "stopped"
    logs = (await client.get(f"/api/v1/bots/{bot['id']}/logs")).json()
    assert [entry["message"] for entry in logs][:2] == [
        "Start requested",
        "Stop requested (and close all positions)",
    ]
    after = logs[0]["id"]
    newer = (await client.get(f"/api/v1/bots/{bot['id']}/logs", params={"after": after})).json()
    assert [e["id"] for e in newer] == [e["id"] for e in logs[1:]]

    # Still "stopping" (no supervisor in tests) until its heartbeat goes stale.
    assert (await client.delete(f"/api/v1/bots/{bot['id']}")).status_code == 409
    async with client.app.state.sessionmaker() as s:
        row = await s.get(Bot, bot["id"])
        row.heartbeat_at = row.started_at = T0 - timedelta(days=1)
        await s.commit()
    assert (await client.get(f"/api/v1/bots/{bot['id']}")).json()["stale"] is True
    assert (await client.delete(f"/api/v1/bots/{bot['id']}")).status_code == 204
    assert (await client.get("/api/v1/bots")).json() == []
    # The account (and its history) stays.
    assert (await client.get(f"/api/v1/accounts/{bot['account_id']}")).status_code == 200


async def test_api_validation_and_kill_switch(client):
    sid = await _strategy(client)
    base = {"name": "x", "strategy_id": sid, "new_account": {"cash": 1000}}
    r = await client.post("/api/v1/bots", json={**base, "params": {"nope": 1}})
    assert r.status_code == 422 and "unknown parameter" in r.json()["detail"]
    r = await client.post("/api/v1/bots", json={**base, "params": {"qty": "lots"}})
    assert r.status_code == 422
    r = await client.post("/api/v1/bots", json={**base, "guardrails": {"max_drawdown_pct": 0}})
    assert r.status_code == 422 and "positive" in r.json()["detail"]
    r = await client.post("/api/v1/bots", json={**base, "account_id": "abc"})
    assert r.status_code == 422  # both an account and a new one

    ids = []
    for name in ("a", "b"):
        r = await client.post("/api/v1/bots", json={**base, "name": name, "start": True})
        assert r.status_code == 201 and r.json()["desired"] == "running"
        ids.append(r.json()["id"])
    r = await client.post("/api/v1/bots/stop-all", json={"flatten": False})
    assert r.json() == {"stopped": 2, "closed": []}
    for bot_id in ids:
        assert (await client.get(f"/api/v1/bots/{bot_id}")).json()["desired"] == "stopped"


async def test_supervisor_backs_off_when_a_bot_keeps_failing(env, monkeypatch):
    """A bot that dies at once while it should still run (the platform failed, e.g. the
    database is unreachable) is retried after a growing pause, not every few seconds."""
    starts = []

    async def broken_run(self, restart=False):
        starts.append(restart)

    monkeypatch.setattr(BotHost, "run", broken_run)
    bot_id = await _bot(env)
    sup = Supervisor(_ctx(env))
    await sup.reconcile()
    await _wait(lambda: asyncio.sleep(0, result=bot_id not in sup.hosts))
    await sup.reconcile()
    assert starts == [True]  # not restarted yet
    _retry_at, pause = sup._backoff[bot_id]
    assert pause == 5.0
    sup._backoff[bot_id] = (0.0, pause)  # time passes
    await sup.reconcile()
    await _wait(lambda: asyncio.sleep(0, result=bot_id not in sup.hosts))
    assert starts == [True, False] and sup._backoff[bot_id][1] == 10.0
