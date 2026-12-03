"""Linked orders: what happens to the rest of a group when one member fills or closes.

* OCO: when any member fills (even partly) or closes, the other members are canceled.
* Bracket / OTO: exit legs wait (status ``held``) until the entry is done. When the entry
  finishes with a fill, the legs activate for the filled quantity; if it closes without
  filling (canceled, expired, rejected) the legs are canceled.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.execution import close_order, record_event
from voidtrader.broker.models import (
    PENDING_STATUSES,
    ExecType,
    Order,
    OrderStatus,
    TimeInForce,
)
from voidtrader.broker.sessions import day_order_expiry


async def apply_group_rules(
    session: AsyncSession, order: Order, now: datetime, filled_now: bool
) -> list[Order]:
    """Call after ``order`` got a fill and/or was closed (inside the same transaction).
    Returns the other orders it changed (to publish and hand to the fill engine)."""
    changed: list[Order] = []
    finished = order.status not in PENDING_STATUSES

    if order.oco_group and (filled_now or finished):
        siblings = (
            (
                await session.execute(
                    select(Order).where(
                        Order.oco_group == order.oco_group,
                        Order.id != order.id,
                        Order.status.in_(PENDING_STATUSES),
                    )
                )
            )
            .scalars()
            .all()
        )
        for sib in siblings:
            why = "filled" if filled_now else order.status.value
            close_order(session, sib, OrderStatus.CANCELED, now, f"OCO: the other order {why}")
            changed.append(sib)

    if finished:
        legs = (
            (
                await session.execute(
                    select(Order).where(
                        Order.parent_id == order.id, Order.status == OrderStatus.HELD
                    )
                )
            )
            .scalars()
            .all()
        )
        for leg in legs:
            if order.filled_qty > 0:
                leg.qty = order.filled_qty
                leg.status = OrderStatus.NEW
                leg.created_at = leg.updated_at = now
                if leg.tif is TimeInForce.DAY:
                    leg.expires_at = day_order_expiry(
                        leg.instrument.asset_class, leg.instrument.exchange.timezone, now
                    )
                record_event(session, leg, ExecType.NEW, now, activated_by=order.id)
            else:
                close_order(
                    session, leg, OrderStatus.CANCELED, now, f"entry order {order.status.value}"
                )
            changed.append(leg)
    return changed
