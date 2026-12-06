"""Phase 4c: margin accounts, short selling, margin calls, financing, day-trading rules."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from tests.broker_helpers import CFG, T0, Env, assert_ledger_balanced, instrument
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker import oms
from voidtrader.broker.execution import apply_fill, lock_account
from voidtrader.broker.margin import day_trade_count, maintenance
from voidtrader.broker.margin_desk import MarginDesk
from voidtrader.broker.models import (
    AccountType,
    Fill,
    LedgerAccount,
    LedgerEntry,
    Liquidity,
    MarginCall,
    MarginCallKind,
    MarginCallStatus,
    Order,
    OrderClass,
    OrderStatus,
    OrderType,
    Position,
    PositionEffect,
    Side,
    TimeInForce,
)
from voidtrader.core.config import Settings
from voidtrader.core.ids import new_id
from voidtrader.refdata.alpaca_assets import parse_assets, sync_alpaca_assets

D = Decimal
GTC = TimeInForce.GTC
REGT_ONLY = replace(CFG, margin=replace(CFG.margin, day_trading="none"))
PDT = replace(CFG, margin=replace(CFG.margin, day_trading="pdt"))


async def use_margin(env: Env, balance: str = "10000", cfg=CFG) -> Env:
    async with env.maker() as s:
        env.account = await acct_svc.create_account(
            s, "Margin", D(balance), T0, type_=AccountType.MARGIN
        )
    env.use_cfg(cfg)
    return env


async def aapl(env: Env, bid="100", ask="100.01", size="100000"):
    inst = await env.inst("AAPL")
    env.set_quote(inst, bid, ask, size=size)
    return inst


async def position(env: Env, symbol: str) -> Position | None:
    async with env.maker() as s:
        inst = await instrument(s, symbol)
        return await s.get(Position, (env.account.id, inst.id))


async def value(env: Env):
    async with env.maker() as s:
        acct = await s.get(type(env.account), env.account.id)
        quotes = {iid: q for iid in env.snaps if (q := env.quote_for(iid))}
        return await acct_svc.value_account(s, acct, quotes, env.cfg)


def desk(env: Env) -> MarginDesk:
    return MarginDesk(
        env.maker, env.redis, env.cfg, env.clock, env.quote_for, env.engine.on_order_notice
    )


async def calls(env: Env) -> list[MarginCall]:
    async with env.maker() as s:
        rows = await s.execute(select(MarginCall).where(MarginCall.account_id == env.account.id))
        return list(rows.scalars())


# --------------------------------------------------------------------------- short selling


async def test_short_sale_then_cover_realizes_the_drop(env):
    await use_margin(env, "100000")
    inst = await aapl(env)
    short = await env.place(inst, Side.SELL, qty="10")
    assert short.status is OrderStatus.FILLED and short.position_effect is PositionEffect.OPEN
    p = await position(env, "AAPL")
    # Sold at the bid; proceeds after the $0.01 TAF are the (negative) cost basis.
    assert (p.qty, p.cost_basis) == (D(-10), D("-999.99"))
    async with env.maker() as s:
        bal = await assert_ledger_balanced(s, env.account.id)
    assert bal[LedgerAccount.CASH] == D("100999.99")

    env.set_quote(inst, "90", "90.01", size="100000")
    cover = await env.place(inst, Side.BUY, qty="10")
    assert cover.position_effect is PositionEffect.CLOSE
    assert await position(env, "AAPL") is None
    async with env.maker() as s:
        fill = (await s.execute(select(Fill).where(Fill.order_id == cover.id))).scalar_one()
        bal = await assert_ledger_balanced(s, env.account.id)
    # Paid 900.10 to buy back what was sold for 999.99 net.
    assert fill.realized_pnl == D("99.89") and fill.day_trade
    assert bal[LedgerAccount.REALIZED_PNL] == D("-99.89")


async def test_cash_accounts_cannot_short(env):
    inst = await aapl(env)
    with pytest.raises(oms.OrderRejected, match="cash accounts cannot sell short"):
        await env.place(inst, Side.SELL, qty="1")


async def test_crypto_and_unborrowable_stocks_cannot_be_shorted(env):
    await use_margin(env)
    btc = await env.inst("BTC-USD")
    env.set_quote(btc, "100", "100.01")
    with pytest.raises(oms.OrderRejected, match="short selling crypto"):
        await env.place(btc, Side.SELL, qty="1")
    async with env.maker() as s:
        (await instrument(s, "AAPL")).shortable = False
        await s.commit()
    inst = await aapl(env)
    with pytest.raises(oms.OrderRejected, match="not available to borrow"):
        await env.place(inst, Side.SELL, qty="1")


async def test_one_order_cannot_flip_a_position(env):
    await use_margin(env, "100000")
    inst = await aapl(env)
    await env.place(inst, Side.BUY, qty="5")
    with pytest.raises(oms.OrderRejected, match="sell 5 to close the position first"):
        await env.place(inst, Side.SELL, qty="10")
    msft = await env.inst("MSFT")
    env.set_quote(msft, "100", "100.01", size="1000")
    await env.place(msft, Side.SELL, qty="5")
    with pytest.raises(oms.OrderRejected, match="buy 5 to cover first"):
        await env.place(msft, Side.BUY, qty="10")


async def test_oco_needs_a_position_to_exit(env):
    await use_margin(env, "100000")
    inst = await aapl(env)
    with pytest.raises(oms.OrderRejected, match="OCO is two exits"):
        await env.place(
            inst,
            Side.SELL,
            OrderType.LIMIT,
            qty="1",
            limit_price=D(110),
            order_class=OrderClass.OCO,
            stop_loss=D(90),
            tif=GTC,
        )


async def test_a_fill_through_zero_closes_then_opens(env):
    """Defensive accounting: if a fill ever crosses zero, it's split correctly."""
    await use_margin(env, "100000")
    inst = await aapl(env)
    await env.place(inst, Side.BUY, qty="5")  # cost 500.05
    async with env.maker() as s:
        acct = await lock_account(s, env.account.id)
        inst = await instrument(s, "AAPL")
        o = Order(
            id=new_id(),
            client_order_id="cross",
            account_id=acct.id,
            instrument_id=inst.id,
            side=Side.SELL,
            type=OrderType.MARKET,
            tif=TimeInForce.DAY,
            qty=D(10),
            status=OrderStatus.NEW,
            filled_qty=D(0),
            instrument=inst,
            created_at=T0,
            updated_at=T0,
        )
        s.add(o)
        fill = await apply_fill(s, acct, o, D(110), Liquidity.TAKER, T0, CFG)
        await s.commit()
        await assert_ledger_balanced(s, env.account.id)
    assert fill.position_effect is PositionEffect.BOTH and fill.realized_pnl == D("49.95")
    p = await position(env, "AAPL")
    assert (p.qty, p.cost_basis) == (D(-5), D("-549.99"))


