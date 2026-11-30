"""Bar storage (a TimescaleDB hypertable on Postgres) and fetched-range coverage."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import ForeignKey, Index, Integer, String, delete, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from voidtrader.db import Base, DecimalType, UTCDateTime
from voidtrader.marketdata.coverage import Interval, merge
from voidtrader.marketdata.types import Bar, Timeframe


class BarRow(Base):
    __tablename__ = "bars"

    instrument_id: Mapped[str] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    timeframe: Mapped[str] = mapped_column(String(4), primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    open: Mapped[Decimal] = mapped_column(DecimalType())
    high: Mapped[Decimal] = mapped_column(DecimalType())
    low: Mapped[Decimal] = mapped_column(DecimalType())
    close: Mapped[Decimal] = mapped_column(DecimalType())
    volume: Mapped[Decimal] = mapped_column(DecimalType())
    trade_count: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16))  # "rest" (authoritative) | "live"

    def to_bar(self) -> Bar:
        return Bar(
            self.ts, self.open, self.high, self.low, self.close, self.volume, self.trade_count
        )


class BarCoverage(Base):
    """Time ranges for which REST history has been fetched and stored completely."""

    __tablename__ = "bar_coverage"
    __table_args__ = (Index("ix_bar_coverage_key", "instrument_id", "timeframe"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id", ondelete="CASCADE"))
    timeframe: Mapped[str] = mapped_column(String(4))
    start: Mapped[datetime] = mapped_column(UTCDateTime())
    end: Mapped[datetime] = mapped_column(UTCDateTime())


async def upsert_bars(
    session: AsyncSession,
    instrument_id: str,
    tf: Timeframe,
    bars: Sequence[Bar],
    source: str,
    overwrite: bool,
) -> None:
    """Insert bars. ``overwrite`` replaces existing rows (REST is authoritative); otherwise
    existing rows are kept (live bars never clobber REST history)."""
    if not bars:
        return
    dialect = session.get_bind().dialect.name
    insert = postgresql.insert if dialect == "postgresql" else sqlite.insert
    rows = [
        {
            "instrument_id": instrument_id,
            "timeframe": tf.value,
            "ts": b.ts,
            "open": b.open,
            "high": b.high,
            "low": b.low,
            "close": b.close,
            "volume": b.volume,
            "trade_count": b.trade_count,
            "source": source,
        }
        for b in bars
    ]
    for i in range(0, len(rows), 1000):
        stmt = insert(BarRow).values(rows[i : i + 1000])
        keys = ["instrument_id", "timeframe", "ts"]
        if overwrite:
            cols = ("open", "high", "low", "close", "volume", "trade_count", "source")
            stmt = stmt.on_conflict_do_update(
                index_elements=keys, set_={c: stmt.excluded[c] for c in cols}
            )
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=keys)
        await session.execute(stmt)


async def load_bars(
    session: AsyncSession,
    instrument_id: str,
    tf: Timeframe,
    start: datetime,
    end: datetime,
    limit: int,
) -> list[Bar]:
    """Newest ``limit`` bars in [start, end), returned oldest first."""
    stmt = (
        select(BarRow)
        .where(
            BarRow.instrument_id == instrument_id,
            BarRow.timeframe == tf.value,
            BarRow.ts >= start,
            BarRow.ts < end,
        )
        .order_by(BarRow.ts.desc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [r.to_bar() for r in reversed(rows)]


async def get_coverage(session: AsyncSession, instrument_id: str, tf: Timeframe) -> list[Interval]:
    stmt = select(BarCoverage.start, BarCoverage.end).where(
        BarCoverage.instrument_id == instrument_id, BarCoverage.timeframe == tf.value
    )
    return [(s, e) for s, e in (await session.execute(stmt)).all()]


async def add_coverage(
    session: AsyncSession, instrument_id: str, tf: Timeframe, new: Sequence[Interval]
) -> None:
    """Record newly covered ranges, merging with existing ones (keeps the table tiny)."""
    if not new:
        return
    merged = merge([*await get_coverage(session, instrument_id, tf), *new])
    await session.execute(
        delete(BarCoverage).where(
            BarCoverage.instrument_id == instrument_id, BarCoverage.timeframe == tf.value
        )
    )
    session.add_all(
        BarCoverage(instrument_id=instrument_id, timeframe=tf.value, start=s, end=e)
        for s, e in merged
    )
