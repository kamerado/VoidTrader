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
from voidtrader.broker.groups import apply_group_rules
from voidtrader.broker.margin import Leverage, can_short, day_trade_count, opened_today, requirement
from voidtrader.broker.matching import MarketState, trail_update
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    AccountType,
    ExecType,
    Liquidity,
    Order,
    OrderClass,
    OrderStatus,
    OrderType,
    Position,
    PositionEffect,
    Side,
    TimeInForce,
)
from voidtrader.broker.risk import assess, reserved_qty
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
    #: Trailing stops: distance as a price amount or a percent (exactly one).
    trail_amount: Decimal | None = None
    trail_percent: Decimal | None = None
    #: Order groups. Bracket = entry + take_profit + stop_loss; OTO = entry + one of them;
    #: OCO = this limit order (the take-profit) + stop_loss, both exits for a position.
    order_class: OrderClass = OrderClass.SIMPLE
    take_profit: Decimal | None = None  # limit price of the take-profit leg
    stop_loss: Decimal | None = None  # stop price of the stop-loss leg
    stop_loss_limit: Decimal | None = None  # optional: makes the stop-loss a stop-limit
    #: Forced sale by the margin desk: skips buying-power and price checks.
    liquidation: bool = False


# --------------------------------------------------------------------------- validation


def _validate_terms(
    inst: Instrument,
    type_: OrderType,
    tif: TimeInForce,
    qty: Decimal,
    limit: Decimal | None,
    stop: Decimal | None,
    trail_amount: Decimal | None = None,
    trail_percent: Decimal | None = None,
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
    if tif in (TimeInForce.IOC, TimeInForce.FOK) and (
        needs_stop or type_ is OrderType.TRAILING_STOP
    ):
        return "stop orders cannot be IOC/FOK"
    if type_ is OrderType.TRAILING_STOP:
        if (trail_amount is None) == (trail_percent is None):
            return "trailing stops need exactly one of trail_amount or trail_percent"
        if trail_amount is not None and (
            trail_amount <= 0 or not is_multiple_of(trail_amount, inst.tick_size)
        ):
            return f"trail amount must be a positive multiple of the tick size {inst.tick_size}"
        if trail_percent is not None and not 0 < trail_percent <= 50:
            return "trail percent must be more than 0 and at most 50"
    elif trail_amount is not None or trail_percent is not None:
        return f"{type_} orders take no trail"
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
    stopish = type_ in (OrderType.STOP, OrderType.TRAILING_STOP)
    ref = stop if stopish else (quote.ask if quote else None)
    if stopish and quote and quote.ask and stop is not None:
        ref = max(stop, quote.ask)
    elif stopish and ref is None and quote and quote.ask:
        ref = quote.ask
    return None if ref is None else ref * buffer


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
    quotes: dict[str, QuoteView] | None = None,
    liquidation: bool = False,
) -> tuple[str | None, Decimal | None, PositionEffect]:
    """Returns (reject reason or None, reserve price, position effect)."""
    # Stock market orders placed outside regular hours wait for the open (like real
    # brokers); the stale/wide quote checks then happen at fill time instead.
    queued = type_ is OrderType.MARKET and session_state(inst.asset_class, now) is not (
        SessionState.REGULAR
    )
    if type_ is OrderType.MARKET and not queued and not liquidation:
        if quote is None:
            return f"no live market data for {inst.symbol}", None, PositionEffect.OPEN
        if problem := quote.problem_for_market_order(now, cfg):
            return problem, None, PositionEffect.OPEN

    # Does it reduce the current position or open/increase one?
    pos = await session.get(Position, (account.id, inst.id))
    held = pos.qty if pos else Decimal(0)
    margin = account.type is AccountType.MARGIN
    if side is Side.SELL and held > 0:
        free = held - await reserved_qty(session, account.id, inst.id, exclude_order_id)
        if qty > free:
            if margin and free == held:
                return (
                    (
                        f"you hold {held} {inst.symbol}: sell {held} to close the position first, "
                        "then sell short in a separate order"
                    ),
                    None,
                    PositionEffect.CLOSE,
                )
            why = "" if margin else " (cash accounts cannot sell short)"
            return (
                f"insufficient position: {free} {inst.symbol} available to sell{why}",
                None,
                PositionEffect.CLOSE,
            )
        effect = PositionEffect.CLOSE
    elif side is Side.BUY and held < 0:
        short = -held
        free = short - await reserved_qty(
            session, account.id, inst.id, exclude_order_id, side=Side.BUY
        )
        if qty > free:
            if free == short:
                return (
                    (
                        f"you are short {short} {inst.symbol}: buy {short} to cover first, "
                        "then buy more in a separate order"
                    ),
                    None,
                    PositionEffect.CLOSE,
                )
            return (
                f"only {free} {inst.symbol} left to cover (the rest has cover orders working)",
                None,
                PositionEffect.CLOSE,
            )
        effect = PositionEffect.CLOSE
    else:
        effect = PositionEffect.OPEN

    if liquidation:
        return None, None, effect
    if reason := price_guard(side, type_, limit, stop, quote, cfg):
        return reason, None, effect

    if effect is PositionEffect.CLOSE:
        reason = await _day_trade_check(session, account, inst, side, quotes, quote, now, cfg)
        return reason, None, effect

    # Opening: needs buying power (and, for a short sale, a margin account and a borrow).
    if side is Side.SELL:
        if not margin:
            return (
                (
                    f"insufficient position: 0 {inst.symbol} available to sell (cash accounts "
                    "cannot sell short — use a margin account)"
                ),
                None,
                effect,
            )
        if no_short := can_short(inst):
            return no_short, None, effect
        price = limit or stop or (quote.bid or quote.last if quote else None)
    else:
        price = reserve_price(side, type_, limit, stop, quote, cfg)
    if queued and price is None and quote is not None and quote.last is not None:
        price = quote.last * (1 + cfg.market_buffer_pct / 100)
    if price is None:
        return f"no price available for {inst.symbol} to check buying power", None, effect
    all_quotes = dict(quotes or {})
    if quote is not None:
        all_quotes[inst.id] = quote
    a = await assess(session, account, all_quotes, cfg, exclude_order_id)
    ccy = account.base_currency
    fee_rate = cfg.fees.rate(inst.asset_class, Liquidity.TAKER)
    notional = price * qty * inst.multiplier
    if a.mode is Leverage.CASH:
        if side is Side.SELL:
            return (
                (
                    f"short selling needs at least {cfg.margin.min_equity:.0f} {ccy} of equity "
                    f"(you have {a.equity:.2f})"
                ),
                None,
                effect,
            )
        cost = notional * (1 + fee_rate)
        if cost > a.excess:
            return (
                (f"insufficient buying power: needs ~{cost:.2f} {ccy}, available {a.excess:.2f}"),
                price,
                effect,
            )
        return None, price, effect
    signed = qty if side is Side.BUY else -qty
    need = requirement(inst, signed, price, cfg.margin, a.mode) + notional * fee_rate
    if need > a.excess:
        return (
            (
                f"insufficient buying power: this {notional:.2f} {ccy} position needs "
                f"~{need:.2f} {ccy} of margin, available {max(a.excess, Decimal(0)):.2f}"
            ),
            price,
            effect,
        )
    return None, price, effect


