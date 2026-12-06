"""Phase 4d: corporate actions — splits, dividends, symbol changes, mergers, spin-offs,
delistings — applied to positions, lots, orders and the ledger."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

from sqlalchemy import select

from tests.broker_helpers import T0, Env, assert_ledger_balanced, instrument
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker.models import (
    AccountType,
    LedgerAccount,
    Order,
    OrderStatus,
    OrderType,
    Position,
    PositionLot,
    Side,
    TimeInForce,
)
from voidtrader.corporate.alpaca import ActionSpec, parse
from voidtrader.corporate.apply import ex_start, split_label, whole
from voidtrader.corporate.desk import CorporateActionDesk, store_specs
from voidtrader.corporate.models import (
    ActionStatus,
    ActionType,
    CorporateAction,
    CorporateActionEntry,
    EntryStatus,
)
from voidtrader.marketdata.store import BarRow
from voidtrader.marketdata.types import L1Snapshot, Quote, Reference, Trade
from voidtrader.marketdata.worker import adjust_event
from voidtrader.refdata.models import InstrumentStatus
from voidtrader.watchlists.models import Watchlist, WatchlistItem

D = Decimal
GTC = TimeInForce.GTC
EX = date(2026, 12, 2)  # Wednesday
AFTER_MIDNIGHT = datetime(2026, 12, 2, 5, 5, tzinfo=UTC)  # 00:05 New York


async def buy(env: Env, symbol: str, qty: str, price: str = "100"):
    inst = await env.inst(symbol)
    env.set_quote(inst, price, price, size="100000")
    await env.place(inst, Side.BUY, qty=qty)
    return inst


async def apply(env: Env, prices: dict[str, str] | None = None, at=AFTER_MIDNIGHT, **action):
    """Store one announcement and run the desk at ``at``."""
    async with env.maker() as s:
        s.add(CorporateAction(id=action.pop("id", f"ca-{action['symbol']}"), **action))
        await s.commit()
    if env.clock.now() < at:
        env.clock.set(at)
    ids: dict[str, str] = {}
    async with env.maker() as s:
        for sym in prices or {}:
            ids[(await instrument(s, sym)).id] = sym
    by_id = {iid: (D(prices[sym]), T0) for iid, sym in ids.items()} if prices else {}
    desk = CorporateActionDesk(
        env.maker, env.redis, env.clock, None, by_id.get, env.engine.on_order_notice
    )
    return desk, await desk.apply_due()


async def pos(env: Env, symbol: str) -> Position | None:
    async with env.maker() as s:
        inst = await instrument(s, symbol)
        return await s.get(Position, (env.account.id, inst.id))


async def entries(env: Env) -> list[CorporateActionEntry]:
    async with env.maker() as s:
        stmt = select(CorporateActionEntry).where(CorporateActionEntry.account_id == env.account.id)
        return list((await s.execute(stmt)).scalars())


async def ledger(env: Env) -> dict:
    async with env.maker() as s:
        return await assert_ledger_balanced(s, env.account.id)


# --------------------------------------------------------------------------- helpers


def test_helpers():
    assert split_label(ActionType.FORWARD_SPLIT, D(10)) == "10-for-1 split"
    assert split_label(ActionType.FORWARD_SPLIT, D("1.5")) == "3-for-2 split"
    assert split_label(ActionType.REVERSE_SPLIT, D("0.1")) == "1-for-10 reverse split"
    assert split_label(ActionType.STOCK_DIVIDEND, D("1.05")) == "5% stock dividend"
    assert whole(D("7.9"), D(1)) == 7 and whole(D("-7.9"), D(1)) == -7
    assert ex_start(EX) == datetime(2026, 12, 2, 5, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- splits


async def test_forward_split_scales_position_and_orders(env: Env):
    inst = await buy(env, "AAPL", "15")
    before = await pos(env, "AAPL")
    limit = await env.place(inst, Side.BUY, OrderType.LIMIT, "10", limit_price=D(90), tif=GTC)
    stop = await env.place(inst, Side.SELL, OrderType.STOP, "5", stop_price=D(80), tif=GTC)
    async with env.maker() as s:
        s.add(BarRow(instrument_id=inst.id, timeframe="1d", ts=T0, open=D(1), high=D(1),
                     low=D(1), close=D(1), volume=D(1), source="rest"))  # fmt: skip
        await s.commit()

    _, n = await apply(
        env, {"AAPL": "100"}, type=ActionType.FORWARD_SPLIT, symbol="AAPL",
        effective_date=EX, rate=D(10),
    )  # fmt: skip
    assert n == 1
    after = await pos(env, "AAPL")
    assert after.qty == 150 and after.cost_basis == before.cost_basis  # cost unchanged
    lim, stp = await env.order(limit.id), await env.order(stop.id)
    assert (lim.qty, lim.limit_price, lim.status) == (100, D(9), OrderStatus.NEW)
    assert (stp.qty, stp.stop_price) == (50, D(8))
    [e] = await entries(env)
    assert e.qty == 15 and "10-for-1 split: 15 → 150 shares" in e.memo
    async with env.maker() as s:
        assert (await s.execute(select(BarRow))).first() is None  # cache refetched adjusted
        a = await s.get(CorporateAction, "ca-AAPL")
        assert a.status is ActionStatus.APPLIED
    await ledger(env)


async def test_reverse_split_pays_cash_in_lieu_and_cancels_orders(env: Env):
    inst = await buy(env, "AAPL", "15")  # cost $1,500
    limit = await env.place(inst, Side.BUY, OrderType.LIMIT, "10", limit_price=D(90), tif=GTC)
    bal0 = await ledger(env)
    # Last trade $100 before the split -> $1,000 after: 1.5 shares -> 1 + $500 in lieu.
    await apply(
        env, {"AAPL": "100"}, type=ActionType.REVERSE_SPLIT, symbol="AAPL",
        effective_date=EX, rate=D("0.1"),
    )  # fmt: skip
    p = await pos(env, "AAPL")
    assert p.qty == 1 and p.cost_basis == D(1000)  # 1/1.5 of the cost
    bal = await ledger(env)
    assert bal[LedgerAccount.CASH] - bal0[LedgerAccount.CASH] == 500
    assert bal.get(LedgerAccount.REALIZED_PNL, 0) == 0  # sold half a share at cost: no P&L
    assert (await env.order(limit.id)).status is OrderStatus.CANCELED
    [e] = await entries(env)
    assert e.cash == 500 and "cash in lieu of 0.5 share" in e.memo


async def test_split_ignores_lots_and_orders_from_the_ex_date(env: Env):
    """A late run (e.g. worker down overnight) must not re-split post-split purchases."""
    env.clock.set(datetime(2026, 12, 2, 15, 0, tzinfo=UTC))  # ex-date, 10:00 NY
    await buy(env, "AAPL", "10", "10")
    _, n = await apply(
        env, at=datetime(2026, 12, 2, 16, 0, tzinfo=UTC), type=ActionType.FORWARD_SPLIT,
        symbol="AAPL", effective_date=EX, rate=D(10),
    )  # fmt: skip
    assert n == 1
    assert (await pos(env, "AAPL")).qty == 10
    assert await entries(env) == []


async def test_stock_dividend(env: Env):
    await buy(env, "AAPL", "100")
    await apply(
        env, {"AAPL": "100"}, type=ActionType.STOCK_DIVIDEND, symbol="AAPL",
        effective_date=EX, rate=D("1.055"),
    )  # fmt: skip
    p = await pos(env, "AAPL")
    assert p.qty == 105  # 105.5 -> 105 + cash in lieu
    [e] = await entries(env)
    assert "5.5% stock dividend" in e.memo and e.cash > 0
    await ledger(env)


async def test_short_split(env: Env):
    async with env.maker() as s:
        env.account = await acct_svc.create_account(s, "M", D(50_000), T0, type_=AccountType.MARGIN)
    inst = await env.inst("AAPL")
    env.set_quote(inst, "100", "100", size="100000")
    await env.place(inst, Side.SELL, qty="15")
    await apply(
        env, {"AAPL": "100"}, type=ActionType.REVERSE_SPLIT, symbol="AAPL",
        effective_date=EX, rate=D("0.1"),
    )  # fmt: skip
    p = await pos(env, "AAPL")
    assert p.qty == -1  # -1.5 -> -1, and the half share is bought back for $500
    [e] = await entries(env)
    assert e.cash == -500
    await ledger(env)


# --------------------------------------------------------------------------- dividends


async def test_cash_dividend_accrues_then_pays_and_adjusts_orders(env: Env):
    async with env.maker() as s:
        env.account = await acct_svc.create_account(s, "M", D(50_000), T0, type_=AccountType.MARGIN)
    aapl = await buy(env, "AAPL", "100")
    msft = await env.inst("MSFT")
    env.set_quote(msft, "200", "200", size="100000")
    await env.place(msft, Side.SELL, qty="50")  # short
    buy_lim = await env.place(aapl, Side.BUY, OrderType.LIMIT, "5", limit_price=D(90), tif=GTC)
    sell_lim = await env.place(aapl, Side.SELL, OrderType.LIMIT, "5", limit_price=D(150), tif=GTC)
    sell_stop = await env.place(aapl, Side.SELL, OrderType.STOP, "5", stop_price=D(80), tif=GTC)
    cash0 = (await ledger(env))[LedgerAccount.CASH]

    pay = date(2026, 12, 10)
    for sym, amount in (("AAPL", "0.25"), ("MSFT", "0.83")):
        desk, _ = await apply(
            env, id=f"div-{sym}", type=ActionType.CASH_DIVIDEND, symbol=sym,
            effective_date=EX, payable_date=pay, cash=D(amount),
        )  # fmt: skip
    bal = await ledger(env)
    assert bal[LedgerAccount.RECEIVABLE] == D("25.00") - D("41.50")
    assert bal[LedgerAccount.CASH] == cash0  # not paid yet
    assert (await env.order(buy_lim.id)).limit_price == D("89.75")  # reduced
    assert (await env.order(sell_lim.id)).limit_price == D(150)  # not reduced
    assert (await env.order(sell_stop.id)).stop_price == D("79.75")
    v = await _value(env)
    assert v.receivable == D("-16.50")
    assert v.equity == v.cash + v.receivable + v.positions_value

    env.clock.set(datetime(2026, 12, 10, 5, 0, tzinfo=UTC))
    assert await desk.pay_due() == {env.account.id}
    bal = await ledger(env)
    assert bal.get(LedgerAccount.RECEIVABLE, D(0)) == 0
    assert bal[LedgerAccount.CASH] == cash0 - D("16.50")
    assert bal[LedgerAccount.DIVIDENDS] == D("16.50")  # net expense
    statuses = {e.memo.split()[0]: e.status for e in await entries(env)}
    assert statuses == {"AAPL": EntryStatus.PAID, "MSFT": EntryStatus.PAID}


async def test_reset_cancels_unpaid_dividends(env: Env):
    await buy(env, "AAPL", "100")
    await apply(
        env, type=ActionType.CASH_DIVIDEND, symbol="AAPL", effective_date=EX,
        payable_date=date(2026, 12, 10), cash=D("0.25"),
    )  # fmt: skip
    async with env.maker() as s:
        await acct_svc.reset_account(s, env.account.id, env.clock.now())
    bal = await ledger(env)
    assert bal.get(LedgerAccount.RECEIVABLE, D(0)) == 0
    [e] = await entries(env)
    assert e.status is EntryStatus.CANCELED


async def _value(env: Env):
    async with env.maker() as s:
        acct = await s.get(type(env.account), env.account.id)
        quotes = {iid: q for iid in env.snaps if (q := env.quote_for(iid))}
        return await acct_svc.value_account(s, acct, quotes, env.cfg)


# --------------------------------------------------------------------------- symbol changes


async def test_name_change_in_place(env: Env):
    inst = await buy(env, "AAPL", "10")
    await apply(env, type=ActionType.NAME_CHANGE, symbol="AAPL", effective_date=EX,
                new_symbol="APPL2")  # fmt: skip
    async with env.maker() as s:
        renamed = await s.get(type(inst), inst.id)
        assert renamed.symbol == "APPL2"
        assert (await s.get(Position, (env.account.id, inst.id))).qty == 10
    [e] = await entries(env)
    assert e.memo == "AAPL now trades as APPL2"


async def test_name_change_into_existing_listing_moves_holdings(env: Env):
    old = await buy(env, "GOOGL", "10")
    order = await env.place(old, Side.BUY, OrderType.LIMIT, "1", limit_price=D(90), tif=GTC)
    async with env.maker() as s:
        wl = Watchlist(name="W")
        s.add(wl)
        await s.flush()
        s.add(WatchlistItem(watchlist_id=wl.id, instrument_id=old.id, position=0))
        await s.commit()
    await apply(env, type=ActionType.NAME_CHANGE, symbol="GOOGL", effective_date=EX,
                new_symbol="META")  # fmt: skip
    assert await pos(env, "GOOGL") is None
    meta = await pos(env, "META")
    assert meta.qty == 10 and meta.cost_basis == 1000
    assert (await env.order(order.id)).status is OrderStatus.CANCELED
    async with env.maker() as s:
        assert (await instrument(s, "GOOGL")).status is InstrumentStatus.INACTIVE
        item = (await s.execute(select(WatchlistItem))).scalar_one()
        assert item.instrument_id == (await instrument(s, "META")).id


# --------------------------------------------------------------------------- mergers


async def test_cash_merger(env: Env):
    inst = await buy(env, "TSLA", "10")  # $1,000
    order = await env.place(inst, Side.SELL, OrderType.LIMIT, "5", limit_price=D(200), tif=GTC)
    await apply(env, type=ActionType.CASH_MERGER, symbol="TSLA", effective_date=EX,
                cash=D(120))  # fmt: skip
    assert await pos(env, "TSLA") is None
    bal = await ledger(env)
    assert bal[LedgerAccount.REALIZED_PNL] == -200  # +$200 gain (credit)
    assert (await env.order(order.id)).status is OrderStatus.CANCELED
    async with env.maker() as s:
        assert (await instrument(s, "TSLA")).status is InstrumentStatus.INACTIVE


async def test_stock_merger_carries_cost_and_holding_period(env: Env):
    await buy(env, "AMD", "15")  # $1,500
    async with env.maker() as s:
        opened = (await s.execute(select(PositionLot))).scalar_one().opened_at
    # 0.5 NVDA per AMD share: 7.5 -> 7 NVDA + half a share in cash at $200.
    await apply(
        env, {"NVDA": "200"}, type=ActionType.STOCK_MERGER, symbol="AMD",
        effective_date=EX, new_symbol="NVDA", rate=D("0.5"),
    )  # fmt: skip
    assert await pos(env, "AMD") is None
    nvda = await pos(env, "NVDA")
    assert nvda.qty == 7 and nvda.cost_basis == 1400  # 7/7.5 of $1,500
    bal = await ledger(env)
    assert bal.get(LedgerAccount.REALIZED_PNL, 0) == 0  # $100 in lieu for $100 of cost
    async with env.maker() as s:
        lot = (await s.execute(select(PositionLot))).scalar_one()
        assert lot.opened_at == opened
    [e] = await entries(env)
    assert "7 NVDA" in e.memo and e.cash == 100


async def test_stock_and_cash_merger_allocates_cost_by_value(env: Env):
    await buy(env, "AMD", "10")  # $1,000
    # Per share: 1 NVDA ($60) + $40 cash -> 60% of the cost goes to NVDA.
    await apply(
        env, {"NVDA": "60"}, type=ActionType.STOCK_AND_CASH_MERGER, symbol="AMD",
        effective_date=EX, new_symbol="NVDA", rate=D(1), cash=D(40),
    )  # fmt: skip
    nvda = await pos(env, "NVDA")
    assert nvda.qty == 10 and nvda.cost_basis == 600
    bal = await ledger(env)
    assert bal.get(LedgerAccount.REALIZED_PNL, 0) == 0  # $400 cash for $400 of cost


async def test_spin_off(env: Env):
    await buy(env, "PEP", "10")  # $1,000
    # 1 KO per 3 PEP. PEP $90, KO $30: 10 PEP = $900, 3.33 KO = $100 -> 10% of the cost.
    await apply(
        env, {"PEP": "90", "KO": "30"}, type=ActionType.SPIN_OFF, symbol="PEP",
        effective_date=EX, new_symbol="KO", rate=D(1) / D(3),
    )  # fmt: skip
    pep, ko = await pos(env, "PEP"), await pos(env, "KO")
    assert pep.qty == 10 and pep.cost_basis == 900
    assert ko.qty == 3 and ko.cost_basis == D("90.00")
    await ledger(env)


async def test_worthless_removal(env: Env):
    await buy(env, "AMD", "10")
    await apply(env, type=ActionType.WORTHLESS, symbol="AMD", effective_date=EX)
    assert await pos(env, "AMD") is None
    bal = await ledger(env)
    assert bal[LedgerAccount.REALIZED_PNL] == 1000  # $1,000 loss (debit)


async def test_unknown_symbol_is_skipped(env: Env):
    await apply(env, type=ActionType.CASH_DIVIDEND, symbol="ZZZZ", effective_date=EX,
                cash=D(1))  # fmt: skip
    async with env.maker() as s:
        a = await s.get(CorporateAction, "ca-ZZZZ")
        assert a.status is ActionStatus.SKIPPED and "isn't listed" in a.note


async def test_future_actions_wait(env: Env):
    await buy(env, "AAPL", "10")
    _, n = await apply(env, at=T0, type=ActionType.FORWARD_SPLIT, symbol="AAPL",
                       effective_date=EX, rate=D(2))  # fmt: skip
    assert n == 0 and (await pos(env, "AAPL")).qty == 10


# --------------------------------------------------------------------------- data


ALPACA = {
    "corporate_actions": {
        "forward_splits": [
            {"id": "s1", "symbol": "NVDA", "ex_date": "2024-06-10", "new_rate": 10,
             "old_rate": 1, "payable_date": "2024-06-10", "record_date": "2024-06-07"}
        ],
        "cash_dividends": [
            {"id": "d1", "symbol": "AAPL", "ex_date": "2024-11-08", "rate": 0.25,
             "payable_date": "2024-11-14", "special": False}
        ],
        "name_changes": [
            {"id": "n1", "old_symbol": "FB", "new_symbol": "META", "process_date": "2022-06-09"}
        ],
        "stock_and_cash_mergers": [
            {"id": "m1", "acquiree_symbol": "ACLX", "acquirer_symbol": "039CVR014",
             "acquiree_rate": 1, "acquirer_rate": 1, "cash_rate": 115,
             "effective_date": "2026-04-29"}
        ],
        "spin_offs": [
            {"id": "o1", "source_symbol": "GE", "new_symbol": "GEHC", "source_rate": 1,
             "new_rate": 0.33333, "ex_date": "2023-01-04"}
        ],
        "rights_distributions": [{"id": "r1"}],
    }
}  # fmt: skip


def test_parse_alpaca():
    specs = {s.id: s for s in parse(ALPACA)}
    assert set(specs) == {"s1", "d1", "n1", "m1", "o1"}  # rights aren't simulated
    assert specs["s1"].rate == 10 and specs["s1"].effective_date == date(2024, 6, 10)
    assert specs["d1"].cash == D("0.25") and specs["d1"].payable_date == date(2024, 11, 14)
    assert (specs["n1"].symbol, specs["n1"].new_symbol) == ("FB", "META")
    assert specs["m1"].cash == 115 and specs["m1"].rate == 1
    assert specs["o1"].rate == D("0.33333")


async def test_store_keeps_listed_symbols_and_refreshes_pending(env: Env):
    spec = ActionSpec("x1", ActionType.CASH_DIVIDEND, "AAPL", EX, cash=D("0.24"))
    unknown = ActionSpec("x2", ActionType.CASH_DIVIDEND, "ZZZZ", EX, cash=D(1))
    async with env.maker() as s:
        assert await store_specs(s, [spec, unknown]) == 1
    async with env.maker() as s:
        assert await store_specs(s, [replace(spec, cash=D("0.26"))]) == 0
        assert (await s.get(CorporateAction, "x1")).cash == D("0.26")
        assert await s.get(CorporateAction, "x2") is None


async def test_desk_sync_uses_source(env: Env):
    class Source:
        async def fetch(self, start, end):
            self.window = (start, end)
            return [ActionSpec("y1", ActionType.CASH_DIVIDEND, "KO", EX, cash=D("0.5"))]

    src = Source()
    desk = CorporateActionDesk(env.maker, env.redis, env.clock, src, lambda _i: None)
    await desk.tick()
    assert src.window == (date(2026, 11, 24), date(2027, 1, 15))
    async with env.maker() as s:
        assert (await s.get(CorporateAction, "y1")).status is ActionStatus.PENDING


# --------------------------------------------------------------------------- prices


def test_adjust_event_scales_pre_split_prices():
    f = D("0.1")
    ts = T0
    q = adjust_event(Quote("AAPL", ts, D(1000), D(5), D("1000.50"), D(7)), f)
    assert (q.bid, q.ask, q.bid_size, q.ask_size) == (D(100), D("100.05"), D(50), D(70))
    t = adjust_event(Trade("AAPL", ts, D(1000), D(3)), f)
    assert (t.price, t.size) == (D(100), D(30))
    r = adjust_event(Reference("AAPL", ts, D(990), "prev_close"), f)
    assert r.price == D(99)


async def test_worker_adjusts_snapshot_on_split_day():
    from voidtrader.marketdata.worker import MarketDataWorker, Tracked

    class Registry:
        sources: ClassVar[dict] = {}
        disabled: ClassVar[dict] = {}

    w = MarketDataWorker(None, None, Registry())  # type: ignore[arg-type]
    snap = L1Snapshot("i1", "AAPL", "fake")
    snap.apply(Quote("AAPL", T0, D(1000), D(1), D(1001), D(1)))
    snap.apply(Trade("AAPL", T0, D(1000), D(1)))
    snap.apply(Reference("AAPL", T0 - timedelta(days=1), D(990), "prev_close"))
    w.tracked["i1"] = Tracked("i1", "AAPL", "fake", snap, None)  # type: ignore[arg-type]
    w._by_symbol[("fake", "AAPL")] = w.tracked["i1"]
    start = ex_start(EX)
    w.clock = type("C", (), {"now": staticmethod(lambda: start + timedelta(hours=5))})()
    w.adjust_prices("i1", start, D("0.1"))
    assert (snap.bid, snap.ask, snap.last, snap.ref_price) == (D(100), D("100.1"), D(100), D(99))
    # An old message arriving late is scaled; a post-split one is not.
    assert w._adjusted("i1", Trade("AAPL", T0, D(1000), D(1))).price == D(100)
    assert w._adjusted("i1", Trade("AAPL", start + timedelta(hours=4), D(101), D(1))).price == 101


# --------------------------------------------------------------------------- API


async def test_api(client):
    app = client.app
    acct = (
        await client.post("/api/v1/accounts", json={"name": "T", "starting_balance": "1000"})
    ).json()
    assert acct["dividends_receivable"] == "0"
    async with app.state.sessionmaker() as s:
        inst = await instrument(s, "AAPL")
        s.add(
            CorporateAction(
                id="api-1", type=ActionType.CASH_DIVIDEND, symbol="AAPL",
                effective_date=date(2099, 1, 2), cash=D("0.25"),
            )
        )  # fmt: skip
        await s.commit()
    rows = (await client.get(f"/api/v1/instruments/{inst.id}/corporate-actions")).json()
    assert rows[0]["description"] == "Dividend $0.25/share"
    assert rows[0]["status"] == "pending"
    r = await client.get(f"/api/v1/accounts/{acct['id']}/corporate-actions")
    assert r.status_code == 200 and r.json() == []


async def test_order_adjustments_reach_the_engine(env: Env):
    inst = await buy(env, "AAPL", "10")
    order = await env.place(inst, Side.BUY, OrderType.LIMIT, "10", limit_price=D(90), tif=GTC)
    await apply(env, type=ActionType.FORWARD_SPLIT, symbol="AAPL", effective_date=EX,
                rate=D(2))  # fmt: skip
    await env.drain()
    wo = env.engine.by_id[order.id]
    assert wo.terms.limit_price == D(45)
    async with env.maker() as s:
        o = await s.get(Order, order.id)
        assert o.qty == 20
