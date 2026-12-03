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
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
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
    #: Displayed size at the bid/ask and size of the triggering trade (None = unknown).
    bid_size: Decimal | None = None
    ask_size: Decimal | None = None
    trade_size: Decimal | None = None


class Action(StrEnum):
    NONE = "none"
    TRIGGER = "trigger"
    FILL = "fill"


@dataclass(frozen=True, slots=True)
class Decision:
    action: Action
    price: Decimal | None = None
    liquidity: Liquidity | None = None
    #: What made it fillable: the opposite "quote" reaching the price, or a "trade" through it.
    source: str | None = None


NO_ACTION = Decision(Action.NONE)


@dataclass(frozen=True, slots=True)
class OrderTerms:
    side: Side
    type: OrderType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    triggered: bool = False


STOP_TYPES = (OrderType.STOP, OrderType.STOP_LIMIT, OrderType.TRAILING_STOP)


def trail_stop_price(
    side: Side, hwm: Decimal, amount: Decimal | None, percent: Decimal | None, tick: Decimal
) -> Decimal:
    """Stop level for a trailing stop whose best price so far is ``hwm``: below it for a
    sell (rounded down to the tick), above it for a buy (rounded up)."""
    dist = amount if amount is not None else hwm * (percent or Decimal(0)) / 100
    raw = hwm - dist if side is Side.SELL else hwm + dist
    rounding = ROUND_FLOOR if side is Side.SELL else ROUND_CEILING
    return (raw / tick).to_integral_value(rounding) * tick


def trail_update(
    side: Side,
    hwm: Decimal | None,
    amount: Decimal | None,
    percent: Decimal | None,
    tick: Decimal,
    m: MarketState,
) -> tuple[Decimal, Decimal] | None:
    """New (high-water mark, stop) if the market moved in the order's favour, else None.
    A sell trails the bid upward; a buy trails the ask downward. It never moves back."""
    ref = m.bid if side is Side.SELL else m.ask
    if ref is None or ref <= 0:
        return None
    if hwm is not None and (ref <= hwm if side is Side.SELL else ref >= hwm):
        return None
    return ref, trail_stop_price(side, ref, amount, percent, tick)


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
    return Decision(Action.FILL, price, Liquidity.TAKER, "quote")


def _limit(side: Side, limit: Decimal, m: MarketState, resting: bool) -> Decision:
    if side is Side.BUY:
        if m.ask is not None and m.ask <= limit:
            return (
                Decision(Action.FILL, limit, Liquidity.MAKER, "quote")
                if resting
                else Decision(Action.FILL, m.ask, Liquidity.TAKER, "quote")
            )
        if resting and m.trade_price is not None and m.trade_price < limit:
            return Decision(Action.FILL, limit, Liquidity.MAKER, "trade")
        return NO_ACTION
    if m.bid is not None and m.bid >= limit:
        return (
            Decision(Action.FILL, limit, Liquidity.MAKER)
            if resting
            else Decision(Action.FILL, m.bid, Liquidity.TAKER)
        )
    if resting and m.trade_price is not None and m.trade_price > limit:
        return Decision(Action.FILL, limit, Liquidity.MAKER, "trade")
    return NO_ACTION


def evaluate(order: OrderTerms, m: MarketState, resting: bool) -> Decision:
    """``resting`` is False when the order is first seen (arrival, or just triggered/replaced)
    and True once it has been sitting in the book."""
    kind = order.type
    if kind in STOP_TYPES and not order.triggered:
        if order.stop_price is None:  # trailing stop with no price reference yet
            return NO_ACTION
        return (
            Decision(Action.TRIGGER) if stop_reached(order.side, order.stop_price, m) else NO_ACTION
        )
    if kind in (OrderType.MARKET, OrderType.STOP, OrderType.TRAILING_STOP):
        return _market(order.side, m)
    assert order.limit_price is not None
    return _limit(order.side, order.limit_price, m, resting)


def available_size(order: OrderTerms, decision: Decision, m: MarketState) -> Decimal | None:
    """Liquidity this fill can take: the displayed size at the touch for quote fills, or the
    size of the print for trade-through fills. None when the feed gave no size."""
    if decision.source == "trade":
        return m.trade_size
    return m.ask_size if order.side is Side.BUY else m.bid_size
