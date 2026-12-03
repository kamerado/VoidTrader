"""Paper accounts: create, deposit, reset, and value them against live prices."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.execution import close_order, lock_account
from voidtrader.broker.ledger import Leg, balances, cash_round, post
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    LedgerAccount,
    Order,
    OrderStatus,
    Position,
    PositionLot,
)
from voidtrader.broker.oms import reserved_cash

MAX_BALANCE = Decimal(1_000_000_000)


async def create_account(
    session: AsyncSession,
    name: str,
    starting_balance: Decimal,
    now: datetime,
    currency: str = "USD",
) -> Account:
    if not 0 < starting_balance <= MAX_BALANCE:
        raise ValueError("starting balance must be between 0 and 1,000,000,000")
    starting_balance = cash_round(starting_balance, currency)
    acct = Account(
        name=name.strip()[:64] or "Paper",
        base_currency=currency,
        starting_balance=starting_balance,
        settings={},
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


async def list_accounts(session: AsyncSession) -> Sequence[Account]:
    return (await session.execute(select(Account).order_by(Account.created_at))).scalars().all()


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


# --------------------------------------------------------------------------- valuation


@dataclass(slots=True)
class PositionValue:
    position: Position
    price: Decimal | None  # mark price
    market_value: Decimal | None
    unrealized_pnl: Decimal | None


@dataclass(slots=True)
class AccountValue:
    account: Account
    cash: Decimal
    reserved: Decimal
    buying_power: Decimal
    positions_value: Decimal
    equity: Decimal
    capital: Decimal  # net deposits
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    total_pnl: Decimal
    positions: list[PositionValue] = field(default_factory=list)


def mark_price(quote: QuoteView | None) -> Decimal | None:
    """Longs are marked at the BID: what you could actually sell for right now. Falls back
    to the last trade when there is no bid (e.g. market closed)."""
    if quote is None:
        return None
    return quote.bid if quote.bid is not None else quote.last


async def value_account(
    session: AsyncSession, account: Account, quotes: dict[str, QuoteView], cfg: BrokerConfig
) -> AccountValue:
    ccy = account.base_currency
    bal = await balances(session, account.id)
    cash = bal.get((LedgerAccount.CASH, ccy), Decimal(0))
    capital = -bal.get((LedgerAccount.CAPITAL, ccy), Decimal(0))
    realized = -bal.get((LedgerAccount.REALIZED_PNL, ccy), Decimal(0))
    reserved = await reserved_cash(session, account, cfg)
    positions = (
        (await session.execute(select(Position).where(Position.account_id == account.id)))
        .scalars()
        .all()
    )
    values: list[PositionValue] = []
    pos_value = unrealized = Decimal(0)
    for p in positions:
        price = mark_price(quotes.get(p.instrument_id))
        if price is None:
            # No quote yet: value at cost so equity isn't misleadingly low.
            values.append(PositionValue(p, None, None, None))
            pos_value += p.cost_basis
            continue
        mv = cash_round(price * p.qty * p.instrument.multiplier, ccy)
        upnl = mv - p.cost_basis
        values.append(PositionValue(p, price, mv, upnl))
        pos_value += mv
        unrealized += upnl
    equity = cash + pos_value
    return AccountValue(
        account=account,
        cash=cash,
        reserved=cash_round(reserved, ccy),
        buying_power=cash_round(max(Decimal(0), cash - reserved), ccy),
        positions_value=pos_value,
        equity=equity,
        capital=capital,
        realized_pnl=realized,
        unrealized_pnl=unrealized,
        total_pnl=equity - capital,
        positions=values,
    )
