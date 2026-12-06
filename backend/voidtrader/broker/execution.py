"""Apply a fill: order, position, FIFO tax lots, ledger and audit trail in one transaction.

Accounting conventions (the usual tax-lot style used by brokers like IBKR):
  * A long lot's cost includes its commission; a short lot's "cost" is minus the net
    proceeds of the short sale (proceeds after commission).
  * A closing trade's realized P&L = cash received (sale proceeds, or minus the cost to
    buy back a short) - FIFO cost of the lots consumed.
  * Cash amounts are rounded to the currency's minor unit (cents for USD).
Ledger postings (each sums to zero):
  buy:         cash -(notional+fee)   securities +(notional+fee)
  sell:        cash +(notional-fee)   securities -cost   realized_pnl -(proceeds-cost)
  sell short:  cash +(notional-fee)   securities -(notional-fee)
  cover:       cash -(notional+fee)   securities -cost   realized_pnl -(-paid-cost)
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.ledger import Leg, cash_balance, cash_round, post
from voidtrader.broker.margin import can_short, opened_today
from voidtrader.broker.models import (
    Account,
    AccountType,
    ExecType,
    Fill,
    LedgerAccount,
    Liquidity,
    Order,
    OrderEvent,
    OrderStatus,
    Position,
    PositionEffect,
    PositionLot,
    Side,
)
from voidtrader.broker.sessions import uses_calendar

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
    Caller must hold the account lock and commit afterwards.

    Positions are signed (negative = short). The part of the fill that goes against the
    current position closes lots oldest-first and realizes P&L; any rest opens a new lot.
    """
    qty = order.remaining_qty if qty is None else qty
    if qty <= 0 or qty > order.remaining_qty:
        raise ValueError(f"invalid fill qty {qty} for remaining {order.remaining_qty}")
    ccy = account.base_currency
    inst = order.instrument
    notional = cash_round(price * qty * inst.multiplier, ccy)
    fee = cfg.fees.commission(inst.asset_class, notional, qty, liquidity, order.side)

    pos = await _position(session, account.id, inst.id)
    held = pos.qty if pos is not None else Decimal(0)
    sign = 1 if order.side is Side.BUY else -1
    close_qty = min(qty, abs(held)) if held * sign < 0 else Decimal(0)
    open_qty = qty - close_qty
    # Split notional and fee between the closing and opening parts (to the cent).
    n_close = notional if open_qty == 0 else cash_round(notional * close_qty / qty, ccy)
    f_close = fee if open_qty == 0 else cash_round(fee * close_qty / qty, ccy)
    n_open, f_open = notional - n_close, fee - f_close
    lot_cost = sign * n_open + f_open  # cash paid for a long lot; minus net proceeds (short)

    # Refuse before writing anything.
    if open_qty > 0:
        if sign < 0 and account.type is not AccountType.MARGIN:
            raise FillRefused("insufficient position (cash accounts cannot sell short)")
        if sign < 0 and (why := can_short(inst)):
            raise FillRefused(why)
        if sign > 0 and account.type is not AccountType.MARGIN:
            cost = lot_cost + n_close + f_close  # all of it is paid in cash
            if cost > await cash_balance(session, account.id, ccy):
                raise FillRefused(f"insufficient cash for fill at {price} (needs {cost} {ccy})")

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
        position_effect=(
            PositionEffect.BOTH
            if close_qty and open_qty
            else PositionEffect.CLOSE
            if close_qty
            else PositionEffect.OPEN
        ),
    )
    session.add(fill)
    await session.flush()  # assigns fill.id

    cash_in = cost_out = realized = Decimal(0)
    if close_qty:
        if uses_calendar(inst.asset_class):
            opening_side = Side.SELL if sign > 0 else Side.BUY
            fill.day_trade = await opened_today(session, account.id, inst.id, opening_side, ts)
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
        remaining = close_qty
        for lot in lots:
            if remaining == 0:
                break
            take = min(remaining, abs(lot.qty))
            if take == abs(lot.qty):
                part = lot.cost  # whole lot: use its exact remaining cost (no rounding drift)
                await session.delete(lot)
            else:
                part = cash_round(lot.cost * take / abs(lot.qty), ccy)  # pro-rata, to the cent
                lot.qty += take * sign  # towards zero
                lot.cost -= part
            cost_out += part
            remaining -= take
        # Cash received for the closing part: sale proceeds, or minus the cost to cover.
        cash_in = -sign * n_close - f_close
        realized = cash_in - cost_out
        fill.realized_pnl = realized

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
    if open_qty:
        session.add(
            PositionLot(
                account_id=account.id,
                instrument_id=inst.id,
                fill_id=fill.id,
                opened_at=ts,
                qty=sign * open_qty,
                cost=lot_cost,
            )
        )
        if held == 0 or close_qty:
            pos.opened_at = ts  # new position (or flipped to the other side)
    pos.qty += sign * qty
    pos.cost_basis += lot_cost - cost_out
    pos.realized_pnl += realized
    verb = {
        (1, False): "buy",
        (1, True): "buy to cover",
        (-1, False): "sell short",
        (-1, True): "sell",
    }[(sign, bool(close_qty))]
    post(
        session,
        account.id,
        ccy,
        [
            Leg(LedgerAccount.CASH, cash_in - lot_cost),
            Leg(LedgerAccount.SECURITIES, lot_cost - cost_out),
            Leg(LedgerAccount.REALIZED_PNL, -realized),
        ],
        "trade",
        ts,
        instrument_id=inst.id,
        order_id=order.id,
        fill_id=fill.id,
        memo=f"{verb} {qty} {inst.symbol} @ {price}",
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
