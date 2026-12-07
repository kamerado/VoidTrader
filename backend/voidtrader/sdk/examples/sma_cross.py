"""Moving-average crossover: the "hello world" of trading bots.

Buy when the fast moving average crosses above the slow one (prices have started rising
faster than their longer-term trend), sell when it crosses back below. It is long-only:
it is either fully invested or in cash.

    voidtrader backtest voidtrader/sdk/examples/sma_cross.py --symbol AAPL --tf 5m \
        --start 2024-01-01 --end 2026-01-01

Trend-following systems like this one win big in long trends and lose small amounts,
often, when prices chop sideways. Try different ``fast``/``slow`` values and see how
sensitive the result is — if a small change ruins it, the "edge" was probably luck.
"""

from voidtrader.sdk import Bar, Strategy
from voidtrader.sdk.indicators import SMA


class SmaCross(Strategy):
    symbol: str = "AAPL"
    timeframe: str = "5m"
    fast: int = 20
    slow: int = 50
    #: Fraction of equity to invest when long (0.95 leaves room for fees and price moves).
    allocation: float = 0.95

    #: Settings worth testing. The strategy editor offers them as "Suggested settings".
    #: The daily "golden cross" (50/200) is the version people quote; on 1- to 5-minute bars
    #: the same rule mostly trades noise, and fees eat it (crypto pays 0.6% a trade).
    presets = {
        "Golden cross: S&P 500 (SPY), daily 50/200": {
            "symbol": "SPY",
            "timeframe": "1d",
            "fast": 50,
            "slow": 200,
        },
        "Golden cross: Nasdaq 100 (QQQ), daily 50/200": {
            "symbol": "QQQ",
            "timeframe": "1d",
            "fast": 50,
            "slow": 200,
        },
        "Bitcoin, daily 20/100": {"symbol": "BTC-USD", "timeframe": "1d", "fast": 20, "slow": 100},
    }

    def initialize(self) -> None:
        if self.fast >= self.slow:
            raise ValueError("fast must be shorter than slow")
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.fast_ma = SMA(self.fast)
        self.slow_ma = SMA(self.slow)
        self.was_above: bool | None = None

    def on_bar(self, bar: Bar) -> None:
        fast = self.fast_ma.update(bar.close)
        slow = self.slow_ma.update(bar.close)
        if fast is None or slow is None:
            return  # still warming up
        self.plot("fast", fast)
        self.plot("slow", slow)
        above = fast > slow
        crossed = self.was_above is not None and above != self.was_above
        self.was_above = above
        if not crossed or self.orders_pending():
            return
        if above and self.portfolio.position(self.sym).is_flat:
            qty = self.sizing.percent_of_equity(self.allocation, self.sym, bar.close)
            self.orders.buy(self.sym, qty, tag="cross up")
        elif not above and self.portfolio.position(self.sym).is_long:
            self.orders.close_position(self.sym, tag="cross down")

    def orders_pending(self) -> bool:
        return bool(self._broker.open_orders(self.sym))
