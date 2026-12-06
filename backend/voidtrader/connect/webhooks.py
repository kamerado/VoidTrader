"""Running a webhook signal: what it asks for, checked against the webhook's settings and
guardrails, then placed on the webhook's account. Every signal is logged."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.bots.service import cancel_open_orders
from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.models import Account, OrderClass, OrderType, Side, TimeInForce
from voidtrader.connect import orders
from voidtrader.connect.gate import parse_guardrails
from voidtrader.connect.models import Webhook, WebhookEvent
from voidtrader.connect.signals import Signal
from voidtrader.connect.symbols import candidates, resolve
from voidtrader.core.money import decimal_to_str

MAX_EVENTS = 1000
SOURCE = "webhook"


@dataclass(frozen=True, slots=True)
class Outcome:
    status: str  # ok | rejected | error | ignored
    message: str
    order_id: str | None = None
    http_status: int = 200


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


async def run_signal(
    session: AsyncSession,
    maker: async_sessionmaker[AsyncSession],
    redis: Redis | None,
    cfg: BrokerConfig,
    now: datetime,
    hook: Webhook,
    sig: Signal,
) -> Outcome:
    inst = await resolve(session, sig.symbol)
    if inst is None:
        return Outcome("rejected", f"unknown symbol {sig.symbol!r}", http_status=422)
    if hook.symbols:
        allowed = {c for s in hook.symbols for c in candidates(s)}
        if inst.symbol not in allowed:
            return Outcome(
                "rejected", f"{inst.symbol} is not one of this webhook's symbols", http_status=422
            )
    account = await session.get(Account, hook.account_id)
    if account is None:
        return Outcome("error", "the webhook's account no longer exists", http_status=410)
    sym = inst.symbol

    if sig.action in ("cancel", "close"):
        n = await cancel_open_orders(
            maker, redis, account.id, now, "canceled by a webhook signal", inst.id
        )
        canceled = f"canceled {_plural(n, 'order')} on {sym}" if n else ""
        if sig.action == "cancel":
            return Outcome("ok" if n else "ignored", canceled or f"no open orders on {sym}")
        held = await orders.position_qty(session, account.id, inst.id)
        if held == 0:
            note = f"no {sym} position to close"
            return Outcome("ok" if n else "ignored", f"{canceled}; {note}" if n else note)
        spec = orders.closing_spec(held, sig.qty)
        spec.client_order_id = sig.client_order_id
        prefix = f"{canceled}; " if n else ""
    else:
        qty = sig.qty or hook.default_qty
        if qty is None:
            return Outcome(
                "rejected",
                'no quantity: add "qty" to the message or set a default quantity on the webhook',
                http_status=422,
            )
        has_tp, has_sl = sig.take_profit is not None, sig.stop_loss is not None
        spec = orders.OrderSpec(
            side=Side(sig.action),
            type=OrderType(sig.type),
            qty=qty,
            tif=TimeInForce(sig.tif),
            limit_price=sig.limit_price,
            stop_price=sig.stop_price,
            order_class=(
                OrderClass.BRACKET
                if has_tp and has_sl
                else OrderClass.OTO
                if has_tp or has_sl
                else OrderClass.SIMPLE
            ),
            take_profit=sig.take_profit,
            stop_loss=sig.stop_loss,
            extended_hours=sig.extended_hours,
            client_order_id=sig.client_order_id,
        )
        prefix = ""

    try:
        order, _legs, created = await orders.submit(
            session,
            redis=redis,
            cfg=cfg,
            now=now,
            account=account,
            inst=inst,
            spec=spec,
            guard=parse_guardrails(hook.guardrails),
            source=SOURCE,
        )
    except orders.Refused as exc:
        return Outcome(
            "rejected",
            f"{prefix}{exc.reason}",
            exc.order.id if exc.order else None,
            404 if exc.kind == "not_found" else 422,
        )
    if not created:
        return Outcome(
            "ignored", f"repeat of client_order_id {spec.client_order_id}: already placed", order.id
        )
    what = "close" if sig.action == "close" else spec.side.value
    price = f" at {decimal_to_str(spec.limit_price)}" if spec.limit_price else ""
    return Outcome(
        "ok",
        f"{prefix}{what}: {spec.side.value} {decimal_to_str(spec.qty)} {sym} "
        f"{spec.type.value.replace('_', ' ')}{price} → {order.status.value}",
        order.id,
    )


async def record(
    session: AsyncSession, hook_id: str, now: datetime, outcome: Outcome, payload: str
) -> WebhookEvent:
    ev = WebhookEvent(
        webhook_id=hook_id,
        ts=now,
        status=outcome.status,
        message=outcome.message[:500],
        payload=payload[:2000],
        order_id=outcome.order_id,
    )
    session.add(ev)
    hook = await session.get(Webhook, hook_id)
    if hook is not None:
        hook.last_signal_at = now
    await session.commit()
    count = (
        await session.execute(
            select(func.count()).select_from(WebhookEvent).where(WebhookEvent.webhook_id == hook_id)
        )
    ).scalar_one()
    if count > MAX_EVENTS + 100:
        cutoff = (
            await session.execute(
                select(WebhookEvent.ts)
                .where(WebhookEvent.webhook_id == hook_id)
                .order_by(WebhookEvent.ts.desc())
                .offset(MAX_EVENTS)
                .limit(1)
            )
        ).scalar_one()
        await session.execute(
            delete(WebhookEvent).where(
                WebhookEvent.webhook_id == hook_id, WebhookEvent.ts <= cutoff
            )
        )
        await session.commit()
    return ev
