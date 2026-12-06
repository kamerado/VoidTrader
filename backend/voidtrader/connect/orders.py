"""Placing and canceling orders for external bots and webhooks: guardrails first, then
the same order management as everything else."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.api.routes_broker import get_quotes, group_members, wait_for_quote
from voidtrader.bots.guardrails import Guardrails
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.models import (
    Account,
    Order,
    OrderClass,
    OrderType,
    Position,
    Side,
    TimeInForce,
)
from voidtrader.broker.notify import notify_engine, publish_order
from voidtrader.connect import gate
from voidtrader.refdata.models import Instrument


class Refused(Exception):
    """The order didn't go out. ``kind``: rejected (broker or guardrail), invalid, not_found."""

    def __init__(self, reason: str, kind: str = "rejected", order: Order | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.kind = kind
        self.order = order


@dataclass(slots=True)
class OrderSpec:
    side: Side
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
    stop_loss_limit: Decimal | None = None
    extended_hours: bool = False
    client_order_id: str | None = None


def quote_price(quote: QuoteView | None, side: Side) -> Decimal | None:
    """What a market order would roughly pay (ask) or get (bid) now."""
    if quote is None:
        return None
    p = quote.ask if side is Side.BUY else quote.bid
    return p or quote.last


def qty_for_notional(notional: Decimal, price: Decimal, inst: Instrument) -> Decimal:
    """Whole lots worth at most ``notional`` at ``price``."""
    lots = (notional / (price * inst.multiplier) / inst.lot_size).to_integral_value(ROUND_DOWN)
    return lots * inst.lot_size


async def held_quotes(
    session: AsyncSession, redis: Redis | None, account_id: str, extra: str | None = None
) -> dict[str, QuoteView]:
    ids = set(
        (
            await session.execute(
                select(Position.instrument_id).where(Position.account_id == account_id)
            )
        ).scalars()
    )
    if extra:
        ids.add(extra)
    return await get_quotes(redis, sorted(ids))


async def market_quote(
    redis: Redis | None, inst: Instrument, order_type: OrderType
) -> QuoteView | None:
    if order_type is OrderType.MARKET:
        return await wait_for_quote(redis, inst.id)
    return (await get_quotes(redis, [inst.id])).get(inst.id)


async def submit(
    session: AsyncSession,
    *,
    redis: Redis | None,
    cfg: BrokerConfig,
    now: datetime,
    account: Account,
    inst: Instrument,
    spec: OrderSpec,
    guard: Guardrails,
    source: str,
    quote: QuoteView | None = None,
) -> tuple[Order, list[Order], bool]:
    """Check the guardrails and place the order. Returns (order, linked legs, created);
    ``created`` is False for a retry with a known client_order_id. Raises Refused."""
    if quote is None:
        quote = await market_quote(redis, inst, spec.type)
    quotes = await held_quotes(session, redis, account.id)
    if spec.client_order_id:
        known = (
            await session.execute(
                select(Order).where(
                    Order.account_id == account.id, Order.client_order_id == spec.client_order_id
                )
            )
        ).scalar_one_or_none()
        if known is not None:  # a retry: no guardrail check, the order already exists
            return known, await group_members(session, known), False
    ref = spec.limit_price or spec.stop_price or quote_price(quote, spec.side)
    if why := await gate.check(
        session,
        guard=guard,
        account=account,
        inst=inst,
        side=spec.side,
        qty=spec.qty,
        ref_price=ref,
        source=source,
        now=now,
        cfg=cfg,
        quotes=quotes,
    ):
        raise Refused(f"guardrail: {why}")
    req = oms.OrderRequest(
        account_id=account.id,
        instrument_id=inst.id,
        side=spec.side,
        type=spec.type,
        qty=spec.qty,
        tif=spec.tif,
        limit_price=spec.limit_price,
        stop_price=spec.stop_price,
        client_order_id=spec.client_order_id,
        source=source,
        extended_hours=spec.extended_hours,
        trail_amount=spec.trail_amount,
        trail_percent=spec.trail_percent,
        order_class=spec.order_class,
        take_profit=spec.take_profit,
        stop_loss=spec.stop_loss,
        stop_loss_limit=spec.stop_loss_limit,
    )
    try:
        order, created = await oms.place_order(session, req, quote, now, cfg, quotes)
    except oms.NotFound as exc:
        raise Refused(str(exc), "not_found") from exc
    except oms.OrderRejected as exc:
        await publish_order(redis, exc.order)
        raise Refused(exc.order.reject_reason or "rejected", order=exc.order) from exc
    legs = await group_members(session, order)
    if created:
        for o in (order, *legs):
            await notify_engine(redis, o.id)
            await publish_order(redis, o)
    return order, legs, created


async def cancel(
    session: AsyncSession, redis: Redis | None, account_id: str, order_id: str, now: datetime
) -> Order:
    """Cancel one order (and what it takes with it). Raises oms.OrderNotOpen."""
    order, changed = await oms.cancel_order(session, account_id, order_id, now)
    for o in (order, *changed):
        await notify_engine(redis, o.id)
        await publish_order(redis, o)
    return order


async def position_qty(session: AsyncSession, account_id: str, instrument_id: str) -> Decimal:
    return (
        await session.execute(
            select(Position.qty).where(
                Position.account_id == account_id, Position.instrument_id == instrument_id
            )
        )
    ).scalar_one_or_none() or Decimal(0)


def closing_spec(held: Decimal, qty: Decimal | None = None) -> OrderSpec:
    """A market order that closes ``qty`` (default all) of a position of ``held``."""
    amount = abs(held) if qty is None else min(abs(qty), abs(held))
    return OrderSpec(side=Side.SELL if held > 0 else Side.BUY, type=OrderType.MARKET, qty=amount)
