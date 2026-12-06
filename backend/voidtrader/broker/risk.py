"""Account valuation and what's still available to trade with.

``assess`` marks every position to the market (longs at the bid, shorts at the ask: what
closing would actually get or cost), adds up margin requirements, subtracts what working
orders have already claimed, and returns the buying power — the single place the OMS,
the account summary and the margin monitor get these numbers from.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.ledger import balances, cash_round
from voidtrader.broker.margin import (
    Exposure,
    Leverage,
    leverage_factor,
    leverage_mode,
    requirement,
)
from voidtrader.broker.models import (
    OPEN_STATUSES,
    Account,
    LedgerAccount,
    Liquidity,
    Order,
    Position,
    PositionEffect,
    Side,
)


def mark_price(quote: QuoteView | None, qty: Decimal = Decimal(1)) -> Decimal | None:
    """Longs are marked at the BID (what you could sell for now), shorts at the ASK (what
    buying back would cost). Falls back to the last trade when that side is missing."""
    if quote is None:
        return None
    side = quote.bid if qty >= 0 else quote.ask
    return side if side is not None else quote.last


def is_opening(o: Order) -> bool:
    if o.position_effect is not None:
        return o.position_effect is PositionEffect.OPEN
    return o.side is Side.BUY  # orders from before short selling existed


def _stored_reserve(o: Order) -> Decimal | None:
    return o.reserve_price if o.reserve_price is not None else o.limit_price


async def _working(session: AsyncSession, account_id: str, **where: object) -> list[Order]:
    stmt = select(Order).where(Order.account_id == account_id, Order.status.in_(OPEN_STATUSES))
    for k, v in where.items():
        stmt = stmt.where(getattr(Order, k) == v)
    return list((await session.execute(stmt)).scalars().all())


def _dedupe(items: list[tuple[Order, Decimal]], exclude: str | None) -> Decimal:
    """Sum, counting each OCO group once (only one member can fill)."""
    total = Decimal(0)
    groups: dict[str, Decimal] = {}
    for o, amount in items:
        if o.id == exclude:
            continue
        if o.oco_group:
            groups[o.oco_group] = max(groups.get(o.oco_group, Decimal(0)), amount)
        else:
            total += amount
    return total + sum(groups.values(), Decimal(0))


async def reserved_cash(
    session: AsyncSession, account: Account, cfg: BrokerConfig, exclude_order_id: str | None = None
) -> Decimal:
    """Cash held back for working buy orders that open positions (incl. taker fees)."""
    items = []
    for o in await _working(session, account.id, side=Side.BUY):
        if not is_opening(o) or (price := _stored_reserve(o)) is None:
            continue
        fee = cfg.fees.rate(o.instrument.asset_class, Liquidity.TAKER)
        items.append((o, price * o.remaining_qty * o.instrument.multiplier * (1 + fee)))
    return _dedupe(items, exclude_order_id)


async def reserved_qty(
    session: AsyncSession,
    account_id: str,
    instrument_id: str,
    exclude_order_id: str | None = None,
    side: Side = Side.SELL,
) -> Decimal:
    """Quantity already committed to working orders on ``side`` (sells: exits for a long;
    buys to cover: exits for a short)."""
    items = []
    for o in await _working(session, account_id, side=side, instrument_id=instrument_id):
        if side is Side.SELL or not is_opening(o):
            items.append((o, o.remaining_qty))
    return _dedupe(items, exclude_order_id)


async def reserved_requirement(
    session: AsyncSession,
    account: Account,
    cfg: BrokerConfig,
    modes: tuple[Leverage, ...],
    exclude_order_id: str | None = None,
) -> dict[Leverage, Decimal]:
    """Margin claimed by working orders that open positions, for each requested mode."""
    items: dict[Leverage, list[tuple[Order, Decimal]]] = {m: [] for m in modes}
    for o in await _working(session, account.id):
        if not is_opening(o) or (price := _stored_reserve(o)) is None:
            continue
        inst = o.instrument
        qty = o.remaining_qty if o.side is Side.BUY else -o.remaining_qty
        fee = price * o.remaining_qty * cfg.fees.rate(inst.asset_class, Liquidity.TAKER)
        for m in modes:
            items[m].append((o, requirement(inst, qty, price, cfg.margin, m) + fee))
    return {m: _dedupe(items[m], exclude_order_id) for m in modes}


@dataclass(slots=True)
class PositionValue:
    position: Position
    price: Decimal | None  # mark price
    market_value: Decimal | None  # negative for shorts
    unrealized_pnl: Decimal | None


@dataclass(slots=True)
class Assessment:
    account: Account
    cash: Decimal  # negative = borrowed (margin loan)
    #: Dividends earned (ex-date passed) but not paid yet; negative = owed on shorts.
    receivable: Decimal
    positions_value: Decimal  # longs minus shorts
    equity: Decimal
    exposure: Exposure
    mode: Leverage
    #: Held for working orders: cash (cash mode) or margin (margin modes).
    reserved: Decimal
    #: Equity not yet needed by positions and orders, under the current mode.
    excess: Decimal
    #: How much ordinary marginable stock could be bought now (cash for cash accounts).
    buying_power: Decimal
    #: Same, but held past the close (Reg-T 2x) — intraday leverage must be gone by then.
    overnight_buying_power: Decimal
    #: For things that can't be bought on margin (crypto, non-marginable stocks).
    non_marginable_buying_power: Decimal
    unrealized_pnl: Decimal
    positions: list[PositionValue] = field(default_factory=list)


async def assess(
    session: AsyncSession,
    account: Account,
    quotes: dict[str, QuoteView],
    cfg: BrokerConfig,
    exclude_order_id: str | None = None,
) -> Assessment:
    ccy = account.base_currency
    bal = await balances(session, account.id)
    cash = bal.get((LedgerAccount.CASH, ccy), Decimal(0))
    receivable = bal.get((LedgerAccount.RECEIVABLE, ccy), Decimal(0))
    positions = (
        (await session.execute(select(Position).where(Position.account_id == account.id)))
        .scalars()
        .all()
    )
    values: list[PositionValue] = []
    exposure = Exposure()
    pos_value = unrealized = Decimal(0)
    for p in positions:
        price = mark_price(quotes.get(p.instrument_id), p.qty)
        if price is None:
            # No quote yet: value at cost so equity isn't misleadingly off.
            values.append(PositionValue(p, None, None, None))
            pos_value += p.cost_basis
            exposure.add(p.instrument, p.qty, abs(p.cost_basis / p.qty), cfg.margin)
            continue
        mv = cash_round(price * p.qty * p.instrument.multiplier, ccy)
        upnl = mv - p.cost_basis
        values.append(PositionValue(p, price, mv, upnl))
        pos_value += mv
        unrealized += upnl
        exposure.add(p.instrument, p.qty, price, cfg.margin)
    equity = cash + receivable + pos_value
    mode = leverage_mode(account, equity, cfg.margin)
    if mode is Leverage.CASH:
        reserved = await reserved_cash(session, account, cfg, exclude_order_id)
        # Short-sale proceeds sit in cash but aren't yours to spend.
        excess = cash - exposure.short_value - reserved
        bp = overnight = non_marginable = max(Decimal(0), excess)
    else:
        held = await reserved_requirement(
            session, account, cfg, (mode, Leverage.REGT), exclude_order_id
        )
        reserved = held[mode]
        excess = equity - exposure.base(mode) - reserved
        bp = max(Decimal(0), excess) * leverage_factor(mode, cfg.margin)
        non_marginable = max(Decimal(0), excess)
        overnight = max(Decimal(0), equity - exposure.initial - held[Leverage.REGT]) * (
            leverage_factor(Leverage.REGT, cfg.margin)
        )
    return Assessment(
        account=account,
        cash=cash,
        receivable=receivable,
        positions_value=pos_value,
        equity=equity,
        exposure=exposure,
        mode=mode,
        reserved=cash_round(reserved, ccy),
        excess=excess,
        buying_power=cash_round(bp, ccy),
        overnight_buying_power=cash_round(overnight, ccy),
        non_marginable_buying_power=cash_round(non_marginable, ccy),
        unrealized_pnl=unrealized,
        positions=values,
    )
