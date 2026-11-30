"""Queries over reference data."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.refdata.models import AssetClass, Exchange, Instrument, InstrumentStatus


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_instruments(
    session: AsyncSession,
    query: str | None = None,
    asset_class: AssetClass | None = None,
    exchange: str | None = None,
    include_inactive: bool = False,
    limit: int = 50,
) -> Sequence[Instrument]:
    """Search by symbol prefix or name substring.

    Ranking tiers (until we have volume data to rank by popularity):
      0 exact symbol                      AAPL
      1 symbol + separator suffix         BRK.B, BTC-USD   (share classes, pairs)
      2 other symbol prefix               AAPB
      3 name is exactly the query         "Bitcoin / US Dollar" (pair base asset)
      4 name starts with query            "Bitcoin Infrastructure Acquisition"
      5 name contains query               "Grayscale Bitcoin Trust"
    Ties: USD-quoted first, then shorter symbol, then alphabetical.
    """
    stmt = select(Instrument)
    if not include_inactive:
        stmt = stmt.where(Instrument.status == InstrumentStatus.ACTIVE)
    if asset_class is not None:
        stmt = stmt.where(Instrument.asset_class == asset_class)
    if exchange:
        stmt = stmt.where(Instrument.exchange_code == exchange.upper())

    q = (query or "").strip()
    if q:
        sym = q.upper()
        esc_sym, esc_q = _escape_like(sym), _escape_like(q)
        sym_prefix = f"{esc_sym}%"
        stmt = stmt.where(
            or_(
                Instrument.symbol.like(sym_prefix, escape="\\"),
                Instrument.name.ilike(f"%{esc_q}%", escape="\\"),
            )
        )
        rank = case(
            (Instrument.symbol == sym, 0),
            (
                or_(*(Instrument.symbol.like(f"{esc_sym}{sep}%", escape="\\") for sep in ".-/")),
                1,
            ),
            (Instrument.symbol.like(sym_prefix, escape="\\"), 2),
            # The asset named exactly the query; pairs are named "Bitcoin / US Dollar".
            (
                or_(
                    func.lower(Instrument.name) == q.lower(),
                    Instrument.name.ilike(f"{esc_q} /%", escape="\\"),
                ),
                3,
            ),
            (Instrument.name.ilike(f"{esc_q}%", escape="\\"), 4),
            else_=5,
        )
        usd_first = case((Instrument.currency == "USD", 0), else_=1)
        stmt = stmt.order_by(rank, usd_first, func.length(Instrument.symbol), Instrument.symbol)
    else:
        stmt = stmt.order_by(Instrument.symbol)

    result = await session.execute(stmt.limit(limit))
    return result.scalars().all()


async def get_instrument(session: AsyncSession, instrument_id: str) -> Instrument | None:
    return await session.get(Instrument, instrument_id)


async def list_exchanges(session: AsyncSession) -> Sequence[Exchange]:
    result = await session.execute(select(Exchange).order_by(Exchange.code))
    return result.scalars().all()


async def count_instruments(session: AsyncSession) -> int:
    result = await session.execute(select(func.count()).select_from(Instrument))
    return int(result.scalar_one())
