"""The backtester: replays historical bars through the real order system and fill engine.

Nothing about order handling is re-implemented here. Each run gets a private in-memory
database with a fresh paper account, and every order goes through ``oms.place_order``
(the same validation, buying-power and margin checks as the API) and fills in
``SimExchange`` (the same matching rules, fees and ledger postings as live trading).

Bars become market data like this. Each bar of the finest timeframe of an instrument is
turned into four synthetic ticks — open, then low and high (in the order that matches the
bar's direction: a rising bar is assumed to dip first), then close — each a two-sided
quote around the price (``spread_bps`` wide) plus a trade print. Working orders are
matched against every tick, so a stop inside a bar's range triggers, and a limit fills if
the price traded through it.

The strategy sees a bar only once it has closed. Orders it sends from ``on_bar`` reach the
exchange after that moment, so a market order fills at the *next* bar's opening quote —
never at a price the bot could not have traded at (no look-ahead).
"""

from __future__ import annotations

import contextlib
import logging
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.backtest.data import BarCache, DataUnavailable, HistBar, to_bars
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.engine import SimExchange
from voidtrader.broker.ledger import Leg, post
from voidtrader.broker.margin import Leverage, leverage_factor
from voidtrader.broker.margin_desk import MarginDesk
from voidtrader.broker.models import (
    Account,
    AccountType,
    LedgerAccount,
    OrderStatus,
    Position,
    PositionLot,
)
from voidtrader.broker.models import Fill as DbFill
from voidtrader.broker.models import Order as DbOrder
from voidtrader.broker.risk import assess
from voidtrader.core.clock import SimClock, ensure_utc
from voidtrader.db import Base, make_engine, make_sessionmaker
from voidtrader.marketdata.types import L1Snapshot, Quote, Timeframe, Trade
from voidtrader.markets.calendar import NEW_YORK, TradingDay, trading_day
from voidtrader.refdata.models import AssetClass, Exchange, Instrument
from voidtrader.sdk.strategy import Bar, Fill, InstrumentInfo, Order, OrderSpec, Strategy
from voidtrader.sdk.strategy import Position as SdkPosition

log = logging.getLogger(__name__)

US_STOCK_CLASSES = (AssetClass.EQUITY, AssetClass.ETF)
MAX_LOGS = 10_000


