"""Phase 4a: market sessions, extended hours, size-limited fills, guards, regulatory fees."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tests.broker_helpers import CFG, Env, quote
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.fees import FeeSchedule
from voidtrader.broker.matching import MarketState, OrderTerms
from voidtrader.broker.models import Liquidity, OrderStatus, OrderType, Side, TimeInForce
from voidtrader.broker.oms import price_guard
from voidtrader.marketdata.types import Quote, Trade
from voidtrader.markets.calendar import NEW_YORK
from voidtrader.refdata.models import AssetClass

D = Decimal


def ny(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=NEW_YORK).astimezone(UTC)


async def fills_of(env: Env, order_id):
    from sqlalchemy import select

    from voidtrader.broker.models import Fill

    async with env.maker() as s:
        return (
            (await s.execute(select(Fill).where(Fill.order_id == order_id).order_by(Fill.ts)))
            .scalars()
            .all()
        )


# --------------------------------------------------------------------------- size-limited fills


async def test_market_order_fills_in_pieces_limited_by_displayed_size(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101", size="1")
    order = await env.place(btc, Side.BUY, qty="2.5")
    assert order.status is OrderStatus.PARTIALLY_FILLED and order.filled_qty == D(1)

    # A trade on the same quote must not re-use the 1 BTC already taken from it.
    await env.tick(btc, Trade("BTC-USD", env.clock.now(), D("101"), D("0.2")))
    assert (await env.order(order.id)).filled_qty == D(1)

    env.clock.advance(timedelta(seconds=1))
    await env.tick(btc, Quote("BTC-USD", env.clock.now(), D(101), D(1), D(102), D(1)))
    env.clock.advance(timedelta(seconds=1))
    await env.tick(btc, Quote("BTC-USD", env.clock.now(), D(102), D(1), D(103), D(5)))
    order = await env.order(order.id)
    assert order.status is OrderStatus.FILLED
    assert [(f.qty, f.price) for f in await fills_of(env, order.id)] == [
        (D(1), D(101)),
        (D(1), D(102)),
        (D("0.5"), D(103)),
    ]
    assert order.avg_fill_price == D("101.8")  # (101 + 102 + 51.5) / 2.5


async def test_fok_cancels_when_not_enough_size_and_ioc_fills_what_it_can(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101", size="0.4")
    fok = await env.place(
        btc, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D(101), tif=TimeInForce.FOK
    )
    assert fok.status is OrderStatus.CANCELED and "only 0.4 available" in fok.reject_reason
    assert await fills_of(env, fok.id) == []

    ioc = await env.place(
        btc, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D(101), tif=TimeInForce.IOC
    )
    assert ioc.status is OrderStatus.CANCELED and ioc.filled_qty == D("0.4")
    assert "rest was canceled" in ioc.reject_reason


async def test_resting_limit_fills_only_the_size_that_traded_through(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101", size="5")
    order = await env.place(
        btc, Side.BUY, OrderType.LIMIT, qty="3", limit_price=D(99), tif=TimeInForce.GTC
    )
    await env.tick(btc, Trade("BTC-USD", env.clock.now(), D("98.5"), D("1.25")))
    order = await env.order(order.id)
    assert order.status is OrderStatus.PARTIALLY_FILLED and order.filled_qty == D("1.25")
    fill = (await fills_of(env, order.id))[0]
    assert fill.liquidity is Liquidity.MAKER and fill.price == D(99)


async def test_stock_fills_round_down_to_whole_shares(env):
    env.clock.set(ny(2026, 12, 1, 10))
    aapl = await env.inst("AAPL")
    env.set_quote(aapl, "200", "200.01")
    snap = env.snaps[aapl.id]
    snap.ask_size = D("2.7")  # odd displayed size
    order = await env.place(aapl, Side.BUY, qty="5")
    assert order.filled_qty == D(2)  # never a fraction of a share


# --------------------------------------------------------------------------- sessions


async def test_market_order_placed_on_weekend_waits_for_the_open(env):
    env.clock.set(ny(2026, 12, 5, 11))  # Saturday
    aapl = await env.inst("AAPL")
    env.set_quote(aapl, "199.5", "200.5", age=3600 * 20)  # Friday's stale, wide quote
    order = await env.place(aapl, Side.BUY, qty="1")  # accepted (queued), not rejected
    assert order.status is OrderStatus.NEW

    env.clock.set(ny(2026, 12, 7, 9, 29))  # Monday pre-market: still not regular hours
    await env.tick(aapl, Quote("AAPL", env.clock.now(), D(201), D(100), D("201.02"), D(100)))
    env.engine.check_timers()
    await env.drain()
    assert (await env.order(order.id)).status is OrderStatus.NEW

    env.clock.set(
        ny(
            2026,
            12,
            7,
            9,
            30,
        )
        + timedelta(seconds=2)
    )
    env.engine.check_timers()  # no timeout: it only became tradable 2s ago
    await env.drain()
    await env.tick(aapl, Quote("AAPL", env.clock.now(), D(201), D(100), D("201.03"), D(100)))
    order = await env.order(order.id)
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D("201.03")


async def test_extended_hours_limit_trades_after_the_close_regular_one_waits(env):
    env.clock.set(ny(2026, 12, 1, 17))  # after-hours
    aapl = await env.inst("AAPL")
    env.set_quote(aapl, "200", "200.05", size="100")
    ext = await env.place(
        aapl, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D("200.10"), extended_hours=True
    )
    regular = await env.place(aapl, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D("200.10"))
    assert ext.status is OrderStatus.FILLED  # marketable and allowed after hours
    assert regular.status is OrderStatus.NEW  # waits for the regular session
    assert regular.expires_at == ny(2026, 12, 2, 16)  # next day's regular close


async def test_extended_hours_day_order_expires_at_20_00(env):
    env.clock.set(ny(2026, 12, 1, 17))
    aapl = await env.inst("AAPL")
    env.set_quote(aapl, "200", "200.05")
    order = await env.place(
        aapl, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D("150"), extended_hours=True
    )
    assert order.expires_at == ny(2026, 12, 1, 20)
    env.clock.set(ny(2026, 12, 1, 20))
    env.engine.check_timers()
    await env.drain()
    assert (await env.order(order.id)).status is OrderStatus.EXPIRED


async def test_extended_hours_requires_a_limit_order(env):
    env.clock.set(ny(2026, 12, 1, 10))
    aapl = await env.inst("AAPL")
    env.set_quote(aapl, "200", "200.05")
    with pytest.raises(oms.OrderRejected, match="must be limit orders"):
        await env.place(aapl, Side.BUY, qty="1", extended_hours=True)


async def test_ioc_while_market_closed_is_canceled(env):
    env.clock.set(ny(2026, 12, 5, 11))  # Saturday
    aapl = await env.inst("AAPL")
    env.set_quote(aapl, "200", "200.05")
    order = await env.place(
        aapl, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D(201), tif=TimeInForce.IOC
    )
    assert order.status is OrderStatus.CANCELED and "market is closed" in order.reject_reason


# --------------------------------------------------------------------------- guards & fees


@pytest.mark.parametrize(
    ("side", "type_", "limit", "stop", "message"),
    [
        (Side.BUY, OrderType.LIMIT, "111", None, "above the ask"),  # > 10% through
        (Side.SELL, OrderType.LIMIT, "89", None, "below the bid"),
        (Side.BUY, OrderType.STOP, None, "100", "buy stop must be above the ask"),
        (Side.SELL, OrderType.STOP, None, "99.99", "sell stop must be below the bid"),
        (Side.BUY, OrderType.LIMIT, "109", None, None),  # within the collar: fine
        (Side.SELL, OrderType.STOP_LIMIT, "94", "95", None),
    ],
)
def test_price_guards(side, type_, limit, stop, message):
    q = quote("99.99", "100.00")
    reason = price_guard(
        side, type_, D(limit) if limit else None, D(stop) if stop else None, q, CFG
    )
    assert (reason is None) if message is None else (message in reason)


def test_regulatory_fees_on_stock_sales_only():
    fees = FeeSchedule(sec_fee_per_million=D("27.80"))
    # 1,000 shares at $200: SEC 200,000 x 27.80/1M = 5.56; TAF 1000 x 0.000166 = 0.166 → 0.17
    assert fees.regulatory_fees(AssetClass.EQUITY, Side.SELL, D(200_000), D(1000)) == D("5.73")
    assert fees.regulatory_fees(AssetClass.EQUITY, Side.BUY, D(200_000), D(1000)) == 0
    assert fees.regulatory_fees(AssetClass.CRYPTO, Side.SELL, D(200_000), D(1000)) == 0
    # TAF is capped per trade.
    assert fees.regulatory_fees(AssetClass.EQUITY, Side.SELL, D(1), D(10**8)) == D("8.31")
    assert fees.commission(AssetClass.EQUITY, D(200_000), D(1000), Liquidity.TAKER, Side.SELL) == D(
        "5.73"
    )


def test_full_fill_model_ignores_size():
    from voidtrader.broker.matching import available_size, evaluate

    m = MarketState(D(100), D(101), ask_size=D("0.1"))
    d = evaluate(OrderTerms(Side.BUY, OrderType.MARKET), m, resting=False)
    assert available_size(OrderTerms(Side.BUY, OrderType.MARKET), d, m) == D("0.1")
    assert BrokerConfig(fill_model="full").fill_model == "full"


async def test_marketable_limit_does_not_fill_against_a_stale_quote(env):
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "101", age=600)  # feed has been quiet for 10 minutes
    order = await env.place(
        btc, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D(102), tif=TimeInForce.GTC
    )
    assert order.status is OrderStatus.NEW  # rests instead of filling at a dead price
    env.clock.advance(timedelta(seconds=1))
    await env.tick(btc, Quote("BTC-USD", env.clock.now(), D(100), D(1), D("100.5"), D(1)))
    order = await env.order(order.id)
    assert order.status is OrderStatus.FILLED and order.avg_fill_price == D(102)  # maker at limit
