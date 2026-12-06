"""Backtest-vs-live consistency check (Phase 6c): the replay's warm-up and starting
positions, matching live and backtest orders, and the check through the API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select, update

from tests.broker_helpers import T0
from tests.test_backtest_api import wait_done
from tests.test_optimize import NOW, WalkSource, day
from voidtrader.backtest.data import BarCache
from voidtrader.backtest.engine import Backtester, BacktestSettings
from voidtrader.backtest.metrics import compute
from voidtrader.backtest.models import BacktestRun
from voidtrader.backtest.runner import report_path
from voidtrader.bots.consistency import (
    Run,
    by_order,
    compare,
    cost_bps,
    fills_pnl,
    gaps,
    match,
)
from voidtrader.bots.models import Bot, BotOrder, BotRun
from voidtrader.broker.models import (
    Fill,
    LedgerEntry,
    Liquidity,
    Order,
    OrderStatus,
    OrderType,
    Side,
    TimeInForce,
)
from voidtrader.core.clock import SimClock
from voidtrader.marketdata.sources import SourceRegistry
from voidtrader.refdata.models import Instrument
from voidtrader.sdk import Bar, Strategy

D = Decimal
H = timedelta(hours=1)


# --------------------------------------------------------------------------- the replay


class Holder(Strategy):
    """Counts warm-up bars, sells what it holds at the start, then buys once."""

    def initialize(self) -> None:
        self.add_instrument("BTC-USD")
        self.subscribe_bars("BTC-USD", "1h")
        self.warm = 0
        self.live = 0
        self.ignored: list[str] = []
        self.history_at_start = 0

    def on_start(self) -> None:
        self.history_at_start = len(self.history("BTC-USD", 1000))
        self.start_qty = self.portfolio.position("BTC-USD").qty

    def on_bar(self, bar: Bar) -> None:
        if self.is_warming_up:
            self.warm += 1
            o = self.orders.buy("BTC-USD", 1)
            assert o is not None and o.status == "rejected"
            self.ignored.append(o.reason or "")
            self.log.info("not logged while warming up")
            return
        self.live += 1
        pos = self.portfolio.position("BTC-USD")
        if self.live == 1 and pos.is_long:
            self.orders.close_position("BTC-USD")
        elif self.live == 3:
            self.orders.buy("BTC-USD", 0.5)


async def test_replay_warms_up_and_starts_from_held_positions(tmp_path) -> None:
    cache = BarCache(tmp_path, SourceRegistry([WalkSource()]), SimClock(NOW))
    settings = BacktestSettings(
        start=day("2026-10-05"),
        end=day("2026-10-06"),
        cash=D(100_000),  # book value: 90,000 cash + 2 BTC that cost 10,000
        benchmark=None,
        warmup_bars=10,
        initial_positions=(("BTC-USD", D(2), D(10_000)), ("ETH-USD", D(1), D(0))),
    )
    strategy = Holder()
    bt = Backtester(strategy, settings, cache)
    result = await bt.run()

    assert strategy.warm == 10 and strategy.history_at_start == 10
    assert set(strategy.ignored) == {"orders are ignored while the bot warms up"}
    assert strategy.start_qty == 2
    assert not any("warming up" in msg for _, _, msg in result.logs)
    assert result.equity[0][0] > settings.start  # the curve starts with the period
    sells = [f for f in result.fills if f.side == "sell"]
    assert sells and sells[0].qty == 2 and sells[0].realized_pnl is not None
    assert sells[0].realized_pnl == sells[0].qty * sells[0].price - 10_000 - sells[0].commission
    assert any("ETH-USD" in w and "left out" in w for w in result.warnings)
    # The held position becomes a round trip that started with the period.
    trades = compute(result)["trades"]
    assert trades[0].entry_ts == settings.start and trades[0].entry_price == 5000
    assert trades[0].exit_ts is not None


class Ender(Strategy):
    """Records which bars close in the run and buys on the 10:35 close."""

    def initialize(self) -> None:
        self.add_instrument("BTC-USD")
        self.subscribe_bars("BTC-USD", "1m")
        self.ends: list[datetime] = []

    def on_bar(self, bar: Bar) -> None:
        self.ends.append(bar.end)
        if bar.end.minute == 35:
            self.orders.buy("BTC-USD", 0.1)


async def test_a_run_starting_mid_bar_and_ending_after_a_close(tmp_path) -> None:
    """A live bot started at 10:30:20 trades on the bar closing at 10:31; one stopped at
    10:35:30 got its 10:35 order filled a moment later. The replay does the same."""
    cache = BarCache(tmp_path, SourceRegistry([WalkSource()]), SimClock(NOW))
    start = datetime(2026, 10, 5, 10, 30, 20, tzinfo=UTC)
    settings = BacktestSettings(
        start=start, end=start + timedelta(minutes=5, seconds=10), benchmark=None
    )
    strategy = Ender()
    result = await Backtester(strategy, settings, cache).run()
    assert [e.minute for e in strategy.ends] == [31, 32, 33, 34, 35]
    at_close = datetime(2026, 10, 5, 10, 35, tzinfo=UTC)
    assert len(result.fills) == 1 and result.fills[0].ts == at_close
    # The equity curve ends after that fill, with its fee in it.
    assert result.equity[-1][0] > at_close and result.equity[-1][1] < 100_000
    assert len(result.exposure) == len(result.equity)


# --------------------------------------------------------------------------- comparison


def _f(oid: str, minute: float, side: str = "buy", qty: float = 1.0, price: float = 100.0):
    return {
        "order_id": oid,
        "ts": T0 + timedelta(minutes=minute),
        "symbol": "BTC-USD",
        "side": side,
        "qty": qty,
        "price": price,
        "commission": 0.1,
        "tag": None,
    }


def _run(start: datetime, stop: datetime) -> Run:
    return Run(start, stop, "", None, {}, 0, False)


def test_gaps_between_runs() -> None:
    runs = [_run(T0, T0 + H), _run(T0 + 2 * H, T0 + 3 * H), _run(T0 + 2.5 * H, T0 + 4 * H)]
    assert gaps(runs, T0, T0 + 5 * H) == [(T0 + H, T0 + 2 * H), (T0 + 4 * H, T0 + 5 * H)]
    assert gaps(runs, T0 + 2 * H, T0 + 3.5 * H) == []
    assert gaps([], T0, T0 + H) == [(T0, T0 + H)]


def test_orders_combine_fills_and_match_by_time() -> None:
    orders = by_order([_f("a", 0, qty=1, price=100), _f("a", 0.1, qty=3, price=104)])
    assert len(orders) == 1 and orders[0].qty == 4 and orders[0].price == 103
    assert orders[0].fills == 2 and orders[0].ts == T0

    live = by_order([_f("l1", 0), _f("l2", 30), _f("l3", 61, "sell")])
    replay = by_order([_f("r1", 0.5), _f("r2", 29), _f("r3", 61), _f("r4", 200)])
    pairs = match(live, replay, timedelta(minutes=5))
    got = [(a.order_id if a else None, b.order_id if b else None) for a, b in pairs]
    # l3 is a sell and r3 a buy: different sides never match.
    assert got == [("l1", "r1"), ("l2", "r2"), ("l3", None), (None, "r3"), (None, "r4")]


def test_price_differences_and_pnl() -> None:
    assert round(cost_bps("buy", 100.1, 100), 6) == 10  # paid more: worse
    assert round(cost_bps("sell", 100.1, 100), 6) == -10  # sold higher: better
    orders = by_order([_f("a", 0, "buy", 2, 100), _f("b", 1, "sell", 1, 110)])
    # -200 - 0.1 + 110 - 0.1 + 1 held at 120
    assert round(fills_pnl(orders, {"BTC-USD": 120}, {}), 6) == 29.8


def _compare(live, replay, off=(), spread=2.0):
    return compare(
        live,
        replay,
        window=timedelta(minutes=3),
        off=list(off),
        tolerance_bps=25,
        spread_bps=spread,
        marks={"BTC-USD": 100},
        mult={},
    )


def test_compare_verdicts() -> None:
    replay = [_f("r1", 0), _f("r2", 60, "sell"), _f("r3", 120), _f("r4", 180, "sell")]
    live = [_f("l1", 0.1, price=100.05), _f("l2", 60.1, "sell", price=99.95)]
    live += [_f("l3", 120.1, price=100.05), _f("l4", 180.1, "sell", price=99.95)]
    out = _compare(live, replay)
    s = out["summary"]
    assert out["verdict"] == "consistent" and s["matched"] == 4 and s["match_rate"] == 1
    assert s["price_diff_bps"]["mean"] == 5 and s["suggested_spread_bps"] == 12
    assert any("12 bp" in r for r in out["reasons"])
    assert [r["status"] for r in out["rows"]] == ["matched"] * 4
    assert out["rows"][0]["time_diff_s"] == 6 and out["rows"][0]["ok"]

    # A missing live order, a bad fill and a different quantity.
    live2 = [live[0], _f("l2", 60.1, "sell", price=99), _f("l3", 120.1, qty=2)]
    out = _compare(live2, replay)
    s = out["summary"]
    assert out["verdict"] == "different"
    assert (s["backtest_only"], s["outside_tolerance"], s["qty_mismatches"]) == (1, 1, 1)
    assert any("filled in the backtest but not live" in r for r in out["reasons"])

    # The backtest order fell in a stretch when the live bot was off: not a difference.
    off = [(T0 + timedelta(minutes=170), T0 + timedelta(minutes=179))]
    out = _compare(live[:3], replay, off=off)
    assert out["verdict"] == "consistent" and out["summary"]["bot_off"] == 1
    assert out["rows"][-1]["status"] == "bot_off"
    assert out["summary"]["backtest_pnl_bot_on"] != out["summary"]["backtest_pnl"]

    assert _compare([], [])["verdict"] == "no_trades"
    # One extra live order out of many: close, not identical.
    many_r = [_f(f"r{i}", i * 10, "buy" if i % 2 == 0 else "sell") for i in range(20)]
    many_l = [{**f, "order_id": "l" + f["order_id"]} for f in many_r] + [_f("x", 205)]
    assert _compare(many_l, many_r)["verdict"] == "close"


# --------------------------------------------------------------------------- the API

FLIP = """
from voidtrader.sdk import Bar, Strategy


