"""The strategy SDK: write a bot once, backtest it, then (Phase 6) run it live on paper.

A strategy is a class with parameters (typed class attributes) and event handlers::

    class SmaCross(Strategy):
        fast: int = 20
        slow: int = 50

        def initialize(self):
            self.sym = self.add_instrument("AAPL")
            self.subscribe_bars(self.sym, "5m")
            self.fast_ma, self.slow_ma = SMA(self.fast), SMA(self.slow)

        def on_bar(self, bar):
            ...

Handlers are plain (synchronous) methods. Orders you send are queued and handed to the
broker as soon as the handler returns; their fills arrive later through ``on_fill`` /
``on_order`` — just as with a real broker, an order is a request, not an instant trade.

Prices and quantities in the SDK are floats for convenience; at the broker boundary they
are converted to exact decimals, quantities rounded *down* to the lot size and prices to
the tick size.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from voidtrader.broker.models import OrderClass, OrderType, TimeInForce
from voidtrader.broker.models import Side as OrderSide
from voidtrader.markets.calendar import is_trading_day

NEW_YORK = ZoneInfo("America/New_York")

# --------------------------------------------------------------------------- data types


@dataclass(frozen=True, slots=True)
class Bar:
    """A finished bar. ``ts`` is when it started, ``end`` when it closed (both UTC). You
    only ever see a bar after ``end`` — never one that's still forming."""

    symbol: str
    timeframe: str
    ts: datetime
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class InstrumentInfo:
    symbol: str
    exchange: str
    asset_class: str
    tick_size: Decimal
    lot_size: Decimal
    min_qty: Decimal
    multiplier: Decimal = Decimal(1)


@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    qty: float = 0.0  # negative = short
    avg_price: float = 0.0
    cost_basis: float = 0.0
    last_price: float | None = None

    @property
    def is_flat(self) -> bool:
        return self.qty == 0

    @property
    def is_long(self) -> bool:
        return self.qty > 0

    @property
    def is_short(self) -> bool:
        return self.qty < 0

    @property
    def market_value(self) -> float:
        return self.qty * (self.last_price if self.last_price is not None else self.avg_price)

    @property
    def unrealized_pnl(self) -> float:
        return self.market_value - self.cost_basis


@dataclass(frozen=True, slots=True)
class Fill:
    symbol: str
    side: OrderSide
    qty: float
    price: float
    commission: float
    ts: datetime
    order_id: str
    client_order_id: str
    realized_pnl: float | None = None


OPEN = ("pending", "new", "partially_filled", "held")


@dataclass(slots=True)
class Order:
    """Your handle on an order. The broker updates ``status``, ``filled_qty`` and
    ``avg_price`` as it works; ``reason`` explains rejections and cancels."""

    client_order_id: str
    symbol: str
    side: OrderSide
    type: OrderType
    qty: float
    limit_price: float | None = None
    stop_price: float | None = None
    tag: str | None = None
    id: str | None = None
    status: str = "pending"
    filled_qty: float = 0.0
    avg_price: float | None = None
    reason: str | None = None

    @property
    def is_open(self) -> bool:
        return self.status in OPEN


@dataclass(frozen=True, slots=True)
class OrderSpec:
    """What a strategy asks the broker for (decimals, already rounded)."""

    symbol: str
    side: OrderSide
    type: OrderType
    qty: Decimal
    tif: TimeInForce = TimeInForce.DAY
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    trail_amount: Decimal | None = None
    trail_percent: Decimal | None = None
    order_class: OrderClass = OrderClass.SIMPLE
    take_profit: Decimal | None = None
    stop_loss: Decimal | None = None
    extended_hours: bool = False
    tag: str | None = None


