"""Messages about orders/fills/balances, published to Redis for the UI stream, and the
control channel the API uses to tell the fill engine about new/changed orders."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis

from voidtrader.broker.models import Fill, Order
from voidtrader.core.money import decimal_to_str

BROKER_CONTROL = "broker:control"


def account_channel(account_id: str) -> str:
    return f"acct:{account_id}"


def _s(v: Decimal | None) -> str | None:
    return None if v is None else decimal_to_str(v)


def _t(v: datetime | None) -> str | None:
    return None if v is None else v.isoformat().replace("+00:00", "Z")


def order_dict(o: Order) -> dict[str, Any]:
    return {
        "id": o.id,
        "client_order_id": o.client_order_id,
        "account_id": o.account_id,
        "instrument_id": o.instrument_id,
        "symbol": o.instrument.symbol,
        "side": o.side.value,
        "type": o.type.value,
        "tif": o.tif.value,
        "qty": _s(o.qty),
        "filled_qty": _s(o.filled_qty),
        "limit_price": _s(o.limit_price),
        "stop_price": _s(o.stop_price),
        "avg_fill_price": _s(o.avg_fill_price),
        "status": o.status.value,
        "triggered": o.triggered,
        "extended_hours": o.extended_hours,
        "order_class": o.order_class.value,
        "parent_id": o.parent_id,
        "oco_group": o.oco_group,
        "trail_amount": _s(o.trail_amount),
        "trail_percent": _s(o.trail_percent),
        "hwm": _s(o.hwm),
        "position_effect": o.position_effect.value if o.position_effect else None,
        "reject_reason": o.reject_reason,
        "source": o.source,
        "created_at": _t(o.created_at),
        "updated_at": _t(o.updated_at),
        "expires_at": _t(o.expires_at),
        "closed_at": _t(o.closed_at),
    }


def fill_dict(f: Fill, symbol: str) -> dict[str, Any]:
    return {
        "id": f.id,
        "order_id": f.order_id,
        "account_id": f.account_id,
        "instrument_id": f.instrument_id,
        "symbol": symbol,
        "ts": _t(f.ts),
        "side": f.side.value,
        "qty": _s(f.qty),
        "price": _s(f.price),
        "notional": _s(f.notional),
        "commission": _s(f.commission),
        "liquidity": f.liquidity.value,
        "realized_pnl": _s(f.realized_pnl),
        "position_effect": f.position_effect.value,
        "day_trade": f.day_trade,
    }


async def publish_order(redis: Redis | None, order: Order, fill: Fill | None = None) -> None:
    if redis is None:
        return
    pipe = redis.pipeline(transaction=False)
    ch = account_channel(order.account_id)
    if fill is not None:
        pipe.publish(
            ch, json.dumps({"type": "fill", "fill": fill_dict(fill, order.instrument.symbol)})
        )
    pipe.publish(ch, json.dumps({"type": "order", "order": order_dict(order)}))
    await pipe.execute()


async def publish_account_changed(redis: Redis | None, account_id: str) -> None:
    """Balances/positions changed (deposit, reset): clients refetch the account."""
    if redis is not None:
        await redis.publish(
            account_channel(account_id), json.dumps({"type": "account", "account_id": account_id})
        )


async def publish_margin_event(
    redis: Redis | None, account_id: str, kind: str, message: str
) -> None:
    """Margin call issued / met, positions liquidated: clients show it and refetch."""
    if redis is not None:
        await redis.publish(
            account_channel(account_id),
            json.dumps(
                {"type": "margin", "account_id": account_id, "kind": kind, "message": message}
            ),
        )


async def publish_corporate_event(redis: Redis | None, account_id: str, message: str) -> None:
    """A split, dividend, merger … changed this account: clients show it and refetch."""
    if redis is not None:
        await redis.publish(
            account_channel(account_id),
            json.dumps({"type": "corporate", "account_id": account_id, "message": message}),
        )


async def notify_engine(redis: Redis | None, order_id: str) -> None:
    if redis is not None:
        await redis.publish(BROKER_CONTROL, json.dumps({"order_id": order_id}))
