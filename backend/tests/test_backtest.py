"""Backtester: data cache, fill timing (no look-ahead), order types inside bars, sessions,
cash vs margin, metrics, report and CLI."""

from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from voidtrader.backtest import data
from voidtrader.backtest.data import BarCache, months
from voidtrader.backtest.engine import Backtester, BacktestResult, BacktestSettings, FillRecord
from voidtrader.backtest.metrics import compute, drawdown, round_trips
from voidtrader.backtest.report import build_report, summary_text
from voidtrader.core.clock import SimClock
from voidtrader.marketdata.sources import SourceRegistry
from voidtrader.marketdata.types import Bar as MdBar
from voidtrader.marketdata.types import Timeframe, bucket_start
from voidtrader.markets.calendar import NEW_YORK
from voidtrader.refdata.seed import EXCHANGES
from voidtrader.sdk import Bar, Fill, Order, Strategy

D = Decimal
ALL_EXCHANGES = frozenset(e[0] for e in EXCHANGES)
NOW = datetime(2027, 1, 1, tzinfo=UTC)  # "today" for the cache: every test month is complete


class WalkSource:
    """Deterministic pseudo-random bars around a slow sine wave, around the clock."""

    name = "walk"
    exchanges = ALL_EXCHANGES

    def __init__(self) -> None:
        self.calls = 0

    async def fetch_bars(
        self, symbol: str, tf: Timeframe, start: datetime, end: datetime
    ) -> list[MdBar]:
        self.calls += 1
        out = []
        ts = bucket_start(start, tf, NEW_YORK)
        while ts < end:
            if ts >= start:
                r = random.Random(f"{symbol}{ts.timestamp()}")
                base = 100 + 10 * math.sin(ts.timestamp() / 86400 / 5)
                o = base + r.uniform(-0.5, 0.5)
                c = o + r.uniform(-0.5, 0.5)
                out.append(
                    MdBar(ts, D(f"{o:.2f}"), D(f"{max(o, c) + 0.2:.2f}"),
                          D(f"{min(o, c) - 0.2:.2f}"), D(f"{c:.2f}"), D(1000))
                )  # fmt: skip
            ts = (
                ts + timedelta(days=1) if tf is Timeframe.D1 else ts + timedelta(seconds=tf.seconds)
            )
            if tf is Timeframe.D1:
                ts = bucket_start(ts + timedelta(hours=12), tf, NEW_YORK)
        return out

    async def aclose(self) -> None:
        pass


class ScriptedSource:
    """Serves exactly the bars given: {(symbol, timeframe): [(ts, o, h, l, c), ...]}."""

    name = "script"
    exchanges = ALL_EXCHANGES

    def __init__(
        self, bars: dict[tuple[str, str], list[tuple[datetime, float, float, float, float]]]
    ):
        self.bars = bars

    async def fetch_bars(self, symbol, tf, start, end):
        rows = self.bars.get((symbol, tf.value), [])
        return [
            MdBar(ts, D(str(o)), D(str(h)), D(str(lo)), D(str(c)), D(500))
            for ts, o, h, lo, c in rows
            if start <= ts < end
        ]

    async def aclose(self) -> None:
        pass


async def run(
    strategy: Strategy, source: Any, tmp_path, start: datetime, end: datetime, **kw: Any
) -> BacktestResult:
    cache = BarCache(tmp_path, SourceRegistry([source]), SimClock(NOW))
    settings = BacktestSettings(start=start, end=end, benchmark=kw.pop("benchmark", None), **kw)
    return await Backtester(strategy, settings, cache).run()


T = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)  # crypto trades around the clock


def minute_bars(
    *rows: tuple[float, float, float, float],
) -> list[tuple[datetime, float, float, float, float]]:
    return [(T + timedelta(minutes=i), *row) for i, row in enumerate(rows)]


# --------------------------------------------------------------------------- data cache


def test_months() -> None:
    got = list(months(datetime(2025, 11, 15, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)))
    assert got == [(2025, 11), (2025, 12), (2026, 1)]


