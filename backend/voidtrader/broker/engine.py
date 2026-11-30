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
from voidtrader.broker.matching import Action, MarketState, OrderTerms, evaluate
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
from voidtrader.core.clock import Clock
from voidtrader.marketdata.types import L1Snapshot, MarketEvent, Trade

log = logging.getLogger(__name__)

WorkKind = Literal["arrive", "tick", "expire", "timeout"]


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

    @property
    def market_like(self) -> bool:
        """Fills at the touch: market orders and triggered stop-market orders."""
        return self.terms.type is OrderType.MARKET or (
            self.terms.type is OrderType.STOP and self.terms.triggered
        )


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
    )


def market_state(snap: L1Snapshot, event: MarketEvent | None = None) -> MarketState:
    trade = event.price if isinstance(event, Trade) and not event.snapshot else None
    return MarketState(snap.bid, snap.ask, trade, snap.quote_ts)


class SimExchange:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        redis: Redis | None,
        cfg: BrokerConfig,
        clock: Clock,
        snapshot_for: Callable[[str], L1Snapshot | None],
        on_interest_changed: Callable[[], None] = lambda: None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.redis = redis
        self.cfg = cfg
        self.clock = clock
        self.snapshot_for = snapshot_for
        self.on_interest_changed = on_interest_changed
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
        for wo in list(orders.values()):
            if wo.id in self.busy:
                continue
            if evaluate(wo.terms, m, wo.resting).action is not Action.NONE:
                self._submit("tick", wo.id, m)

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

            if kind == "expire":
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
                fill = await self._try_fill(s, account, order, wo, m, now)
                if (
                    order.status.is_open
                    and kind == "arrive"
                    and order.tif in (TimeInForce.IOC, TimeInForce.FOK)
                ):
                    close_order(
                        s,
                        order,
                        OrderStatus.CANCELED,
                        now,
                        f"{order.tif.value.upper()} order was not marketable",
                    )
            await s.commit()
            if not order.status.is_open:
                self._drop(order_id)
            await publish_order(self.redis, order, fill)

    async def _try_fill(
        self,
        s: AsyncSession,
        account: Account,
        order: Order,
        wo: WorkingOrder,
        m: MarketState | None,
        now: datetime,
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
                assert decision.price is not None and decision.liquidity is not None
                try:
                    fill = await apply_fill(
                        s, account, order, decision.price, decision.liquidity, now, self.cfg
                    )
                except FillRefused as exc:
                    close_order(s, order, OrderStatus.CANCELED, now, str(exc))
                    return None
                self.fills += 1
                return fill
            break
        wo.resting = True  # it had its chance at arrival; from now on it rests in the book
        return None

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
            elif (
                wo.terms.type is OrderType.MARKET
                and (now - wo.created_at).total_seconds() > self.cfg.market_timeout
            ):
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
