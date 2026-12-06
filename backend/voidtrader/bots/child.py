"""The bot process: runs one strategy's code, and nothing else.

Started by the bot supervisor as ``python -m voidtrader.bots.child``. It never touches the
database, Redis or the broker: it talks to the supervisor through JSON lines on
stdin/stdout. The supervisor sends market data, account snapshots and order updates; this
process runs the strategy's handlers and sends back the orders, logs and plots they
produce. Orders are placed by the supervisor, which checks the guardrails first.

The protocol (one JSON object per line, ``t`` is the message type):

supervisor → bot
    init     code, class, params, now, headroom, closures   (first message)
    reply    id, ok, data | error                           (answer to a ``call``)
    start    now, account, orders, warmup                    (go live)
    bar      now, bar, account
    order    now, order
    fill     now, fill, account
    account  now, account
    tick     now, prices                                     (about once a second)
    stop     now, reason

bot → supervisor
    call     id, op, ...       (blocking lookup, only during initialize)
    ready    subs, symbols     (initialize finished)
    submit   client_order_id, spec
    cancel   client_order_id, id
    log      ts, level, msg
    plot     ts, name, value
    done                       (finished handling one message)
    error    message, line     (the strategy raised; the process then exits)
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import math
import os
import sys
import uuid
from collections import deque
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import IO, Any

from voidtrader.backtest.loader import describe_error, load_strategy_source
from voidtrader.broker.models import OrderType, Side
from voidtrader.markets import calendar
from voidtrader.sdk.strategy import (
    Bar,
    Fill,
    InstrumentInfo,
    Order,
    OrderSpec,
    Position,
    Strategy,
)

MAX_HISTORY = 5_000  # bars kept per subscription
MAX_MESSAGE = 2_000  # characters per log line


def _ts(d: datetime) -> str:
    return d.isoformat().replace("+00:00", "Z")


def _dt(s: str) -> datetime:
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _f(v: Any) -> float | None:
    return None if v is None else float(v)


def _s(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


def bar_from(d: dict[str, Any]) -> Bar:
    return Bar(
        d["symbol"],
        d["timeframe"],
        _dt(d["ts"]),
        _dt(d["end"]),
        float(d["open"]),
        float(d["high"]),
        float(d["low"]),
        float(d["close"]),
        float(d["volume"]),
    )


class Fatal(Exception):
    """The supervisor went away, or sent something unusable."""


class Channel:
    def __init__(self, rx: IO[str], tx: IO[str]) -> None:
        self.rx, self.tx = rx, tx
        self.pending: deque[dict[str, Any]] = deque()
        self._next = 0

    def send(self, msg: dict[str, Any]) -> None:
        self.tx.write(json.dumps(msg, separators=(",", ":")) + "\n")
        self.tx.flush()

    def _read(self) -> dict[str, Any]:
        line = self.rx.readline()
        if not line:
            raise Fatal("the supervisor closed the connection")
        msg: dict[str, Any] = json.loads(line)
        return msg

    def recv(self) -> dict[str, Any]:
        return self.pending.popleft() if self.pending else self._read()

    def call(self, op: str, **kw: Any) -> Any:
        """A blocking request (only used while the strategy initialises)."""
        self._next += 1
        rid = self._next
        self.send({"t": "call", "id": rid, "op": op, **kw})
        while True:
            msg = self._read()
            if msg.get("t") == "reply" and msg.get("id") == rid:
                if not msg.get("ok"):
                    raise ValueError(msg.get("error") or f"{op} failed")
                return msg.get("data")
            self.pending.append(msg)


class _PrintToLog(io.TextIOBase):
    """``print()`` in a strategy goes to the bot's log (stdout carries the protocol)."""

    def __init__(self, broker: LiveBroker) -> None:
        self.broker = broker
        self.buf = ""

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                self.broker.log(logging.INFO, line)
        return len(s)