# --------------------------------------------------------------------------- buying power


async def test_intraday_margin_allows_about_4x(env):
    await use_margin(env, "10000")
    inst = await aapl(env)
    with pytest.raises(oms.OrderRejected, match=r"needs ~10026.00 USD of margin"):
        await env.place(inst, Side.BUY, OrderType.LIMIT, qty="401", limit_price=D("100.01"))
    o = await env.place(inst, Side.BUY, OrderType.LIMIT, qty="399", limit_price=D("100.01"))
    assert o.status is OrderStatus.FILLED
    v = await value(env)
    assert v.cash == D("-29903.99")  # borrowed
    assert v.risk.mode.value == "intraday" and v.equity == D("9996.01")
    assert v.risk.exposure.maintenance == D(9975)  # 25% of 39,900 (marked at the bid)
    assert v.risk.overnight_buying_power == 0  # 2x overnight is exceeded


async def test_regt_only_allows_2x(env):
    await use_margin(env, "10000", REGT_ONLY)
    inst = await aapl(env)
    with pytest.raises(oms.OrderRejected, match="insufficient buying power"):
        await env.place(inst, Side.BUY, OrderType.LIMIT, qty="201", limit_price=D("100.01"))
    o = await env.place(inst, Side.BUY, OrderType.LIMIT, qty="199", limit_price=D("100.01"))
    assert o.status is OrderStatus.FILLED
    assert (await value(env)).risk.mode.value == "regt"


async def test_cash_account_buying_power_is_unchanged(env):
    inst = await aapl(env)
    with pytest.raises(oms.OrderRejected, match="insufficient buying power: needs"):
        await env.place(inst, Side.BUY, OrderType.LIMIT, qty="1000", limit_price=D("100.01"))
    v = await value(env)
    assert v.buying_power == D(100000) and v.risk.mode.value == "cash"


async def test_small_margin_accounts_cannot_borrow_or_short(env):
    await use_margin(env, "1500")
    inst = await aapl(env)
    with pytest.raises(oms.OrderRejected, match="short selling needs at least 2000"):
        await env.place(inst, Side.SELL, qty="1")
    with pytest.raises(oms.OrderRejected, match="insufficient buying power"):
        await env.place(inst, Side.BUY, OrderType.LIMIT, qty="20", limit_price=D("100.01"))