async def _day_trade_check(
    session: AsyncSession,
    account: Account,
    inst: Instrument,
    side: Side,
    quotes: dict[str, QuoteView] | None,
    quote: QuoteView | None,
    now: datetime,
    cfg: BrokerConfig,
) -> str | None:
    """The pre-2026 pattern-day-trader rule (when enabled): a margin account under $25,000
    may make at most 3 day trades in 5 trading days. Like most brokers, the 4th is refused
    rather than letting the account get flagged."""
    rules = cfg.margin
    if (
        rules.day_trading != "pdt"
        or account.type is not AccountType.MARGIN
        or not uses_calendar(inst.asset_class)
    ):
        return None
    opening_side = Side.SELL if side is Side.BUY else Side.BUY
    if not await opened_today(session, account.id, inst.id, opening_side, now):
        return None
    count = await day_trade_count(session, account.id, now)
    if count < rules.pdt_max_day_trades:
        return None
    all_quotes = dict(quotes or {})
    if quote is not None:
        all_quotes[inst.id] = quote
    a = await assess(session, account, all_quotes, cfg)
    if a.equity >= rules.pdt_min_equity:
        return None
    return (
        f"this would be day trade #{count + 1} in 5 trading days; with under "
        f"{rules.pdt_min_equity:,.0f} {account.base_currency} equity the pattern day trader "
        "rule allows 3 — hold the position overnight or add funds"
    )


# --------------------------------------------------------------------------- operations