class LiveBroker:
    """The SDK's ``Broker`` for live trading: a local mirror of the account, positions,
    prices and orders, kept current by the supervisor's messages."""

    def __init__(self, chan: Channel, now: datetime, headroom: float) -> None:
        self.chan = chan
        self._now = now
        self.headroom = headroom
        self.started = False
        self.warming_up = False
        self.infos: dict[str, InstrumentInfo] = {}
        self.subs: list[tuple[str, str]] = []
        self.bars: dict[tuple[str, str], deque[Bar]] = {}
        self.last: dict[str, float] = {}
        self._cash = 0.0
        self._receivable = 0.0
        self._other = 0.0  # positions in instruments this bot didn't add
        self._pos: dict[str, tuple[float, float]] = {}
        self._bp = 0.0
        self._bp_equity = 0.0
        self._bp_factor = 0.0
        self.handles: dict[str, Order] = {}  # client_order_id -> handle
        self.by_id: dict[str, Order] = {}
        self.intents: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ Broker protocol

    def now(self) -> datetime:
        return self._now

    def add_instrument(self, symbol: str, exchange: str | None = None) -> InstrumentInfo:
        if self.started:
            raise RuntimeError("add instruments in initialize(), before the bot starts")
        key = symbol.strip().upper()
        if key in self.infos:
            return self.infos[key]
        d = self.chan.call("instrument", symbol=symbol, exchange=exchange)
        info = InstrumentInfo(
            symbol=d["symbol"],
            exchange=d["exchange"],
            asset_class=d["asset_class"],
            tick_size=Decimal(d["tick_size"]),
            lot_size=Decimal(d["lot_size"]),
            min_qty=Decimal(d["min_qty"]),
            multiplier=Decimal(d["multiplier"]),
        )
        self.infos[info.symbol] = info
        return info

    def subscribe_bars(self, symbol: str, timeframe: str) -> None:
        if self.started:
            raise RuntimeError("subscribe to bars in initialize(), before the bot starts")
        sym = self.instrument(symbol).symbol
        valid = ("1m", "5m", "15m", "1h", "1d")
        if timeframe not in valid:
            raise ValueError(f"unknown timeframe {timeframe!r} (have: {', '.join(valid)})")
        if (sym, timeframe) not in self.subs:
            self.subs.append((sym, timeframe))
            self.bars[(sym, timeframe)] = deque(maxlen=MAX_HISTORY)

    def instrument(self, symbol: str) -> InstrumentInfo:
        info = self.infos.get(symbol.strip().upper())
        if info is None:
            raise ValueError(f"{symbol}: call add_instrument({symbol!r}) in initialize() first")
        return info

    def position(self, symbol: str) -> Position:
        sym = self.instrument(symbol).symbol
        qty, cost = self._pos.get(sym, (0.0, 0.0))
        mult = float(self.infos[sym].multiplier)
        avg = cost / (qty * mult) if qty else 0.0
        return Position(sym, qty, avg, cost, self.last.get(sym))

    def positions(self) -> list[Position]:
        return [self.position(sym) for sym, (qty, _) in self._pos.items() if qty]

    def cash(self) -> float:
        return self._cash

    def equity(self) -> float:
        total = self._cash + self._receivable + self._other
        for sym, (qty, cost) in self._pos.items():
            px = self.last.get(sym)
            total += cost if px is None else qty * px * float(self.infos[sym].multiplier)
        return total

    def buying_power(self) -> float:
        if self._bp_factor == 0:
            return self._bp
        return max(0.0, self._bp + (self.equity() - self._bp_equity) * self._bp_factor)

    def order_headroom(self) -> float:
        return self.headroom

    def last_price(self, symbol: str) -> float | None:
        return self.last.get(self.instrument(symbol).symbol)

    def history(self, symbol: str, timeframe: str | None, n: int) -> list[Bar]:
        sym = self.instrument(symbol).symbol
        if timeframe is None:
            tfs = [tf for s, tf in self.subs if s == sym]
            if not tfs:
                return []
            timeframe = tfs[0]
        bars = self.bars.get((sym, timeframe))
        if not bars or n <= 0:
            return []
        return list(bars)[-n:]

    def submit(self, spec: OrderSpec) -> Order:
        self.instrument(spec.symbol)
        handle = Order(
            client_order_id=uuid.uuid4().hex,
            symbol=spec.symbol,
            side=spec.side,
            type=spec.type,
            qty=float(spec.qty),
            limit_price=_f(spec.limit_price),
            stop_price=_f(spec.stop_price),
            tag=spec.tag,
        )
        if self.warming_up or not self.started:
            handle.status = "rejected"
            handle.reason = "orders are ignored while the bot warms up"
            return handle
        self.handles[handle.client_order_id] = handle
        self.intents.append(
            {
                "t": "submit",
                "client_order_id": handle.client_order_id,
                "spec": {
                    "symbol": spec.symbol,
                    "side": spec.side.value,
                    "type": spec.type.value,
                    "qty": str(spec.qty),
                    "tif": spec.tif.value,
                    "limit_price": _s(spec.limit_price),
                    "stop_price": _s(spec.stop_price),
                    "trail_amount": _s(spec.trail_amount),
                    "trail_percent": _s(spec.trail_percent),
                    "order_class": spec.order_class.value,
                    "take_profit": _s(spec.take_profit),
                    "stop_loss": _s(spec.stop_loss),
                    "extended_hours": spec.extended_hours,
                    "tag": spec.tag,
                },
            }
        )
        return handle

    def cancel(self, order: Order) -> None:
        if not order.is_open:
            return
        if order.id is None and any(
            i.get("client_order_id") == order.client_order_id and i["t"] == "submit"
            for i in self.intents
        ):  # still queued: never sent
            self.intents = [
                i for i in self.intents if i.get("client_order_id") != order.client_order_id
            ]
            order.status, order.reason = "canceled", "canceled before it was sent"
            return
        self.intents.append({"t": "cancel", "client_order_id": order.client_order_id})

    def open_orders(self, symbol: str | None = None) -> list[Order]:
        sym = None if symbol is None else self.instrument(symbol).symbol
        return [h for h in self.handles.values() if h.is_open and (sym is None or h.symbol == sym)]

    def record(self, name: str, value: float) -> None:
        v = float(value)
        if math.isfinite(v):
            self.chan.send({"t": "plot", "ts": _ts(self._now), "name": str(name)[:40], "value": v})

    def log(self, level: int, message: str) -> None:
        if self.warming_up:
            return  # replayed history: its messages were logged the first time round
        self.chan.send(
            {
                "t": "log",
                "ts": _ts(self._now),
                "level": logging.getLevelName(level),
                "msg": str(message)[:MAX_MESSAGE],
            }
        )

    # ------------------------------------------------------------------ updates

    def apply_account(self, a: dict[str, Any] | None) -> None:
        if not a:
            return
        for sym, px in (a.get("prices") or {}).items():
            if px is not None:
                self.last[sym] = float(px)
        self._cash = float(a["cash"])
        self._receivable = float(a.get("receivable") or 0)
        self._other = float(a.get("other") or 0)
        self._pos = {s: (float(q), float(c)) for s, (q, c) in (a.get("positions") or {}).items()}
        self._bp = float(a["buying_power"])
        self._bp_factor = float(a.get("bp_factor") or 0)
        self._bp_equity = self.equity()

    def apply_order(self, d: dict[str, Any]) -> Order | None:
        """Update (or create) the handle for an order; returns it if anything changed."""
        h = (self.by_id.get(d["id"]) if d.get("id") else None) or self.handles.get(
            d["client_order_id"]
        )
        if h is None:
            if d.get("symbol") not in self.infos or not d.get("id"):
                return None
            h = Order(
                client_order_id=d["client_order_id"],
                symbol=d["symbol"],
                side=Side(d["side"]),
                type=OrderType(d["type"]),
                qty=float(d["qty"]),
                limit_price=_f(d.get("limit_price")),
                stop_price=_f(d.get("stop_price")),
                tag=d.get("tag"),
            )
            self.handles[h.client_order_id] = h
        before = (h.status, h.filled_qty)
        if d.get("id"):
            h.id = d["id"]
            self.by_id[d["id"]] = h
        h.status = d["status"]
        h.filled_qty = float(d.get("filled_qty") or 0)
        h.avg_price = _f(d.get("avg_price"))
        h.stop_price = _f(d.get("stop_price"))
        if d.get("reason"):
            h.reason = d["reason"]
        if not h.is_open:
            self.handles.pop(h.client_order_id, None)
        return h if (h.status, h.filled_qty) != before else None

    def fill_from(self, d: dict[str, Any]) -> Fill:
        h = self.by_id.get(d["order_id"])
        return Fill(
            d["symbol"],
            Side(d["side"]),
            float(d["qty"]),
            float(d["price"]),
            float(d.get("commission") or 0),
            _dt(d["ts"]),
            d["order_id"],
            h.client_order_id if h else d.get("client_order_id", ""),
            _f(d.get("realized_pnl")),
        )

    def flush(self) -> None:
        intents, self.intents = self.intents, []
        for it in intents:
            self.chan.send(it)