async def test_bar_cache_keeps_finished_months(tmp_path, monkeypatch) -> None:
    src = WalkSource()
    clock = SimClock(datetime(2026, 3, 15, tzinfo=UTC))
    cache = BarCache(tmp_path, SourceRegistry([src]), clock)
    start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 3, 10, tzinfo=UTC)
    df = await cache.load("BTC-USD", "COINBASE", Timeframe.H1, start, end)
    assert src.calls == 1 and df.height == (31 + 28 + 9) * 24  # one request for all three
    assert df["ts"].is_sorted() and df["ts"].min() == start
    assert cache.path("walk", "BTC-USD", Timeframe.H1, 2026, 2).exists()
    assert not cache.path("walk", "BTC-USD", Timeframe.H1, 2026, 3).exists()  # still running
    again = await cache.load("BTC-USD", "COINBASE", Timeframe.H1, start, end)
    assert src.calls == 1  # the current month was fetched moments ago: kept in memory
    assert again.equals(df)
    monkeypatch.setattr(data, "RECENT_TTL", 0.0)
    again = await cache.load("BTC-USD", "COINBASE", Timeframe.H1, start, end)
    assert src.calls == 2  # once that expires, only the current month is fetched again
    assert cache.fetched == 4
    assert again.equals(df)


async def test_bar_cache_fetches_each_gap_once(tmp_path) -> None:
    src = WalkSource()
    clock = SimClock(datetime(2026, 6, 15, tzinfo=UTC))
    cache = BarCache(tmp_path, SourceRegistry([src]), clock)
    feb = (datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC))
    await cache.load("BTC-USD", "COINBASE", Timeframe.D1, *feb)
    assert src.calls == 1
    start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 5, 1, tzinfo=UTC)
    df = await cache.load("BTC-USD", "COINBASE", Timeframe.D1, start, end)
    assert src.calls == 3  # January, then March-April in one go; February from disk
    assert df.height == 31 + 28 + 31 + 30 and df["ts"].is_unique().all()
    for m in (1, 3, 4):
        assert cache.path("walk", "BTC-USD", Timeframe.D1, 2026, m).exists()


# --------------------------------------------------------------------------- fills


class BuyOnce(Strategy):
    symbol: str = "BTC-USD"
    timeframe: str = "1m"
    qty: float = 1.0

    def initialize(self) -> None:
        self.add_instrument(self.symbol)
        self.subscribe_bars(self.symbol, self.timeframe)
        self.seen: list[Bar] = []
        self.events: list[tuple[str, str]] = []

    def on_bar(self, bar: Bar) -> None:
        self.seen.append(bar)
        if len(self.seen) == 1:
            self.orders.buy(self.symbol, self.qty, tag="entry")

    def on_order(self, order: Order) -> None:
        self.events.append((order.tag or "", order.status))


async def test_market_order_fills_at_next_bar_open(tmp_path) -> None:
    src = ScriptedSource({("BTC-USD", "1m"): minute_bars(
        (100, 101, 99, 100.5), (102, 103, 101, 102.5), (103, 104, 102, 103.5),
    )})  # fmt: skip
    strat = BuyOnce()
    r = await run(strat, src, tmp_path, T, T + timedelta(minutes=3), spread_bps=10)
    [fill] = r.fills
    # Decided on bar 0's close; filled at bar 1's opening ask (102 + 5 bp, rounded up).
    assert fill.ts == T + timedelta(minutes=1)
    assert fill.price == pytest.approx(102.06)
    assert fill.commission == pytest.approx(102.06 * 0.006, abs=0.01)  # 60 bp taker fee
    assert strat.seen[0].end == T + timedelta(minutes=1)
    assert strat.events == [("entry", "new"), ("entry", "filled")]
    # Equity: cash after the buy + 1 coin at the last trade (bar 2's close).
    eq = r.equity[-1][1]
    assert eq == pytest.approx(100_000 - 102.06 - fill.commission + 103.5, abs=0.02)
    assert [p.symbol for p in r.final_positions] == ["BTC-USD"]


