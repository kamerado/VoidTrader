"""Dollar-cost averaging: invest a fixed amount on a schedule, whatever the price.

Every week (or month) it buys ``amount`` dollars' worth, until the cash runs out. When
prices are low the same money buys more shares, so the average cost ends up below the
average price. There is no prediction at all: it is the plain "invest regularly"
approach many long-term investors use.

    voidtrader backtest voidtrader/sdk/examples/dca.py --symbol SPY --tf 1d \
        --start 2022-01-01 --end 2026-01-01

Comparing it with the benchmark is a little unfair either way: buy-and-hold invests all
the cash on day one, while DCA keeps part of it uninvested for months. Set the
starting cash to what you would really put in (say ``amount`` x the number of weeks).
"""

from voidtrader.sdk import Bar, Strategy


class DollarCostAveraging(Strategy):
    symbol: str = "SPY"
    timeframe: str = "1d"
    #: Dollars invested each time.
    amount: float = 1000.0
    #: How often: weekly or monthly (on the first trading day of each).
    frequency: str = "weekly"

    def initialize(self) -> None:
        if self.frequency not in ("weekly", "monthly"):
            raise ValueError("frequency must be 'weekly' or 'monthly'")
        if self.amount <= 0:
            raise ValueError("amount must be positive")
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.last_period: tuple[int, int] | None = None
        self.invested = 0.0

    def on_bar(self, bar: Bar) -> None:
        d = bar.ts.date()
        period = (d.isocalendar().year, d.isocalendar().week)
        if self.frequency == "monthly":
            period = (d.year, d.month)
        if period == self.last_period:
            return
        self.last_period = period
        spend = min(self.amount, self.portfolio.cash * 0.99)
        if spend < bar.close:
            return  # not enough cash left for a share
        qty = spend / bar.close
        if self.orders.buy(self.sym, qty, tag=self.frequency) is not None:
            self.invested += spend
            self.plot("invested", self.invested)