async def place_order(
    session: AsyncSession,
    req: OrderRequest,
    quote: QuoteView | None,
    now: datetime,
    cfg: BrokerConfig,
    quotes: dict[str, QuoteView] | None = None,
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
        order_class=req.order_class,
        trail_amount=req.trail_amount,
        trail_percent=req.trail_percent,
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
        reason = _validate_terms(
            inst,
            req.type,
            req.tif,
            req.qty,
            req.limit_price,
            req.stop_price,
            req.trail_amount,
            req.trail_percent,
        )
    # Extended hours only exist for stocks (crypto trades around the clock): ignore otherwise.
    order.extended_hours = req.extended_hours and uses_calendar(inst.asset_class)
    if (
        reason is None
        and order.extended_hours
        and (req.type is not OrderType.LIMIT or req.tif not in (TimeInForce.DAY, TimeInForce.GTC))
    ):
        reason = "extended-hours orders must be limit orders with DAY or GTC time in force"
    if reason is None:
        reason = _validate_group(req, inst, quote)
    # Trailing stops start from the current bid (sell) / ask (buy); without a quote the
    # engine sets the starting point on the first tick.
    if (
        reason is None
        and req.type is OrderType.TRAILING_STOP
        and quote is not None
        and (
            start := trail_update(
                req.side,
                None,
                req.trail_amount,
                req.trail_percent,
                inst.tick_size,
                MarketState(quote.bid, quote.ask),
            )
        )
    ):
        order.hwm, order.stop_price = start
    if reason is None:
        reason, order.reserve_price, order.position_effect = await _risk_check(
            session,
            account,
            inst,
            req.side,
            req.type,
            req.qty,
            req.limit_price,
            order.stop_price,
            quote,
            now,
            cfg,
            quotes=quotes,
            liquidation=req.liquidation,
        )
    if (
        reason is None
        and req.order_class is OrderClass.OCO
        and order.position_effect is PositionEffect.OPEN
    ):
        reason = "an OCO is two exits for a position you hold; this order would open one"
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
    for leg in _make_legs(order, req, now):
        session.add(leg)
        record_event(
            session,
            leg,
            ExecType.NEW if leg.status is OrderStatus.NEW else ExecType.HELD,
            now,
            group=order.order_class.value,
        )
    await session.commit()
    return order, True


def _validate_group(req: OrderRequest, inst: Instrument, quote: QuoteView | None) -> str | None:
    cls = req.order_class
    tp, sl, sl_limit = req.take_profit, req.stop_loss, req.stop_loss_limit
    if cls is OrderClass.SIMPLE:
        if tp is not None or sl is not None or sl_limit is not None:
            return "take_profit / stop_loss need order_class bracket, oto or oco"
        return None
    if req.tif not in (TimeInForce.DAY, TimeInForce.GTC):
        return f"{cls} orders must be DAY or GTC"
    if req.extended_hours:
        return f"{cls} orders can't use extended hours"
    for name, price in (("take-profit", tp), ("stop-loss", sl), ("stop-loss limit", sl_limit)):
        if price is not None and (price <= 0 or not is_multiple_of(price, inst.tick_size)):
            return f"{name} price must be a positive multiple of the tick size {inst.tick_size}"
    if sl_limit is not None and sl is None:
        return "stop_loss_limit needs a stop_loss price"
    if cls is OrderClass.OCO:
        if req.type is not OrderType.LIMIT or tp is not None or sl is None:
            return "an OCO is a limit order (the take-profit) plus a stop_loss price"
        exit_side = req.side
        take: Decimal | None = req.limit_price
        stop: Decimal | None = sl
    else:
        if req.type not in (OrderType.MARKET, OrderType.LIMIT):
            return f"{cls} entries must be market or limit orders"
        if cls is OrderClass.BRACKET and (tp is None or sl is None):
            return "a bracket needs both take_profit and stop_loss"
        if cls is OrderClass.OTO and (tp is None) == (sl is None):
            return "an OTO needs exactly one of take_profit or stop_loss"
        exit_side = Side.SELL if req.side is Side.BUY else Side.BUY
        take, stop = tp, sl
        base = req.limit_price or (
            (quote.ask if req.side is Side.BUY else quote.bid) if quote else None
        )
        if base is not None:
            if take is not None and (take <= base if req.side is Side.BUY else take >= base):
                return (
                    f"take-profit {take} must be {'above' if req.side is Side.BUY else 'below'} "
                    f"the entry price ({base})"
                )
            if stop is not None and (stop >= base if req.side is Side.BUY else stop <= base):
                return (
                    f"stop-loss {stop} must be {'below' if req.side is Side.BUY else 'above'} "
                    f"the entry price ({base})"
                )
    if (
        take is not None
        and stop is not None
        and (take <= stop if exit_side is Side.SELL else take >= stop)
    ):
        return "the take-profit must be on the profitable side of the stop-loss"
    if (
        sl_limit is not None
        and stop is not None
        and (sl_limit > stop if exit_side is Side.SELL else sl_limit < stop)
    ):
        return "a stop-loss limit must be at or beyond its stop price"
    return None


def _make_legs(parent: Order, req: OrderRequest, now: datetime) -> list[Order]:
    """Exit legs for a group. Bracket/OTO legs are held until the entry fills; OCO legs
    work immediately (they are exits for an existing position)."""
    if req.order_class is OrderClass.SIMPLE:
        return []
    oco = req.order_class is OrderClass.OCO
    held = not oco
    exit_side = parent.side if oco else (Side.SELL if parent.side is Side.BUY else Side.BUY)
    group = new_id() if (oco or req.order_class is OrderClass.BRACKET) else None
    if oco:
        parent.oco_group = group

    def leg(type_: OrderType, limit: Decimal | None, stop: Decimal | None, suffix: str) -> Order:
        o = Order(
            id=new_id(),
            client_order_id=f"{parent.client_order_id[:58]}-{suffix}",
            account_id=parent.account_id,
            instrument_id=parent.instrument_id,
            side=exit_side,
            type=type_,
            tif=parent.tif,
            qty=parent.qty,
            limit_price=limit,
            stop_price=stop,
            status=OrderStatus.HELD if held else OrderStatus.NEW,
            filled_qty=Decimal(0),
            source=parent.source,
            instrument=parent.instrument,
            created_at=now,
            updated_at=now,
            order_class=parent.order_class,
            parent_id=None if oco else parent.id,
            oco_group=group,
            position_effect=PositionEffect.CLOSE,
            expires_at=None if held else parent.expires_at,
        )
        return o

    legs = []
    if req.take_profit is not None and not oco:
        legs.append(leg(OrderType.LIMIT, req.take_profit, None, "tp"))
    if req.stop_loss is not None:
        kind = OrderType.STOP_LIMIT if req.stop_loss_limit is not None else OrderType.STOP
        legs.append(leg(kind, req.stop_loss_limit, req.stop_loss, "sl"))
    return legs


async def _pending_order(session: AsyncSession, account_id: str, order_id: str) -> Order:
    """A working or held order of this account (else NotFound / OrderNotOpen)."""
    order = await session.get(Order, order_id)
    if order is None or order.account_id != account_id:
        raise NotFound("order not found")
    await session.refresh(order)
    if order.status not in PENDING_STATUSES:
        raise OrderNotOpen(f"order is already {order.status.value}")
    return order


async def cancel_order(
    session: AsyncSession,
    account_id: str,
    order_id: str,
    now: datetime,
    reason: str = "canceled by user",
) -> tuple[Order, list[Order]]:
    """Cancel a working or held order. Returns it and any orders the cancel also changed
    (its OCO partner, or a bracket's held exit legs)."""
    await lock_account(session, account_id)
    order = await _pending_order(session, account_id, order_id)
    close_order(session, order, OrderStatus.CANCELED, now, reason)
    changed = await apply_group_rules(session, order, now, filled_now=False)
    await session.commit()
    return order, changed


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
    quotes: dict[str, QuoteView] | None = None,
) -> Order:
    """Modify a working order's quantity and/or prices (FIX cancel/replace)."""
    account = await lock_account(session, account_id)
    order = await _pending_order(session, account_id, order_id)
    if order.type is OrderType.TRAILING_STOP and (
        limit_price is not None or stop_price is not None
    ):
        raise ValueError(
            "a trailing stop's price moves by itself; change its quantity or cancel it"
        )
    new_qty = qty if qty is not None else order.qty
    new_limit = limit_price if limit_price is not None else order.limit_price
    new_stop = stop_price if stop_price is not None else order.stop_price
    if new_qty <= order.filled_qty:
        raise ValueError(f"new quantity must exceed the filled quantity {order.filled_qty}")
    if order.triggered and stop_price is not None:
        raise ValueError("stop already triggered")
    if reason := _validate_terms(
        order.instrument,
        order.type,
        order.tif,
        new_qty,
        new_limit,
        new_stop,
        order.trail_amount,
        order.trail_percent,
    ):
        raise ValueError(reason)
    if order.status is OrderStatus.HELD:
        # A held exit isn't backed by a position yet: only check its prices.
        if reason := price_guard(order.side, order.type, new_limit, new_stop, quote, cfg):
            raise ValueError(reason)
        order.qty, order.limit_price, order.stop_price = new_qty, new_limit, new_stop
        record_event(session, order, ExecType.REPLACED, now)
        await session.commit()
        return order
    reason, reserve, _effect = await _risk_check(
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
        quotes=quotes,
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