class Broker(Protocol):
    """What a strategy runs against: the backtester, or (Phase 6) the live paper runner."""

    def now(self) -> datetime: ...
    def add_instrument(self, symbol: str, exchange: str | None) -> InstrumentInfo: ...
    def subscribe_bars(self, symbol: str, timeframe: str) -> None: ...
    def instrument(self, symbol: str) -> InstrumentInfo: ...
    def position(self, symbol: str) -> Position: ...
    def positions(self) -> list[Position]: ...
    def cash(self) -> float: ...
    def equity(self) -> float: ...
    def buying_power(self) -> float: ...
    def order_headroom(self) -> float: ...
    def last_price(self, symbol: str) -> float | None: ...
    def history(self, symbol: str, timeframe: str | None, n: int) -> list[Bar]: ...
    def submit(self, spec: OrderSpec) -> Order: ...
    def cancel(self, order: Order) -> None: ...
    def open_orders(self, symbol: str | None = None) -> list[Order]: ...
    def record(self, name: str, value: float) -> None: ...
    def log(self, level: int, message: str) -> None: ...


# --------------------------------------------------------------------------- helpers


def round_qty(qty: float | Decimal, info: InstrumentInfo) -> Decimal:
    """Round down (towards zero) to the lot size."""
    q = Decimal(str(abs(qty)))
    return (q / info.lot_size).to_integral_value(ROUND_DOWN) * info.lot_size


def round_price(price: float | Decimal, info: InstrumentInfo) -> Decimal:
    p = Decimal(str(price))
    return ((p / info.tick_size).to_integral_value(ROUND_HALF_UP) * info.tick_size).normalize()


class StrategyLog:
    """``self.log.info("...")``: messages go to the run's log, stamped with the
    simulated time."""

    def __init__(self, broker: Broker) -> None:
        self._broker = broker

    def debug(self, msg: str) -> None:
        self._broker.log(logging.DEBUG, msg)

    def info(self, msg: str) -> None:
        self._broker.log(logging.INFO, msg)

    def warning(self, msg: str) -> None:
        self._broker.log(logging.WARNING, msg)

    def error(self, msg: str) -> None:
        self._broker.log(logging.ERROR, msg)


class Portfolio:
    def __init__(self, broker: Broker) -> None:
        self._b = broker

    def position(self, symbol: str) -> Position:
        return self._b.position(symbol)

    def positions(self) -> list[Position]:
        return self._b.positions()

    @property
    def cash(self) -> float:
        return self._b.cash()

    @property
    def equity(self) -> float:
        return self._b.equity()

    @property
    def buying_power(self) -> float:
        return self._b.buying_power()