class StopAfterEntry(BuyOnce):
    stop: float = 95.0

    def on_fill(self, fill: Fill) -> None:
        if fill.side == "buy":
            self.orders.stop(self.symbol, "sell", fill.qty, self.stop, tag="stop")


async def test_stop_triggers_inside_a_bar(tmp_path) -> None:
    src = ScriptedSource({("BTC-USD", "1m"): minute_bars(
        (100, 100, 100, 100), (100, 101, 99, 100), (99, 99.5, 94, 98), (98, 99, 97, 98),
    )})  # fmt: skip
    r = await run(StopAfterEntry(), src, tmp_path, T, T + timedelta(minutes=4))
    buy, sell = r.fills
    assert buy.side == "buy" and sell.side == "sell" and sell.tag == "stop"
    bar2 = T + timedelta(minutes=2)
    assert bar2 < sell.ts < bar2 + timedelta(minutes=1)  # during the bar that dipped to 94
    assert 93.9 <= sell.price <= 95
    assert sell.realized_pnl is not None and sell.realized_pnl < 0


class LimitBuy(BuyOnce):
    limit: float = 97.0

    def on_bar(self, bar: Bar) -> None:
        self.seen.append(bar)
        if len(self.seen) == 1:
            self.order = self.orders.limit(self.symbol, "buy", 1, self.limit)


async def test_limit_order_fills_only_when_price_reaches_it(tmp_path) -> None:
    rows = minute_bars((100, 100, 100, 100), (100, 101, 98, 99), (99, 99, 96.5, 98))
    r = await run(LimitBuy(), ScriptedSource({("BTC-USD", "1m"): rows}), tmp_path, T,
                  T + timedelta(minutes=3))  # fmt: skip
    [fill] = r.fills
    assert fill.price == pytest.approx(97.0) and fill.ts > T + timedelta(minutes=2)
    r2 = await run(LimitBuy(limit=90), ScriptedSource({("BTC-USD", "1m"): rows}), tmp_path, T,
                   T + timedelta(minutes=3))  # fmt: skip
    assert r2.fills == [] and r2.orders == 1


# --------------------------------------------------------------------------- stocks


class DayTrader(Strategy):
    """Buys at the first bar of the day, exits at 15:55 New York with a scheduled job."""

    symbol: str = "AAPL"
    timeframe: str = "5m"

    def initialize(self) -> None:
        self.add_instrument(self.symbol)
        self.subscribe_bars(self.symbol, self.timeframe)
        self.schedule.every_day("15:55", self.flatten)
        self.bars = 0

    def on_bar(self, bar: Bar) -> None:
        self.bars += 1
        if bar.ts.astimezone(NEW_YORK).strftime("%H:%M") == "09:30":
            self.orders.buy(self.symbol, 10)

    def flatten(self) -> None:
        self.orders.close_position(self.symbol, tag="eod")


async def test_stock_session_schedule_and_benchmark(tmp_path) -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)  # Tuesday
    end = datetime(2026, 12, 5, tzinfo=UTC)  # Saturday: Tue, Wed, Thu, Fri
    strat = DayTrader()
    r = await run(strat, WalkSource(), tmp_path, start, end, benchmark="auto")
    assert r.bars == strat.bars == 4 * 78  # regular session only: 6.5 h of 5-minute bars
    assert len(r.fills) == 8
    for buy, sell in zip(r.fills[::2], r.fills[1::2], strict=True):
        assert buy.ts.astimezone(NEW_YORK).strftime("%H:%M") == "09:35"
        assert sell.ts.astimezone(NEW_YORK).strftime("%H:%M") == "15:55" and sell.tag == "eod"
    assert r.final_positions == []
    assert r.benchmark == "SPY" and len(r.benchmark_closes) == 4
    assert any("Survivorship" in w for w in r.warnings)
    stats = compute(r)
    assert stats["metrics"]["trades"] == 4
    assert stats["metrics"]["periods_per_year"] == 252


