import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import fakeredis
import pytest
from sqlalchemy import select

from tests.fakes import FakeSource, fake_registry
from voidtrader.core.clock import SimClock
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.marketdata import keys
from voidtrader.marketdata.history import HistoryService
from voidtrader.marketdata.store import BarRow
from voidtrader.marketdata.types import FeedState, FeedStatus, Quote, Timeframe, Trade
from voidtrader.marketdata.worker import MarketDataWorker
from voidtrader.models import Base
from voidtrader.refdata.models import Instrument
from voidtrader.refdata.seed import seed
from voidtrader.watchlists.service import ensure_default_watchlist

D = Decimal
T0 = datetime(2026, 1, 2, 12, 0, 30, tzinfo=UTC)


@pytest.fixture
async def maker():
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    mk = make_sessionmaker(engine)
    async with mk() as s:
        await seed(s, "fixture")
        await ensure_default_watchlist(s)
    yield mk
    await engine.dispose()


async def instrument(session, symbol: str) -> Instrument:
    return (
        await session.execute(select(Instrument).where(Instrument.symbol == symbol))
    ).scalar_one()


# --------------------------------------------------------------------------- history


async def test_history_fetches_gaps_once_and_always_refreshes_forming_bar(maker):
    src = FakeSource()
    clock = SimClock(T0)
    history = HistoryService(fake_registry(src), clock)
    async with maker() as s:
        btc = await instrument(s, "BTC-USD")
        r1 = await history.get_bars(s, btc, Timeframe.M1, limit=10)
    assert len(r1.bars) == 10 and r1.source == "fake" and r1.errors == []
    assert r1.bars[-1].ts == datetime(2026, 1, 2, 12, 0, tzinfo=UTC)  # forming bar included
    assert [c[3] for c in src.calls] == [
        T0.replace(second=0),
        T0.replace(second=0) + timedelta(minutes=1),
    ]

    src.calls.clear()
    async with maker() as s:
        await history.get_bars(s, btc, Timeframe.M1, limit=10)
    assert len(src.calls) == 1  # only the forming bar; the rest is cached

    clock.advance(timedelta(minutes=5))
    src.calls.clear()
    async with maker() as s:
        r3 = await history.get_bars(s, btc, Timeframe.M1, limit=10)
    gap = src.calls[0]
    assert (gap[2], gap[3]) == (
        datetime(2026, 1, 2, 12, 0, tzinfo=UTC),
        datetime(2026, 1, 2, 12, 5, tzinfo=UTC),
    )
    assert r3.bars[-1].ts == datetime(2026, 1, 2, 12, 5, tzinfo=UTC)


async def test_history_without_source_reports_why(maker):
    history = HistoryService(fake_registry(), SimClock(T0))
    async with maker() as s:
        aapl = await instrument(s, "AAPL")
        r = await history.get_bars(s, aapl, Timeframe.D1, limit=5)
    assert r.bars == [] and r.source is None and "ALPACA" in r.errors[0]


# --------------------------------------------------------------------------- worker


async def test_worker_streams_watchlist_and_viewed_symbols(maker):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    src = FakeSource(snapshots=[Trade("BTC-USD", T0, D("50000"), D("0.1"), snapshot=True)])
    worker = MarketDataWorker(maker, redis, fake_registry(src), clock=SimClock(T0))

    await worker.reconcile()
    # Default watchlist has BTC/ETH/SOL (crypto) and AAPL/NVDA/SPY (no stock source here).
    assert src.feed.desired == {"BTC-USD", "ETH-USD", "SOL-USD"}
    btc_id = next(t.instrument_id for t in worker.tracked.values() if t.symbol == "BTC-USD")
    assert worker.tracked[btc_id].snapshot.last == D("50000")  # from fetch_snapshots

    async with maker() as s:
        xrp = await instrument(s, "XRP-USD")
    await redis.set(keys.want_key(xrp.id), "1", ex=60)  # a chart is open on XRP
    await worker.reconcile()
    assert "XRP-USD" in src.feed.desired
    await redis.delete(keys.want_key(xrp.id))
    await worker.reconcile()
    assert "XRP-USD" not in src.feed.desired


async def test_worker_publishes_conflated_snapshots_and_persists_bars(maker):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    clock = SimClock(T0)
    worker = MarketDataWorker(maker, redis, fake_registry(), clock=clock)
    await worker.reconcile()
    btc_id = next(t.instrument_id for t in worker.tracked.values() if t.symbol == "BTC-USD")

    pubsub = redis.pubsub()
    await pubsub.subscribe(keys.quote_channel(btc_id), keys.bar_channel(btc_id, Timeframe.M1))
    await pubsub.get_message(timeout=0.1)
    await pubsub.get_message(timeout=0.1)

    for i in range(20):  # a burst of quotes → one published snapshot
        await worker.on_event(
            "fake",
            Quote("BTC-USD", T0 + timedelta(milliseconds=i), D(100 + i), D(1), D(101 + i), D(1)),
        )
    await worker.on_event("fake", Trade("BTC-USD", T0, D("100.5"), D("2")))
    await worker.on_event("fake", Trade("BTC-USD", T0 + timedelta(seconds=10), D("99"), D("1")))
    await worker.on_event("fake", Trade("BTC-USD", T0 + timedelta(minutes=1), D("98"), D("1")))
    await worker.publish()

    msgs = []
    while (m := await pubsub.get_message(timeout=0.1)) is not None:
        msgs.append(json.loads(m["data"]))
    quotes = [m for m in msgs if m["type"] == "quote"]
    bars = [m for m in msgs if m["type"] == "bar"]
    assert len(quotes) == 1 and quotes[0]["bid"] == "119" and quotes[0]["last"] == "98"
    assert [(b["closed"], b["bar"]["t"]) for b in bars] == [
        (True, "2026-01-02T12:00:00Z"),
        (False, "2026-01-02T12:01:00Z"),
    ]
    assert bars[0]["bar"]["v"] == "3" and bars[0]["bar"]["h"] == "100.5"
    assert json.loads(await redis.get(keys.snapshot_key(btc_id)))["bid"] == "119"

    clock.advance(timedelta(minutes=10))
    await worker.publish()  # time-based close of the remaining bars
    await worker.persist()
    async with maker() as s:
        rows = (
            (
                await s.execute(
                    select(BarRow).where(BarRow.instrument_id == btc_id, BarRow.timeframe == "1m")
                )
            )
            .scalars()
            .all()
        )
    assert sorted((r.ts.minute, r.close, r.source) for r in rows) == [
        (0, D("99"), "live"),
        (1, D("98"), "live"),
    ]
    await pubsub.aclose()


async def test_worker_status_is_stored_with_ttl_and_published(maker):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    worker = MarketDataWorker(maker, redis, fake_registry(), clock=SimClock(T0))
    await worker.on_status(FeedStatus("fake", FeedState.CONNECTED, T0))
    raw = await redis.get(keys.status_key("fake"))
    assert json.loads(raw)["state"] == "connected"
    assert 0 < await redis.ttl(keys.status_key("fake")) <= keys.STATUS_TTL_SECONDS
