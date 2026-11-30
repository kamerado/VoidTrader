"""Builds OHLCV bars for several timeframes at once from a stream of trades."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from voidtrader.marketdata.types import Bar, Timeframe, Trade, bucket_end, bucket_start

LIVE_TIMEFRAMES: tuple[Timeframe, ...] = tuple(Timeframe)


@dataclass(frozen=True, slots=True)
class BarUpdate:
    timeframe: Timeframe
    bar: Bar
    closed: bool


class BarBuilder:
    """One per instrument. Feed it trades; it reports updated and closed bars.

    A bar closes when a trade lands in a later bucket, or when ``flush(now)`` is called
    after the bucket's end (so quiet markets still close their bars). Trades older than
    the current bar are dropped — they arrive late and the REST history will be
    authoritative for that period anyway.
    """

    def __init__(self, tz: ZoneInfo, timeframes: tuple[Timeframe, ...] = LIVE_TIMEFRAMES) -> None:
        self.tz = tz
        self.timeframes = timeframes
        self._current: dict[Timeframe, Bar] = {}
        self._ends: dict[Timeframe, datetime] = {}
        self.late_trades = 0

    def current(self, tf: Timeframe) -> Bar | None:
        return self._current.get(tf)

    def on_trade(self, trade: Trade) -> list[BarUpdate]:
        if trade.snapshot or trade.size < 0:
            return []
        updates: list[BarUpdate] = []
        late = False
        for tf in self.timeframes:
            start = bucket_start(trade.ts, tf, self.tz)
            bar = self._current.get(tf)
            if bar is not None and start < bar.ts:
                late = True
                continue
            if bar is not None and start > bar.ts:
                updates.append(BarUpdate(tf, bar, closed=True))
                bar = None
            if bar is None:
                bar = Bar(start, trade.price, trade.price, trade.price, trade.price, trade.size, 1)
                self._ends[tf] = bucket_end(start, tf, self.tz)
            else:
                bar = bar.with_trade(trade.price, trade.size)
            self._current[tf] = bar
            updates.append(BarUpdate(tf, bar, closed=False))
        self.late_trades += late
        return updates

    def flush(self, now: datetime) -> list[BarUpdate]:
        """Close every bar whose bucket has ended by ``now``."""
        closed = []
        for tf, bar in list(self._current.items()):
            if now >= self._ends[tf]:
                closed.append(BarUpdate(tf, bar, closed=True))
                del self._current[tf]
                del self._ends[tf]
        return closed