class DailySwing(Strategy):
    def initialize(self) -> None:
        self.add_instrument("MSFT")
        self.subscribe_bars("MSFT", "1d")
        self.closes: list[datetime] = []

    def on_bar(self, bar: Bar) -> None:
        self.closes.append(bar.end)
        if len(self.closes) == 1:
            self.orders.buy("MSFT", 5)


async def test_daily_bars_trade_at_the_session_open_and_close(tmp_path) -> None:
    start, end = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)
    strat = DailySwing()
    r = await run(strat, WalkSource(), tmp_path, start, end)
    assert [c.astimezone(NEW_YORK).strftime("%d %H:%M") for c in strat.closes] == [
        "01 16:00", "02 16:00", "03 16:00",
    ]  # fmt: skip
    [fill] = r.fills
    assert fill.ts.astimezone(NEW_YORK).strftime("%d %H:%M") == "02 09:30"


class ShortSeller(Strategy):
    def initialize(self) -> None:
        self.add_instrument("AAPL")
        self.subscribe_bars("AAPL", "1h")
        self.statuses: list[str] = []

    def on_bar(self, bar: Bar) -> None:
        if not self.statuses:
            self.statuses.append("sent")
            self.orders.sell("AAPL", 10)

    def on_order(self, order: Order) -> None:
        self.statuses.append(order.status)


async def test_shorting_needs_a_margin_account(tmp_path) -> None:
    start, end = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)
    cash = ShortSeller()
    r = await run(cash, WalkSource(), tmp_path, start, end)
    assert r.rejected == 1 and r.fills == [] and cash.statuses == ["sent", "rejected"]
    margin = ShortSeller()
    r = await run(margin, WalkSource(), tmp_path, start, end, margin=True)
    assert r.rejected == 0 and r.fills[0].side == "sell"
    assert r.final_positions[0].qty == -10


async def test_setup_errors(tmp_path) -> None:
    class Nothing(Strategy):
        pass

    class Unknown(Strategy):
        def initialize(self) -> None:
            self.add_instrument("NOPE")

    t0, t1 = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)
    with pytest.raises(ValueError, match="subscribed to no bars"):
        await run(Nothing(), WalkSource(), tmp_path, t0, t1)
    with pytest.raises(ValueError, match="unknown instrument"):
        await run(Unknown(), WalkSource(), tmp_path, t0, t1)
    with pytest.raises(ValueError, match="end must be after start"):
        BacktestSettings(start=t1, end=t0)


# --------------------------------------------------------------------------- metrics


def _fill(minute: int, side: str, qty: float, price: float, pnl: float | None = None) -> FillRecord:
    return FillRecord(T + timedelta(minutes=minute), "X", side, qty, price, 0.0, pnl, "o", None)


def test_round_trips() -> None:
    fills = [
        _fill(0, "buy", 10, 100),
        _fill(1, "buy", 10, 110),  # scale in: average entry 105
        _fill(2, "sell", 20, 120, pnl=300),  # flat: one winning trade
        _fill(3, "sell", 5, 120),  # open a short
        _fill(4, "buy", 10, 125, pnl=-25),  # flip: short closed, 5 long opened
    ]
    t1, t2, t3 = round_trips(fills)
    assert (t1.direction, t1.entry_price, t1.qty, t1.exit_price, t1.pnl) == (
        "long", 105, 20, 120, 300,
    )  # fmt: skip
    assert (t2.direction, t2.pnl, t2.exit_ts) == ("short", -25, T + timedelta(minutes=4))
    assert t3.open and t3.direction == "long" and t3.qty == 5


def test_drawdown() -> None:
    pts = [(T + timedelta(days=i), v) for i, v in enumerate([100, 120, 90, 110, 130, 125])]
    worst, days, series = drawdown(pts)
    assert worst == pytest.approx(-0.25)
    assert days == 3  # peak on day 1, recovered on day 4
    assert series[2] == pytest.approx(-0.25) and series[-1] == pytest.approx(125 / 130 - 1)


