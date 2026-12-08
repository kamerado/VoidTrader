from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.auth.models import User
from voidtrader.auth.service import owned, owns
from voidtrader.refdata.models import Instrument, InstrumentStatus
from voidtrader.watchlists.models import Watchlist, WatchlistItem

DEFAULT_SYMBOLS = [
    ("BTC-USD", "COINBASE"),
    ("ETH-USD", "COINBASE"),
    ("SOL-USD", "COINBASE"),
    ("AAPL", "XNAS"),
    ("NVDA", "XNAS"),
    ("SPY", "ARCX"),
]


class WatchlistError(ValueError):
    pass


async def list_watchlists(session: AsyncSession, user: User) -> Sequence[Watchlist]:
    stmt = (
        select(Watchlist)
        .where(owned(Watchlist.owner_id, user))
        .order_by(Watchlist.position, Watchlist.created_at)
    )
    return (await session.execute(stmt)).scalars().all()


async def get_watchlist(session: AsyncSession, watchlist_id: str, user: User) -> Watchlist | None:
    wl = await session.get(Watchlist, watchlist_id)
    return wl if wl is not None and owns(wl.owner_id, user) else None


async def create_watchlist(session: AsyncSession, name: str, user: User) -> Watchlist:
    count = (
        await session.execute(
            select(func.count()).select_from(Watchlist).where(owned(Watchlist.owner_id, user))
        )
    ).scalar_one()
    wl = Watchlist(
        name=name.strip()[:64] or "Watchlist", position=int(count), items=[], owner_id=user.id
    )
    session.add(wl)
    await session.commit()
    return wl


async def add_item(session: AsyncSession, wl: Watchlist, instrument_id: str) -> Watchlist:
    inst = await session.get(Instrument, instrument_id)
    if inst is None:
        raise WatchlistError("instrument not found")
    if any(i.instrument_id == instrument_id for i in wl.items):
        return wl
    if len(wl.items) >= 200:
        raise WatchlistError("watchlist is full (200 symbols)")
    pos = max((i.position for i in wl.items), default=-1) + 1
    wl.items.append(WatchlistItem(instrument_id=instrument_id, position=pos, instrument=inst))
    await session.commit()
    return wl


async def remove_item(session: AsyncSession, wl: Watchlist, instrument_id: str) -> Watchlist:
    wl.items = [i for i in wl.items if i.instrument_id != instrument_id]
    await session.commit()
    return wl


async def watched_instrument_ids(session: AsyncSession) -> set[str]:
    """Every active instrument on any watchlist (the worker always streams these)."""
    stmt = (
        select(WatchlistItem.instrument_id)
        .join(Instrument, Instrument.id == WatchlistItem.instrument_id)
        .where(Instrument.status == InstrumentStatus.ACTIVE)
    )
    return set((await session.execute(stmt)).scalars().all())


async def ensure_default_watchlist(session: AsyncSession) -> None:
    """Create a starter watchlist on a fresh install."""
    if (await session.execute(select(func.count()).select_from(Watchlist))).scalar_one():
        return
    await create_default_watchlist(session, None)


async def create_default_watchlist(session: AsyncSession, owner_id: str | None) -> None:
    wl = Watchlist(name="Main", position=0, items=[], owner_id=owner_id)
    for pos, (symbol, exchange) in enumerate(DEFAULT_SYMBOLS):
        inst = (
            await session.execute(
                select(Instrument).where(
                    Instrument.symbol == symbol, Instrument.exchange_code == exchange
                )
            )
        ).scalar_one_or_none()
        if inst is not None:
            wl.items.append(WatchlistItem(instrument_id=inst.id, position=pos, instrument=inst))
    session.add(wl)
    await session.commit()
