"""Phase 4b: trailing stops and order groups (bracket / OCO / OTO)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import or_, select

from tests.broker_helpers import Env, assert_ledger_balanced
from voidtrader.broker import oms
from voidtrader.broker.matching import MarketState, trail_stop_price, trail_update
from voidtrader.broker.models import Order, OrderClass, OrderStatus, OrderType, Side, TimeInForce
from voidtrader.marketdata.types import Quote, Trade

D = Decimal
GTC = TimeInForce.GTC


async def members(env: Env, order: Order) -> list[Order]:
    conds = [Order.parent_id == order.id]
    if order.oco_group:
        conds.append(Order.oco_group == order.oco_group)
    async with env.maker() as s:
        rows = await s.execute(select(Order).where(or_(*conds), Order.id != order.id))
        return sorted(rows.scalars().all(), key=lambda o: o.type.value)


async def quote_tick(env: Env, inst, bid, ask, size="10"):
    env.clock.advance(timedelta(seconds=1))
    await env.tick(inst, Quote(inst.symbol, env.clock.now(), D(bid), D(size), D(ask), D(size)))


async def own_btc(env: Env, qty="1"):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "100", size="100")
    await env.place(btc, Side.BUY, qty=qty)
    return btc


# --------------------------------------------------------------------------- trailing maths


def test_trail_stop_rounds_in_the_safe_direction():
    assert trail_stop_price(Side.SELL, D("100"), None, D("3.333"), D("0.01")) == D("96.66")
    assert trail_stop_price(Side.BUY, D("100"), None, D("3.333"), D("0.01")) == D("103.34")
    assert trail_stop_price(Side.SELL, D("100"), D("2.5"), None, D("0.01")) == D("97.5")


def test_trail_only_moves_in_your_favour():
    m = lambda bid, ask: MarketState(D(bid), D(ask))  # noqa: E731
    assert trail_update(Side.SELL, D(100), None, D(5), D("0.01"), m(110, 111)) == (
        D(110),
        D("104.5"),
    )
    assert trail_update(Side.SELL, D(110), None, D(5), D("0.01"), m(105, 106)) is None
    assert trail_update(Side.BUY, D(100), D(2), None, D("0.01"), m(89, 90)) == (D(90), D(92))
    assert trail_update(Side.BUY, D(90), D(2), None, D("0.01"), m(94, 95)) is None


# --------------------------------------------------------------------------- trailing stops


async def test_trailing_sell_follows_the_bid_then_triggers(env):
    btc = await own_btc(env)
    trail = await env.place(
        btc, Side.SELL, OrderType.TRAILING_STOP, qty="1", trail_percent=D(5), tif=GTC
    )
    assert (trail.hwm, trail.stop_price) == (D(100), D(95))

    await quote_tick(env, btc, "110", "110.01")  # new high → stop 104.5
    await quote_tick(env, btc, "106", "106.01")  # pull-back: stop stays
    o = await env.order(trail.id)
    assert (o.hwm, o.stop_price, o.status) == (D(110), D("104.5"), OrderStatus.NEW)  # saved

    await quote_tick(env, btc, "104.4", "104.41")  # bid through the stop → triggers, sells at bid
    o = await env.order(trail.id)
    assert o.triggered and o.status is OrderStatus.FILLED and o.avg_fill_price == D("104.4")
    async with env.maker() as s:
        await assert_ledger_balanced(s, env.account.id)


async def test_trailing_buy_by_amount_follows_the_ask_down(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "99.99", "100", size="10")
    trail = await env.place(
        btc, Side.BUY, OrderType.TRAILING_STOP, qty="1", trail_amount=D(3), tif=GTC
    )
    assert trail.stop_price == D(103)
    await quote_tick(env, btc, "89.99", "90")
    assert (await env.order(trail.id)).stop_price == D(93)
    await quote_tick(env, btc, "92.99", "93")  # ask back up to the stop → buy
    o = await env.order(trail.id)
    assert o.status is OrderStatus.FILLED and o.avg_fill_price == D(93)


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"trail_percent": D(5), "trail_amount": D(1)}, "exactly one"),
        ({}, "exactly one"),
        ({"trail_percent": D(60)}, "at most 50"),
        ({"trail_amount": D("0.005")}, "multiple of the tick"),
        ({"trail_percent": D(5), "tif": TimeInForce.IOC}, "IOC/FOK"),
    ],
)
async def test_trailing_validation(env, kw, message):
    btc = await own_btc(env)
    with pytest.raises(oms.OrderRejected, match=message):
        await env.place(btc, Side.SELL, OrderType.TRAILING_STOP, qty="1", **kw)


# --------------------------------------------------------------------------- brackets


async def test_bracket_legs_activate_on_fill_and_take_profit_cancels_stop_loss(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "99.99", "100", size="10")
    entry = await env.place(
        btc,
        Side.BUY,
        qty="1",
        order_class=OrderClass.BRACKET,
        take_profit=D(110),
        stop_loss=D(95),
        tif=GTC,
    )
    assert entry.status is OrderStatus.FILLED
    sl, tp = await members(env, entry)  # sorted by type: limit, stop
    tp, sl = (tp, sl) if tp.type is OrderType.LIMIT else (sl, tp)
    assert {tp.status, sl.status} == {OrderStatus.NEW} and tp.qty == sl.qty == D(1)
    assert tp.side is sl.side is Side.SELL and tp.oco_group == sl.oco_group is not None

    await env.tick(btc, Trade("BTC-USD", env.clock.now(), D("110.5"), D(5)))
    tp, sl = await env.order(tp.id), await env.order(sl.id)
    assert tp.status is OrderStatus.FILLED and tp.avg_fill_price == D(110)
    assert sl.status is OrderStatus.CANCELED and "other order filled" in sl.reject_reason
    async with env.maker() as s:
        await assert_ledger_balanced(s, env.account.id)


async def test_bracket_legs_wait_and_die_with_an_unfilled_entry(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "99.99", "100", size="10")
    entry = await env.place(
        btc,
        Side.BUY,
        OrderType.LIMIT,
        qty="1",
        limit_price=D(98),
        order_class=OrderClass.BRACKET,
        take_profit=D(105),
        stop_loss=D(95),
        tif=GTC,
    )
    legs = await members(env, entry)
    assert [leg.status for leg in legs] == [OrderStatus.HELD, OrderStatus.HELD]
    assert legs[0].id not in env.engine.by_id  # held legs are not working

    async with env.maker() as s:
        _, changed = await oms.cancel_order(s, env.account.id, entry.id, env.clock.now())
    assert {o.status for o in changed} == {OrderStatus.CANCELED}
    assert all("entry order canceled" in o.reject_reason for o in changed)


async def test_partially_filled_entry_activates_legs_for_the_filled_size(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "99.99", "100", size="0.4")
    entry = await env.place(
        btc,
        Side.BUY,
        OrderType.LIMIT,
        qty="1",
        limit_price=D(100),
        order_class=OrderClass.BRACKET,
        take_profit=D(105),
        stop_loss=D(95),
        tif=GTC,
    )
    assert entry.filled_qty == D("0.4") and entry.status is OrderStatus.PARTIALLY_FILLED
    assert {leg.status for leg in await members(env, entry)} == {OrderStatus.HELD}
    async with env.maker() as s:
        _, changed = await oms.cancel_order(s, env.account.id, entry.id, env.clock.now())
    assert {(o.status, o.qty) for o in changed} == {(OrderStatus.NEW, D("0.4"))}


async def test_held_leg_can_be_modified_before_the_entry_fills(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "99.99", "100", size="10")
    entry = await env.place(
        btc,
        Side.BUY,
        OrderType.LIMIT,
        qty="1",
        limit_price=D(98),
        order_class=OrderClass.OTO,
        take_profit=D(105),
        tif=GTC,
    )
    (tp,) = await members(env, entry)
    async with env.maker() as s:
        tp = await oms.replace_order(
            s, env.account.id, tp.id, env.clock.now(), env_cfg(), None, limit_price=D(107)
        )
    assert tp.limit_price == D(107) and tp.status is OrderStatus.HELD


def env_cfg():
    from tests.broker_helpers import CFG

    return CFG


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"take_profit": D(99), "stop_loss": D(95)}, "take-profit 99 must be above"),
        ({"take_profit": D(110), "stop_loss": D(101)}, "stop-loss 101 must be below"),
        ({"take_profit": D(110)}, "needs both"),
        ({"take_profit": D(110), "stop_loss": D(95), "tif": TimeInForce.IOC}, "DAY or GTC"),
    ],
)
async def test_bracket_validation(env, kw, message):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "99.99", "100", size="10")
    with pytest.raises(oms.OrderRejected, match=message):
        await env.place(btc, Side.BUY, qty="1", order_class=OrderClass.BRACKET, **kw)


# --------------------------------------------------------------------------- OCO exits


async def test_oco_exit_shares_one_reservation_and_stop_cancels_target(env):
    btc = await own_btc(env)
    tp = await env.place(
        btc,
        Side.SELL,
        OrderType.LIMIT,
        qty="1",
        limit_price=D(120),
        order_class=OrderClass.OCO,
        stop_loss=D(90),
        tif=GTC,
    )
    (sl,) = await members(env, tp)
    assert tp.status is sl.status is OrderStatus.NEW and sl.type is OrderType.STOP

    # Both legs cover the same 1 BTC: nothing else is free to sell.
    with pytest.raises(oms.OrderRejected, match="0 BTC-USD available"):
        await env.place(btc, Side.SELL, OrderType.LIMIT, qty="0.1", limit_price=D(130))

    await quote_tick(env, btc, "89", "89.5")
    sl, tp = await env.order(sl.id), await env.order(tp.id)
    assert sl.status is OrderStatus.FILLED and tp.status is OrderStatus.CANCELED


async def test_canceling_one_oco_leg_cancels_the_other(env):
    btc = await own_btc(env)
    tp = await env.place(
        btc,
        Side.SELL,
        OrderType.LIMIT,
        qty="1",
        limit_price=D(120),
        order_class=OrderClass.OCO,
        stop_loss=D(90),
        tif=GTC,
    )
    async with env.maker() as s:
        _, changed = await oms.cancel_order(s, env.account.id, tp.id, env.clock.now())
    assert [(o.type, o.status) for o in changed] == [(OrderType.STOP, OrderStatus.CANCELED)]


async def test_oco_needs_a_limit_and_a_stop(env):
    btc = await own_btc(env)
    with pytest.raises(oms.OrderRejected, match="limit order"):
        await env.place(btc, Side.SELL, qty="1", order_class=OrderClass.OCO, stop_loss=D(90))
