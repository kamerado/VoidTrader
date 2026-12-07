"""Historical bars for backtests, cached on disk as Parquet.

Bars come from the same sources as the charts (Alpaca for stocks — split-adjusted —
Coinbase for crypto) and are stored one file per source, symbol, timeframe and month::

    <data dir>/bars/alpaca/AAPL/5m/2025-03.parquet

Months that are over are fetched once and kept; the current month is always refetched.
Parquet is columnar and compressed: two years of 5-minute bars for a stock is ~3 MB and
loads in milliseconds, so repeated backtests don't touch the network.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl

from voidtrader.core.clock import Clock, LiveClock
from voidtrader.marketdata.sources import SourceRegistry
from voidtrader.marketdata.types import Timeframe

log = logging.getLogger(__name__)

SCHEMA: dict[str, Any] = {
    "ts": pl.Datetime("us", "UTC"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
}


class DataUnavailable(Exception):
    """No source can provide this history."""


@dataclass(frozen=True, slots=True)
class HistBar:
    """One bar of history. ``ts`` is the bar's start (UTC); prices are floats for speed."""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


def months(start: datetime, end: datetime) -> Iterator[tuple[int, int]]:
    """(year, month) for every month overlapping [start, end)."""
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        if datetime(y, m, 1, tzinfo=UTC) >= end:
            break
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def _runs(todo: list[tuple[int, int]]) -> Iterator[list[tuple[int, int]]]:
    """Split a sorted list of (year, month) into runs of consecutive months."""
    run: list[tuple[int, int]] = []
    for y, m in todo:
        if run and (y * 12 + m) - (run[-1][0] * 12 + run[-1][1]) != 1:
            yield run
            run = []
        run.append((y, m))
    if run:
        yield run


def month_bounds(y: int, m: int) -> tuple[datetime, datetime]:
    nxt = (y + 1, 1) if m == 12 else (y, m + 1)
    return datetime(y, m, 1, tzinfo=UTC), datetime(*nxt, 1, tzinfo=UTC)


def _safe(symbol: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", symbol)


#: The current (unfinished) month of each series, kept in memory for a few minutes so the
#: trials of an optimisation don't download it again for every run.
_RECENT: dict[Path, tuple[float, pl.DataFrame]] = {}
RECENT_TTL = 300.0


class BarCache:
    def __init__(self, root: Path, registry: SourceRegistry | None, clock: Clock | None = None):
        self.root = root
        self.registry = registry
        self.clock = clock or LiveClock()
        self.fetched = 0  # months downloaded (for tests and progress output)

    def path(self, source: str, symbol: str, tf: Timeframe, y: int, m: int) -> Path:
        return self.root / "bars" / source / _safe(symbol) / tf.value / f"{y:04d}-{m:02d}.parquet"

    async def load(
        self, symbol: str, exchange_code: str, tf: Timeframe, start: datetime, end: datetime
    ) -> pl.DataFrame:
        """Bars with start <= ts < end, oldest first."""
        src = self.registry.for_exchange(exchange_code) if self.registry else None
        source = getattr(src, "cache_key", src.name) if src else None
        now = self.clock.now()
        frames: list[pl.DataFrame] = []
        todo: list[tuple[int, int]] = []  # months to download, in order
        for y, m in months(start, end):
            lo, hi = month_bounds(y, m)
            complete = hi <= now
            path = self.path(source or "none", symbol, tf, y, m)
            if complete and path.exists():
                frames.append(pl.read_parquet(path))
                continue
            recent = _RECENT.get(path)
            if not complete and recent is not None and time.monotonic() - recent[0] < RECENT_TTL:
                frames.append(recent[1])
                continue
            if src is None:
                raise DataUnavailable(f"no market-data source for {symbol} ({exchange_code})")
            todo.append((y, m))
        # Consecutive months come in one request: 20 years of daily bars is one call
        # instead of 240 (which also ran into the providers' rate limits).
        for run in _runs(todo):
            assert src is not None
            lo, hi = month_bounds(*run[0])[0], month_bounds(*run[-1])[1]
            bars = await src.fetch_bars(symbol, tf, lo, min(hi, now))
            self.fetched += len(run)
            whole = pl.DataFrame(
                {
                    "ts": [b.ts for b in bars],
                    "open": [float(b.open) for b in bars],
                    "high": [float(b.high) for b in bars],
                    "low": [float(b.low) for b in bars],
                    "close": [float(b.close) for b in bars],
                    "volume": [float(b.volume) for b in bars],
                },
                schema=SCHEMA,
            )
            for y, m in run:
                m_lo, m_hi = month_bounds(y, m)
                df = whole.filter((pl.col("ts") >= m_lo) & (pl.col("ts") < m_hi))
                key = getattr(src, "cache_key", src.name)  # read again: after any fallback
                path = self.path(key, symbol, tf, y, m)
                if m_hi <= now:
                    # Write then rename: several backtests may fetch the same month at once.
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
                    df.write_parquet(tmp)
                    os.replace(tmp, path)
                else:
                    _RECENT[path] = (time.monotonic(), df)
                frames.append(df)
        if not frames:
            return pl.DataFrame(schema=SCHEMA)
        df = pl.concat(frames).unique("ts", keep="last").sort("ts")
        return df.filter((pl.col("ts") >= start) & (pl.col("ts") < end))


def to_bars(df: pl.DataFrame) -> list[HistBar]:
    return [HistBar(*row) for row in df.select(list(SCHEMA)).iter_rows()]
