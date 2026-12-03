"""Apply a fill: order, position, FIFO tax lots, ledger and audit trail in one transaction.

Accounting conventions (the usual tax-lot style used by brokers like IBKR):
  * A buy lot's cost includes its commission.
  * A sell's realized P&L = proceeds after commission - FIFO cost of the lots consumed.
  * Cash amounts are rounded to the currency's minor unit (cents for USD).
Ledger postings (each sums to zero):
  buy:   cash -(notional+fee)          securities +(notional+fee)
  sell:  cash +(notional-fee)          securities -cost          realized_pnl -(proceeds-cost)
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.ledger import Leg, cash_balance, cash_round, post
from voidtrader.broker.models import (
    Account,
    ExecType,
    Fill,
    LedgerAccount,
    Liquidity,
    Order,
    OrderEvent,
    OrderStatus,
    Position,
    PositionLot,
    Side,
)

AVG_PRICE_STEP = Decimal("1e-10")


class FillRefused(Exception):
    """The fill can't be applied (e.g. not enough cash at the actual price)."""


async def lock_account(session: AsyncSession, account_id: str) -> Account:
    """Row-lock the account (Postgres ``SELECT … FOR UPDATE``) so the API and the fill
    engine never modify the same account's orders, cash or positions concurrently."""
    acct = (
        await session.execute(select(Account).where(Account.id == account_id).with_for_update())
    ).scalar_one_or_none()
    if acct is None:
        raise LookupError("account not found")
    return acct


def record_event(
    session: AsyncSession,
    order: Order,
    exec_type: ExecType,
    ts: datetime,
    fill_id: str | None = None,
    **details: object,
) -> None:
    session.add(
        OrderEvent(
            order=order,
            ts=ts,
            exec_type=exec_type,
            status=order.status,
            fill_id=fill_id,
            details={k: str(v) for k, v in details.items()},
        )
    )


def close_order(
    session: AsyncSession,
    order: Order,
    status: OrderStatus,
    ts: datetime,
    reason: str | None = None,
) -> None:
    order.status = status
    order.closed_at = ts
    if reason:
        order.reject_reason = reason
    exec_type = {
        OrderStatus.CANCELED: ExecType.CANCELED,
        OrderStatus.EXPIRED: ExecType.EXPIRED,
        OrderStatus.REJECTED: ExecType.REJECTED,
    }[status]
    record_event(session, order, exec_type, ts, **({"reason": reason} if reason else {}))


async def _position(session: AsyncSession, account_id: str, instrument_id: str) -> Position | None:
    return await session.get(Position, (account_id, instrument_id))


async def apply_fill(
    session: AsyncSession,
    account: Account,
    order: Order,
    price: Decimal,
    liquidity: Liquidity,
    ts: datetime,
    cfg: BrokerConfig,
    qty: Decimal | None = None,
) -> Fill:
    """Fill ``qty`` (default: everything remaining) of ``order`` at ``price``.
    Caller must hold the account lock and commit afterwards."""
    qty = order.remaining_qty if qty is None else qty
    if qty <= 0 or qty > order.remaining_qty:
        raise ValueError(f"invalid fill qty {qty} for remaining {order.remaining_qty}")
    ccy = account.base_currency
    inst = order.instrument
    notional = cash_round(price * qty, ccy)
    fee = cfg.fees.commission(inst.asset_class, notional, qty, liquidity, order.side)
    fill = Fill(
        order=order,
        account_id=account.id,
        instrument_id=inst.id,
        ts=ts,
        side=order.side,
        qty=qty,
        price=price,
        notional=notional,
        commission=fee,
        liquidity=liquidity,
    )
    session.add(fill)
    await session.flush()  # assigns fill.id

    pos = await _position(session, account.id, inst.id)
    if order.side is Side.BUY:
        cost = notional + fee
        if cost > await cash_balance(session, account.id, ccy):
            raise FillRefused(f"insufficient cash for fill at {price} (needs {cost} {ccy})")
        session.add(
            PositionLot(
                account_id=account.id,
                instrument_id=inst.id,
                fill_id=fill.id,
                opened_at=ts,
                qty=qty,
                cost=cost,
            )
        )
        if pos is None:
            pos = Position(
                account_id=account.id,
                instrument_id=inst.id,
                qty=Decimal(0),
                cost_basis=Decimal(0),
                realized_pnl=Decimal(0),
                opened_at=ts,
            )
            session.add(pos)
        pos.qty += qty
        pos.cost_basis += cost
        post(
            session,
            account.id,
            ccy,
            [Leg(LedgerAccount.CASH, -cost), Leg(LedgerAccount.SECURITIES, cost)],
            "trade",
            ts,
            instrument_id=inst.id,
            order_id=order.id,
            fill_id=fill.id,
            memo=f"buy {qty} {inst.symbol} @ {price}",
        )
    else:
        if pos is None or pos.qty < qty:
            raise FillRefused("insufficient position (cash accounts cannot sell short)")
        lots = (
            (
                await session.execute(
                    select(PositionLot)
                    .where(
                        PositionLot.account_id == account.id, PositionLot.instrument_id == inst.id
                    )
                    .order_by(PositionLot.opened_at, PositionLot.id)
                )
            )
            .scalars()
            .all()
        )
        remaining, cost_out = qty, Decimal(0)
        for lot in lots:
            if remaining == 0:
                break
            take = min(remaining, lot.qty)
            if take == lot.qty:
                part = lot.cost  # whole lot: use its exact remaining cost (no rounding drift)
                await session.delete(lot)
            else:
                part = cash_round(lot.cost * take / lot.qty, ccy)  # pro-rata, to the cent
                lot.qty -= take
                lot.cost -= part
            cost_out += part
            remaining -= take
        proceeds = notional - fee
        realized = proceeds - cost_out
        fill.realized_pnl = realized
        pos.qty -= qty
        pos.cost_basis -= cost_out
        pos.realized_pnl += realized
        post(
            session,
            account.id,
            ccy,
            [
                Leg(LedgerAccount.CASH, proceeds),
                Leg(LedgerAccount.SECURITIES, -cost_out),
                Leg(LedgerAccount.REALIZED_PNL, -realized),
            ],
            "trade",
            ts,
            instrument_id=inst.id,
            order_id=order.id,
            fill_id=fill.id,
            memo=f"sell {qty} {inst.symbol} @ {price}",
        )
        if pos.qty == 0:
            await session.delete(pos)

    prev_value = (order.avg_fill_price or Decimal(0)) * order.filled_qty
    order.filled_qty += qty
    order.avg_fill_price = ((prev_value + price * qty) / order.filled_qty).quantize(AVG_PRICE_STEP)
    if order.filled_qty == order.qty:
        order.status = OrderStatus.FILLED
        order.closed_at = ts
    else:
        order.status = OrderStatus.PARTIALLY_FILLED
    record_event(
        session,
        order,
        ExecType.TRADE,
        ts,
        fill.id,
        qty=qty,
        price=price,
        liquidity=liquidity.value,
        commission=fee,
    )
    return fill
