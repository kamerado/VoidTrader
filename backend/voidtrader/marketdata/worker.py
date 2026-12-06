"""Market-data ingest worker (runs as its own process: ``voidtrader marketdata``).

Responsibilities:
  1. Decide what to stream: every watchlist symbol + anything a UI client is viewing
     (``md:want:*`` keys with a TTL, refreshed by the API while someone watches).
  2. Run one Feed per provider and keep its subscriptions in sync.
  3. Merge events into an L1 snapshot per instrument and build live bars.
  4. Publish to Redis, *conflated*: at most one snapshot / one bar update per instrument
     per publish tick, however many messages arrived. Real platforms do this too —
     a UI can't use 50 updates/second, and it keeps Redis and browsers calm.
  5. Store closed bars (never overwriting authoritative REST history).
  6. Host the simulated exchange, the margin desk and the corporate-actions desk, which
     need every tick (or the latest prices) in-process.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.engine import SimExchange
from voidtrader.broker.equity import held_instrument_ids, record_snapshots
from voidtrader.broker.margin_desk import MarginDesk
from voidtrader.core.clock import Clock, LiveClock
from voidtrader.corporate.alpaca import ActionSource
from voidtrader.corporate.desk import CorporateActionDesk
from voidtrader.marketdata import keys
from voidtrader.marketdata.bars import BarBuilder, BarUpdate
from voidtrader.marketdata.feed import Feed
from voidtrader.marketdata.sources import SourceRegistry, SourceUnavailable
from voidtrader.marketdata.store import upsert_bars
from voidtrader.marketdata.types import (
    Bar,
    FeedState,
    FeedStatus,
    L1Snapshot,
    MarketEvent,
    Quote,
    Reference,
    Timeframe,
    Trade,
)
from voidtrader.refdata.models import Instrument, InstrumentStatus
from voidtrader.watchlists.service import watched_instrument_ids

log = logging.getLogger(__name__)

PRICE_STEP = Decimal("0.0001")


def _scale(v: Decimal | None, f: Decimal) -> Decimal | None:
    return None if v is None else (v * f).quantize(PRICE_STEP)


def _scale_size(v: Decimal | None, f: Decimal) -> Decimal | None:
    return None if v is None else (v / f).quantize(PRICE_STEP)


def adjust_event(event: MarketEvent, f: Decimal) -> MarketEvent:
    """A pre-split price in post-split terms (prices x f, sizes / f)."""
    match event:
        case Quote():
            return replace(
                event,
                bid=_scale(event.bid, f),
                ask=_scale(event.ask, f),
                bid_size=_scale_size(event.bid_size, f),
                ask_size=_scale_size(event.ask_size, f),
            )
        case Trade():
            return replace(
                event,
                price=(event.price * f).quantize(PRICE_STEP),
                size=(event.size / f).quantize(PRICE_STEP),
            )
        case Reference():
            return replace(event, price=(event.price * f).quantize(PRICE_STEP))


@dataclass(slots=True)
class Tracked:
    instrument_id: str
    symbol: str
    source: str
    snapshot: L1Snapshot
    builder: BarBuilder


def quote_message(snap: L1Snapshot) -> str:
    return json.dumps({"type": "quote", **snap.to_dict()})


def bar_message(instrument_id: str, tf: Timeframe, bar: Bar, closed: bool) -> str:
    return json.dumps(
        {
            "type": "bar",
            "instrument_id": instrument_id,
            "timeframe": tf.value,
            "closed": closed,
            "bar": bar.to_dict(),
        }
    )


def status_message(status: FeedStatus) -> str:
    return json.dumps({"type": "status", **status.to_dict()})


class MarketDataWorker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        redis: Redis,
        registry: SourceRegistry,
        clock: Clock | None = None,
        reconcile_interval: float = 5.0,
        publish_interval: float = 0.2,
        persist_interval: float = 1.0,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.redis = redis
        self.registry = registry
        self.clock = clock or LiveClock()
        self.reconcile_interval = reconcile_interval
        self.publish_interval = publish_interval
        self.persist_interval = persist_interval

        self.feeds: dict[str, Feed] = {
            name: src.create_feed(self.on_event, self.on_status, self.clock)
            for name, src in registry.sources.items()
        }
        self.statuses: dict[str, FeedStatus] = {}
        self.tracked: dict[str, Tracked] = {}
        self._by_symbol: dict[tuple[str, str], Tracked] = {}
        self._dirty_snapshots: set[str] = set()
        self._dirty_bars: dict[tuple[str, Timeframe], Bar] = {}
        self._closed_bars: list[tuple[str, Timeframe, Bar]] = []
        self._to_persist: list[tuple[str, Timeframe, Bar]] = []
        self._reconcile_now = asyncio.Event()
        #: The simulated exchange (fill engine), attached by ``attach_exchange``.
        self.exchange: SimExchange | None = None
        self.margin_desk: MarginDesk | None = None
        self.corporate_desk: CorporateActionDesk | None = None
        #: Split days: instrument -> (ex-date start, price factor). Prices stamped before
        #: the ex-date (yesterday's close, the last overnight trade) are pre-split.
        self.adjustments: dict[str, tuple[datetime, Decimal]] = {}

    def attach_exchange(self, cfg: BrokerConfig) -> SimExchange:
        """Run the fill engine in this process so it sees every tick."""
        self.exchange = SimExchange(
            self.sessionmaker,
            self.redis,
            cfg,
            self.clock,
            snapshot_for=lambda iid: t.snapshot if (t := self.tracked.get(iid)) else None,
            on_interest_changed=self._reconcile_now.set,
        )
        self.margin_desk = MarginDesk(
            self.sessionmaker,
            self.redis,
            cfg,
            self.clock,
            self.quote_for,
            on_order_notice=self.exchange.on_order_notice,
        )
        return self.exchange

    def attach_corporate_actions(self, source: ActionSource | None) -> CorporateActionDesk:
        """Apply splits, dividends, mergers … (needs the exchange for order notices)."""
        self.corporate_desk = CorporateActionDesk(
            self.sessionmaker,
            self.redis,
            self.clock,
            source,
            self.last_trade,
            on_order_notice=self.exchange.on_order_notice if self.exchange else lambda _id: None,
            on_price_adjust=self.adjust_prices,
            on_instrument_changed=self.forget,
        )
        return self.corporate_desk

    def last_trade(self, iid: str) -> tuple[Decimal, datetime] | None:
        t = self.tracked.get(iid)
        if t is None or t.snapshot.last is None or t.snapshot.trade_ts is None:
            return None
        return t.snapshot.last, t.snapshot.trade_ts

    def adjust_prices(self, iid: str, start: datetime, factor: Decimal) -> None:
        """A split took effect today: show older prices in post-split terms, so P&L,
        margin and the fill engine don't see a 10x jump before the first new trade."""
        self.adjustments[iid] = (start, factor)
        t = self.tracked.get(iid)
        if t is None:
            return
        snap = t.snapshot
        if snap.quote_ts is not None and snap.quote_ts < start:
            snap.bid, snap.ask = _scale(snap.bid, factor), _scale(snap.ask, factor)
            snap.bid_size = _scale_size(snap.bid_size, factor)
            snap.ask_size = _scale_size(snap.ask_size, factor)
        if snap.trade_ts is not None and snap.trade_ts < start:
            snap.last = _scale(snap.last, factor)
            snap.last_size = _scale_size(snap.last_size, factor)
        snap.ref_price = _scale(snap.ref_price, factor)  # yesterday's close
        self._dirty_snapshots.add(iid)

    def forget(self, iid: str) -> None:
        """An instrument was renamed or delisted: resubscribe from fresh reference data."""
        t = self.tracked.pop(iid, None)
        if t is not None:
            self._by_symbol.pop((t.source, t.symbol), None)
        self._reconcile_now.set()

    def _adjusted(self, iid: str, event: MarketEvent) -> MarketEvent:
        adj = self.adjustments.get(iid)
        if adj is None or event.ts >= adj[0]:
            return event
        if self.clock.now() - adj[0] > timedelta(days=2):
            del self.adjustments[iid]
            return event
        return adjust_event(event, adj[1])

    def quote_for(self, iid: str) -> QuoteView | None:
        t = self.tracked.get(iid)
        if t is None:
            return None
        snap = t.snapshot
        return QuoteView(snap.bid, snap.ask, snap.last, snap.quote_ts)

    # ------------------------------------------------------------------ event intake

    async def on_event(self, source: str, event: MarketEvent) -> None:
        t = self._by_symbol.get((source, event.symbol))
        if t is None:
            return  # late message for something we just unsubscribed
        if self.adjustments:
            event = self._adjusted(t.instrument_id, event)
        if t.snapshot.apply(event):
            self._dirty_snapshots.add(t.instrument_id)
        if isinstance(event, Trade):
            for update in t.builder.on_trade(event):
                self._on_bar(t.instrument_id, update)
        if self.exchange is not None:
            self.exchange.on_market_event(t.instrument_id, event, t.snapshot)

    def _on_bar(self, instrument_id: str, update: BarUpdate) -> None:
        key = (instrument_id, update.timeframe)
        if update.closed:
            self._dirty_bars.pop(key, None)
            self._closed_bars.append((instrument_id, update.timeframe, update.bar))
            self._to_persist.append((instrument_id, update.timeframe, update.bar))
        else:
            self._dirty_bars[key] = update.bar

    async def on_status(self, status: FeedStatus) -> None:
        self.statuses[status.source] = status
        log.info(
            "feed %s: %s%s",
            status.source,
            status.state,
            f" ({status.detail})" if status.detail else "",
        )
        await self._write_status(status)
        await self.redis.publish(keys.STATUS_CHANNEL, status_message(status))

    async def _write_status(self, status: FeedStatus) -> None:
        await self.redis.set(
            keys.status_key(status.source), status_message(status), ex=keys.STATUS_TTL_SECONDS
        )

    # ------------------------------------------------------------------ subscriptions

    async def wanted_ids(self) -> set[str]:
        async with self.sessionmaker() as session:
            wanted = await watched_instrument_ids(session)
        async for key in self.redis.scan_iter(match=keys.WANT_PATTERN, count=500):
            wanted.add(str(key).rsplit(":", 1)[-1])
        if self.exchange is not None:  # working orders need prices to fill
            wanted |= self.exchange.instrument_ids()
            async with self.sessionmaker() as session:  # positions need live P&L
                wanted |= await held_instrument_ids(session)
        return wanted

    async def reconcile(self) -> None:
        wanted = await self.wanted_ids()
        for iid in set(self.tracked) - wanted:
            t = self.tracked.pop(iid)
            self._by_symbol.pop((t.source, t.symbol), None)

        new_ids = wanted - set(self.tracked)
        added: dict[str, list[str]] = defaultdict(list)
        if new_ids:
            async with self.sessionmaker() as session:
                rows = (
                    (
                        await session.execute(
                            select(Instrument).where(
                                Instrument.id.in_(new_ids),
                                Instrument.status == InstrumentStatus.ACTIVE,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            for inst in rows:
                src = self.registry.for_exchange(inst.exchange_code)
                if src is None:
                    continue
                t = Tracked(
                    inst.id,
                    inst.symbol,
                    src.name,
                    L1Snapshot(inst.id, inst.symbol, src.name),
                    BarBuilder(ZoneInfo(inst.exchange.timezone)),
                )
                self.tracked[inst.id] = t
                self._by_symbol[(src.name, inst.symbol)] = t
                added[src.name].append(inst.symbol)

        for name, feed in self.feeds.items():
            feed.set_symbols({t.symbol for t in self.tracked.values() if t.source == name})

        for name, symbols in added.items():
            try:
                for event in await self.registry.sources[name].fetch_snapshots(symbols):
                    await self.on_event(name, event)
            except SourceUnavailable as exc:
                log.warning("initial snapshot from %s failed: %s", name, exc)

    # ------------------------------------------------------------------ periodic work

    async def publish(self) -> None:
        now = self.clock.now()
        for t in self.tracked.values():
            for update in t.builder.flush(now):
                self._on_bar(t.instrument_id, update)

        if not (self._dirty_snapshots or self._dirty_bars or self._closed_bars):
            return
        pipe = self.redis.pipeline(transaction=False)
        for iid in self._dirty_snapshots:
            if (tr := self.tracked.get(iid)) is not None:
                msg = quote_message(tr.snapshot)
                pipe.set(keys.snapshot_key(iid), msg)
                pipe.publish(keys.quote_channel(iid), msg)
        for iid, tf, bar in self._closed_bars:
            pipe.publish(keys.bar_channel(iid, tf), bar_message(iid, tf, bar, closed=True))
        for (iid, tf), bar in self._dirty_bars.items():
            pipe.publish(keys.bar_channel(iid, tf), bar_message(iid, tf, bar, closed=False))
        self._dirty_snapshots.clear()
        self._dirty_bars.clear()
        self._closed_bars.clear()
        await pipe.execute()

    async def persist(self) -> None:
        if not self._to_persist:
            return
        batch, self._to_persist = self._to_persist, []
        grouped: dict[tuple[str, Timeframe], list[Bar]] = defaultdict(list)
        for iid, tf, bar in batch:
            grouped[(iid, tf)].append(bar)
        async with self.sessionmaker() as session:
            for (iid, tf), bars in grouped.items():
                await upsert_bars(session, iid, tf, bars, "live", overwrite=False)
            await session.commit()

    async def snapshot_equity(self) -> None:
        """Record every account's value (for equity curves and today's P&L)."""
        if self.exchange is None:
            return
        async with self.sessionmaker() as session:
            await record_snapshots(session, self.quote_for, self.exchange.cfg, self.clock.now())

    async def _corporate_loop(self, desk: CorporateActionDesk) -> None:
        try:
            await desk.load_adjustments()
        except Exception:
            log.exception("loading split adjustments failed")
        await asyncio.sleep(20.0)  # let the first snapshots arrive (cash in lieu uses them)
        while True:
            try:
                await desk.tick()
            except Exception:
                log.exception("corporate actions step failed")
            await asyncio.sleep(60.0)

    async def _every(self, interval: float, fn: Any, name: str) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await fn()
            except Exception:
                log.exception("worker %s step failed", name)

    async def _reconcile_loop(self) -> None:
        while True:
            try:
                await self.reconcile()
            except Exception:
                log.exception("reconcile failed")
            self._reconcile_now.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._reconcile_now.wait(), self.reconcile_interval)

    async def _control_loop(self) -> None:
        pubsub = self.redis.pubsub()
        await pubsub.subscribe(keys.CONTROL_CHANNEL)
        try:
            async for msg in pubsub.listen():
                if msg.get("type") == "message":
                    self._reconcile_now.set()
        finally:
            await pubsub.aclose()

    async def _status_heartbeat(self) -> None:
        for status in self.statuses.values():
            await self._write_status(status)

    async def run(self) -> None:
        for name, reason in self.registry.disabled.items():
            await self.on_status(FeedStatus(name, FeedState.DISABLED, self.clock.now(), reason))
        for name in self.feeds:
            await self.on_status(FeedStatus(name, FeedState.IDLE, self.clock.now()))
        log.info("market-data worker started (sources: %s)", ", ".join(self.feeds) or "none")
        try:
            async with asyncio.TaskGroup() as tg:
                for feed in self.feeds.values():
                    tg.create_task(feed.run())
                tg.create_task(self._reconcile_loop())
                if self.exchange is not None:
                    tg.create_task(self.exchange.run())
                    tg.create_task(self._every(60.0, self.snapshot_equity, "equity"))
                if self.margin_desk is not None:
                    tg.create_task(self._every(5.0, self.margin_desk.check, "margin"))
                    tg.create_task(self._every(60.0, self.margin_desk.daily, "margin-daily"))
                if self.corporate_desk is not None:
                    tg.create_task(self._corporate_loop(self.corporate_desk))
                tg.create_task(self._control_loop())
                tg.create_task(self._every(self.publish_interval, self.publish, "publish"))
                tg.create_task(self._every(self.persist_interval, self.persist, "persist"))
                tg.create_task(self._every(5.0, self._status_heartbeat, "status"))
        finally:
            try:
                await self.persist()
            except Exception:
                log.exception("final persist failed")