async def test_benchmark_days_line_up_with_the_strategy(tmp_path) -> None:
    """Holding the benchmark itself: beta and correlation close to 1. (Daily benchmark
    closes used to land on the day before, which made these numbers meaningless.)"""
    from voidtrader.sdk.examples.rebalance import Rebalance

    start, end = datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)
    for sym in ("AAPL", "ETH-USD"):
        strat = Rebalance(targets=f"{sym}:95", frequency="quarterly", band=50)
        r = await run(strat, WalkSource(), tmp_path, start, end, benchmark=sym)
        m = build_report(r)["metrics"]
        assert m["correlation"] > 0.99, (sym, m)
        assert m["beta"] == pytest.approx(0.95, abs=0.03), (sym, m)


async def test_report_is_json_and_readable(tmp_path) -> None:
    from voidtrader.sdk.examples.sma_cross import SmaCross

    start, end = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)
    r = await run(SmaCross(symbol="ETH-USD", timeframe="1h", fast=5, slow=20), WalkSource(),
                  tmp_path, start, end, benchmark="auto")  # fmt: skip
    rep = build_report(r)
    json.dumps(rep)
    m = rep["metrics"]
    assert m["trades"] > 0 and m["periods_per_year"] == 365
    assert m["benchmark"] == "ETH-USD" and m["beta"] is not None
    assert m["end_value"] == pytest.approx(r.equity[-1][1])
    assert set(rep["monthly_returns"]) == {"2026-10", "2026-11"}
    assert len(rep["equity"]) <= 2001 and rep["plots"]["fast"]
    text = summary_text(rep)
    assert "Sharpe ratio" in text and "ETH-USD buy & hold" in text
    text.encode("ascii")  # prints on any terminal


def test_cli_backtest(tmp_path, monkeypatch, capsys) -> None:
    from pathlib import Path

    from voidtrader import cli
    from voidtrader.core.config import Settings

    base = Settings(api_key="k", database_url="sqlite+aiosqlite:///:memory:", redis_url="")
    monkeypatch.setattr(cli, "get_settings", lambda: base.model_copy(update={"data_dir": tmp_path}))
    monkeypatch.setattr(
        "voidtrader.marketdata.sources.build_registry", lambda _s: SourceRegistry([WalkSource()])
    )
    example = Path(__file__).parents[1] / "voidtrader" / "sdk" / "examples" / "sma_cross.py"
    out = tmp_path / "report.json"
    code = cli.main([
        "backtest", str(example), "--symbol", "BTC-USD", "--tf", "1h", "--start", "2026-11-01",
        "--end", "2026-11-15", "--param", "fast=5", "--param", "slow=15", "--offline",
        "--quiet", "--out", str(out),
    ])  # fmt: skip
    assert code == 0
    printed = capsys.readouterr().out
    assert "SmaCross" in printed and "report written" in printed
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["params"]["fast"] == 5 and rep["symbols"] == ["BTC-USD"]
    assert (tmp_path / "bars" / "walk" / "BTC-USD" / "1h" / "2026-11.parquet").exists()


class AllIn(BuyOnce):
    """Sizes with a tiny stop so the buying-power cap decides the quantity."""

    def on_bar(self, bar: Bar) -> None:
        self.seen.append(bar)
        if len(self.seen) == 1:
            qty = self.sizing.risk_based(0.5, stop_distance=0.01, price=bar.close)
            self.orders.buy(self.symbol, qty)


async def test_capped_size_is_still_accepted(tmp_path) -> None:
    rows = minute_bars((100, 100, 100, 100), (100, 101, 99, 100), (100, 100, 100, 100))
    r = await run(AllIn(), ScriptedSource({("BTC-USD", "1m"): rows}), tmp_path, T,
                  T + timedelta(minutes=3))  # fmt: skip
    assert r.rejected == 0
    [fill] = r.fills
    assert 90_000 < fill.qty * fill.price <= 100_000  # nearly all-in, within buying power