class Orders:
    """Order helpers. Every method returns the ``Order`` handle, or None when the
    quantity rounds to zero (a warning is logged)."""

    def __init__(self, s: Strategy) -> None:
        self._s = s

    @property
    def _b(self) -> Broker:
        return self._s._broker

    def _qty(self, symbol: str, qty: float) -> Decimal | None:
        info = self._b.instrument(symbol)
        q = round_qty(qty, info)
        if q <= 0 or q < info.min_qty:
            self._b.log(logging.WARNING, f"{symbol}: quantity {qty} rounds to 0, order skipped")
            return None
        return q

    def _px(self, symbol: str, price: float | None) -> Decimal | None:
        return None if price is None else round_price(price, self._b.instrument(symbol))

    def _send(self, symbol: str, side: OrderSide | str, qty: float, **kw: Any) -> Order | None:
        q = self._qty(symbol, qty)
        if q is None:
            return None
        return self._b.submit(OrderSpec(symbol=symbol, side=OrderSide(side), qty=q, **kw))

    def market(
        self, symbol: str, side: OrderSide | str, qty: float, tif: TimeInForce = TimeInForce.DAY,
        tag: str | None = None,
    ) -> Order | None:  # fmt: skip
        return self._send(symbol, side, qty, type=OrderType.MARKET, tif=tif, tag=tag)

    def limit(
        self, symbol: str, side: OrderSide | str, qty: float, price: float,
        tif: TimeInForce = TimeInForce.GTC, extended_hours: bool = False, tag: str | None = None,
    ) -> Order | None:  # fmt: skip
        return self._send(
            symbol, side, qty, type=OrderType.LIMIT, tif=tif, limit_price=self._px(symbol, price),
            extended_hours=extended_hours, tag=tag,
        )  # fmt: skip

    def stop(
        self, symbol: str, side: OrderSide | str, qty: float, stop_price: float,
        tif: TimeInForce = TimeInForce.GTC, tag: str | None = None,
    ) -> Order | None:  # fmt: skip
        return self._send(
            symbol, side, qty, type=OrderType.STOP, tif=tif,
            stop_price=self._px(symbol, stop_price), tag=tag,
        )  # fmt: skip

    def stop_limit(
        self, symbol: str, side: OrderSide | str, qty: float, stop_price: float, limit_price: float,
        tif: TimeInForce = TimeInForce.GTC, tag: str | None = None,
    ) -> Order | None:  # fmt: skip
        return self._send(
            symbol, side, qty, type=OrderType.STOP_LIMIT, tif=tif,
            stop_price=self._px(symbol, stop_price), limit_price=self._px(symbol, limit_price),
            tag=tag,
        )  # fmt: skip

    def trailing_stop(
        self, symbol: str, side: OrderSide | str, qty: float, percent: float | None = None,
        amount: float | None = None, tif: TimeInForce = TimeInForce.GTC, tag: str | None = None,
    ) -> Order | None:  # fmt: skip
        if (percent is None) == (amount is None):
            raise ValueError("give exactly one of percent= or amount=")
        return self._send(
            symbol, side, qty, type=OrderType.TRAILING_STOP, tif=tif,
            trail_percent=None if percent is None else Decimal(str(percent)),
            trail_amount=self._px(symbol, amount), tag=tag,
        )  # fmt: skip

    def buy(self, symbol: str, qty: float, limit: float | None = None, **kw: Any) -> Order | None:
        if limit is None:
            return self.market(symbol, OrderSide.BUY, qty, **kw)
        return self.limit(symbol, OrderSide.BUY, qty, limit, **kw)

    def sell(self, symbol: str, qty: float, limit: float | None = None, **kw: Any) -> Order | None:
        if limit is None:
            return self.market(symbol, OrderSide.SELL, qty, **kw)
        return self.limit(symbol, OrderSide.SELL, qty, limit, **kw)

    def bracket(
        self, symbol: str, side: OrderSide | str, qty: float, take_profit: float | None = None,
        stop_loss: float | None = None, limit_price: float | None = None,
        tif: TimeInForce = TimeInForce.GTC, tag: str | None = None,
    ) -> Order | None:  # fmt: skip
        """An entry (market, or limit with ``limit_price``) with exits that activate when it
        fills: a take-profit limit and/or a stop-loss; when one fills the other is canceled."""
        if take_profit is None and stop_loss is None:
            raise ValueError("a bracket needs take_profit= and/or stop_loss=")
        both = take_profit is not None and stop_loss is not None
        return self._send(
            symbol, side, qty,
            type=OrderType.MARKET if limit_price is None else OrderType.LIMIT,
            limit_price=self._px(symbol, limit_price), tif=tif,
            order_class=OrderClass.BRACKET if both else OrderClass.OTO,
            take_profit=self._px(symbol, take_profit), stop_loss=self._px(symbol, stop_loss),
            tag=tag,
        )  # fmt: skip

    def oco(
        self, symbol: str, side: OrderSide | str, qty: float, take_profit: float, stop_loss: float,
        tif: TimeInForce = TimeInForce.GTC, tag: str | None = None,
    ) -> Order | None:  # fmt: skip
        """Two exits for a position you hold: a limit (take-profit) and a stop; when one
        fills the other is canceled."""
        return self._send(
            symbol, side, qty, type=OrderType.LIMIT, tif=tif,
            limit_price=self._px(symbol, take_profit), order_class=OrderClass.OCO,
            stop_loss=self._px(symbol, stop_loss), tag=tag,
        )  # fmt: skip

    def cancel(self, order: Order | None) -> None:
        if order is not None and order.is_open:
            self._b.cancel(order)

    def cancel_all(self, symbol: str | None = None) -> None:
        for o in self._b.open_orders(symbol):
            self._b.cancel(o)

    def close_position(self, symbol: str, tag: str | None = None) -> Order | None:
        """Cancel the symbol's working orders and flatten the position at market."""
        self.cancel_all(symbol)
        pos = self._b.position(symbol)
        if pos.is_flat:
            return None
        side = OrderSide.SELL if pos.is_long else OrderSide.BUY
        return self.market(symbol, side, abs(pos.qty), tag=tag or "close")

    def close_all(self) -> None:
        for p in self._b.positions():
            self.close_position(p.symbol)

    def target_percent(self, symbol: str, fraction: float, tag: str | None = None) -> Order | None:
        """Buy or sell at market so the position is ``fraction`` of equity (0.5 = 50%;
        negative = short, margin accounts only)."""
        price = self._b.last_price(symbol)
        if not price:
            self._b.log(logging.WARNING, f"{symbol}: no price yet, target_percent skipped")
            return None
        info = self._b.instrument(symbol)
        target = self._b.equity() * fraction / (price * float(info.multiplier))
        diff = target - self._b.position(symbol).qty
        if abs(diff) < float(info.lot_size):
            return None
        side = OrderSide.BUY if diff > 0 else OrderSide.SELL
        return self.market(symbol, side, abs(diff), tag=tag)


