"""Historical bars: a read-through cache over provider REST APIs.

For a request we compute the time span needed, look up which parts were already fetched
(``bar_coverage``), download only the gaps, store them, then answer from the database.
The newest, still-forming bar is always refetched. This doubles as gap backfill: after a
feed outage, the next chart load fills whatever is missing.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.core.clock import Clock, LiveClock
from voidtrader.marketdata.coverage import missing
from voidtrader.marketdata.sources import SourceRegistry, SourceUnavailable
from voidtrader.marketdata.store import add_coverage, get_coverage, load_bars, upsert_bars
from voidtrader.marketdata.types import Bar, Timeframe, bucket_end, bucket_start
from voidtrader.refdata.models import AssetClass, Instrument

log = logging.getLogger(__name__)

MAX_BARS = 5000


def lookback_factor(asset_class: AssetClass, tf: Timeframe) -> float:
    """How much wall-clock time ``n`` bars span relative to ``n * tf``. Crypto trades 24/7;
    stocks trade ~16h/day (incl. extended hours) on ~252 of 365 days."""
    if asset_class is AssetClass.CRYPTO:
        return 1.05
    return 1.6 if tf is Timeframe.D1 else 4.0


@dataclass(slots=True)
class HistoryResult:
    bars: list[Bar]
    source: str | None
    errors: list[str] = field(default_factory=list)


class HistoryService:
    def __init__(self, registry: SourceRegistry, clock: Clock | None = None) -> None:
        self.registry = registry
        self.clock = clock or LiveClock()
        self._locks: dict[tuple[str, Timeframe], asyncio.Lock] = {}

    async def get_bars(
        self,
        session: AsyncSession,
        instrument: Instrument,
        tf: Timeframe,
        limit: int = 500,
        end: datetime | None = None,
    ) -> HistoryResult:
        limit = max(1, min(limit, MAX_BARS))
        tz = ZoneInfo(instrument.exchange.timezone)
        now = self.clock.now()
        end = min(end or now, now)
        span = timedelta(seconds=tf.seconds * limit * lookback_factor(instrument.asset_class, tf))
        start = bucket_start(end - span, tf, tz)
        query_end = bucket_end(bucket_start(end, tf, tz), tf, tz)  # include forming bar

        source = self.registry.for_exchange(instrument.exchange_code)
        result = HistoryResult([], source.name if source else None)
        if source is None:
            reason = next(iter(self.registry.disabled.values()), "no data source configured")
            result.errors.append(reason)
        else:
            lock = self._locks.setdefault((instrument.id, tf), asyncio.Lock())
            async with lock:
                await self._fill(session, instrument, tf, start, end, tz, result)

        result.bars = await load_bars(session, instrument.id, tf, start, query_end, limit)
        return result

    async def _fill(
        self,
        session: AsyncSession,
        instrument: Instrument,
        tf: Timeframe,
        start: datetime,
        end: datetime,
        tz: ZoneInfo,
        result: HistoryResult,
    ) -> None:
        source = self.registry.for_exchange(instrument.exchange_code)
        assert source is not None
        forming = bucket_start(self.clock.now(), tf, tz)  # first incomplete bucket
        complete_until = min(bucket_end(bucket_start(end, tf, tz), tf, tz), forming)
        covered = await get_coverage(session, instrument.id, tf)
        gaps = missing((start, complete_until), covered) if start < complete_until else []
        try:
            for gap_start, gap_end in gaps:
                bars = await source.fetch_bars(instrument.symbol, tf, gap_start, gap_end)
                await upsert_bars(session, instrument.id, tf, bars, "rest", overwrite=True)
                await add_coverage(session, instrument.id, tf, [(gap_start, gap_end)])
            # The forming bar is never marked covered, so it is refreshed on every request.
            if end >= forming:
                tail_end = bucket_end(forming, tf, tz)
                bars = await source.fetch_bars(instrument.symbol, tf, forming, tail_end)
                await upsert_bars(session, instrument.id, tf, bars, "rest", overwrite=True)
            await session.commit()
        except SourceUnavailable as exc:
            await session.rollback()
            log.warning("history fetch failed for %s %s: %s", instrument.symbol, tf, exc)
            result.errors.append(str(exc))
