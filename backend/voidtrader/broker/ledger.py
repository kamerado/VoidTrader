"""Double-entry ledger. Money never changes by editing a balance: every movement is a set
of immutable entries that sum to zero per currency, and balances are sums of entries.
That makes every cent auditable — the same discipline real brokers use."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.models import LedgerAccount, LedgerBalance, LedgerEntry
from voidtrader.core.ids import new_id

# Minor units per currency for cash amounts. Unknown currencies keep 8 decimals.
_MINOR_UNITS = {"USD": 2, "EUR": 2, "GBP": 2, "JPY": 0, "CAD": 2, "AUD": 2, "CHF": 2}


def cash_round(amount: Decimal, currency: str) -> Decimal:
    places = _MINOR_UNITS.get(currency.upper(), 8)
    return amount.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


class UnbalancedTransaction(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Leg:
    ledger: LedgerAccount
    amount: Decimal


def post(
    session: AsyncSession,
    account_id: str,
    currency: str,
    legs: Sequence[Leg],
    kind: str,
    ts: datetime,
    *,
    instrument_id: str | None = None,
    order_id: str | None = None,
    fill_id: str | None = None,
    memo: str | None = None,
) -> str:
    """Record one balanced transaction. Zero-amount legs are skipped. Returns the txn id."""
    if sum((leg.amount for leg in legs), Decimal(0)) != 0:
        raise UnbalancedTransaction(f"legs do not balance: {legs!r}")
    txn_id = new_id()
    for leg in legs:
        if leg.amount == 0:
            continue
        session.add(
            LedgerEntry(
                account_id=account_id,
                txn_id=txn_id,
                ts=ts,
                ledger=leg.ledger,
                currency=currency,
                amount=leg.amount,
                kind=kind,
                instrument_id=instrument_id,
                order_id=order_id,
                fill_id=fill_id,
                memo=memo,
            )
        )
    return txn_id


async def balances(
    session: AsyncSession, account_id: str
) -> dict[tuple[LedgerAccount, str], Decimal]:
    """Balance per (ledger account, currency), including this session's unsaved entries."""
    await session.flush()  # folds pending entries into the running balances
    stmt = select(LedgerBalance.ledger, LedgerBalance.currency, LedgerBalance.amount).where(
        LedgerBalance.account_id == account_id
    )
    return {(lg, ccy): amt for lg, ccy, amt in (await session.execute(stmt)).all()}


async def entry_balances(
    session: AsyncSession, account_id: str
) -> dict[tuple[LedgerAccount, str], Decimal]:
    """Balances recomputed from every entry (the source of truth; slow for long histories)."""
    await session.flush()
    stmt = select(LedgerEntry.ledger, LedgerEntry.currency, LedgerEntry.amount).where(
        LedgerEntry.account_id == account_id
    )
    # Summed in Python: exact Decimal arithmetic on every database (SQLite stores text).
    out: dict[tuple[LedgerAccount, str], Decimal] = defaultdict(lambda: Decimal(0))
    for ledger, currency, amount in (await session.execute(stmt)).all():
        out[(ledger, currency)] += amount
    return dict(out)


async def cash_balance(session: AsyncSession, account_id: str, currency: str) -> Decimal:
    return (await balances(session, account_id)).get((LedgerAccount.CASH, currency), Decimal(0))


async def entry_count(session: AsyncSession, account_id: str) -> int:
    stmt = select(func.count()).select_from(LedgerEntry).where(LedgerEntry.account_id == account_id)
    return int((await session.execute(stmt)).scalar_one())