class Sizing:
    """Position-size helpers (they return a quantity; nothing is ordered). The buying-power
    cap leaves the headroom the broker holds back on a market order (a price buffer and
    fees), so a capped order is still accepted."""

    def __init__(self, s: Strategy) -> None:
        self._s = s

    def _price(self, symbol: str, price: float | None) -> float:
        p = price if price is not None else self._s._broker.last_price(symbol)
        if not p:
            raise ValueError(f"{symbol}: no price yet")
        return p

    def percent_of_equity(
        self, fraction: float, symbol: str | None = None, price: float | None = None
    ) -> float:
        """Quantity worth ``fraction`` of equity (0.1 = 10%), capped by buying power."""
        b = self._s._broker
        sym = symbol or self._s.symbols[0]
        p = self._price(sym, price)
        info = b.instrument(sym)
        value = min(b.equity() * fraction, b.buying_power() / (1 + b.order_headroom()))
        return float(round_qty(max(0.0, value / (p * float(info.multiplier))), info))

    def risk_based(
        self, risk_fraction: float, stop_distance: float, symbol: str | None = None,
        price: float | None = None,
    ) -> float:  # fmt: skip
        """Quantity that loses ``risk_fraction`` of equity (0.01 = 1%) if the price moves
        ``stop_distance`` against you — the classic fixed-fractional sizing. Capped by
        buying power."""
        if stop_distance <= 0:
            raise ValueError("stop_distance must be positive")
        b = self._s._broker
        sym = symbol or self._s.symbols[0]
        info = b.instrument(sym)
        mult = float(info.multiplier)
        qty = b.equity() * risk_fraction / (stop_distance * mult)
        cap = b.buying_power() / (1 + b.order_headroom()) / (self._price(sym, price) * mult)
        return float(round_qty(max(0.0, min(qty, cap)), info))


@dataclass(slots=True)
class _Job:
    fn: Callable[[], Any]
    next_at: datetime
    step: timedelta
    trading_days_only: bool
    tz: ZoneInfo


class Schedule:
    """Timed callbacks: ``every_day("15:55", fn)`` (New York time, trading days only by
    default) or ``every(minutes=30, fn=...)``. A job runs at the first moment the run
    reaches its time (between bars, it runs when the next bar closes)."""

    def __init__(self, s: Strategy) -> None:
        self._s = s
        self.jobs: list[_Job] = []

    def every_day(
        self, at: str, fn: Callable[[], Any], tz: str = "America/New_York",
        trading_days_only: bool = True,
    ) -> None:  # fmt: skip
        zone = ZoneInfo(tz)
        hh, mm = (int(x) for x in at.split(":"))
        now = self._s.now.astimezone(zone)
        first = datetime.combine(now.date(), time(hh, mm), tzinfo=zone)
        if first <= now:
            first += timedelta(days=1)
        self.jobs.append(_Job(fn, first, timedelta(days=1), trading_days_only, zone))

    def every(self, minutes: float, fn: Callable[[], Any]) -> None:
        step = timedelta(minutes=minutes)
        self.jobs.append(_Job(fn, self._s.now + step, step, False, NEW_YORK))

    def due(self, now: datetime) -> list[Callable[[], Any]]:
        """Jobs whose time has come (each runs at most once per call)."""
        out = []
        for job in self.jobs:
            if job.next_at > now:
                continue
            fire = False
            while job.next_at <= now:
                local: date = job.next_at.astimezone(job.tz).date()
                if not job.trading_days_only or is_trading_day(local):
                    fire = True
                job.next_at = (job.next_at.astimezone(job.tz) + job.step).astimezone(job.tz)
            if fire:
                out.append(job.fn)
        return out


