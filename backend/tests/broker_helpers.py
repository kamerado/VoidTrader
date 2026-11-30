"""Shared fixtures/helpers for broker tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.ledger import balances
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
    return {k[0]: v for k, v in bal.items()}


def cash_of(bal: dict) -> Decimal:
    return bal.get(LedgerAccount.CASH, D(0))