def _overrides(strategy: Strategy, name: str) -> bool:
    return getattr(type(strategy), name) is not getattr(Strategy, name)


class BotProcess:
    def __init__(self, chan: Channel) -> None:
        self.chan = chan

    def run(self) -> int:
        try:
            self._run()
        except (Fatal, KeyboardInterrupt):
            return 2
        except BaseException as exc:  # the strategy's error (even sys.exit): report it
            message, line = describe_error(exc)
            with contextlib.suppress(Exception):
                self.chan.send({"t": "error", "message": message, "line": line})
            return 1
        return 0

    def _run(self) -> None:
        init = self.chan.recv()
        if init.get("t") != "init":
            raise Fatal("expected init")
        calendar.configure([date.fromisoformat(d) for d in init.get("closures") or []])
        broker = LiveBroker(self.chan, _dt(init["now"]), float(init.get("headroom") or 0.0))
        sys.stdout = _PrintToLog(broker)
        cls = load_strategy_source(init["code"], init.get("class"))
        strategy = cls(**(init.get("params") or {}))
        strategy.bind(broker)
        strategy.initialize()
        if not broker.subs:
            raise ValueError("the strategy subscribed to no bars (call subscribe_bars)")
        self.chan.send(
            {
                "t": "ready",
                "subs": [list(s) for s in broker.subs],
                "symbols": list(broker.infos),
                "params": strategy.param_values(),
            }
        )
        while True:
            msg = self.chan.recv()
            t = msg.get("t")
            if "now" in msg:
                broker._now = _dt(msg["now"])
            if t == "start":
                broker.apply_account(msg.get("account"))
                for o in msg.get("orders") or []:
                    broker.apply_order(o)
                broker.warming_up = True
                try:
                    for b in msg.get("warmup") or []:
                        bar = bar_from(b)
                        broker._now = bar.end
                        broker.bars[(bar.symbol, bar.timeframe)].append(bar)
                        broker.last[bar.symbol] = bar.close
                        strategy.on_bar(bar)
                finally:
                    broker.warming_up = False
                    broker.intents.clear()
                broker._now = _dt(msg["now"])
                broker.apply_account(msg.get("account"))  # live prices again
                broker.started = True
                strategy.on_start()
            elif t == "bar":
                bar = bar_from(msg["bar"])
                broker.apply_account(msg.get("account"))
                key = (bar.symbol, bar.timeframe)
                if key in broker.bars:
                    broker.bars[key].append(bar)
                broker.last[bar.symbol] = bar.close
                strategy.on_bar(bar)
                for job in strategy.schedule.due(broker._now):
                    job()
            elif t == "order":
                h = broker.apply_order(msg["order"])
                if h is not None and _overrides(strategy, "on_order"):
                    strategy.on_order(h)
            elif t == "fill":
                broker.apply_account(msg.get("account"))
                fill = broker.fill_from(msg["fill"])
                if fill.symbol in broker.infos and _overrides(strategy, "on_fill"):
                    strategy.on_fill(fill)
            elif t == "account":
                broker.apply_account(msg.get("account"))
            elif t == "tick":
                for sym, px in (msg.get("prices") or {}).items():
                    if px is not None:
                        broker.last[sym] = float(px)
                if broker.started:
                    for job in strategy.schedule.due(broker._now):
                        job()
            elif t == "stop":
                strategy.on_end()
                broker.flush()
                self.chan.send({"t": "done"})
                return
            broker.flush()
            self.chan.send({"t": "done"})


def _limit_resources() -> None:
    """Lower this process's own limits before any strategy code runs (they can't be raised
    again). Memory is address space, so a runaway list fails with MemoryError."""
    if sys.platform == "win32":
        return
    import resource

    mb = int(os.environ.get("VT_BOT_MEMORY_MB", "0") or 0)
    if mb > 0:
        resource.setrlimit(resource.RLIMIT_AS, (mb * 2**20, mb * 2**20))
    files = int(os.environ.get("VT_BOT_MAX_FILES", "0") or 0)
    if files > 0:
        resource.setrlimit(resource.RLIMIT_NOFILE, (files, files))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def main() -> int:
    # The protocol gets private copies of stdin/stdout; the strategy gets an empty stdin,
    # and anything written straight to file descriptor 1 lands on stderr.
    rx = os.fdopen(os.dup(0), "r", encoding="utf-8", newline="\n")
    tx = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(2, 1)
    sys.stdin = io.StringIO("")
    _limit_resources()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    return BotProcess(Channel(rx, tx)).run()


if __name__ == "__main__":
    raise SystemExit(main())
