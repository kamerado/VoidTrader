"""Paper accounts: create, deposit, reset, and value them against live prices."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.execution import close_order, lock_account
from voidtrader.broker.ledger import Leg, balances, cash_round, post
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    AccountType,
    LedgerAccount,
    MarginCall,
    MarginCallStatus,
    Order,
    OrderStatus,
    Position,
    PositionLot,
)
from voidtrader.broker.risk import Assessment, PositionValue, assess
from voidtrader.broker.risk import mark_price as mark_price
from voidtrader.corporate.models import CorporateActionEntry, EntryStatus

MAX_BALANCE = Decimal(1_000_000_000)


async def create_account(
    session: AsyncSession,
    name: str,
    starting_balance: Decimal,
    now: datetime,
    currency: str = "USD",
    type_: AccountType = AccountType.CASH,
    owner_id: str | None = None,
) -> Account:
    if not 0 < starting_balance <= MAX_BALANCE:
        raise ValueError("starting balance must be between 0 and 1,000,000,000")
    starting_balance = cash_round(starting_balance, currency)
    acct = Account(
        name=name.strip()[:64] or "Paper",
        base_currency=currency,
        starting_balance=starting_balance,
        type=type_,
        settings={},
        owner_id=owner_id,
    )
    session.add(acct)
    await session.flush()
    post(
        session,
        acct.id,
        currency,
        [Leg(LedgerAccount.CASH, starting_balance), Leg(LedgerAccount.CAPITAL, -starting_balance)],
        "deposit",
        now,
        memo="initial paper deposit",
    )
    await session.commit()
    return acct


async def list_accounts(session: AsyncSession, user: Any = None) -> Sequence[Account]:
    """Every account, or only ``user``'s (a ``voidtrader.auth.models.User``)."""
    stmt = select(Account).order_by(Account.created_at)
    if user is not None:
        from voidtrader.auth.service import owned

        stmt = stmt.where(owned(Account.owner_id, user))
    return (await session.execute(stmt)).scalars().all()


async def ensure_default_account(
    session: AsyncSession, starting_balance: Decimal, now: datetime
) -> None:
    count = (await session.execute(select(func.count()).select_from(Account))).scalar_one()
    if not count:
        await create_account(session, "Paper", starting_balance, now)


async def deposit(session: AsyncSession, account_id: str, amount: Decimal, now: datetime) -> None:
    acct = await lock_account(session, account_id)
    amount = cash_round(amount, acct.base_currency)
    if amount == 0 or abs(amount) > MAX_BALANCE:
        raise ValueError("amount must be non-zero and at most 1,000,000,000")
    if amount < 0:
        cash = (await balances(session, acct.id)).get(
            (LedgerAccount.CASH, acct.base_currency), Decimal(0)
        )
        if cash + amount < 0:
            raise ValueError("cannot withdraw more cash than the account holds")
    post(
        session,
        acct.id,
        acct.base_currency,
        [Leg(LedgerAccount.CASH, amount), Leg(LedgerAccount.CAPITAL, -amount)],
        "deposit",
        now,
        memo="paper deposit" if amount > 0 else "paper withdrawal",
    )
    await session.commit()


async def reset_account(session: AsyncSession, account_id: str, now: datetime) -> list[Order]:
    """Start over: cancel working orders, drop positions, restore the starting balance.
    History (orders, fills, ledger) is kept; the reset itself is a ledger transaction."""
    acct = await lock_account(session, account_id)
    open_orders = (
        (
            await session.execute(
                select(Order).where(Order.account_id == acct.id, Order.status.in_(PENDING_STATUSES))
            )
        )
        .scalars()
        .all()
    )
    for o in open_orders:
        close_order(session, o, OrderStatus.CANCELED, now, "account reset")
    for call in await open_margin_calls(session, acct.id):
        call.status, call.resolved_at = MarginCallStatus.CANCELED, now
    pending = await session.execute(
        select(CorporateActionEntry).where(
            CorporateActionEntry.account_id == acct.id,
            CorporateActionEntry.status == EntryStatus.PENDING,
        )
    )
    for entry in pending.scalars():  # the reset zeroes the receivable
        entry.status = EntryStatus.CANCELED
    await session.execute(delete(PositionLot).where(PositionLot.account_id == acct.id))
    await session.execute(delete(Position).where(Position.account_id == acct.id))
    # Move every ledger to its fresh-account balance. Balances always sum to zero, so the
    # adjustments (target - current) do too.
    bal = await balances(session, acct.id)
    ccy = acct.base_currency
    target = {
        LedgerAccount.CASH: acct.starting_balance,
        LedgerAccount.CAPITAL: -acct.starting_balance,
    }
    legs = [
        Leg(la, target.get(la, Decimal(0)) - bal.get((la, ccy), Decimal(0))) for la in LedgerAccount
    ]
    post(session, acct.id, ccy, legs, "reset", now, memo="account reset")
    await session.commit()
    return list(open_orders)


async def open_margin_calls(session: AsyncSession, account_id: str) -> list[MarginCall]:
    stmt = select(MarginCall).where(
        MarginCall.account_id == account_id, MarginCall.status == MarginCallStatus.OPEN
    )
    return list((await session.execute(stmt.order_by(MarginCall.issued_at))).scalars().all())


async def set_account_type(session: AsyncSession, account_id: str, type_: AccountType) -> None:
    """Upgrade to margin, or go back to cash once nothing is borrowed or short."""
    acct = await lock_account(session, account_id)
    if acct.type is type_:
        await session.commit()
        return
    if type_ is AccountType.CASH:
        cash = (await balances(session, acct.id)).get(
            (LedgerAccount.CASH, acct.base_currency), Decimal(0)
        )
        held = (
            await session.execute(select(Position.qty).where(Position.account_id == acct.id))
        ).scalars()
        if any(q < 0 for q in held):  # compared in Python: SQLite stores decimals as text
            raise ValueError("cover your short positions before switching to a cash account")
        if cash < 0:
            raise ValueError("repay the margin loan (negative cash) before switching to cash")
        if await open_margin_calls(session, acct.id):
            raise ValueError("meet the open margin call before switching to a cash account")
    acct.type = type_
    await session.commit()


# --------------------------------------------------------------------------- valuation


@dataclass(slots=True)
class AccountValue:
    account: Account
    cash: Decimal
    receivable: Decimal
    reserved: Decimal
    buying_power: Decimal
    positions_value: Decimal
    equity: Decimal
    capital: Decimal  # net deposits
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    total_pnl: Decimal
    risk: Assessment
    positions: list[PositionValue] = field(default_factory=list)


async def value_account(
    session: AsyncSession, account: Account, quotes: dict[str, QuoteView], cfg: BrokerConfig
) -> AccountValue:
    ccy = account.base_currency
    bal = await balances(session, account.id)
    capital = -bal.get((LedgerAccount.CAPITAL, ccy), Decimal(0))
    realized = -bal.get((LedgerAccount.REALIZED_PNL, ccy), Decimal(0))
    a = await assess(session, account, quotes, cfg)
    return AccountValue(
        account=account,
        cash=a.cash,
        receivable=a.receivable,
        reserved=a.reserved,
        buying_power=a.buying_power,
        positions_value=a.positions_value,
        equity=a.equity,
        capital=capital,
        realized_pnl=realized,
        unrealized_pnl=a.unrealized_pnl,
        total_pnl=a.equity - capital,
        risk=a,
        positions=a.positions,
    )
