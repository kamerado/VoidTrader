from decimal import Decimal

import pytest

from voidtrader.broker.matching import Action, MarketState, OrderTerms, evaluate
from voidtrader.broker.models import Liquidity, OrderType, Side

D = Decimal
BUY, SELL = Side.BUY, Side.SELL
M, L, S, SL = OrderType.MARKET, OrderType.LIMIT, OrderType.STOP, OrderType.STOP_LIMIT


def q(bid, ask, trade=None):
    return MarketState(D(bid), D(ask), D(trade) if trade is not None else None)


def fill(price, liq):
    return (Action.FILL, D(price), liq)


def run(terms, m, resting=False):
    d = evaluate(terms, m, resting)
    return (d.action, d.price, d.liquidity) if d.action is Action.FILL else d.action


T, MK = Liquidity.TAKER, Liquidity.MAKER


@pytest.mark.parametrize(
    ("terms", "market", "resting", "expected"),
    [
        # Market orders cross the spread: buy at the ask, sell at the bid. Never "last".
        (OrderTerms(BUY, M), q("99", "101", trade="100"), False, fill("101", T)),
        (OrderTerms(SELL, M), q("99", "101", trade="100"), False, fill("99", T)),
        (OrderTerms(BUY, M), MarketState(D(99), None), False, Action.NONE),  # no ask, no fill
        # Limit buy marketable on arrival: fills at the (better) ask, as a taker.
        (OrderTerms(BUY, L, limit_price=D(102)), q("99", "101"), False, fill("101", T)),
        # Limit buy not marketable: rests.
        (OrderTerms(BUY, L, limit_price=D(100)), q("99", "101"), False, Action.NONE),
        # Resting limit buy: ask comes down to the limit → fills AT the limit, as a maker.
        (OrderTerms(BUY, L, limit_price=D(100)), q("98", "100"), True, fill("100", MK)),
        (OrderTerms(BUY, L, limit_price=D(100)), q("97", "99"), True, fill("100", MK)),
        # Trade exactly at the limit does NOT fill (we'd be behind the queue) ...
        (OrderTerms(BUY, L, limit_price=D(100)), q("99", "101", trade="100"), True, Action.NONE),
        # ... a trade THROUGH the limit does.
        (
            OrderTerms(BUY, L, limit_price=D(100)),
            q("99", "101", trade="99.99"),
            True,
            fill("100", MK),
        ),
        # Trade-through only counts once resting (not on arrival).
        (OrderTerms(BUY, L, limit_price=D(100)), q("99", "101", trade="99"), False, Action.NONE),
        # Sell limits mirror buys.
        (OrderTerms(SELL, L, limit_price=D(98)), q("99", "101"), False, fill("99", T)),
        (OrderTerms(SELL, L, limit_price=D(100)), q("100", "102"), True, fill("100", MK)),
        (
            OrderTerms(SELL, L, limit_price=D(100)),
            q("99", "101", trade="100.01"),
            True,
            fill("100", MK),
        ),
        (OrderTerms(SELL, L, limit_price=D(100)), q("99", "101", trade="100"), True, Action.NONE),
        # Stops trigger on the opposite quote or a trade reaching the stop price.
        (OrderTerms(BUY, S, stop_price=D(105)), q("103", "104"), True, Action.NONE),
        (OrderTerms(BUY, S, stop_price=D(105)), q("104", "105"), True, Action.TRIGGER),
        (OrderTerms(BUY, S, stop_price=D(105)), q("103", "104", trade="105"), True, Action.TRIGGER),
        (OrderTerms(SELL, S, stop_price=D(95)), q("95", "96"), True, Action.TRIGGER),
        (OrderTerms(SELL, S, stop_price=D(95)), q("96", "97", trade="95"), True, Action.TRIGGER),
        # Once triggered, a stop is a market order; a stop-limit is a limit order.
        (
            OrderTerms(SELL, S, stop_price=D(95), triggered=True),
            q("94", "95"),
            False,
            fill("94", T),
        ),
        (
            OrderTerms(SELL, SL, limit_price=D(94.5), stop_price=D(95), triggered=True),
            q("94", "95"),
            False,
            Action.NONE,
        ),
        (
            OrderTerms(SELL, SL, limit_price=D(94), stop_price=D(95), triggered=True),
            q("94", "95"),
            False,
            fill("94", T),
        ),
    ],
)
def test_fill_rules(terms, market, resting, expected):
    assert run(terms, market, resting) == expected
