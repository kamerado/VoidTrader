"""Bot actions shared by the API and the bot supervisor: logging, canceling a bot's orders
and closing its positions (the kill switch)."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.api.routes_broker import get_quotes, wait_for_quote
from voidtrader.bots.models import Bot, BotLog, BotOrder, BotPlot, BotStatus
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.models import PENDING_STATUSES, Order, OrderType, Position, Side
from voidtrader.broker.notify import notify_engine, publish_order

log = logging.getLogger(__name__)

#: Redis channel: "<bot id>" (or "*") → the supervisor re-reads what should be running.
CONTROL_CHANNEL = "bots:control"
#: Bots whose last heartbeat is older than this are shown as not responding.
STALE_SECONDS = 60
MAX_LOGS_PER_BOT = 5_000
MAX_PLOT_POINTS_PER_BOT = 50_000


async def notify_supervisor(redis: Redis | None, bot_id: str = "*") -> None:
    if redis is not None:
        await redis.publish(CONTROL_CHANNEL, bot_id)


def add_log(session: AsyncSession, bot_id: str, level: str, message: str, now: datetime) -> None:
    session.add(BotLog(bot_id=bot_id, ts=now, level=level, source="system", message=message))


def is_stale(bot: Bot, now: datetime) -> bool:
    """Should be running, but the supervisor hasn't reported for a while."""
    if bot.status not in (BotStatus.STARTING, BotStatus.RUNNING, BotStatus.STOPPING):
        return False
    hb = bot.heartbeat_at or bot.started_at
    return hb is None or (now - hb).total_seconds() > STALE_SECONDS


async def cancel_open_orders(
    maker: async_sessionmaker[AsyncSession],
    redis: Redis | None,
    account_id: str,
    now: datetime,
    reason: str,
) -> int:
    """Cancel every working order on the account. Returns how many were canceled."""
    async with maker() as s:
        ids = list(
            (
                await s.execute(
                    select(Order.id).where(
                        Order.account_id == account_id,
                        Order.status.in_(PENDING_STATUSES),
                        Order.parent_id.is_(None),
                    )
                )
            ).scalars()
        )
        ids += list(
            (
                await s.execute(
                    select(Order.id).where(
                        Order.account_id == account_id,
                        Order.status.in_(PENDING_STATUSES),
                        Order.parent_id.is_not(None),
                    )
                )
            ).scalars()
        )
    n = 0
    for oid in ids:
        async with maker() as s:
            try:
                order, changed = await oms.cancel_order(s, account_id, oid, now, reason)
            except (oms.OrderNotOpen, oms.NotFound):
                continue  # filled meanwhile, or canceled along with its parent
            n += 1
            for o in (order, *changed):
                await notify_engine(redis, o.id)
                await publish_order(redis, o)
    return n


async def flatten_account(
    maker: async_sessionmaker[AsyncSession],
    redis: Redis | None,
    cfg: BrokerConfig,
    account_id: str,
    now: datetime,
    bot_id: str | None = None,
) -> list[str]:
    """Cancel working orders, then close every position at market. Returns one line per
    action, for the bot's log."""
    notes: list[str] = []
    canceled = await cancel_open_orders(maker, redis, account_id, now, "canceled: closing out")
    if canceled:
        notes.append(f"canceled {canceled} working order{'s' if canceled != 1 else ''}")
    async with maker() as s:
        positions = (
            (
                await s.execute(
                    select(Position).where(
                        Position.account_id == account_id, Position.qty != Decimal(0)
                    )
                )
            )
            .scalars()
            .all()
        )
        held = [(p.instrument_id, p.qty) for p in positions]
    for iid, qty in held:
        quote = await wait_for_quote(redis, iid)
        async with maker() as s:
            req = oms.OrderRequest(
                account_id=account_id,
                instrument_id=iid,
                side=Side.SELL if qty > 0 else Side.BUY,
                type=OrderType.MARKET,
                qty=abs(qty),
                client_order_id=f"close-{uuid.uuid4().hex[:24]}",
                source="bot",
            )
            others = await get_quotes(redis, [i for i, _ in held])
            try:
                order, _ = await oms.place_order(s, req, quote, now, cfg, others)
            except oms.OrderRejected as exc:
                await publish_order(redis, exc.order)
                notes.append(f"could not close {exc.order.instrument.symbol}: {exc}")
                continue
            if bot_id is not None:
                s.add(BotOrder(order_id=order.id, bot_id=bot_id, tag="close out"))
                await s.commit()
            notes.append(
                f"closing {order.instrument.symbol}: {req.side.value} {abs(qty)} at market"
            )
            await notify_engine(redis, order.id)
            await publish_order(redis, order)
    return notes


async def prune(session: AsyncSession, bot_id: str) -> None:
    """Keep the newest logs and plot points only."""
    for model, cap in ((BotLog, MAX_LOGS_PER_BOT), (BotPlot, MAX_PLOT_POINTS_PER_BOT)):
        count = (
            await session.execute(select(func.count()).where(model.bot_id == bot_id))
        ).scalar_one()
        if count <= cap:
            continue
        cutoff = (
            await session.execute(
                select(model.id)
                .where(model.bot_id == bot_id)
                .order_by(model.id.desc())
                .offset(cap)
                .limit(1)
            )
        ).scalar_one_or_none()
        if cutoff is not None:
            await session.execute(delete(model).where(model.bot_id == bot_id, model.id <= cutoff))
    await session.commit()


def control_message(raw: Any) -> str:
    """The bot id in a control message ("*": all)."""
    if isinstance(raw, bytes):
        raw = raw.decode()
    return str(raw or "*").strip() or "*"
