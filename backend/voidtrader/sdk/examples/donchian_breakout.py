"""Donchian breakout: buy a new multi-week high, sell a new multi-week low.

Richard Donchian's channel rule, made famous by the "Turtle traders" of the 1980s and
still the core of many trend-following funds. Buy when the close breaks above the
highest high of the last ``entry`` bars; sell when it breaks below the lowest low of the
last ``exit`` bars. The exit is shorter than the entry, so a trend that has turned is
left sooner than one is joined.

What people report: most trades are small losses (breakouts that fail), paid for by a
few big winners in long trends, so long losing streaks are normal. It shines in
markets that trend hard (commodities, currencies, crypto, bonds in 2022) and suffers
in choppy ones. The funds that use it trade dozens of markets at once to catch
whichever is trending; on a single market the results depend a lot on luck.

    voidtrader backtest voidtrader/sdk/examples/donchian_breakout.py --symbol BTC-USD \
        --tf 1d --start 2017-03-01 --end 2026-12-01 --warmup 300

``stop_atr`` adds the Turtles' protective stop: sell if the close falls that many ATRs
(average daily ranges, measured at the entry) below the entry price.
"""

from voidtrader.sdk import Bar, Fill, Strategy
from voidtrader.sdk.indicators import ATR, Highest, Lowest


class DonchianBreakout(Strategy):
    symbol: str = "BTC-USD"
    timeframe: str = "1d"
    #: Buy when the close beats the highest high of this many bars.
    entry: int = 55
    #: Sell when the close falls below the lowest low of this many bars.
    exit: int = 20
    #: Protective stop, in ATRs below the entry price (0 = none).
    stop_atr: float = 0.0
    #: Fraction of the account per trade.
    allocation: float = 0.99

    #: Settings worth testing. The strategy editor offers them as "Suggested settings".
    presets = {
        "Turtle long-term on Bitcoin: 55-day high in, 20-day low out": {
            "symbol": "BTC-USD",
            "entry": 55,
            "exit": 20,
        },
        "Turtle short-term on Bitcoin: 20 in, 10 out": {
            "symbol": "BTC-USD",
            "entry": 20,
            "exit": 10,
        },
        "Ethereum: 55 in, 20 out": {"symbol": "ETH-USD", "entry": 55, "exit": 20},
        "Gold (GLD): 55 in, 20 out": {"symbol": "GLD", "entry": 55, "exit": 20},
    }

    def initialize(self) -> None:
        if self.entry < 2 or self.exit < 2:
            raise ValueError("entry and exit must be at least 2 bars")
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.high = Highest(self.entry)
        self.low = Lowest(self.exit)
        self.atr = ATR(20)
        self.stop = 0.0

    def on_bar(self, bar: Bar) -> None:
        # Compare with the channel of the bars *before* this one, then add this bar.
        top, bottom = self.high.value, self.low.value
        self.high.update(bar.high)
        self.low.update(bar.low)
        atr = self.atr.update(bar)
        if top is None or bottom is None or atr is None:
            return
        self.plot("channel high", top)
        self.plot("channel low", bottom)
        if self.is_warming_up or self._broker.open_orders(self.sym):
            return
        if self.portfolio.position(self.sym).is_long:
            if bar.close < bottom:
                self.orders.close_position(self.sym, tag=f"{self.exit}-bar low")
            elif self.stop and bar.close < self.stop:
                self.orders.close_position(self.sym, tag="stop")
        elif bar.close > top:
            self.stop = bar.close - self.stop_atr * atr if self.stop_atr > 0 else 0.0
            qty = self.sizing.percent_of_equity(self.allocation, self.sym, bar.close)
            self.orders.buy(self.sym, qty, tag=f"{self.entry}-bar high")

    def on_fill(self, fill: Fill) -> None:
        self.log.info(f"{fill.side} {fill.qty:g} {fill.symbol} at {fill.price:.2f}")
