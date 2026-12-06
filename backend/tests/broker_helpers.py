"""Shared fixtures/helpers for broker tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.ledger import balances, entry_balances
from voidtrader.broker.models import LedgerAccount, LedgerEntry
from voidtrader.refdata.models import Instrument

D = Decimal
# Tuesday 2026-12-01 10:00 New York — US market open.
T0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
CFG = BrokerConfig()


def quote(bid: str, ask: str, ts: datetime = T0, last: str | None = None) -> QuoteView:
    return QuoteView(D(bid), D(ask), D(last) if last else None, ts - timedelta(seconds=1))


async def instrument(session, symbol: str) -> Instrument:
    stmt = select(Instrument).where(Instrument.symbol == symbol)
    return (await session.execute(stmt)).scalar_one()


async def assert_ledger_balanced(session, account_id: str) -> dict:
    """Every transaction sums to zero, so the whole ledger must too (per currency)."""
    rows = (
        (await session.execute(select(LedgerEntry).where(LedgerEntry.account_id == account_id)))
        .scalars()
        .all()
    )
    by_txn: dict[str, Decimal] = {}
    for r in rows:
        by_txn[r.txn_id] = by_txn.get(r.txn_id, D(0)) + r.amount
    assert all(v == 0 for v in by_txn.values()), by_txn
    bal = await balances(session, account_id)
    assert sum(bal.values(), D(0)) == 0
    # The running balances must match a full recompute from the entries.
    assert bal == await entry_balances(session, account_id)
    return {k[0]: v for k, v in bal.items()}


def cash_of(bal: dict) -> Decimal:
    return bal.get(LedgerAccount.CASH, D(0))


# --------------------------------------------------------------------------- engine test harness

from voidtrader.broker import oms as _oms  # noqa: E402
from voidtrader.broker.engine import SimExchange  # noqa: E402
from voidtrader.broker.models import Order, OrderType  # noqa: E402
from voidtrader.marketdata.types import L1Snapshot, Quote  # noqa: E402


class Env:
    def __init__(self, maker, redis, clock, account):
        self.maker, self.redis, self.clock, self.account = maker, redis, clock, account
        self.snaps: dict[str, L1Snapshot] = {}
        self.cfg = CFG
        self.engine = SimExchange(maker, redis, CFG, clock, self.snaps.get)

    def use_cfg(self, cfg):
        self.cfg = cfg
        self.engine.cfg = cfg

    def quote_for(self, iid):
        snap = self.snaps.get(iid)
        return None if snap is None else QuoteView(snap.bid, snap.ask, snap.last, snap.quote_ts)

    async def inst(self, symbol):
        async with self.maker() as s:
            return await instrument(s, symbol)

    def set_quote(self, inst, bid, ask, age=1, size="1"):
        snap = self.snaps.setdefault(inst.id, L1Snapshot(inst.id, inst.symbol, "fake"))
        snap.apply(
            Quote(
                inst.symbol,
                self.clock.now() - timedelta(seconds=age),
                D(bid),
                D(size),
                D(ask),
                D(size),
            )
        )
        return snap

    async def place(self, inst, side, type_=OrderType.MARKET, qty="1", **kw):
        snap = self.snaps.get(inst.id)
        q = quote(str(snap.bid), str(snap.ask), self.clock.now()) if snap else None
        r = _oms.OrderRequest(
            account_id=self.account.id,
            instrument_id=inst.id,
            side=side,
            type=type_,
            qty=D(qty),
            **kw,
        )
        async with self.maker() as s:
            quotes = {iid: v for iid in self.snaps if (v := self.quote_for(iid))}
            order, _ = await _oms.place_order(s, r, q, self.clock.now(), self.cfg, quotes)
        self.engine.on_order_notice(order.id)
        # Like the API: also hand the engine any linked legs (OCO partners work at once).
        async with self.maker() as s:
            from sqlalchemy import or_, select

            conds = [Order.parent_id == order.id]
            if order.oco_group:
                conds.append(Order.oco_group == order.oco_group)
            for leg_id in (
                await s.execute(select(Order.id).where(or_(*conds), Order.id != order.id))
            ).scalars():
                self.engine.on_order_notice(leg_id)
        await self.drain()
        return await self.order(order.id)

    async def tick(self, inst, event):
        snap = self.snaps[inst.id]
        snap.apply(event)
        self.engine.on_market_event(inst.id, event, snap)
        await self.drain()

    async def drain(self):
        while not self.engine.queue.empty():
            kind, oid, m = self.engine.queue.get_nowait()
            await self.engine.process(kind, oid, m)
            self.engine.busy.discard(oid)

    async def order(self, order_id) -> Order:
        async with self.maker() as s:
            return await s.get(Order, order_id)
