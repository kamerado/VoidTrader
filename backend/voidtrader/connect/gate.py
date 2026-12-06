"""Guardrails for orders that come from outside (API keys and webhooks).

The same limits as live bots, applied as a gate on each order: too many orders today, an
order or position that is too big, or — once today's loss passes the daily limit — any
order that would open or grow a position. Orders that reduce a position always pass the
loss check, so you can still get out. (A drawdown limit needs a bot that is watched
continuously, so it is for hosted bots only.)
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.bots.guardrails import GuardrailError, Guardrails, check_losses, check_order
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.equity import day_start_baseline, start_of_day
from voidtrader.broker.models import Account, Order, Position, Side
from voidtrader.refdata.models import Instrument


def parse_guardrails(raw: dict[str, Any] | None) -> Guardrails:
    """Validated limits; the defaults are the live-bot ones minus the drawdown limit."""
    raw = dict(raw or {})
    if raw.get("max_drawdown_pct") not in (None, ""):
        raise GuardrailError("the drawdown limit is for hosted bots only")
    raw["max_drawdown_pct"] = None
    return Guardrails.from_dict(raw)


async def check(
    session: AsyncSession,
    *,
    guard: Guardrails,
    account: Account,
    inst: Instrument,
    side: Side,
    qty: Decimal,
    ref_price: Decimal | None,
    source: str,
    now: datetime,
    cfg: BrokerConfig,
    quotes: dict[str, QuoteView],
) -> str | None:
    """Why this order may not go out (None: it may)."""
    orders_today = (
        await session.execute(
            select(func.count())
            .select_from(Order)
            .where(
                Order.account_id == account.id,
                Order.source == source,
                Order.created_at >= start_of_day(now),
                Order.parent_id.is_(None),
            )
        )
    ).scalar_one()
    pos = (
        await session.execute(
            select(Position.qty).where(
                Position.account_id == account.id, Position.instrument_id == inst.id
            )
        )
    ).scalar_one_or_none() or Decimal(0)
    new_pos = pos + (qty if side is Side.BUY else -qty)
    grows = abs(new_pos) > abs(pos) or (pos != 0 and new_pos != 0 and (pos > 0) != (new_pos > 0))
    value = await acct_svc.value_account(session, account, quotes, cfg)
    notional = after = None
    if ref_price is not None:
        notional = float(qty * ref_price * inst.multiplier)
        if grows:
            after = float(abs(new_pos) * ref_price * inst.multiplier)
    if why := check_order(
        guard,
        notional=notional,
        position_after=after,
        equity=float(value.equity),
        orders_today=orders_today,
    ):
        return why
    if grows and guard.max_daily_loss_pct is not None:
        base = await day_start_baseline(session, account, now)
        if base is not None:
            day_pnl = (value.equity - value.capital) - (base[0] - base[1])
            pnl = float(value.equity - value.capital)
            if why := check_losses(
                guard,
                day_pnl=float(day_pnl),
                day_start_equity=float(base[0]),
                pnl=pnl,
                peak_pnl=pnl,
                capital=float(value.capital),
            ):
                return f"{why}; only orders that reduce a position are accepted until tomorrow"
    return None