async def test_short_maintenance_uses_finra_minimums(env):
    async with env.maker() as s:
        inst = await instrument(s, "AAPL")
    rules = CFG.margin
    assert maintenance(inst, D(-100), D(4), rules) == D(400)  # under $5: 100%
    assert maintenance(inst, D(-100), D(2), rules) == D(250)  # ... but at least $2.50/share
    assert maintenance(inst, D(-100), D(10), rules) == D(500)  # $5/share beats 30%
    assert maintenance(inst, D(-100), D(50), rules) == D(1500)  # 30%
    assert maintenance(inst, D(100), D(50), rules) == D(1250)  # longs: 25%


async def test_shorts_are_marked_at_the_ask(env):
    await use_margin(env, "100000")
    inst = await aapl(env)
    await env.place(inst, Side.SELL, qty="10")
    env.set_quote(inst, "99", "101")
    v = await value(env)
    (pv,) = v.positions
    assert (pv.price, pv.market_value, pv.unrealized_pnl) == (D(101), D(-1010), D("-10.01"))


# --------------------------------------------------------------------------- day trades


async def test_pdt_rule_refuses_a_fourth_day_trade_under_25k(env):
    await use_margin(env, "10000", PDT)
    inst = await aapl(env)
    for _ in range(3):
        await env.place(inst, Side.BUY, qty="1")
        await env.place(inst, Side.SELL, qty="1")
    async with env.maker() as s:
        assert await day_trade_count(s, env.account.id, env.clock.now()) == 3
    await env.place(inst, Side.BUY, qty="1")
    with pytest.raises(oms.OrderRejected, match="day trade #4"):
        await env.place(inst, Side.SELL, qty="1")
    env.use_cfg(CFG)  # FINRA's 2026 intraday standard: no day-trade count
    assert (await env.place(inst, Side.SELL, qty="1")).status is OrderStatus.FILLED


async def test_selling_yesterdays_position_is_not_a_day_trade(env):
    await use_margin(env, "10000", PDT)
    inst = await aapl(env)
    await env.place(inst, Side.BUY, qty="1")
    env.clock.advance(timedelta(days=1))  # Wednesday 10:00
    inst = await aapl(env)
    sell = await env.place(inst, Side.SELL, qty="1")
    async with env.maker() as s:
        fill = (await s.execute(select(Fill).where(Fill.order_id == sell.id))).scalar_one()
    assert not fill.day_trade


# --------------------------------------------------------------------------- margin calls


async def leveraged(env: Env):
    await use_margin(env, "10000")
    inst = await aapl(env)
    await env.place(inst, Side.BUY, OrderType.LIMIT, qty="399", limit_price=D("100.01"))
    return inst


async def test_maintenance_call_is_issued_and_met(env):
    inst = await leveraged(env)
    env.set_quote(inst, "99.5", "99.51")  # equity 9,796.51 < maintenance 9,925.13
    await desk(env).check_account(env.account.id)
    (call,) = await calls(env)
    assert call.kind is MarginCallKind.MAINTENANCE and call.status is MarginCallStatus.OPEN
    assert call.amount == D("128.62")
    # Due at the close two trading days later (Thursday 16:00 New York).
    assert call.due_at == datetime(2026, 12, 3, 21, 0, tzinfo=UTC)

    env.set_quote(inst, "100.5", "100.51")
    await desk(env).check_account(env.account.id)
    (call,) = await calls(env)
    assert call.status is MarginCallStatus.MET


async def test_deep_shortfall_liquidates_at_once(env):
    inst = await leveraged(env)
    exit_ = await env.place(inst, Side.SELL, OrderType.LIMIT, qty="1", limit_price=D(120), tif=GTC)
    env.set_quote(inst, "80", "80.01", size="100000")  # equity 2,016 vs maintenance 7,980
    await desk(env).check_account(env.account.id)
    await env.drain()
    (call,) = await calls(env)
    assert call.status is MarginCallStatus.LIQUIDATED
    assert (await env.order(exit_.id)).status is OrderStatus.CANCELED
    async with env.maker() as s:
        liq = (await s.execute(select(Order).where(Order.source == "system"))).scalar_one()
    # Enough to cover the shortfall (+10%): 5,964 * 1.1 / $20 freed per share = 329 shares.
    assert liq.status is OrderStatus.FILLED and liq.qty == D(329)
    assert (await position(env, "AAPL")).qty == D(70)
    v = await value(env)
    assert v.equity >= v.risk.exposure.maintenance


async def test_unmet_call_is_liquidated_when_due(env):
    inst = await leveraged(env)
    env.set_quote(inst, "99.5", "99.51")
    await desk(env).check_account(env.account.id)
    env.clock.set(datetime(2026, 12, 3, 21, 0, 1, tzinfo=UTC))  # after Thursday's close
    env.set_quote(inst, "99.5", "99.51")
    await desk(env).check_account(env.account.id)
    await env.drain()
    async with env.maker() as s:
        liq = (await s.execute(select(Order).where(Order.source == "system"))).scalar_one()
    assert liq.status is OrderStatus.NEW  # market closed: waits for Friday's open
    assert (await calls(env))[0].status is MarginCallStatus.LIQUIDATED


