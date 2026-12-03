"""Order management: validate, risk-check and record orders; cancel and replace them.

Every rejected order is still saved (status ``rejected`` + reason) for the audit trail, the
way real brokers keep rejected orders in your order history.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.execution import close_order, lock_account, record_event
from voidtrader.broker.ledger import cash_balance
from voidtrader.broker.models import (
    OPEN_STATUSES,
    Account,
    ExecType,
    Liquidity,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
    TimeInForce,
)
from voidtrader.broker.sessions import day_order_expiry, session_state, uses_calendar
from voidtrader.core.ids import new_id
from voidtrader.core.money import is_multiple_of
from voidtrader.markets.calendar import SessionState
from voidtrader.refdata.models import Instrument, InstrumentStatus


class NotFound(LookupError):
    pass


class OrderRejected(Exception):
    def __init__(self, order: Order) -> None:
        super().__init__(order.reject_reason)
        self.order = order


class OrderNotOpen(Exception):
    pass


@dataclass(frozen=True, slots=True)
class OrderRequest:
    account_id: str
    instrument_id: str
    side: Side
    type: OrderType
    qty: Decimal
    tif: TimeInForce = TimeInForce.DAY
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    client_order_id: str | None = None
    source: str = "api"
    extended_hours: bool = False


# --------------------------------------------------------------------------- validation


def _validate_terms(
    inst: Instrument,
    type_: OrderType,
    tif: TimeInForce,
    qty: Decimal,
    limit: Decimal | None,
    stop: Decimal | None,
) -> str | None:
    if qty <= 0:
        return "quantity must be positive"
    if not is_multiple_of(qty, inst.lot_size):
        return f"quantity must be a multiple of {inst.lot_size}"
    if qty < inst.min_qty:
        return f"minimum quantity is {inst.min_qty}"
    needs_limit = type_ in (OrderType.LIMIT, OrderType.STOP_LIMIT)
    needs_stop = type_ in (OrderType.STOP, OrderType.STOP_LIMIT)
    if needs_limit != (limit is not None):
        return "limit price is required" if needs_limit else f"{type_} orders take no limit price"
    if needs_stop != (stop is not None):
        return "stop price is required" if needs_stop else f"{type_} orders take no stop price"
    for name, price in (("limit", limit), ("stop", stop)):
        if price is not None:
            if price <= 0:
                return f"{name} price must be positive"
            if not is_multiple_of(price, inst.tick_size):
                return f"{name} price must be a multiple of the tick size {inst.tick_size}"
    if tif in (TimeInForce.IOC, TimeInForce.FOK) and needs_stop:
        return "stop orders cannot be IOC/FOK"
    return None


def reserve_price(
    side: Side,
    type_: OrderType,
    limit: Decimal | None,
    stop: Decimal | None,
    quote: QuoteView | None,
    cfg: BrokerConfig,
) -> Decimal | None:
    """Worst-case price we hold buying power for while a buy order is working."""
    if side is Side.SELL:
        return None
    if type_ in (OrderType.LIMIT, OrderType.STOP_LIMIT):
        return limit
    buffer = 1 + cfg.market_buffer_pct / 100
    ref = stop if type_ is OrderType.STOP else (quote.ask if quote else None)
    if type_ is OrderType.STOP and quote and quote.ask and stop is not None:
        ref = max(stop, quote.ask)
    return None if ref is None else ref * buffer


async def reserved_cash(
    session: AsyncSession, account: Account, cfg: BrokerConfig, exclude_order_id: str | None = None
) -> Decimal:
    """Cash held back for working buy orders (incl. estimated taker fees)."""
    rows = (
        (
            await session.execute(
                select(Order).where(
                    Order.account_id == account.id,
                    Order.side == Side.BUY,
                    Order.status.in_(OPEN_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    total = Decimal(0)
    for o in rows:
        if o.id == exclude_order_id:
            continue
        price = _stored_reserve(o)
        if price is None:
            continue
        notional = price * o.remaining_qty
        total += notional * (1 + cfg.fees.rate(o.instrument.asset_class, Liquidity.TAKER))
    return total


def _stored_reserve(o: Order) -> Decimal | None:
    return o.reserve_price if o.reserve_price is not None else o.limit_price


async def reserved_qty(
    session: AsyncSession, account_id: str, instrument_id: str, exclude_order_id: str | None = None
) -> Decimal:
    """Quantity already committed to working sell orders."""
    rows = (
        (
            await session.execute(
                select(Order).where(
                    Order.account_id == account_id,
                    Order.side == Side.SELL,
                    Order.instrument_id == instrument_id,
                    Order.status.in_(OPEN_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    return sum((o.remaining_qty for o in rows if o.id != exclude_order_id), Decimal(0))


def price_guard(
    side: Side,
    type_: OrderType,
    limit: Decimal | None,
    stop: Decimal | None,
    quote: QuoteView | None,
    cfg: BrokerConfig,
) -> str | None:
    """Fat-finger and wrong-side checks against the current quote (skipped without one)."""
    if quote is None or quote.bid is None or quote.ask is None:
        return None
    collar = cfg.collar_pct / 100
    if limit is not None:
        if side is Side.BUY and limit > quote.ask * (1 + collar):
            pct = (limit / quote.ask - 1) * 100
            return (
                f"limit {limit} is {pct:.0f}% above the ask ({quote.ask}) — probably a typo; "
                f"limits more than {cfg.collar_pct}% through the market are refused"
            )
        if side is Side.SELL and limit < quote.bid * (1 - collar):
            pct = (1 - limit / quote.bid) * 100
            return (
                f"limit {limit} is {pct:.0f}% below the bid ({quote.bid}) — probably a typo; "
                f"limits more than {cfg.collar_pct}% through the market are refused"
            )
    if stop is not None and type_ in (OrderType.STOP, OrderType.STOP_LIMIT):
        if side is Side.BUY and stop <= quote.ask:
            return (
                f"a buy stop must be above the ask ({quote.ask}); at {stop} it would trigger "
                "immediately — use a market or limit order"
            )
        if side is Side.SELL and stop >= quote.bid:
            return (
                f"a sell stop must be below the bid ({quote.bid}); at {stop} it would trigger "
                "immediately — use a market or limit order"
            )
    return None


async def _risk_check(
    session: AsyncSession,
    account: Account,
    inst: Instrument,
    side: Side,
    type_: OrderType,
    qty: Decimal,
    limit: Decimal | None,
    stop: Decimal | None,
    quote: QuoteView | None,
    now: datetime,
    cfg: BrokerConfig,
    exclude_order_id: str | None = None,
) -> tuple[str | None, Decimal | None]:
    """Returns (reject reason or None, reserve price)."""
    # Stock market orders placed outside regular hours wait for the open (like real
    # brokers); the stale/wide quote checks then happen at fill time instead.
    queued = type_ is OrderType.MARKET and session_state(inst.asset_class, now) is not (
        SessionState.REGULAR
    )
    if type_ is OrderType.MARKET and not queued:
        if quote is None:
            return f"no live market data for {inst.symbol}", None
        if problem := quote.problem_for_market_order(now, cfg):
            return problem, None
    if reason := price_guard(side, type_, limit, stop, quote, cfg):
        return reason, None
    price = reserve_price(side, type_, limit, stop, quote, cfg)
    if queued and price is None and quote is not None and quote.last is not None:
        price = quote.last * (1 + cfg.market_buffer_pct / 100)
    if side is Side.BUY:
        if price is None:
            return f"no price available for {inst.symbol} to check buying power", None
        notional = price * qty
        cost = notional * (1 + cfg.fees.rate(inst.asset_class, Liquidity.TAKER))
        cash = await cash_balance(session, account.id, account.base_currency)
        available = cash - await reserved_cash(session, account, cfg, exclude_order_id)
        if cost > available:
            return (
                f"insufficient buying power: needs ~{cost:.2f} {account.base_currency}, "
                f"available {available:.2f}"
            ), price
    else:
        pos = await session.get(Position, (account.id, inst.id))
        held = pos.qty if pos else Decimal(0)
        free = held - await reserved_qty(session, account.id, inst.id, exclude_order_id)
        if qty > free:
            return (
                f"insufficient position: {free} {inst.symbol} available to sell "
                "(cash accounts cannot sell short)"
            ), None
    return None, price


# --------------------------------------------------------------------------- operations


async def place_order(
    session: AsyncSession,
    req: OrderRequest,
    quote: QuoteView | None,
    now: datetime,
    cfg: BrokerConfig,
) -> tuple[Order, bool]:
    """Create an order. Returns (order, created). ``created`` is False when an order with
    the same ``client_order_id`` already exists (safe retries). Raises OrderRejected."""
    account = await lock_account(session, req.account_id)
    if req.client_order_id:
        existing = (
            await session.execute(
                select(Order).where(
                    Order.account_id == account.id, Order.client_order_id == req.client_order_id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            await session.commit()  # release the lock; keeps the loaded order usable
            return existing, False
    inst = await session.get(Instrument, req.instrument_id)
    if inst is None:
        raise NotFound("instrument not found")

    order = Order(
        id=new_id(),
        client_order_id=req.client_order_id or new_id(),
        account_id=account.id,
        instrument_id=inst.id,
        side=req.side,
        type=req.type,
        tif=req.tif,
        qty=req.qty,
        limit_price=req.limit_price,
        stop_price=req.stop_price,
        status=OrderStatus.NEW,
        filled_qty=Decimal(0),
        source=req.source,
        instrument=inst,
        created_at=now,
        updated_at=now,
    )
    reason = None
    if inst.status is not InstrumentStatus.ACTIVE:
        reason = f"{inst.symbol} is not tradable (inactive)"
    elif inst.currency != account.base_currency:
        reason = (
            f"{inst.symbol} is quoted in {inst.currency}; this account trades "
            f"{account.base_currency} instruments only (currency conversion comes later)"
        )
    else:
        reason = _validate_terms(inst, req.type, req.tif, req.qty, req.limit_price, req.stop_price)
    # Extended hours only exist for stocks (crypto trades around the clock): ignore otherwise.
    order.extended_hours = req.extended_hours and uses_calendar(inst.asset_class)
    if (
        reason is None
        and order.extended_hours
        and (req.type is not OrderType.LIMIT or req.tif not in (TimeInForce.DAY, TimeInForce.GTC))
    ):
        reason = "extended-hours orders must be limit orders with DAY or GTC time in force"
    if reason is None:
        reason, order.reserve_price = await _risk_check(
            session,
            account,
            inst,
            req.side,
            req.type,
            req.qty,
            req.limit_price,
            req.stop_price,
            quote,
            now,
            cfg,
        )
    session.add(order)
    if reason is not None:
        order.status = OrderStatus.REJECTED
        order.reject_reason = reason
        order.closed_at = now
        record_event(session, order, ExecType.REJECTED, now, reason=reason)
        await session.commit()
        raise OrderRejected(order)
    if req.tif is TimeInForce.DAY:
        order.expires_at = day_order_expiry(
            inst.asset_class, inst.exchange.timezone, now, order.extended_hours
        )
    record_event(session, order, ExecType.NEW, now)
    await session.commit()
    return order, True


async def _open_order(session: AsyncSession, account_id: str, order_id: str) -> Order:
    order = await session.get(Order, order_id)
    if order is None or order.account_id != account_id:
        raise NotFound("order not found")
    await session.refresh(order)
    if not order.status.is_open:
        raise OrderNotOpen(f"order is already {order.status.value}")
    return order


async def cancel_order(
    session: AsyncSession,
    account_id: str,
    order_id: str,
    now: datetime,
    reason: str = "canceled by user",
) -> Order:
    await lock_account(session, account_id)
    order = await _open_order(session, account_id, order_id)
    close_order(session, order, OrderStatus.CANCELED, now, reason)
    await session.commit()
    return order


async def replace_order(
    session: AsyncSession,
    account_id: str,
    order_id: str,
    now: datetime,
    cfg: BrokerConfig,
    quote: QuoteView | None,
    qty: Decimal | None = None,
    limit_price: Decimal | None = None,
    stop_price: Decimal | None = None,
) -> Order:
    """Modify a working order's quantity and/or prices (FIX cancel/replace)."""
    account = await lock_account(session, account_id)
    order = await _open_order(session, account_id, order_id)
    new_qty = qty if qty is not None else order.qty
    new_limit = limit_price if limit_price is not None else order.limit_price
    new_stop = stop_price if stop_price is not None else order.stop_price
    if new_qty <= order.filled_qty:
        raise ValueError(f"new quantity must exceed the filled quantity {order.filled_qty}")
    if order.type is OrderType.STOP and order.triggered and stop_price is not None:
        raise ValueError("stop already triggered")
    if reason := _validate_terms(
        order.instrument, order.type, order.tif, new_qty, new_limit, new_stop
    ):
        raise ValueError(reason)
    reason, reserve = await _risk_check(
        session,
        account,
        order.instrument,
        order.side,
        order.type,
        new_qty - order.filled_qty,
        new_limit,
        new_stop,
        quote,
        now,
        cfg,
        exclude_order_id=order.id,
    )
    if reason:
        raise ValueError(reason)
    old_qty, old_limit, old_stop = order.qty, order.limit_price, order.stop_price
    order.qty, order.limit_price, order.stop_price = new_qty, new_limit, new_stop
    order.reserve_price = reserve
    record_event(
        session,
        order,
        ExecType.REPLACED,
        now,
        old_qty=old_qty,
        old_limit_price=old_limit,
        old_stop_price=old_stop,
    )
    await session.commit()
    return order
