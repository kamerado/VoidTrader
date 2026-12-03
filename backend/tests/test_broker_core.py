from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from tests.broker_helpers import CFG, T0, assert_ledger_balanced, cash_of, instrument, quote
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.execution import FillRefused, apply_fill, lock_account
from voidtrader.broker.fees import FeeSchedule
from voidtrader.broker.models import (
    LedgerAccount,
    Liquidity,
    Order,
    OrderEvent,
    OrderStatus,
    OrderType,
    Position,
    PositionLot,
    Side,
    TimeInForce,
)
from voidtrader.broker.sessions import day_order_expiry
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.models import Base
from voidtrader.refdata.models import AssetClass
from voidtrader.refdata.seed import seed

D = Decimal
NO_FEES = BrokerConfig(fees=FeeSchedule(crypto_taker_bps=D(0), crypto_maker_bps=D(0)))


@pytest.fixture
async def s():
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with make_sessionmaker(engine)() as session:
        await seed(session, "fixture")
        yield session
    await engine.dispose()


@pytest.fixture
async def acct(s):
    return await acct_svc.create_account(s, "Test", D(100_000), T0)


def req(acct, inst, side, type_=OrderType.MARKET, qty="1", **kw):
    return oms.OrderRequest(
        account_id=acct.id, instrument_id=inst.id, side=side, type=type_, qty=D(qty), **kw
    )


async def fill_now(s, acct, order, price, liq=Liquidity.TAKER, cfg=CFG, ts=T0):
    account = await lock_account(s, acct.id)
    await s.refresh(order)
    f = await apply_fill(s, account, order, D(price), liq, ts, cfg)
    await s.commit()
    return f


# --------------------------------------------------------------------------- the roadmap scenario


async def test_phase2_done_when_scenario(s, acct):
    """Buy 0.1 BTC and 10 AAPL at the ask, prices move, sell at the bid: every number is
    exact and the ledger reconciles to the cent."""
    btc, aapl = await instrument(s, "BTC-USD"), await instrument(s, "AAPL")

    o1, _ = await oms.place_order(
        s, req(acct, btc, Side.BUY, qty="0.1"), quote("49999", "50000"), T0, CFG
    )
    f1 = await fill_now(s, acct, o1, "50000")  # engine fills at the ask
    assert (f1.notional, f1.commission) == (D("5000.00"), D("30.00"))  # 0.60% taker fee
    o2, _ = await oms.place_order(
        s, req(acct, aapl, Side.BUY, qty="10"), quote("199.99", "200"), T0, CFG
    )
    await fill_now(s, acct, o2, "200.00")

    # Prices move: longs are marked at the bid.
    quotes = {btc.id: quote("51000", "51001"), aapl.id: quote("210", "210.01")}
    v = await acct_svc.value_account(s, acct, quotes, CFG)
    assert v.cash == D("92970.00")
    assert [
        (p.position.instrument.symbol, p.unrealized_pnl)
        for p in sorted(v.positions, key=lambda p: p.position.instrument.symbol)
    ] == [
        ("AAPL", D("100.00")),
        ("BTC-USD", D("70.00")),  # BTC: 5100 - (5000 + 30 fee)
    ]
    assert v.equity == D("100170.00") and v.total_pnl == D("170.00")

    o3, _ = await oms.place_order(s, req(acct, btc, Side.SELL, qty="0.1"), quotes[btc.id], T0, CFG)
    f3 = await fill_now(s, acct, o3, "51000")
    assert f3.commission == D("30.60") and f3.realized_pnl == D("39.40")  # 5069.40 - 5030
    o4, _ = await oms.place_order(s, req(acct, aapl, Side.SELL, qty="10"), quotes[aapl.id], T0, CFG)
    await fill_now(s, acct, o4, "210")

    bal = await assert_ledger_balanced(s, acct.id)
    assert cash_of(bal) == D("100139.39")  # 1 cent FINRA TAF on the stock sale
    assert bal.get(LedgerAccount.SECURITIES, D(0)) == 0  # flat: nothing held at cost
    assert -bal[LedgerAccount.REALIZED_PNL] == D("139.39")
    v = await acct_svc.value_account(s, acct, {}, CFG)
    assert v.positions == [] and v.total_pnl == D("139.39") == v.realized_pnl
    assert (await s.execute(select(PositionLot))).scalars().all() == []


# --------------------------------------------------------------------------- accounting


