"""The simulated exchange: matches working orders against every live quote and trade.

It runs inside the market-data worker so it sees *every* tick (not the conflated stream
the UI gets). Hot path: on each tick, working orders for that instrument are evaluated
with the pure rules in ``matching``; only orders that should act are queued. A single
executor task applies fills one at a time, each in a DB transaction holding the account
lock, re-checking that the order is still open (the user may have just canceled it).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Literal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.execution import (
    FillRefused,
    apply_fill,
    close_order,
    lock_account,
    record_event,
)
from voidtrader.broker.groups import apply_group_rules
from voidtrader.broker.matching import (
    Action,
    Decision,
    MarketState,
    OrderTerms,
    available_size,
    evaluate,
    trail_update,
)
from voidtrader.broker.models import (
    OPEN_STATUSES,
    Account,
    ExecType,
    Fill,
    Order,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from voidtrader.broker.notify import BROKER_CONTROL, publish_order
from voidtrader.broker.sessions import can_trade_now, uses_calendar
from voidtrader.core.clock import Clock
from voidtrader.marketdata.types import L1Snapshot, MarketEvent, Trade
from voidtrader.markets.calendar import session_at
from voidtrader.refdata.models import AssetClass

log = logging.getLogger(__name__)

WorkKind = Literal["arrive", "tick", "expire", "timeout", "trail"]


@dataclass(slots=True)
class WorkingOrder:
    id: str
    account_id: str
    instrument_id: str
    terms: OrderTerms
    tif: TimeInForce
    created_at: datetime
    expires_at: datetime | None
    resting: bool
    asset_class: AssetClass = AssetClass.CRYPTO
    extended_hours: bool = False
    lot_size: Decimal = Decimal("0.00000001")
    tick_size: Decimal = Decimal("0.01")
    trail_amount: Decimal | None = None
    trail_percent: Decimal | None = None
    hwm: Decimal | None = None
    #: Trailing stop moved in memory but not yet saved (saved at most once a second).
    trail_dirty: bool = False
    trail_saved: datetime | None = None
    #: Size already taken from the current quote (so one displayed size isn't used twice).
    quote_mark: datetime | None = None
    quote_used: Decimal = Decimal(0)

    def can_trade(self, now: datetime) -> bool:
        return can_trade_now(self.asset_class, self.terms.type, self.extended_hours, now)

    @property
    def market_like(self) -> bool:
        """Fills at the touch: market orders and triggered stop-market orders."""
        return self.terms.type is OrderType.MARKET or (
            self.terms.type in (OrderType.STOP, OrderType.TRAILING_STOP) and self.terms.triggered
        )

    @property
    def trailing(self) -> bool:
        return self.terms.type is OrderType.TRAILING_STOP and not self.terms.triggered

    def update_trail(self, m: MarketState) -> bool:
        """Follow the market; returns True if the stop moved."""
        upd = trail_update(
            self.terms.side, self.hwm, self.trail_amount, self.trail_percent, self.tick_size, m
        )
        if upd is None:
            return False
        self.hwm, stop = upd
        if stop == self.terms.stop_price:
            return False
        self.terms = replace(self.terms, stop_price=stop)
        self.trail_dirty = True
        return True


def _working(o: Order, resting: bool) -> WorkingOrder:
    return WorkingOrder(
        o.id,
        o.account_id,
        o.instrument_id,
        OrderTerms(o.side, o.type, o.limit_price, o.stop_price, o.triggered),
        o.tif,
        o.created_at,
        o.expires_at,
        resting,
        o.instrument.asset_class,
        o.extended_hours,
        o.instrument.lot_size,
        o.instrument.tick_size,
        o.trail_amount,
        o.trail_percent,
        o.hwm,
    )


def market_state(snap: L1Snapshot, event: MarketEvent | None = None) -> MarketState:
    is_trade = isinstance(event, Trade) and not event.snapshot
    return MarketState(
        snap.bid,
        snap.ask,
        event.price if is_trade else None,  # type: ignore[union-attr]
        snap.quote_ts,
        snap.bid_size,
        snap.ask_size,
        event.size if is_trade else None,  # type: ignore[union-attr]
    )


class SimExchange:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        redis: Redis | None,
        cfg: BrokerConfig,
        clock: Clock,
        snapshot_for: Callable[[str], L1Snapshot | None],
        on_interest_changed: Callable[[], None] = lambda: None,
        on_report: Callable[[Order, Fill | None], None] | None = None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.redis = redis
        self.cfg = cfg
        self.clock = clock
        self.snapshot_for = snapshot_for
        self.on_interest_changed = on_interest_changed
        #: Execution reports in-process (the backtester, bot runners), besides Redis.
        self.on_report = on_report
        self.by_id: dict[str, WorkingOrder] = {}
        self.by_instrument: dict[str, dict[str, WorkingOrder]] = defaultdict(dict)
        self.busy: set[str] = set()
        self.queue: asyncio.Queue[tuple[WorkKind, str, MarketState | None]] = asyncio.Queue()
        self.fills = 0

    # ------------------------------------------------------------------ book keeping

    def instrument_ids(self) -> set[str]:
        return {iid for iid, orders in self.by_instrument.items() if orders}

    def _put(self, wo: WorkingOrder) -> None:
        self._drop(wo.id)
        self.by_id[wo.id] = wo
        self.by_instrument[wo.instrument_id][wo.id] = wo

    def _drop(self, order_id: str) -> None:
        wo = self.by_id.pop(order_id, None)
        if wo is not None:
            self.by_instrument[wo.instrument_id].pop(order_id, None)

    def _submit(self, kind: WorkKind, order_id: str, m: MarketState | None = None) -> None:
        self.busy.add(order_id)
        self.queue.put_nowait((kind, order_id, m))

    async def load(self) -> None:
        async with self.sessionmaker() as s:
            rows = (
                (await s.execute(select(Order).where(Order.status.in_(OPEN_STATUSES))))
                .scalars()
                .all()
            )
        for o in rows:
            self._put(_working(o, resting=True))
        log.info("fill engine loaded %d working orders", len(rows))

    # ------------------------------------------------------------------ inputs

    def on_market_event(self, instrument_id: str, event: MarketEvent, snap: L1Snapshot) -> None:
        """Called for every tick. Must stay fast: evaluation only, no I/O."""
        orders = self.by_instrument.get(instrument_id)
        if not orders:
            return
        m = market_state(snap, event)
        now = self.clock.now()
        for wo in list(orders.values()):
            if wo.id in self.busy or not wo.can_trade(now):
                continue
            if wo.trailing:
                wo.update_trail(m)
            if evaluate(wo.terms, m, wo.resting).action is not Action.NONE:
                self._submit("tick", wo.id, m)
            elif wo.trail_dirty and (
                wo.trail_saved is None or (now - wo.trail_saved).total_seconds() >= 1
            ):
                self._submit("trail", wo.id, m)

    def on_order_notice(self, order_id: str) -> None:
        """An order was created, replaced or canceled through the API."""
        self._submit("arrive", order_id)
        self.on_interest_changed()

    # ------------------------------------------------------------------ processing

    def _market_problem(self, m: MarketState, now: datetime) -> str | None:
        return QuoteView(m.bid, m.ask, None, m.quote_ts).problem_for_market_order(now, self.cfg)

    async def process(self, kind: WorkKind, order_id: str, m: MarketState | None) -> None:
        now = self.clock.now()
        fill: Fill | None = None
        async with self.sessionmaker() as s:
            order = await s.get(Order, order_id)
            if order is None:
                self._drop(order_id)
                return
            account = await lock_account(s, order.account_id)
            await s.refresh(order)
            if not order.status.is_open:
                self._drop(order_id)
                return

            changed: list[Order] = []
            if (wo0 := self.by_id.get(order_id)) is not None and wo0.trail_dirty:
                order.hwm, order.stop_price = wo0.hwm, wo0.terms.stop_price
                wo0.trail_dirty, wo0.trail_saved = False, now
            if kind == "trail":
                pass  # just saved the moved stop above
            elif kind == "expire":
                close_order(s, order, OrderStatus.EXPIRED, now, "day order expired")
            elif kind == "timeout":
                close_order(
                    s,
                    order,
                    OrderStatus.REJECTED,
                    now,
                    "no fresh market data to fill the market order",
                )
            else:
                if kind == "arrive":
                    self._put(_working(order, resting=False))
                    snap = self.snapshot_for(order.instrument_id)
                    m = market_state(snap) if snap is not None else None
                wo = self.by_id[order_id]
                if wo.trailing and m is not None and wo.update_trail(m):
                    order.hwm, order.stop_price = wo.hwm, wo.terms.stop_price
                    wo.trail_dirty, wo.trail_saved = False, now
                immediate = order.tif in (TimeInForce.IOC, TimeInForce.FOK)
                if not wo.can_trade(now):
                    # Outside its session: it waits in the book (IOC/FOK can't wait).
                    if kind == "arrive" and immediate:
                        close_order(
                            s,
                            order,
                            OrderStatus.CANCELED,
                            now,
                            f"market is closed; {order.tif.value.upper()} can't wait",
                        )
                else:
                    fill = await self._try_fill(
                        s,
                        account,
                        order,
                        wo,
                        m,
                        now,
                        fok=kind == "arrive" and order.tif is TimeInForce.FOK,
                    )
                    if order.status.is_open and kind == "arrive" and immediate:
                        tif = order.tif.value.upper()
                        reason = (
                            f"{tif}: only part could fill immediately; the rest was canceled"
                            if fill is not None
                            else f"{tif} order was not marketable"
                        )
                        close_order(s, order, OrderStatus.CANCELED, now, reason)
            if fill is not None or not order.status.is_open:
                changed = await apply_group_rules(s, order, now, filled_now=fill is not None)
            await s.commit()
            if not order.status.is_open:
                self._drop(order_id)
            await publish_order(self.redis, order, fill)
            if self.on_report is not None:
                self.on_report(order, fill)
            for other in changed:  # OCO partners canceled / bracket legs activated
                await publish_order(self.redis, other)
                if self.on_report is not None:
                    self.on_report(other, None)
                self.on_order_notice(other.id)

    async def _try_fill(
        self,
        s: AsyncSession,
        account: Account,
        order: Order,
        wo: WorkingOrder,
        m: MarketState | None,
        now: datetime,
        fok: bool = False,
    ) -> Fill | None:
        for _ in range(2):  # a stop may trigger and then fill on the same tick
            if m is None:
                return None
            decision = evaluate(wo.terms, m, wo.resting)
            if decision.action is Action.TRIGGER:
                order.triggered = True
                wo.terms = replace(wo.terms, triggered=True)
                wo.resting = False  # now behaves like a freshly arrived market/limit order
                record_event(
                    s, order, ExecType.TRIGGERED, now, bid=m.bid, ask=m.ask, trade=m.trade_price
                )
                continue
            if decision.action is Action.FILL:
                if wo.market_like and (problem := self._market_problem(m, now)):
                    log.info("holding market order %s: %s", order.id, problem)
                    return None
                # Fills taken from the quote need a live quote: a stale one (feed quiet,
                # exchange closed) means nobody is actually there to trade with.
                if decision.source == "quote" and self._quote_stale(m, now):
                    wo.resting = True  # a held limit rests at its price, as in a real book
                    return None
                assert decision.price is not None and decision.liquidity is not None
                qty = self._fill_qty(order, wo, decision, m)
                if qty <= 0:
                    return None  # nothing left at this price on this quote
                if fok and qty < order.remaining_qty:
                    close_order(
                        s,
                        order,
                        OrderStatus.CANCELED,
                        now,
                        f"FOK: only {qty} available at the touch",
                    )
                    return None
                try:
                    fill = await apply_fill(
                        s, account, order, decision.price, decision.liquidity, now, self.cfg, qty
                    )
                except FillRefused as exc:
                    close_order(s, order, OrderStatus.CANCELED, now, str(exc))
                    return None
                if decision.source == "quote":
                    if wo.quote_mark != m.quote_ts:
                        wo.quote_mark, wo.quote_used = m.quote_ts, Decimal(0)
                    wo.quote_used += qty
                self.fills += 1
                wo.resting = True  # any remainder of a limit now rests at its price
                return fill
            break
        wo.resting = True  # it had its chance at arrival; from now on it rests in the book
        return None

    def _quote_stale(self, m: MarketState, now: datetime) -> bool:
        return m.quote_ts is None or (now - m.quote_ts).total_seconds() > self.cfg.max_quote_age

    def _fill_qty(self, order: Order, wo: WorkingOrder, d: Decision, m: MarketState) -> Decimal:
        """How much fills now: everything ("full" model), or no more than the displayed
        size / print size, rounded down to the lot size ("size_limited")."""
        remaining = order.remaining_qty
        if self.cfg.fill_model == "full":
            return remaining
        size = available_size(wo.terms, d, m)
        if size is None:
            return remaining  # feed gave no size: assume it's there
        if d.source == "quote" and wo.quote_mark == m.quote_ts:
            size -= wo.quote_used
        qty = min(remaining, size)
        return (qty / wo.lot_size).to_integral_value(ROUND_FLOOR) * wo.lot_size

    # ------------------------------------------------------------------ loops

    async def _executor(self) -> None:
        while True:
            kind, order_id, m = await self.queue.get()
            try:
                await self.process(kind, order_id, m)
            except Exception:
                log.exception("fill engine failed processing %s %s", kind, order_id)
            finally:
                self.busy.discard(order_id)

    def check_timers(self) -> None:
        now = self.clock.now()
        for wo in list(self.by_id.values()):
            if wo.id in self.busy:
                continue
            if wo.expires_at is not None and now >= wo.expires_at:
                self._submit("expire", wo.id)
            elif wo.terms.type is OrderType.MARKET and wo.can_trade(now):
                # Count from when it could first trade (a queued order waits for the open).
                started = wo.created_at
                if uses_calendar(wo.asset_class) and (day := session_at(now).day) is not None:
                    started = max(started, day.open.astimezone(now.tzinfo))
                if (now - started).total_seconds() > self.cfg.market_timeout:
                    self._submit("timeout", wo.id)

    async def _timer_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            self.check_timers()

    async def _control_loop(self) -> None:
        if self.redis is None:
            return
        pubsub = self.redis.pubsub()
        await pubsub.subscribe(BROKER_CONTROL)
        try:
            async for msg in pubsub.listen():
                if msg.get("type") != "message":
                    continue
                try:
                    order_id = str(json.loads(msg["data"])["order_id"])
                except (ValueError, KeyError, TypeError):
                    continue
                self.on_order_notice(order_id)
        finally:
            await pubsub.aclose()

    async def run(self) -> None:
        await self.load()
        self.on_interest_changed()
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._executor())
            tg.create_task(self._timer_loop())
            tg.create_task(self._control_loop())
