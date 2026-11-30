from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from voidtrader.marketdata.bars import BarBuilder
from voidtrader.marketdata.coverage import merge, missing
from voidtrader.marketdata.feed import backoff_delay
from voidtrader.marketdata.types import (
    L1Snapshot,
    Quote,
    Reference,
    Timeframe,
    Trade,
    bucket_end,
    bucket_start,
    parse_ts,
)

NY = ZoneInfo("America/New_York")
UTCZ = ZoneInfo("UTC")
D = Decimal


def t(h: int, m: int, s: int = 0, day: int = 2) -> datetime:
    return datetime(2026, 1, day, h, m, s, tzinfo=UTC)


@pytest.mark.parametrize(
    ("tf", "expected"),
    [
        (Timeframe.M1, t(14, 37)),
        (Timeframe.M5, t(14, 35)),
        (Timeframe.M15, t(14, 30)),
        (Timeframe.H1, t(14, 0)),
        (Timeframe.D1, t(0, 0)),
    ],
)
def test_bucket_start_utc(tf, expected):
    assert bucket_start(t(14, 37, 42), tf, UTCZ) == expected


def test_daily_bucket_uses_exchange_timezone_and_dst():
    # 02:00 UTC on Jan 2 is still Jan 1 in New York (EST, UTC-5): bar starts 05:00 UTC Jan 1.
    assert bucket_start(t(2, 0), Timeframe.D1, NY) == datetime(2026, 1, 1, 5, tzinfo=UTC)
    # DST starts 2026-03-08: that day is 23 hours long in New York.
    start = bucket_start(datetime(2026, 3, 8, 12, tzinfo=UTC), Timeframe.D1, NY)
    assert start == datetime(2026, 3, 8, 5, tzinfo=UTC)
    assert bucket_end(start, Timeframe.D1, NY) - start == timedelta(hours=23)


def test_parse_ts_handles_nanoseconds_and_z():
    assert parse_ts("2026-01-02T14:30:00.123456789Z") == datetime(
        2026, 1, 2, 14, 30, 0, 123456, tzinfo=UTC
    )
    assert parse_ts("2026-01-02T14:30:00Z") == t(14, 30)
    assert parse_ts("2026-01-02T09:30:00-05:00") == t(14, 30)


def trade(ts: datetime, price: str, size: str = "1", snapshot: bool = False) -> Trade:
    return Trade("BTC-USD", ts, D(price), D(size), snapshot=snapshot)


def test_bar_builder_ohlcv_and_close_on_new_bucket():
    b = BarBuilder(UTCZ, (Timeframe.M1, Timeframe.M5))
    b.on_trade(trade(t(10, 0, 5), "100", "2"))
    b.on_trade(trade(t(10, 0, 20), "105", "1"))
    b.on_trade(trade(t(10, 0, 40), "98", "0.5"))
    bar = b.current(Timeframe.M1)
    assert (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.trade_count) == (
        D(100),
        D(105),
        D(98),
        D(98),
        D("3.5"),
        3,
    )
    updates = b.on_trade(trade(t(10, 1, 1), "99"))
    closed = [u for u in updates if u.closed]
    assert [(u.timeframe, u.bar.ts) for u in closed] == [(Timeframe.M1, t(10, 0))]
    assert b.current(Timeframe.M5).volume == D("4.5")  # 5m bar still open


def test_bar_builder_ignores_snapshot_and_late_trades():
    b = BarBuilder(UTCZ, (Timeframe.M1,))
    assert b.on_trade(trade(t(10, 0), "100", snapshot=True)) == []
    b.on_trade(trade(t(10, 1), "100"))
    assert b.on_trade(trade(t(10, 0, 59), "50")) == []
    assert b.late_trades == 1
    assert b.current(Timeframe.M1).low == D(100)


def test_bar_builder_flush_closes_quiet_bars():
    b = BarBuilder(UTCZ, (Timeframe.M1, Timeframe.H1))
    b.on_trade(trade(t(10, 0, 30), "100"))
    assert b.flush(t(10, 0, 59)) == []
    closed = b.flush(t(10, 1, 0))
    assert [u.timeframe for u in closed] == [Timeframe.M1]
    assert b.current(Timeframe.M1) is None and b.current(Timeframe.H1) is not None


def test_snapshot_merges_and_ignores_stale_events():
    snap = L1Snapshot("id", "BTC-USD", "coinbase")
    assert snap.apply(Quote("BTC-USD", t(10, 0, 1), D(1), D(2), D(3), D(4)))
    assert not snap.apply(Quote("BTC-USD", t(10, 0, 0), D(9), D(9), D(9), D(9)))
    assert snap.bid == D(1)
    assert snap.apply(trade(t(10, 0, 2), "2.5"))
    assert snap.apply(Reference("BTC-USD", t(10, 0), D("2.0"), "open_24h"))
    assert not snap.apply(Reference("BTC-USD", t(10, 0), D("2.0"), "open_24h"))
    d = snap.to_dict()
    assert d["last"] == "2.5" and d["ref_price"] == "2" and d["quote_ts"] == "2026-01-02T10:00:01Z"


def test_coverage_merge_and_missing():
    a, b, c, e = t(1, 0), t(2, 0), t(3, 0), t(5, 0)
    assert merge([(c, e), (a, b), (b, c)]) == [(a, e)]
    assert missing((a, e), []) == [(a, e)]
    assert missing((a, e), [(b, c)]) == [(a, b), (c, e)]
    assert missing((a, c), [(a, e)]) == []
    assert missing((b, e), [(a, t(2, 30)), (t(4, 0), t(6, 0))]) == [(t(2, 30), t(4, 0))]


def test_backoff_grows_and_is_capped():
    assert 0.25 <= backoff_delay(0) <= 0.5
    assert 2 <= backoff_delay(3) <= 4
    assert all(30 <= backoff_delay(20) <= 60 for _ in range(50))