async def test_fifo_lots_and_pro_rata_cost(s, acct):
    btc = await instrument(s, "BTC-USD")
    for price in ("100", "200"):
        o, _ = await oms.place_order(
            s, req(acct, btc, Side.BUY, qty="1"), quote(price, price), T0, NO_FEES
        )
        await fill_now(s, acct, o, price, cfg=NO_FEES)
    sell, _ = await oms.place_order(
        s, req(acct, btc, Side.SELL, qty="1.5"), quote("300", "301"), T0, NO_FEES
    )
    f = await fill_now(s, acct, sell, "300", cfg=NO_FEES)
    assert f.realized_pnl == D("250.00")  # 450 - (100 first lot + half of 200)
    lots = (await s.execute(select(PositionLot))).scalars().all()
    assert [(lot.qty, lot.cost) for lot in lots] == [(D("0.5"), D("100.00"))]
    pos = await s.get(Position, (acct.id, btc.id))
    assert (pos.qty, pos.cost_basis) == (D("0.5"), D("100.00"))
    await assert_ledger_balanced(s, acct.id)


async def test_pro_rata_rounding_never_drifts(s, acct):
    btc = await instrument(s, "BTC-USD")
    o, _ = await oms.place_order(
        s, req(acct, btc, Side.BUY, qty="3"), quote("0.01", "0.01"), T0, NO_FEES
    )
    await fill_now(s, acct, o, "0.01", cfg=NO_FEES)  # cost 0.03
    for _ in range(3):
        o, _ = await oms.place_order(
            s, req(acct, btc, Side.SELL, qty="1"), quote("0.01", "0.01"), T0, NO_FEES
        )
        await fill_now(s, acct, o, "0.01", cfg=NO_FEES)
    bal = await assert_ledger_balanced(s, acct.id)
    assert bal.get(LedgerAccount.SECURITIES, D(0)) == 0 and cash_of(bal) == D("100000.00")


async def test_fill_refused_when_cash_ran_out(s, acct):
    aapl = await instrument(s, "AAPL")
    o, _ = await oms.place_order(
        s, req(acct, aapl, Side.BUY, qty="400"), quote("200", "200.01"), T0, CFG
    )
    with pytest.raises(FillRefused):
        await fill_now(s, acct, o, "300")  # 120,000 > 100,000 cash


async def test_deposit_withdraw_and_reset(s, acct):
    btc = await instrument(s, "BTC-USD")
    await acct_svc.deposit(s, acct.id, D("500.005"), T0)
    with pytest.raises(ValueError):
        await acct_svc.deposit(s, acct.id, D(-1_000_000), T0)
    o, _ = await oms.place_order(s, req(acct, btc, Side.BUY, qty="1"), quote("100", "100"), T0, CFG)
    await fill_now(s, acct, o, "100")
    working, _ = await oms.place_order(
        s, req(acct, btc, Side.BUY, OrderType.LIMIT, qty="1", limit_price=D(50)), None, T0, CFG
    )
    canceled = await acct_svc.reset_account(s, acct.id, T0)
    assert [o.id for o in canceled] == [working.id]
    v = await acct_svc.value_account(s, acct, {}, CFG)
    assert (v.cash, v.positions, v.total_pnl, v.realized_pnl) == (D(100_000), [], 0, 0)
    await assert_ledger_balanced(s, acct.id)


# --------------------------------------------------------------------------- order validation & risk


@pytest.mark.parametrize(
    ("symbol", "kw", "q", "reason"),
    [
        ("AAPL", {"qty": "0.5"}, ("200", "200.01"), "multiple of 1"),
        ("AAPL", {"type_": OrderType.LIMIT, "limit_price": D("200.005")}, None, "tick size"),
        ("AAPL", {"type_": OrderType.LIMIT}, None, "limit price is required"),
        (
            "AAPL",
            {"type_": OrderType.STOP, "stop_price": D(1), "tif": TimeInForce.IOC},
            None,
            "IOC/FOK",
        ),
        ("AAPL", {}, None, "no live market data"),
        ("AAPL", {}, ("200", "200.01", T0 - timedelta(minutes=5)), "stale"),
        ("AAPL", {}, ("341.08", "370.18"), "spread is 8.2%"),  # IEX after the close
        ("AAPL", {"qty": "1000"}, ("200", "200.01"), "insufficient buying power"),
    ],
)
async def test_rejections_are_recorded(s, acct, symbol, kw, q, reason):
    inst = await instrument(s, symbol)
    qv = quote(*q[:2], ts=q[2]) if q and len(q) == 3 else (quote(*q) if q else None)
    with pytest.raises(oms.OrderRejected) as exc:
        await oms.place_order(s, req(acct, inst, Side.BUY, **kw), qv, T0, CFG)
    assert reason in exc.value.order.reject_reason
    stored = await s.get(Order, exc.value.order.id)
    assert stored.status is OrderStatus.REJECTED  # kept for the audit trail