async def test_regt_call_at_the_close_for_leverage_held_overnight(env):
    await leveraged(env)
    env.clock.set(datetime(2026, 12, 1, 21, 1, tzinfo=UTC))  # 16:01 New York
    d = desk(env)
    await d.close_check(env.account.id, env.clock.now())
    await d.close_check(env.account.id, env.clock.now())  # once per day
    (call,) = await calls(env)
    # Overnight needs 50% of 39,900 = 19,950; equity is 9,996.01.
    assert call.kind is MarginCallKind.REGT and call.amount == D("9953.99")


# --------------------------------------------------------------------------- financing


async def test_daily_interest_and_borrow_fees(env):
    await use_margin(env, "10000")
    inst = await aapl(env)
    await env.place(inst, Side.BUY, OrderType.LIMIT, qty="300", limit_price=D("100.01"))
    msft = await env.inst("MSFT")
    env.set_quote(msft, "100", "100.01", size="1000")
    await env.place(msft, Side.SELL, qty="10")
    d = desk(env)
    await d.accrue(env.account.id, env.clock.now())  # first run just starts the clock
    env.clock.advance(timedelta(days=1))
    env.set_quote(inst, "100", "100.01")
    env.set_quote(msft, "100", "100.01")
    await d.accrue(env.account.id, env.clock.now())
    await d.accrue(env.account.id, env.clock.now())  # already charged today
    async with env.maker() as s:
        bal = await assert_ledger_balanced(s, env.account.id)
        kinds = (
            await s.execute(
                select(LedgerEntry.kind, LedgerEntry.amount).where(
                    LedgerEntry.account_id == env.account.id,
                    LedgerEntry.ledger == LedgerAccount.FINANCING,
                )
            )
        ).all()
    # Borrowed 19,003.01 at 7%/360 for a day = 3.70; borrow fee on $1,000.10 at 0.3% = 0.01.
    assert sorted(kinds) == [("borrow_fee", D("0.01")), ("interest", D("3.70"))]
    assert bal[LedgerAccount.FINANCING] == D("3.71")


# --------------------------------------------------------------------------- account type


async def test_switching_back_to_cash_needs_no_shorts_or_loan(env):
    await use_margin(env, "100000")
    inst = await aapl(env)
    await env.place(inst, Side.SELL, qty="1")
    async with env.maker() as s:
        with pytest.raises(ValueError, match="cover your short"):
            await acct_svc.set_account_type(s, env.account.id, AccountType.CASH)
    await env.place(inst, Side.BUY, qty="1")
    async with env.maker() as s:
        await acct_svc.set_account_type(s, env.account.id, AccountType.CASH)
        assert (await s.get(type(env.account), env.account.id)).type is AccountType.CASH


async def test_api_margin_account(client):
    r = await client.post(
        "/api/v1/accounts", json={"name": "Margin", "starting_balance": "20000", "type": "margin"}
    )
    assert r.status_code == 201
    a = r.json()
    assert (a["type"], a["leverage"], a["margin_calls"], a["day_trades"]) == (
        "margin",
        "intraday",
        [],
        0,
    )
    assert a["buying_power"] == "80000" and a["overnight_buying_power"] == "40000"
    r = await client.patch(f"/api/v1/accounts/{a['id']}", json={"type": "cash"})
    assert r.json()["type"] == "cash" and r.json()["buying_power"] == "20000"
    cfg = (await client.get("/api/v1/broker/config")).json()
    assert cfg["day_trading_rules"] == "intraday" and cfg["margin_maint_short_pct"] == "30"


# --------------------------------------------------------------------------- asset flags


ASSETS = [
    {
        "class": "us_equity",
        "symbol": "AAPL",
        "tradable": True,
        "shortable": True,
        "easy_to_borrow": False,
        "marginable": True,
        "maintenance_margin_requirement": 30,
    },
    {"class": "us_equity", "symbol": "ZZZZ", "tradable": False, "shortable": True},
]


def test_parse_assets():
    flags = parse_assets(ASSETS)
    assert flags == {"AAPL": (True, False, True, D(30))}


async def test_sync_alpaca_assets(env):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=json.dumps(ASSETS))

    settings = Settings(
        env="test",
        api_key=SecretStr("x"),
        alpaca_key_id=SecretStr("k"),
        alpaca_secret_key=SecretStr("s"),
    )
    async with env.maker() as s:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        assert await sync_alpaca_assets(s, settings, client) == 1
        inst = await instrument(s, "AAPL")
        assert not inst.easy_to_borrow and inst.maint_margin_pct == D(30)
    assert seen[0].headers["APCA-API-KEY-ID"] == "k" and "/v2/assets" in str(seen[0].url)
