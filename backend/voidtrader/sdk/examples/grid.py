"""Grid trading: buy dips and sell bounces at fixed price steps.

At the start it lays a ladder of buy orders below the price, ``spacing`` percent apart.
Whenever a buy fills, it places a sell one step higher; when that sells, it puts the buy
back. Each completed buy-then-sell earns about one step, so the strategy makes money
from prices that wobble up and down within the grid.

    voidtrader backtest voidtrader/sdk/examples/grid.py --symbol BTC-USD --tf 1h \
        --start 2025-01-01 --end 2026-01-01

The catch: in a steady fall it keeps buying and ends up holding a lot at a loss, and
when the price climbs above the grid it sits in cash and misses the rally. ``recenter``
moves the whole grid when the price has left it for good.
"""

from voidtrader.sdk import Bar, Order, Strategy


class GridTrading(Strategy):
    symbol: str = "BTC-USD"
    timeframe: str = "1h"
    #: Distance between grid lines, in percent of the price.
    spacing: float = 1.0
    #: Buy lines below the starting price.
    levels: int = 5
    #: Fraction of equity per grid line.
    order_size: float = 0.1
    #: Rebuild the grid around the price once it is this many steps above the top line
    #: with nothing held (0 = never).
    recenter: int = 3

    def initialize(self) -> None:
        if self.spacing <= 0 or self.levels < 1:
            raise ValueError("spacing must be positive and levels at least 1")
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.center = 0.0
        self.qty = 0.0
        #: Working order -> (grid line, side). Line 0 is the center, -1 one step below...
        self.lines: dict[str, tuple[int, str]] = {}

    def price_of(self, line: int) -> float:
        return self.center * (1 + self.spacing / 100) ** line

    def build(self, price: float) -> None:
        self.orders.cancel_all(self.sym)
        self.lines.clear()
        self.center = price
        self.qty = self.sizing.percent_of_equity(self.order_size, self.sym, price)
        for line in range(-self.levels, 0):
            self.place(line, "buy")
        self.log.info(f"grid around {price:.2f}, {self.qty:g} per line")

    def place(self, line: int, side: str) -> None:
        order = self.orders.limit(self.sym, side, self.qty, self.price_of(line), tag=f"{line:+d}")
        if order is not None:
            self.lines[order.client_order_id] = (line, side)

    def on_bar(self, bar: Bar) -> None:
        if self.center == 0:
            self.build(bar.close)
            return
        self.plot("grid center", self.center)
        top = self.price_of(self.recenter)
        if self.recenter and bar.close > top and self.portfolio.position(self.sym).is_flat:
            self.build(bar.close)

    def on_order(self, order: Order) -> None:
        if order.status != "filled" or order.client_order_id not in self.lines:
            return
        line, side = self.lines.pop(order.client_order_id)
        if side == "buy":
            self.place(line + 1, "sell")  # take profit one step up
        else:
            self.place(line - 1, "buy")  # and wait for the next dip