# --------------------------------------------------------------------------- strategy


_CASTS: dict[str, type] = {"int": int, "float": float, "bool": bool, "str": str}


def _cast(typ: type, value: Any) -> Any:
    if typ is bool and isinstance(value, str):
        if value.lower() in ("1", "true", "yes", "on"):
            return True
        if value.lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"not a boolean: {value!r}")
    return typ(value)


@dataclass(slots=True)
class Parameter:
    name: str
    type: type
    default: Any


class Strategy:
    """Base class for bots. Override ``initialize`` and ``on_bar`` (and optionally
    ``on_start``, ``on_fill``, ``on_order``, ``on_end``)."""

    _broker: Broker
    symbols: list[str]

    def __init__(self, **params: Any) -> None:
        declared = self.parameters()
        for name, value in params.items():
            if name not in declared:
                raise ValueError(f"unknown parameter {name!r} (have: {', '.join(declared)})")
            setattr(self, name, _cast(declared[name].type, value))
        self.symbols = []

    @classmethod
    def parameters(cls) -> dict[str, Parameter]:
        """Typed class attributes with defaults (``fast: int = 20``) are parameters: the
        UI builds a form from them and the optimizer can sweep them."""
        out: dict[str, Parameter] = {}
        for klass in reversed(cls.__mro__):
            if klass in (Strategy, object):
                continue
            for name, ann in inspect.get_annotations(klass).items():
                typ = _CASTS.get(ann) if isinstance(ann, str) else ann
                if name.startswith("_") or not isinstance(typ, type) or name not in vars(klass):
                    continue
                if typ not in (int, float, bool, str):
                    continue
                out[name] = Parameter(name, typ, vars(klass)[name])
        return out

    def param_values(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.parameters()}

    def bind(self, broker: Broker) -> None:
        self._broker = broker
        self.orders = Orders(self)
        self.portfolio = Portfolio(broker)
        self.sizing = Sizing(self)
        self.schedule = Schedule(self)
        self.log = StrategyLog(broker)

    # -- setup ----------------------------------------------------------------

    def add_instrument(self, symbol: str, exchange: str | None = None) -> str:
        info = self._broker.add_instrument(symbol, exchange)
        if info.symbol not in self.symbols:
            self.symbols.append(info.symbol)
        return info.symbol

    def subscribe_bars(self, symbol: str, timeframe: str = "1d") -> None:
        self._broker.subscribe_bars(symbol, timeframe)

    # -- data -----------------------------------------------------------------

    @property
    def now(self) -> datetime:
        return self._broker.now()

    def history(self, symbol: str, n: int = 100, timeframe: str | None = None) -> list[Bar]:
        """The last ``n`` finished bars (oldest first)."""
        return self._broker.history(symbol, timeframe, n)

    def price(self, symbol: str) -> float | None:
        return self._broker.last_price(symbol)

    @property
    def is_warming_up(self) -> bool:
        """True while a live bot replays recent history before trading (orders sent now
        are ignored). Never true in a backtest."""
        return bool(getattr(self._broker, "warming_up", False))

    def plot(self, name: str, value: float) -> None:
        """Record a custom series (shown with the backtest report)."""
        self._broker.record(name, value)

    # -- events ---------------------------------------------------------------

    def initialize(self) -> None:
        """Add instruments, subscribe to bars, create indicators and schedules."""

    def on_start(self) -> None:
        """Called once data has started (after ``initialize``)."""

    def on_bar(self, bar: Bar) -> None:
        """Called when a bar closes."""

    def on_fill(self, fill: Fill) -> None:
        """Called for every fill of your orders."""

    def on_order(self, order: Order) -> None:
        """Called when an order's status changes (accepted, canceled, rejected, filled)."""

    def on_end(self) -> None:
        """Called after the last bar."""


@dataclass(slots=True)
class Plot:
    name: str
    points: list[tuple[datetime, float]] = field(default_factory=list)