async def test_currency_and_short_selling_rules(s, acct):
    from voidtrader.refdata.seed import InstrumentSpec, upsert_instruments

    one = D(1)
    eur = InstrumentSpec(
        "BTC-EUR",
        "COINBASE",
        AssetClass.CRYPTO,
        "Bitcoin / Euro",
        "EUR",
        D("0.01"),
        D("0.00000001"),
        D("0.00000001"),
        base_currency="BTC",
    )
    await upsert_instruments(s, [eur])
    await s.commit()
    with pytest.raises(oms.OrderRejected, match="quoted in EUR"):
        await oms.place_order(
            s,
            req(acct, await instrument(s, "BTC-EUR"), Side.BUY, qty="1"),
            quote("1", "1"),
            T0,
            CFG,
        )

    aapl = await instrument(s, "AAPL")
    with pytest.raises(oms.OrderRejected, match="cannot sell short"):
        await oms.place_order(
            s, req(acct, aapl, Side.SELL, qty=str(one)), quote("200", "200.01"), T0, CFG
        )


async def test_buying_power_counts_working_orders(s, acct):
    aapl = await instrument(s, "AAPL")
    await oms.place_order(
        s, req(acct, aapl, Side.BUY, OrderType.LIMIT, qty="400", limit_price=D(200)), None, T0, CFG
    )  # holds 80,000
    with pytest.raises(oms.OrderRejected, match="insufficient buying power"):
        await oms.place_order(
            s,
            req(acct, aapl, Side.BUY, OrderType.LIMIT, qty="101", limit_price=D(200)),
            None,
            T0,
            CFG,
        )
    v = await acct_svc.value_account(s, acct, {}, CFG)
    assert v.reserved == D("80000.00") and v.buying_power == D("20000.00")


async def test_sell_orders_reserve_shares(s, acct):
    btc = await instrument(s, "BTC-USD")
    o, _ = await oms.place_order(s, req(acct, btc, Side.BUY, qty="1"), quote("100", "100"), T0, CFG)
    await fill_now(s, acct, o, "100")
    await oms.place_order(
        s, req(acct, btc, Side.SELL, OrderType.LIMIT, qty="0.6", limit_price=D(200)), None, T0, CFG
    )
    with pytest.raises(oms.OrderRejected, match=r"0.4 BTC-USD available"):
        await oms.place_order(
            s,
            req(acct, btc, Side.SELL, OrderType.LIMIT, qty="0.5", limit_price=D(200)),
            None,
            T0,
            CFG,
        )


async def test_idempotent_client_order_id(s, acct):
    aapl = await instrument(s, "AAPL")
    r = req(acct, aapl, Side.BUY, OrderType.LIMIT, limit_price=D(100), client_order_id="abc")
    o1, created1 = await oms.place_order(s, r, None, T0, CFG)
    o2, created2 = await oms.place_order(s, r, None, T0, CFG)
    assert created1 and not created2 and o1.id == o2.id
    assert len((await s.execute(select(Order))).scalars().all()) == 1


async def test_cancel_and_replace(s, acct):
    aapl = await instrument(s, "AAPL")
    o, _ = await oms.place_order(
        s, req(acct, aapl, Side.BUY, OrderType.LIMIT, qty="10", limit_price=D(100)), None, T0, CFG
    )
    o = await oms.replace_order(s, acct.id, o.id, T0, CFG, None, qty=D(20), limit_price=D(99))
    assert (o.qty, o.limit_price, o.status) == (D(20), D(99), OrderStatus.NEW)
    with pytest.raises(ValueError, match="tick size"):
        await oms.replace_order(s, acct.id, o.id, T0, CFG, None, limit_price=D("99.001"))
    o, _ = await oms.cancel_order(s, acct.id, o.id, T0)
    assert o.status is OrderStatus.CANCELED
    with pytest.raises(oms.OrderNotOpen):
        await oms.cancel_order(s, acct.id, o.id, T0)
    events = (
        (
            await s.execute(
                select(OrderEvent.exec_type)
                .where(OrderEvent.order_id == o.id)
                .order_by(OrderEvent.ts)
            )
        )
        .scalars()
        .all()
    )
    assert [e.value for e in events] == ["new", "replaced", "canceled"]


# --------------------------------------------------------------------------- sessions


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 1, 15, 0, tzinfo=UTC), datetime(2026, 12, 1, 21, 0, tzinfo=UTC)),
        (datetime(2026, 12, 1, 22, 0, tzinfo=UTC), datetime(2026, 12, 2, 21, 0, tzinfo=UTC)),
        (datetime(2026, 12, 4, 22, 0, tzinfo=UTC), datetime(2026, 12, 7, 21, 0, tzinfo=UTC)),
        (datetime(2026, 7, 1, 15, 0, tzinfo=UTC), datetime(2026, 7, 1, 20, 0, tzinfo=UTC)),  # EDT
    ],
)
def test_day_expiry_for_us_stocks(now, expected):
    assert day_order_expiry(AssetClass.EQUITY, "America/New_York", now) == expected


def test_day_expiry_for_crypto_is_utc_midnight():
    now = datetime(2026, 12, 1, 23, 59, tzinfo=UTC)
    assert day_order_expiry(AssetClass.CRYPTO, "UTC", now) == datetime(2026, 12, 2, tzinfo=UTC)