class Flip(Strategy):
    hold: int = 3

    def initialize(self):
        self.add_instrument("BTC-USD")
        self.subscribe_bars("BTC-USD", "1m")
        self.n = 0

    def on_bar(self, bar: Bar):
        self.n += 1
        if self.n % (2 * self.hold) == 1:
            self.orders.buy("BTC-USD", 0.5, tag="in")
        elif self.n % (2 * self.hold) == 1 + self.hold:
            self.orders.close_position("BTC-USD", tag="out")
"""


async def _make_bot(client) -> dict:
    r = await client.post("/api/v1/strategies", json={"name": "flip", "code": FLIP})
    sid = r.json()["id"]
    body = {"name": "Flipper", "strategy_id": sid, "new_account": {"cash": 10_000}}
    r = await client.post("/api/v1/bots", json={**body, "warmup_bars": 0})
    assert r.status_code == 201, r.text
    return r.json()


async def _add_live_fills(client, bot: dict, fills: list[dict], bump_bps: float) -> None:
    """Record fills as if the live bot had made them, ``bump_bps`` worse than ``fills``."""
    async with client.app.state.sessionmaker() as s:
        btc = (await s.execute(select(Instrument).where(Instrument.symbol == "BTC-USD"))).scalar()
        for i, f in enumerate(fills):
            side = Side(f["side"])
            sign = 1 if side is Side.BUY else -1
            price = D(str(round(f["price"] * (1 + sign * bump_bps / 10_000), 2)))
            ts = datetime.fromisoformat(f["ts"]) + timedelta(seconds=4)
            order = Order(
                client_order_id=f"live-{i}",
                account_id=bot["account_id"],
                instrument_id=btc.id,
                side=side,
                type=OrderType.MARKET,
                tif=TimeInForce.GTC,
                qty=D(str(f["qty"])),
                status=OrderStatus.FILLED,
                filled_qty=D(str(f["qty"])),
                source="bot",
            )
            s.add(order)
            await s.flush()
            s.add(BotOrder(order_id=order.id, bot_id=bot["id"], tag=f["tag"]))
            s.add(
                Fill(
                    order_id=order.id,
                    account_id=bot["account_id"],
                    instrument_id=btc.id,
                    ts=ts,
                    side=side,
                    qty=D(str(f["qty"])),
                    price=price,
                    notional=price * D(str(f["qty"])),
                    commission=D(str(f["commission"])),
                    liquidity=Liquidity.TAKER,
                )
            )
        await s.commit()


async def _check(client, bot_id: str, **body) -> dict:
    r = await client.post(f"/api/v1/bots/{bot_id}/checks", json=body)
    assert r.status_code == 201, r.text
    run = await wait_done(client, r.json()["id"], timeout=60)
    assert run["status"] == "done", run["error"]
    report = (await client.get(f"/api/v1/backtests/{run['id']}/report")).json()
    return {"run": run, "report": report, "c": report["consistency"]}


async def test_check_through_the_api(client) -> None:
    bot = await _make_bot(client)
    r = await client.post(f"/api/v1/bots/{bot['id']}/checks", json={})
    assert r.status_code == 400 and "hasn't run live yet" in r.json()["detail"]

    # The bot "ran" from 3 hours ago until 1 hour ago (its account existed before).
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start, end = now - 3 * H, now - H
    async with client.app.state.sessionmaker() as s:
        await s.execute(
            update(LedgerEntry)
            .where(LedgerEntry.account_id == bot["account_id"])
            .values(ts=start - H)
        )
        row = await s.get(Bot, bot["id"])
        s.add(
            BotRun(
                bot_id=bot["id"], started_at=start, stopped_at=end, code=row.code,
                class_name="Flip", params={"hold": 3}, warmup_bars=0, extended_hours=False,
            )
        )  # fmt: skip
        await s.commit()

    # Nothing filled live yet: every backtest order is a difference.
    first = await _check(client, bot["id"])
    c = first["c"]
    n = c["summary"]["backtest_orders"]
    assert n >= 30 and c["summary"]["live_orders"] == 0 and c["verdict"] == "different"
    assert first["run"]["kind"] == "replay" and first["run"]["bot_id"] == bot["id"]
    assert first["run"]["settings"]["start"] == start.isoformat()
    assert first["run"]["summary"]["verdict"] == "different"
    assert {r["status"] for r in c["rows"]} == {"backtest_only"}

    # The live bot made the same trades, 3 bp worse each: consistent.
    await _add_live_fills(client, bot, first["report"]["fills"], bump_bps=3)
    second = await _check(client, bot["id"], tolerance_bps=10)
    c = second["c"]
    assert c["verdict"] == "consistent", c["reasons"]
    assert c["summary"]["matched"] == n and 2.5 < c["summary"]["price_diff_bps"]["mean"] < 3.5
    assert c["summary"]["live_pnl"] < c["summary"]["backtest_pnl"]
    assert c["rows"][0]["time_diff_s"] == 4 and c["rows"][0]["tag"] == "in"

    # A stricter tolerance flags every fill.
    strict = await _check(client, bot["id"], tolerance_bps=1)
    assert strict["c"]["summary"]["outside_tolerance"] == n
    assert strict["c"]["verdict"] == "different"

    # The bot was off for part of the time: its live fills there go, and the backtest's
    # orders in that stretch are explained rather than counted.
    gap = (start + H, start + 1.5 * H)
    async with client.app.state.sessionmaker() as s:
        run = (await s.execute(select(BotRun))).scalar_one()
        run.stopped_at = gap[0]
        s.add(
            BotRun(
                bot_id=bot["id"], started_at=gap[1], stopped_at=end, code=run.code,
                class_name="Flip", params={"hold": 3}, warmup_bars=0, extended_hours=False,
            )
        )  # fmt: skip
        ids = [
            f.order_id
            for f in (await s.execute(select(Fill))).scalars()
            if gap[0] <= f.ts <= gap[1] + timedelta(minutes=3)
        ]
        await s.execute(delete(Fill).where(Fill.order_id.in_(ids)))
        await s.commit()
    third = await _check(client, bot["id"], start=start.isoformat(), end=end.isoformat())
    c = third["c"]
    assert c["summary"]["bot_off"] >= 5 and c["verdict"] in ("consistent", "close")
    assert len(c["gaps"]) == 1 and any("wasn't running" in note for note in c["notes"])

    checks = (await client.get(f"/api/v1/bots/{bot['id']}/checks")).json()
    assert len(checks) == 4 and checks[0]["id"] == third["run"]["id"]
    assert (await client.get("/api/v1/backtests")).json() == []  # not with the backtests

    # A longer period is cut to when the bot was running.
    wide = await _check(
        client, bot["id"], start=(now - timedelta(days=60)).isoformat(), end=now.isoformat()
    )
    assert wide["run"]["settings"]["start"] == start.isoformat()
    assert wide["run"]["settings"]["end"] == end.isoformat()
    r = await client.post(
        f"/api/v1/bots/{bot['id']}/checks",
        json={"start": (now - 30 * H).isoformat(), "end": (now - 20 * H).isoformat()},
    )
    assert r.status_code == 400 and "wasn't running" in r.json()["detail"]

    async with client.app.state.sessionmaker() as s:  # an old run, 40 days ago
        s.add(
            BotRun(
                bot_id=bot["id"], started_at=now - timedelta(days=40),
                stopped_at=now - timedelta(days=39), code=FLIP, class_name="Flip", params={},
                warmup_bars=0, extended_hours=False,
            )
        )  # fmt: skip
        await s.commit()
    r = await client.post(
        f"/api/v1/bots/{bot['id']}/checks",
        json={"start": (now - timedelta(days=41)).isoformat(), "end": now.isoformat()},
    )
    assert r.status_code == 400 and "at most 31 days" in r.json()["detail"]

    # Deleting the bot deletes its checks and their reports.
    data_dir = client.app.state.settings.data_dir
    assert report_path(data_dir, third["run"]["id"]).exists()
    assert (await client.delete(f"/api/v1/bots/{bot['id']}")).status_code == 204
    assert not report_path(data_dir, third["run"]["id"]).exists()
    async with client.app.state.sessionmaker() as s:
        assert (await s.execute(select(BacktestRun))).scalars().all() == []


class Rotate(Strategy):
    """Buys SPY on the first bar, then TLT from on_order as soon as SPY has filled."""

    def initialize(self) -> None:
        for sym in ("SPY", "TLT"):
            self.add_instrument(sym)
            self.subscribe_bars(sym, "1d")
        self.sent = False
        self.rejected: list[str] = []

    def on_bar(self, bar: Bar) -> None:
        if not self.sent and bar.symbol == "TLT":
            self.sent = True
            self.orders.buy("SPY", 1)

    def on_order(self, order) -> None:
        if order.symbol == "SPY" and order.status == "filled":
            self.orders.buy("TLT", 1)
        if order.status == "rejected":
            self.rejected.append(order.reason or "")


async def test_handlers_see_every_quote_of_the_moment(tmp_path) -> None:
    """At the open both stocks get a new quote; an order sent when the first one fills must
    not be checked against the other's quote from the day before."""
    cache = BarCache(tmp_path, SourceRegistry([WalkSource()]), SimClock(NOW))
    settings = BacktestSettings(start=day("2026-10-05"), end=day("2026-10-10"), benchmark=None)
    strategy = Rotate()
    result = await Backtester(strategy, settings, cache).run()
    assert strategy.rejected == []
    assert [f.symbol for f in result.fills] == ["SPY", "TLT"]
    assert result.fills[0].ts == result.fills[1].ts  # both at the same opening moment