@dataclass(frozen=True, slots=True)
class BacktestSettings:
    start: datetime
    end: datetime
    cash: Decimal = Decimal(100_000)
    margin: bool = False
    #: Width of the simulated bid/ask spread in basis points (1 bp = 0.01%).
    spread_bps: float = 2.0
    #: "full": an order fills completely when its price is reached. "size_limited": no
    #: more than the bar's volume per tick (free IEX volumes are tiny, so off by default).
    fill_model: str = "full"
    #: Include pre-market and after-hours stock bars (otherwise regular session only).
    extended_hours: bool = False
    #: Symbol to compare against: "auto" (SPY for stocks, else the first instrument), or
    #: None for no comparison.
    benchmark: str | None = "auto"
    broker: BrokerConfig = field(default_factory=BrokerConfig)
    #: Bars of history fed to ``on_bar`` before ``start`` with orders ignored, as a live
    #: bot warms up (0 = none: indicators fill up during the run instead).
    warmup_bars: int = 0
    #: Positions held at ``start``: (symbol, quantity, cost basis), negative for shorts.
    #: Their cost is part of ``cash`` (``cash`` is the book value: cash plus cost), so a
    #: replay of a live account starts from that account's exact state.
    initial_positions: tuple[tuple[str, Decimal, Decimal], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", ensure_utc(self.start))
        object.__setattr__(self, "end", ensure_utc(self.end))
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if self.fill_model not in ("full", "size_limited"):
            raise ValueError("fill_model must be 'full' or 'size_limited'")


@dataclass(frozen=True, slots=True)
class FillRecord:
    ts: datetime
    symbol: str
    side: str
    qty: float
    price: float
    commission: float
    realized_pnl: float | None
    order_id: str
    tag: str | None


@dataclass(slots=True)
class BacktestResult:
    strategy: str
    params: dict[str, Any]
    settings: BacktestSettings
    symbols: list[str]
    #: Any US stocks/ETFs (daily figures then use New York days and 252 days a year).
    stocks: bool
    subscriptions: list[tuple[str, str]]
    #: Account equity after each bar close (and its gross exposure / equity).
    equity: list[tuple[datetime, float]]
    exposure: list[float]
    fills: list[FillRecord]
    orders: int
    rejected: int
    final_positions: list[SdkPosition]
    benchmark: str | None
    benchmark_closes: list[tuple[datetime, float]]
    #: Every replayed bar of each instrument's finest timeframe: (start, open, high, low, close).
    prices: dict[str, list[tuple[datetime, float, float, float, float]]]
    plots: dict[str, list[tuple[datetime, float]]]
    logs: list[tuple[datetime, str, str]]
    warnings: list[str]
    bars: int
    ticks: int
    elapsed: float


# --------------------------------------------------------------------------- catalogue


def _columns(obj: Any) -> dict[str, Any]:
    return {a.key: getattr(obj, a.key) for a in sa_inspect(type(obj)).column_attrs}


@dataclass(slots=True)
class Catalogue:
    """Instrument reference data the run can draw from (loaded up front so the
    strategy's synchronous ``add_instrument`` can answer immediately)."""

    exchanges: list[dict[str, Any]]
    instruments: dict[str, list[dict[str, Any]]]  # symbol -> rows (one per exchange)

    @classmethod
    async def load(cls, maker: async_sessionmaker[AsyncSession]) -> Catalogue:
        async with maker() as s:
            exchanges = [_columns(e) for e in (await s.execute(select(Exchange))).scalars()]
            rows: dict[str, list[dict[str, Any]]] = {}
            for inst in (await s.execute(select(Instrument))).scalars():
                rows.setdefault(inst.symbol, []).append(_columns(inst))
        return cls(exchanges, rows)

    def find(self, symbol: str, exchange: str | None = None) -> dict[str, Any]:
        rows = self.instruments.get(symbol.strip().upper(), [])
        if exchange is not None:
            rows = [r for r in rows if r["exchange_code"] == exchange.upper()]
        if not rows:
            where = f" on {exchange}" if exchange else ""
            raise ValueError(f"unknown instrument {symbol!r}{where}")
        # Prefer US stocks/ETFs, then whatever is listed first alphabetically by venue.
        return sorted(
            rows, key=lambda r: (r["asset_class"] not in US_STOCK_CLASSES, r["exchange_code"])
        )[0]


# --------------------------------------------------------------------------- events


@dataclass(slots=True)
class _Feed:
    """One instrument's tick-generating bars (its finest subscribed timeframe)."""

    iid: str
    symbol: str
    tick: Decimal
    tick_f: float


@dataclass(slots=True)
class _Cancel:
    order: Order


CLOSE, TICK = 0, 1  # at the same moment a bar closes before the next one's open tick


def _session(d: date, cache: dict[date, TradingDay | None]) -> TradingDay | None:
    if d not in cache:
        cache[d] = trading_day(d)
    return cache[d]


def bar_span(
    ts: datetime,
    tf: Timeframe,
    stock: bool,
    extended_hours: bool,
    sessions: dict[date, TradingDay | None],
) -> tuple[datetime, datetime] | None:
    """When the bar starting at ``ts`` trades: (first moment, close). None: outside the
    session, skip it. US stocks only trade in their session (regular hours, or pre- to
    post-market with ``extended_hours``), so a daily bar closes at 4pm New York and the
    bars around the open and close are cut to the session. The live bot runner uses this
    too, so live bars close at exactly the moments backtest bars do."""
    if not stock:
        end = ts + timedelta(days=1) if tf is Timeframe.D1 else ts + timedelta(seconds=tf.seconds)
        return ts, end
    day = _session(ts.astimezone(NEW_YORK).date(), sessions)
    if day is None:
        return None
    if tf is Timeframe.D1:
        return day.open.astimezone(UTC), day.close.astimezone(UTC)
    lo, hi = (day.pre_open, day.post_close) if extended_hours else (day.open, day.close)
    lo_u, hi_u = lo.astimezone(UTC), hi.astimezone(UTC)
    end = ts + timedelta(seconds=tf.seconds)
    if end <= lo_u or ts >= hi_u:
        return None
    return max(ts, lo_u), min(end, hi_u)


class Backtester:
    """Runs one strategy over one period. Implements the SDK's ``Broker`` protocol."""

    def __init__(
        self,
        strategy: Strategy,
        settings: BacktestSettings,
        cache: BarCache,
        refdata: async_sessionmaker[AsyncSession] | None = None,
        progress: Callable[[float], None] | None = None,
        catalogue: Catalogue | None = None,
    ) -> None:
        self.strategy = strategy
        self.settings = settings
        self.cache = cache
        #: Where instruments come from (the app database); None: the built-in fixture list.
        self.refdata = refdata
        self.progress = progress
        s = settings
        self.cfg = BrokerConfig(
            fees=s.broker.fees,
            starting_balance=s.cash,
            max_quote_age=s.broker.max_quote_age,
            max_spread_pct=s.broker.max_spread_pct,
            market_buffer_pct=s.broker.market_buffer_pct,
            market_timeout=s.broker.market_timeout,
            fill_model=s.fill_model,
            collar_pct=s.broker.collar_pct,
            margin=s.broker.margin,
        )
        self.clock = SimClock(s.start)
        self.half_spread = s.spread_bps / 20_000

        #: Instruments loaded up front (an optimisation shares one across its trials).
        self.catalogue: Catalogue | None = catalogue
        self.infos: dict[str, InstrumentInfo] = {}
        self.rows: dict[str, dict[str, Any]] = {}
        self.iid: dict[str, str] = {}
        self.sym: dict[str, str] = {}
        self.subs: list[tuple[str, Timeframe]] = []
        self.snaps: dict[str, L1Snapshot] = {}
        self.last: dict[str, float] = {}
        self.bars_seen: dict[tuple[str, Timeframe], list[Bar]] = {}
        self._started = False
        #: True while history before the start is replayed (orders ignored).
        self.warming_up = False
        self._warm_now: datetime | None = None
        self._series: list[tuple[str, Timeframe, list[HistBar], list[datetime], list[datetime]]]
        self._series = []
        self._feed_series: dict[int, int] = {}  # feed -> index into _series
        self._own_catalogue = False
        self._frames: dict[str, list[HistBar]] = {}

        # Account state, refreshed from the database only when it changes (after fills).
        self.account_id = ""
        self._cash = float(s.cash)
        self._receivable = 0.0
        self._pos: dict[str, tuple[float, float]] = {}  # symbol -> (qty, cost basis)
        self._bp = float(s.cash)
        self._bp_equity = float(s.cash)
        self._bp_factor = 0.0
        self._dirty = False

        self._intents: list[tuple[OrderSpec, Order] | _Cancel] = []
        self._handles: dict[str, Order] = {}
        self._callbacks: list[tuple[Callable[[Any], Any], Any]] = []

        self.fills: list[FillRecord] = []
        self.curve: list[tuple[datetime, float]] = []
        self.exposure: list[float] = []
        self.plots: dict[str, list[tuple[datetime, float]]] = {}
        self.logs: list[tuple[datetime, str, str]] = []
        self.warnings: list[str] = []
        self.orders = self.rejected = self.n_bars = self.n_ticks = 0

    # ================================================================== Broker protocol

    def now(self) -> datetime:
        return self._warm_now or self.clock.now()

    def add_instrument(self, symbol: str, exchange: str | None = None) -> InstrumentInfo:
        if self._started:
            raise RuntimeError("add instruments in initialize(), before the run starts")
        assert self.catalogue is not None
        row = self.catalogue.find(symbol, exchange)
        sym = row["symbol"]
        if sym not in self.infos:
            self.rows[sym] = row
            self.iid[sym], self.sym[row["id"]] = row["id"], sym
            self.infos[sym] = InstrumentInfo(
                symbol=sym,
                exchange=row["exchange_code"],
                asset_class=str(row["asset_class"]),
                tick_size=row["tick_size"],
                lot_size=row["lot_size"],
                min_qty=row["min_qty"],
                multiplier=row["multiplier"] or Decimal(1),
            )
        return self.infos[sym]

    def subscribe_bars(self, symbol: str, timeframe: str) -> None:
        if self._started:
            raise RuntimeError("subscribe to bars in initialize(), before the run starts")
        sym = self.instrument(symbol).symbol
        try:
            tf = Timeframe(timeframe)
        except ValueError:
            have = ", ".join(t.value for t in Timeframe)
            raise ValueError(f"unknown timeframe {timeframe!r} (have: {have})") from None
        if (sym, tf) not in self.subs:
            self.subs.append((sym, tf))
            self.bars_seen[(sym, tf)] = []

    def instrument(self, symbol: str) -> InstrumentInfo:
        info = self.infos.get(symbol.strip().upper())
        if info is None:
            raise ValueError(f"{symbol}: call add_instrument({symbol!r}) in initialize() first")
        return info

    def position(self, symbol: str) -> SdkPosition:
        sym = self.instrument(symbol).symbol
        qty, cost = self._pos.get(sym, (0.0, 0.0))
        mult = float(self.infos[sym].multiplier)
        avg = cost / (qty * mult) if qty else 0.0
        return SdkPosition(sym, qty, avg, cost, self.last.get(sym))

    def positions(self) -> list[SdkPosition]:
        return [self.position(sym) for sym, (qty, _) in self._pos.items() if qty]

    def cash(self) -> float:
        return self._cash

    def equity(self) -> float:
        total = self._cash + self._receivable
        for sym, (qty, cost) in self._pos.items():
            px = self.last.get(sym)
            total += cost if px is None else qty * px * float(self.infos[sym].multiplier)
        return total

    def buying_power(self) -> float:
        """As of the last account change, adjusted for price moves since (margin)."""
        if self._bp_factor == 0:
            return self._bp
        return max(0.0, self._bp + (self.equity() - self._bp_equity) * self._bp_factor)

    def order_headroom(self) -> float:
        """Market buys reserve a price buffer, and fees come on top (crypto taker: 0.6%)."""
        return float(self.cfg.market_buffer_pct) / 100 + 0.007

    def last_price(self, symbol: str) -> float | None:
        return self.last.get(self.instrument(symbol).symbol)

    def history(self, symbol: str, timeframe: str | None, n: int) -> list[Bar]:
        sym = self.instrument(symbol).symbol
        if timeframe is None:
            tfs = [tf for s, tf in self.subs if s == sym]
            if not tfs:
                return []
            tf = tfs[0]
        else:
            tf = Timeframe(timeframe)
        return self.bars_seen.get((sym, tf), [])[-n:] if n > 0 else []

    def submit(self, spec: OrderSpec) -> Order:
        self.instrument(spec.symbol)
        handle = Order(
            client_order_id=uuid.uuid4().hex,
            symbol=spec.symbol,
            side=spec.side,
            type=spec.type,
            qty=float(spec.qty),
            limit_price=None if spec.limit_price is None else float(spec.limit_price),
            stop_price=None if spec.stop_price is None else float(spec.stop_price),
            tag=spec.tag,
        )
        if self.warming_up:
            handle.status = "rejected"
            handle.reason = "orders are ignored while the bot warms up"
            return handle
        self._intents.append((spec, handle))
        return handle

    def cancel(self, order: Order) -> None:
        if order.is_open:
            self._intents.append(_Cancel(order))

    def open_orders(self, symbol: str | None = None) -> list[Order]:
        sym = None if symbol is None else self.instrument(symbol).symbol
        pending = [h for it in self._intents if not isinstance(it, _Cancel) for h in (it[1],)]
        out = [h for h in (*self._handles.values(), *pending) if h.is_open]
        return [h for h in out if sym is None or h.symbol == sym]

    def record(self, name: str, value: float) -> None:
        if self.warming_up:
            return
        self.plots.setdefault(name, []).append((self.now(), float(value)))

    def log(self, level: int, message: str) -> None:
        if self.warming_up:
            return  # as live: replayed history isn't logged
        if len(self.logs) < MAX_LOGS:
            self.logs.append((self.now(), logging.getLevelName(level), message))
        elif len(self.logs) == MAX_LOGS:
            self.logs.append((self.now(), "WARNING", "log limit reached; further lines dropped"))

    # ================================================================== the run

    async def run(self) -> BacktestResult:
        started = time.perf_counter()
        db = make_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with db.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            self.maker = make_sessionmaker(db)
            await self._setup_refdata()
            async with self.maker() as s:
                acct = await acct_svc.create_account(
                    s,
                    "Backtest",
                    self.settings.cash,
                    self.settings.start,
                    type_=AccountType.MARGIN if self.settings.margin else AccountType.CASH,
                )
                await s.commit()
                self.account_id = acct.id
            self.exchange = SimExchange(
                self.maker,
                None,
                self.cfg,
                self.clock,
                self.snaps.get,
                on_report=self._on_report,
            )
            self.desk = (
                MarginDesk(
                    self.maker,
                    None,
                    self.cfg,
                    self.clock,
                    self._quote,
                    on_order_notice=self.exchange.on_order_notice,
                )
                if self.settings.margin
                else None
            )

            self.strategy.bind(self)
            self.strategy.initialize()
            if not self.subs:
                raise ValueError("the strategy subscribed to no bars (call subscribe_bars)")
            await self._copy_instruments()
            await self._seed_positions()
            warmup = await self._load_warmup()
            events, feeds, frames = await self._load_events()
            bench_sym, bench = await self._load_benchmark()
            self._add_warnings(frames)
            self._frames = frames
            self._started = True

            await self._refresh()
            self._warm_up(warmup)
            self.strategy.on_start()
            await self._dispatch()
            await self._replay(events, feeds)
            self.strategy.on_end()
            await self._dispatch()
        finally:
            await db.dispose()

        return BacktestResult(
            strategy=type(self.strategy).__name__,
            params=self.strategy.param_values(),
            settings=self.settings,
            symbols=list(self.infos),
            stocks=any(r["asset_class"] in US_STOCK_CLASSES for r in self.rows.values()),
            subscriptions=[(s, tf.value) for s, tf in self.subs],
            equity=self.curve,
            exposure=self.exposure,
            fills=self.fills,
            orders=self.orders,
            rejected=self.rejected,
            final_positions=self.positions(),
            benchmark=bench_sym,
            benchmark_closes=bench,
            prices={
                sym: [(b.ts, b.open, b.high, b.low, b.close) for b in bars]
                for sym, bars in self._frames.items()
            },
            plots=self.plots,
            logs=self.logs,
            warnings=self.warnings,
            bars=self.n_bars,
            ticks=self.n_ticks,
            elapsed=time.perf_counter() - started,
        )

    async def prefetch(self) -> None:
        """Download (and cache on disk) the bars this run needs, without running it. An
        optimisation calls this once before its worker processes start, so they don't
        all download the same months at the same time."""
        if self.catalogue is None:
            if self.refdata is None:
                return
            self.catalogue = await Catalogue.load(self.refdata)
        self.strategy.bind(self)
        self.strategy.initialize()
        s = self.settings
        for sym, tf in self.subs:
            with contextlib.suppress(DataUnavailable):
                await self.cache.load(sym, self.infos[sym].exchange, tf, s.start, s.end)
        await self._load_benchmark()

    async def _setup_refdata(self) -> None:
        if self.catalogue is None and self.refdata is None:
            from voidtrader.refdata.seed import seed

            async with self.maker() as s:
                await seed(s, "fixture")
            self.catalogue = await Catalogue.load(self.maker)
            self._own_catalogue = True
            return
        if self.catalogue is None:
            assert self.refdata is not None
            self.catalogue = await Catalogue.load(self.refdata)
        self._own_catalogue = False
        async with self.maker() as s:
            s.add_all(Exchange(**row) for row in self.catalogue.exchanges)
            await s.commit()

    async def _copy_instruments(self) -> None:
        if self._own_catalogue:
            return
        async with self.maker() as s:
            s.add_all(Instrument(**row) for row in self.rows.values())
            await s.commit()

    # ------------------------------------------------------------------ data

    async def _load_events(
        self,
    ) -> tuple[list[tuple[datetime, int, int, int, int]], list[_Feed], dict[str, list[HistBar]]]:
        """Bars for every subscription, turned into a time-ordered list of bar closes and
        ticks: ``(time, CLOSE|TICK, subscription|feed, bar index, tick number)``."""
        s = self.settings
        finest: dict[str, Timeframe] = {}
        for sym, tf in self.subs:
            if sym not in finest or tf.seconds < finest[sym].seconds:
                finest[sym] = tf

        self._series = []
        frames: dict[str, list[HistBar]] = {}
        sessions: dict[date, TradingDay | None] = {}
        for sym, tf in self.subs:
            info = self.infos[sym]
            try:
                # From one bar earlier: a bar that opened before the start but closes
                # after it belongs to the run (a live bot started mid-bar trades on it).
                since = s.start - timedelta(seconds=tf.seconds)
                df = await self.cache.load(sym, info.exchange, tf, since, s.end)
            except DataUnavailable as exc:
                raise ValueError(str(exc)) from exc
            bars = to_bars(df)
            starts, ends, kept = [], [], []
            stock = self.rows[sym]["asset_class"] in US_STOCK_CLASSES
            for b in bars:
                span = self._span(b, tf, stock, sessions)
                # Skipped, closed by the start, or not open yet at the end. A bar still
                # open at the end only provides ticks up to the end (no close).
                if span is None or span[1] <= s.start or span[0] >= s.end:
                    continue
                kept.append(b)
                starts.append(span[0])
                ends.append(span[1])
            self._series.append((sym, tf, kept, starts, ends))
            if tf is finest[sym]:
                frames[sym] = kept

        feeds: list[_Feed] = []
        events: list[tuple[datetime, int, int, int, int]] = []
        for k, (sym, tf, _bars, starts, ends) in enumerate(self._series):
            for i, end in enumerate(ends):
                if end <= s.end:
                    events.append((end, CLOSE, k, i, tf.seconds))
            if tf is not finest[sym] or any(f.symbol == sym for f in feeds):
                continue
            tick = self.infos[sym].tick_size
            feeds.append(_Feed(self.iid[sym], sym, tick, float(tick)))
            f = len(feeds) - 1
            for i, (t0, t1) in enumerate(zip(starts, ends, strict=True)):
                third = (t1 - t0) / 3
                times = (t0, t0 + third, t0 + 2 * third, t1 - timedelta(seconds=1))
                for n, t in enumerate(times):
                    if t <= s.end:
                        events.append((t, TICK, f, i, n))
            self._feed_series[f] = k
        # Closes before ticks at the same moment; finer timeframes close first.
        events.sort(key=lambda e: (e[0], e[1], e[4] if e[1] == CLOSE else 0, e[2]))
        return events, feeds, frames

    async def _seed_positions(self) -> None:
        """Open the starting positions at their cost (moved from cash to securities)."""
        if not self.settings.initial_positions:
            return
        start = self.settings.start
        async with self.maker() as s:
            for sym, qty, cost in self.settings.initial_positions:
                if not qty:
                    continue
                if sym not in self.infos:  # not the strategy's: leave it (and its cost) out
                    post(
                        s, self.account_id, "USD",
                        [Leg(LedgerAccount.CASH, -cost), Leg(LedgerAccount.CAPITAL, cost)],
                        "transfer", start, memo=f"{sym} position left out",
                    )  # fmt: skip
                    self.warnings.append(
                        f"The account held {qty:f} {sym}, which this strategy doesn't trade; "
                        "it is left out."
                    )
                    continue
                iid = self.iid[sym]
                s.add(
                    Position(
                        account_id=self.account_id, instrument_id=iid, qty=qty,
                        cost_basis=cost, realized_pnl=Decimal(0), opened_at=start,
                    )
                )  # fmt: skip
                s.add(
                    PositionLot(
                        account_id=self.account_id, instrument_id=iid, fill_id="opening",
                        opened_at=start, qty=qty, cost=cost,
                    )
                )  # fmt: skip
                post(
                    s, self.account_id, "USD",
                    [Leg(LedgerAccount.SECURITIES, cost), Leg(LedgerAccount.CASH, -cost)],
                    "transfer", start, instrument_id=iid, memo=f"opening position {qty:f} {sym}",
                )  # fmt: skip
            await s.commit()
        self._dirty = True

    async def _load_warmup(self) -> list[Bar]:
        """The last ``warmup_bars`` bars of every subscription that closed by the start,
        in delivery order (as a live bot's warm-up)."""
        s = self.settings
        n = s.warmup_bars
        if n <= 0:
            return []
        out: list[tuple[datetime, int, Bar]] = []
        sessions: dict[date, TradingDay | None] = {}
        for sym, tf in self.subs:
            info = self.infos[sym]
            stock = self.rows[sym]["asset_class"] in US_STOCK_CLASSES
            since = s.start - warmup_lookback(tf, n, stock, s.extended_hours)
            try:
                df = await self.cache.load(sym, info.exchange, tf, since, s.start)
            except DataUnavailable as exc:
                self.warnings.append(f"No warm-up history for {sym} {tf.value}: {exc}")
                continue
            kept: list[Bar] = []
            for b in to_bars(df):
                span = self._span(b, tf, stock, sessions)
                if span is None or span[1] > s.start:
                    continue
                kept.append(
                    Bar(sym, tf.value, b.ts, span[1], b.open, b.high, b.low, b.close, b.volume)
                )
            kept = kept[-n:]
            if len(kept) < n:
                self.warnings.append(
                    f"Only {len(kept)} of {n} warm-up bars of {sym} {tf.value} were available."
                )
            out.extend((b.end, tf.seconds, b) for b in kept)
        out.sort(key=lambda x: (x[0], x[1]))
        return [b for _, _, b in out]

    def _warm_up(self, bars: list[Bar]) -> None:
        """Feed history before the start through ``on_bar``; orders sent now are ignored."""
        if not bars:
            return
        self.warming_up = True
        try:
            for bar in bars:
                self._warm_now = bar.end
                self.bars_seen[(bar.symbol, Timeframe(bar.timeframe))].append(bar)
                self.last[bar.symbol] = bar.close
                self.strategy.on_bar(bar)
        finally:
            self.warming_up = False
            self._warm_now = None
            self._intents.clear()

    def _span(
        self, b: HistBar, tf: Timeframe, stock: bool, sessions: dict[date, TradingDay | None]
    ) -> tuple[datetime, datetime] | None:
        """When this bar trades for the simulation (None: skip it)."""
        return bar_span(b.ts, tf, stock, self.settings.extended_hours, sessions)

    async def _load_benchmark(self) -> tuple[str | None, list[tuple[datetime, float]]]:
        name = self.settings.benchmark
        if name is None:
            return None, []
        assert self.catalogue is not None
        if name == "auto":
            stocks = any(r["asset_class"] in US_STOCK_CLASSES for r in self.rows.values())
            name = "SPY" if stocks else next(iter(self.infos))
        try:
            row = self.catalogue.find(name)
            df = await self.cache.load(
                row["symbol"], row["exchange_code"], Timeframe.D1, self.settings.start,
                self.settings.end,
            )  # fmt: skip
        except (ValueError, DataUnavailable) as exc:
            self.warnings.append(f"No benchmark: {exc}")
            return None, []
        # Stamp each close when it happens (a daily bar's ts is its start: midnight), so
        # the benchmark's day lines up with the strategy's when they are compared.
        stock = row["asset_class"] in US_STOCK_CLASSES
        sessions: dict[date, TradingDay | None] = {}
        closes = []
        for bar in to_bars(df):
            span = bar_span(bar.ts, Timeframe.D1, stock, False, sessions)
            if span is not None:
                closes.append((span[1], bar.close))
        return row["symbol"], closes

    def _add_warnings(self, frames: dict[str, list[HistBar]]) -> None:
        s = self.settings
        for sym, bars in frames.items():
            if not bars:
                raise ValueError(f"no {sym} bars between {s.start:%Y-%m-%d} and {s.end:%Y-%m-%d}")
            if bars[0].ts - s.start > timedelta(days=7):
                self.warnings.append(
                    f"{sym} data starts on {bars[0].ts:%Y-%m-%d}, after the requested start "
                    "(listed later, or the provider has no older history)."
                )
        if any(r["asset_class"] in US_STOCK_CLASSES for r in self.rows.values()):
            self.warnings.append(
                "Survivorship bias: only symbols that still trade today can be tested; "
                "companies that went bankrupt or were bought out are missing."
            )
            self.warnings.append(
                "Stock bars are split-adjusted; dividends are not credited in backtests, so "
                "buy-and-hold returns of dividend payers are understated."
            )
        self.warnings.append(
            f"Fills are simulated from bars (open, low/high, close) with a {s.spread_bps:g} bp "
            "spread; real fills, especially for large orders, can be worse."
        )

    # ------------------------------------------------------------------ replay

    async def _replay(
        self, events: list[tuple[datetime, int, int, int, int]], feeds: list[_Feed]
    ) -> None:
        series = self._series
        feed_series = self._feed_series
        hs = self.half_spread
        last_equity_at: datetime | None = None
        next_margin_check = self.settings.start
        margin_day: date | None = None
        total = len(events)
        report_every = max(1, total // 100)
        clock, exchange = self.clock, self.exchange
        for n, (t, kind, k, i, sub) in enumerate(events):
            if t > clock.now():
                clock.set(t)
            if kind == TICK:
                feed = feeds[k]
                b = series[feed_series[k]][2][i]
                price = _path(b, sub)
                self._tick(feed, t, price, b.volume / 4, hs)
                self.n_ticks += 1
                await self._drain()
                exchange.check_timers()
                await self._drain()
                nxt = events[n + 1] if n + 1 < total else None
                if nxt is not None and nxt[0] == t and nxt[1] == TICK:
                    continue  # every instrument's quote for this moment first, then handlers
                if self._callbacks or self._intents:
                    await self._dispatch()
                continue

            # A bar closed.
            sym, tf, bars, _starts, ends = series[k]
            hb = bars[i]
            bar = Bar(sym, tf.value, hb.ts, ends[i], hb.open, hb.high, hb.low, hb.close, hb.volume)
            self.bars_seen[(sym, tf)].append(bar)
            self.n_bars += 1
            exchange.check_timers()
            await self._drain()
            if self.desk is not None and self._pos:
                if t >= next_margin_check:
                    await self.desk.check_account(self.account_id)
                    next_margin_check = t + timedelta(hours=1)
                    self._dirty = True
                local = t.astimezone(NEW_YORK)
                if local.hour >= 16 and margin_day != local.date():
                    margin_day = local.date()
                    await self.desk.accrue(self.account_id, t)
                    await self.desk.close_check(self.account_id, t)
                    self._dirty = True
                await self._drain()
            if self._dirty:
                await self._refresh()
            if t != last_equity_at:
                last_equity_at = t
                eq = self.equity()
                self.curve.append((t, eq))
                gross = sum(
                    abs(q) * self.last.get(s, 0.0) * float(self.infos[s].multiplier)
                    for s, (q, _) in self._pos.items()
                )
                self.exposure.append(gross / eq if eq > 0 else 0.0)
            self.strategy.on_bar(bar)
            for job in self.strategy.schedule.due(t):
                job()
            # Orders from on_bar reach the exchange now; they meet the next tick's quote.
            await self._dispatch(drain=False)
            if self.progress is not None and n % report_every == 0:
                self.progress(n / total)
        await self._drain()
        await self._dispatch()
        if self._dirty:
            await self._refresh()
        # Ticks after the last close (a bar still open at the end) may have filled orders.
        if self.curve and clock.now() > self.curve[-1][0]:
            eq = self.equity()
            self.curve.append((clock.now(), eq))
            gross = sum(
                abs(q) * self.last.get(s, 0.0) * float(self.infos[s].multiplier)
                for s, (q, _) in self._pos.items()
            )
            self.exposure.append(gross / eq if eq > 0 else 0.0)

    def _tick(self, feed: _Feed, t: datetime, price: float, size: float, hs: float) -> None:
        tick_f, tick = feed.tick_f, feed.tick
        bid_k = math.floor(price * (1 - hs) / tick_f + 1e-9)
        ask_k = math.ceil(price * (1 + hs) / tick_f - 1e-9)
        if ask_k <= bid_k:
            ask_k = bid_k + 1
        bid_k = max(bid_k, 1)
        qty = Decimal(int(size)) if size >= 1 else None
        quote = Quote(feed.symbol, t, Decimal(bid_k) * tick, qty, Decimal(ask_k) * tick, qty)
        trade_px = Decimal(max(1, round(price / tick_f))) * tick
        trade = Trade(feed.symbol, t, trade_px, qty or Decimal(1))
        snap = self.snaps.get(feed.iid)
        if snap is None:
            snap = self.snaps[feed.iid] = L1Snapshot(feed.iid, feed.symbol, "backtest")
        snap.apply(quote)
        self.exchange.on_market_event(feed.iid, quote, snap)
        snap.apply(trade)
        self.exchange.on_market_event(feed.iid, trade, snap)
        self.last[feed.symbol] = float(trade_px)

    async def _drain(self) -> None:
        ex = self.exchange
        while not ex.queue.empty():
            kind, oid, m = ex.queue.get_nowait()
            await ex.process(kind, oid, m)
            ex.busy.discard(oid)

    # ------------------------------------------------------------------ orders

    def _quote(self, iid: str) -> QuoteView | None:
        snap = self.snaps.get(iid)
        return None if snap is None else QuoteView(snap.bid, snap.ask, snap.last, snap.quote_ts)

    def _quotes(self) -> dict[str, QuoteView]:
        return {iid: q for iid in self.snaps if (q := self._quote(iid)) is not None}

    async def _dispatch(self, drain: bool = True) -> None:
        """Hand queued orders/cancels to the broker and deliver events to the strategy,
        until both queues are empty (handlers may send more orders)."""
        for _ in range(1000):
            if self._intents:
                await self._flush()
                if drain:
                    await self._drain()
            if not self._callbacks:
                if not self._intents:
                    return
                continue
            if self._dirty:  # handlers see the account as it is now
                await self._refresh()
            callbacks, self._callbacks = self._callbacks, []
            for fn, arg in callbacks:
                fn(arg)
        raise RuntimeError("the strategy keeps sending orders from its event handlers")

    async def _flush(self) -> None:
        intents, self._intents = self._intents, []
        now = self.now()
        for it in intents:
            if isinstance(it, _Cancel):
                await self._cancel(it.order, now)
            else:
                await self._place(*it, now)

    async def _place(self, spec: OrderSpec, handle: Order, now: datetime) -> None:
        if handle.status == "canceled":  # canceled before it was sent
            return
        iid = self.iid[spec.symbol]
        req = oms.OrderRequest(
            account_id=self.account_id,
            instrument_id=iid,
            side=spec.side,
            type=spec.type,
            qty=spec.qty,
            tif=spec.tif,
            limit_price=spec.limit_price,
            stop_price=spec.stop_price,
            client_order_id=handle.client_order_id,
            source="bot",
            extended_hours=spec.extended_hours,
            trail_amount=spec.trail_amount,
            trail_percent=spec.trail_percent,
            order_class=spec.order_class,
            take_profit=spec.take_profit,
            stop_loss=spec.stop_loss,
        )
        self.orders += 1
        async with self.maker() as s:
            try:
                order, _ = await oms.place_order(
                    s, req, self._quote(iid), now, self.cfg, self._quotes()
                )
            except oms.OrderRejected as exc:
                self.rejected += 1
                handle.id = exc.order.id
                handle.status, handle.reason = "rejected", exc.order.reject_reason
                self.log(logging.WARNING, f"order rejected: {handle.reason}")
                self._notify("on_order", handle)
                return
            conds = [DbOrder.parent_id == order.id]
            if order.oco_group:
                conds.append(DbOrder.oco_group == order.oco_group)
            legs = (
                (await s.execute(select(DbOrder).where(or_(*conds), DbOrder.id != order.id)))
                .scalars()
                .all()
            )
        handle.id, handle.status = order.id, order.status.value
        self._handles[order.id] = handle
        self._notify("on_order", handle)
        self.exchange.on_order_notice(order.id)
        for leg in legs:
            self._handle_for(leg, tag=handle.tag)
            self.exchange.on_order_notice(leg.id)
        self._dirty = True

    async def _cancel(self, handle: Order, now: datetime) -> None:
        if handle.id is None:  # still queued: never sent
            handle.status, handle.reason = "canceled", "canceled before it was sent"
            self._notify("on_order", handle)
            return
        async with self.maker() as s:
            try:
                order, changed = await oms.cancel_order(
                    s, self.account_id, handle.id, now, "canceled by strategy"
                )
            except (oms.OrderNotOpen, oms.NotFound):
                return  # filled or closed in the meantime
        for o in (order, *changed):
            self.exchange.on_order_notice(o.id)
            self._on_report(o, None)

    def _handle_for(self, o: DbOrder, tag: str | None = None) -> Order:
        h = self._handles.get(o.id)
        if h is None:
            h = Order(
                client_order_id=o.client_order_id,
                symbol=self.sym.get(o.instrument_id, o.instrument_id),
                side=o.side,
                type=o.type,
                qty=float(o.qty),
                limit_price=None if o.limit_price is None else float(o.limit_price),
                stop_price=None if o.stop_price is None else float(o.stop_price),
                tag=tag if tag is not None else ("liquidation" if o.source == "system" else None),
                id=o.id,
                status=o.status.value,
            )
            self._handles[o.id] = h
        return h

    def _on_report(self, o: DbOrder, fill: DbFill | None) -> None:
        """Execution report from the exchange (called inside its transaction loop)."""
        h = self._handle_for(o)
        before = (h.status, h.filled_qty)
        h.status = o.status.value
        h.filled_qty = float(o.filled_qty)
        h.avg_price = None if o.avg_fill_price is None else float(o.avg_fill_price)
        h.stop_price = None if o.stop_price is None else float(o.stop_price)
        if o.status in (OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED):
            h.reason = o.reject_reason
        self._dirty = True
        if fill is not None:
            rec = FillRecord(
                ts=fill.ts,
                symbol=h.symbol,
                side=fill.side.value,
                qty=float(fill.qty),
                price=float(fill.price),
                commission=float(fill.commission),
                realized_pnl=None if fill.realized_pnl is None else float(fill.realized_pnl),
                order_id=o.id,
                tag=h.tag,
            )
            self.fills.append(rec)
            self._notify(
                "on_fill",
                Fill(
                    rec.symbol,
                    fill.side,
                    rec.qty,
                    rec.price,
                    rec.commission,
                    rec.ts,
                    o.id,
                    o.client_order_id,
                    rec.realized_pnl,
                ),
            )
        if (h.status, h.filled_qty) != before:
            self._notify("on_order", h)

    def _notify(self, handler: str, arg: Any) -> None:
        """Queue a strategy event, unless the strategy doesn't handle it."""
        fn = getattr(self.strategy, handler)
        if getattr(type(self.strategy), handler) is not getattr(Strategy, handler):
            self._callbacks.append((fn, arg))

    async def _refresh(self) -> None:
        """Reload cash, positions and buying power from the ledger."""
        self._dirty = False
        async with self.maker() as s:
            acct = await s.get(Account, self.account_id)
            assert acct is not None
            a = await assess(s, acct, self._quotes(), self.cfg)
            rows = (
                (await s.execute(select(Position).where(Position.account_id == self.account_id)))
                .scalars()
                .all()
            )
        self._cash, self._receivable = float(a.cash), float(a.receivable)
        self._pos = {
            self.sym[p.instrument_id]: (float(p.qty), float(p.cost_basis))
            for p in rows
            if p.qty != 0 and p.instrument_id in self.sym
        }
        self._bp = float(a.buying_power)
        self._bp_equity = self.equity()
        self._bp_factor = (
            0.0 if a.mode is Leverage.CASH else float(leverage_factor(a.mode, self.cfg.margin))
        )


def warmup_lookback(tf: Timeframe, n: int, stock: bool, extended_hours: bool) -> timedelta:
    """How far back ``n`` bars of ``tf`` reach, with room for nights, weekends and
    holidays (stocks) and gaps in the data."""
    if tf.seconds >= 86_400:
        days = n * tf.seconds / 86_400
    else:  # intraday: only the traded hours of each day produce bars
        per_day = 86_400 if not stock else 57_600 if extended_hours else 23_400
        days = n * tf.seconds / per_day
    days *= 1.5 if stock else 1.2
    return timedelta(days=min(days + 5, 3650))


def _path(b: HistBar, n: int) -> float:
    """Price of tick ``n`` (0-3) of a bar: open, then the nearer extreme, then the other,
    then close. A bar that closed up is assumed to have dipped first."""
    if n == 0:
        return b.open
    if n == 3:
        return b.close
    first, second = (b.low, b.high) if b.close >= b.open else (b.high, b.low)
    return first if n == 1 else second
