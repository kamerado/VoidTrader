"""Equity history: periodic snapshots of every account's value, and queries over them."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.accounts import value_account
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.models import Account, EquitySnapshot, Position

NEW_YORK = ZoneInfo("America/New_York")


async def held_instrument_ids(session: AsyncSession) -> set[str]:
    """Instruments in any account — the worker streams these so P&L stays live."""
    return set((await session.execute(select(Position.instrument_id).distinct())).scalars())


async def record_snapshots(
    session: AsyncSession,
    quote_for: Callable[[str], QuoteView | None],
    cfg: BrokerConfig,
    now: datetime,
) -> int:
    accounts = (await session.execute(select(Account))).scalars().all()
    for acct in accounts:
        ids = (
            (
                await session.execute(
                    select(Position.instrument_id).where(Position.account_id == acct.id)
                )
            )
            .scalars()
            .all()
        )
        quotes = {iid: q for iid in ids if (q := quote_for(iid)) is not None}
        v = await value_account(session, acct, quotes, cfg)
        session.add(
            EquitySnapshot(
                account_id=acct.id, ts=now, equity=v.equity, cash=v.cash, capital=v.capital
            )
        )
    await session.commit()
    return len(accounts)


async def equity_history(
    session: AsyncSession, account_id: str, since: datetime | None, max_points: int = 500
) -> Sequence[EquitySnapshot]:
    stmt = select(EquitySnapshot).where(EquitySnapshot.account_id == account_id)
    if since is not None:
        stmt = stmt.where(EquitySnapshot.ts >= since)
    rows = (await session.execute(stmt.order_by(EquitySnapshot.ts))).scalars().all()
    if len(rows) <= max_points:
        return rows
    step = len(rows) / max_points  # keep evenly spaced points, always including the last
    picked = [rows[int(i * step)] for i in range(max_points - 1)]
    return [*picked, rows[-1]]


def start_of_day(now: datetime) -> datetime:
    """'Today' starts at midnight New York time (US-market convention)."""
    local = now.astimezone(NEW_YORK)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(now.tzinfo)


async def day_start_baseline(
    session: AsyncSession, account: Account, now: datetime
) -> tuple[Decimal, Decimal] | None:
    """(equity, capital) as of the start of today: the last snapshot before midnight NY,
    else the first snapshot today. None if there is no history yet."""
    sod = start_of_day(now)
    before = (
        await session.execute(
            select(EquitySnapshot)
            .where(EquitySnapshot.account_id == account.id, EquitySnapshot.ts < sod)
            .order_by(EquitySnapshot.ts.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if before is None:
        before = (
            await session.execute(
                select(EquitySnapshot)
                .where(
                    EquitySnapshot.account_id == account.id,
                    EquitySnapshot.ts >= sod,
                    EquitySnapshot.ts <= now + timedelta(seconds=1),
                )
                .order_by(EquitySnapshot.ts)
                .limit(1)
            )
        ).scalar_one_or_none()
    return None if before is None else (before.equity, before.capital)
