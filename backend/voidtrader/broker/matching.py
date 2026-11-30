"""When does a simulated order fill, and at what price? Pure functions, no I/O.

The conservative rules from docs/01-how-markets-work.md §8:
  * Market buy fills at the ASK, market sell at the BID — never at "last".
  * A limit order that is marketable on arrival fills immediately at the current ask/bid
    (taker). Once resting, it fills at its own limit price (maker) when the opposite quote
    reaches it, or when a trade prints strictly THROUGH it (a trade *at* the limit doesn't
    count: we'd likely be behind other orders in the queue).
  * Stops trigger when the opposite quote or a trade reaches the stop price, then behave as
    a market (stop) or a marketable-on-arrival limit (stop-limit).
Real paper platforms are often more optimistic than this; see the docs for why we aren't.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from voidtrader.broker.models import Liquidity, OrderType, Side


@dataclass(frozen=True, slots=True)
class MarketState:
    bid: Decimal | None
    ask: Decimal | None
    #: Price of the trade that caused this evaluation (None if it was a quote update).
    trade_price: Decimal | None = None
    #: When the bid/ask was quoted (used by callers for staleness checks, not by evaluate).
    quote_ts: datetime | None = None


class Action(StrEnum):
    NONE = "none"
    TRIGGER = "trigger"
    FILL = "fill"


@dataclass(frozen=True, slots=True)
class Decision:
    action: Action
    price: Decimal | None = None
    liquidity: Liquidity | None = None


NO_ACTION = Decision(Action.NONE)


@dataclass(frozen=True, slots=True)
class OrderTerms:
    side: Side
    type: OrderType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    triggered: bool = False


def stop_reached(side: Side, stop: Decimal, m: MarketState) -> bool:
    if side is Side.BUY:
        return (m.ask is not None and m.ask >= stop) or (
            m.trade_price is not None and m.trade_price >= stop
        )
    return (m.bid is not None and m.bid <= stop) or (
        m.trade_price is not None and m.trade_price <= stop
    )


def _market(side: Side, m: MarketState) -> Decision:
    price = m.ask if side is Side.BUY else m.bid
    if price is None or price <= 0:
        return NO_ACTION
    return Decision(Action.FILL, price, Liquidity.TAKER)


def _limit(side: Side, limit: Decimal, m: MarketState, resting: bool) -> Decision:
    if side is Side.BUY:
        if m.ask is not None and m.ask <= limit:
            return (
                Decision(Action.FILL, limit, Liquidity.MAKER)
                if resting
                else Decision(Action.FILL, m.ask, Liquidity.TAKER)
            )
        if resting and m.trade_price is not None and m.trade_price < limit:
            return Decision(Action.FILL, limit, Liquidity.MAKER)
        return NO_ACTION
    if m.bid is not None and m.bid >= limit:
        return (
            Decision(Action.FILL, limit, Liquidity.MAKER)
            if resting
            else Decision(Action.FILL, m.bid, Liquidity.TAKER)
        )
    if resting and m.trade_price is not None and m.trade_price > limit:
        return Decision(Action.FILL, limit, Liquidity.MAKER)
    return NO_ACTION


def evaluate(order: OrderTerms, m: MarketState, resting: bool) -> Decision:
    """``resting`` is False when the order is first seen (arrival, or just triggered/replaced)
    and True once it has been sitting in the book."""
    kind = order.type
    if kind in (OrderType.STOP, OrderType.STOP_LIMIT) and not order.triggered:
        assert order.stop_price is not None
        return (
            Decision(Action.TRIGGER) if stop_reached(order.side, order.stop_price, m) else NO_ACTION
        )
    if kind in (OrderType.MARKET, OrderType.STOP):
        return _market(order.side, m)
    assert order.limit_price is not None
    return _limit(order.side, order.limit_price, m, resting)
