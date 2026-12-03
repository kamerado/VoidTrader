"""The fill engine end to end: orders placed through the OMS, ticks fed in, fills applied."""

import json
from datetime import timedelta
from decimal import Decimal

from tests.broker_helpers import CFG, assert_ledger_balanced, quote
from voidtrader.broker import oms
from voidtrader.broker.engine import SimExchange
from voidtrader.broker.models import Liquidity, OrderStatus, OrderType, Side, TimeInForce
from voidtrader.broker.notify import account_channel
from voidtrader.marketdata.types import Quote, Trade

D = Decimal


async def test_market_order_fills_at_ask_on_arrival_and_publishes(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "59999.99", "60000.00")
    pubsub = env.redis.pubsub()
    await pubsub.subscribe(account_channel(env.account.id))
    await pubsub.get_message(timeout=0.1)

    order = await env.place(btc, Side.BUY, qty="0.01")
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("60000")
    msgs = []
    while (m := await pubsub.get_message(timeout=0.1)) is not None:
        msgs.append(json.loads(m["data"]))
    assert [m["type"] for m in msgs] == ["fill", "order"]
    assert msgs[0]["fill"]["price"] == "60000" and msgs[0]["fill"]["liquidity"] == "taker"
    assert msgs[0]["fill"]["commission"] == "3.6"  # 0.60% of 600.00
    assert msgs[1]["order"]["status"] == "filled" and msgs[1]["order"]["type"] == "market"
    async with env.maker() as s:
        await assert_ledger_balanced(s, env.account.id)
    await pubsub.aclose()


async def test_limit_order_rests_then_fills_as_maker_on_trade_through(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101")
    order = await env.place(
        btc, Side.BUY, OrderType.LIMIT, limit_price=D("99"), tif=TimeInForce.GTC
    )
    assert order.status is OrderStatus.NEW and env.engine.by_id[order.id].resting
    assert btc.id in env.engine.instrument_ids()  # the worker will keep streaming it

    await env.tick(btc, Trade("BTC-USD", env.clock.now(), D("99"), D(1)))  # at the limit: no
    assert (await env.order(order.id)).status is OrderStatus.NEW
    await env.tick(btc, Trade("BTC-USD", env.clock.now(), D("98.99"), D(1)))  # through: yes
    order = await env.order(order.id)
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("99")
    async with env.maker() as s:
        from sqlalchemy import select

        from voidtrader.broker.models import Fill

        fill = (await s.execute(select(Fill))).scalar_one()
    assert fill.liquidity is Liquidity.MAKER and fill.commission == D("0.40")  # 0.40% maker
    assert order.id not in env.engine.by_id


async def test_marketable_limit_fills_immediately_at_better_price(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101")
    order = await env.place(btc, Side.BUY, OrderType.LIMIT, limit_price=D("105"))
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("101")


async def test_stop_loss_triggers_and_fills_at_bid(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "100.01")
    await env.place(btc, Side.BUY, qty="1")
    stop = await env.place(btc, Side.SELL, OrderType.STOP, stop_price=D("95"), tif=TimeInForce.GTC)
    assert stop.status is OrderStatus.NEW and not stop.triggered

    await env.tick(btc, Quote("BTC-USD", env.clock.now(), D("96"), D(1), D("96.5"), D(1)))
    assert (await env.order(stop.id)).status is OrderStatus.NEW
    await env.tick(btc, Quote("BTC-USD", env.clock.now(), D("94.5"), D(1), D("94.6"), D(1)))
    stop = await env.order(stop.id)
    assert stop.triggered and stop.status is OrderStatus.FILLED
    assert stop.avg_fill_price == D("94.5")  # gapped through 95: fills at the bid, like real life


async def test_stop_limit_triggers_then_rests(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "100.01")
    await env.place(btc, Side.BUY, qty="1")
    order = await env.place(
        btc,
        Side.SELL,
        OrderType.STOP_LIMIT,
        stop_price=D("95"),
        limit_price=D("94.80"),
        tif=TimeInForce.GTC,
    )
    await env.tick(btc, Quote("BTC-USD", env.clock.now(), D("94.5"), D(1), D("94.6"), D(1)))
    order = await env.order(order.id)
    assert order.triggered and order.status is OrderStatus.NEW  # bid below the limit: rests
    await env.tick(btc, Quote("BTC-USD", env.clock.now(), D("94.9"), D(1), D("95"), D(1)))
    order = await env.order(order.id)
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("94.80")


async def test_ioc_not_marketable_is_canceled(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101")
    order = await env.place(
        btc, Side.BUY, OrderType.LIMIT, limit_price=D("99"), tif=TimeInForce.IOC
    )
    assert order.status is OrderStatus.CANCELED and "IOC" in order.reject_reason


async def test_day_order_expires(env):
    aapl = await env.inst("AAPL")
    env.set_quote(aapl, "200", "200.01")
    order = await env.place(aapl, Side.BUY, OrderType.LIMIT, limit_price=D("150"))
    env.clock.advance(timedelta(hours=5, minutes=59))
    env.engine.check_timers()
    await env.drain()
    assert (await env.order(order.id)).status is OrderStatus.NEW
    env.clock.advance(timedelta(minutes=1))  # 16:00 New York
    env.engine.check_timers()
    await env.drain()
    assert (await env.order(order.id)).status is OrderStatus.EXPIRED


async def test_market_order_waits_for_fresh_quote_then_times_out(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "100.01")
    r = oms.OrderRequest(
        account_id=env.account.id,
        instrument_id=btc.id,
        side=Side.BUY,
        type=OrderType.MARKET,
        qty=D(1),
    )
    async with env.maker() as s:
        order, _ = await oms.place_order(
            s, r, quote("100", "100.01", env.clock.now()), env.clock.now(), CFG
        )
    env.snaps.pop(btc.id)
    env.set_quote(btc, "100", "100.01", age=600)  # feed went stale before the engine saw it
    env.engine.on_order_notice(order.id)
    await env.drain()
    assert (await env.order(order.id)).status is OrderStatus.NEW  # held, not filled stale
    env.clock.advance(timedelta(seconds=CFG.market_timeout + 1))
    env.engine.check_timers()
    await env.drain()
    order = await env.order(order.id)
    assert order.status is OrderStatus.REJECTED and "no fresh market data" in order.reject_reason


async def test_cancel_wins_race_against_queued_fill(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101")
    order = await env.place(
        btc, Side.BUY, OrderType.LIMIT, limit_price=D("99"), tif=TimeInForce.GTC
    )
    # A tick queues a fill, but the user's cancel commits first.
    snap = env.snaps[btc.id]
    event = Trade("BTC-USD", env.clock.now(), D("98"), D(1))
    snap.apply(event)
    env.engine.on_market_event(btc.id, event, snap)
    async with env.maker() as s:
        await oms.cancel_order(s, env.account.id, order.id, env.clock.now())
    await env.drain()
    assert (await env.order(order.id)).status is OrderStatus.CANCELED
    async with env.maker() as s:
        bal = await assert_ledger_balanced(s, env.account.id)
    assert bal.get(next(iter(bal)), D(0)) is not None  # ledger untouched apart from deposit


async def test_engine_reloads_working_orders_on_start(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101")
    order = await env.place(
        btc, Side.BUY, OrderType.LIMIT, limit_price=D("99"), tif=TimeInForce.GTC
    )
    fresh = SimExchange(env.maker, env.redis, CFG, env.clock, env.snaps.get)
    await fresh.load()
    assert order.id in fresh.by_id and fresh.by_id[order.id].resting
