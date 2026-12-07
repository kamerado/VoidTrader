"""RSI(2) pullback: in an uptrend, buy a sharp two- or three-day dip; sell the bounce.

Larry Connors' best-known rule ("Short Term Trading Strategies That Work", 2008). Only
while ``symbol`` is above its ``trend_sma``-day average (a long-term uptrend): buy when
the 2-day RSI closes below ``entry`` (a few down days in a row, an unusually fast drop),
and sell when the close gets back above the ``exit_sma``-day average.

What people report: on broad US index funds (SPY, QQQ) most trades win, and a trade
lasts a few days, so the money is in the market only part of the time. Wins are small
and the occasional loser is large (a dip that keeps dipping), which is why ``max_bars``
caps how long a trade can last and ``stop_pct`` can cut it. It works far less well on
single stocks and crypto, which trend more and bounce back less.

    voidtrader backtest voidtrader/sdk/examples/rsi2_pullback.py --tf 1d \
        --start 2017-03-01 --end 2026-12-01 --warmup 300

The published tests buy at the close of the signal day. A bot sees that close only once
the day is over, so here the order fills at the next open: a little worse, and closer to
what you would really get.
"""

from voidtrader.sdk import Bar, Fill, Strategy
from voidtrader.sdk.indicators import RSI, SMA


class Rsi2Pullback(Strategy):
    symbol: str = "SPY"
    timeframe: str = "1d"
    #: RSI length in bars (2 is Connors' choice; 14 is the textbook default).
    rsi_period: int = 2
    #: Buy when the RSI is below this.
    entry: float = 10.0
    #: Only buy above this moving average (0 = no trend filter).
    trend_sma: int = 200
    #: Sell when the close is above this moving average.
    exit_sma: int = 5
    #: Sell after this many bars whatever happens (0 = no time limit).
    max_bars: int = 10
    #: Sell if the close is this many percent below the entry (0 = no stop).
    stop_pct: float = 0.0
    #: Fraction of the account per trade.
    allocation: float = 0.99

    #: Settings worth testing. The strategy editor offers them as "Suggested settings".
    presets = {
        "Classic: SPY, RSI(2) below 10": {"symbol": "SPY", "entry": 10.0},
        "More trades: RSI(2) below 25": {"symbol": "SPY", "entry": 25.0},
        "Deep dips only: RSI(2) below 5": {"symbol": "SPY", "entry": 5.0},
        "Nasdaq 100 (QQQ), RSI(2) below 10": {"symbol": "QQQ", "entry": 10.0},
    }

    def initialize(self) -> None:
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.rsi = RSI(self.rsi_period)
        self.trend = SMA(self.trend_sma) if self.trend_sma > 0 else None
        self.exit_avg = SMA(self.exit_sma)
        self.bars_held = 0
        self.entry_price = 0.0

    def on_bar(self, bar: Bar) -> None:
        rsi = self.rsi.update(bar.close)
        exit_avg = self.exit_avg.update(bar.close)
        trend = self.trend.update(bar.close) if self.trend else 0.0
        if rsi is None or exit_avg is None or trend is None:
            return
        self.plot("rsi", rsi)
        if self.is_warming_up or self._broker.open_orders(self.sym):
            return
        pos = self.portfolio.position(self.sym)
        if pos.is_long:
            self.bars_held += 1
            stopped = self.stop_pct > 0 and bar.close < self.entry_price * (1 - self.stop_pct / 100)
            if bar.close > exit_avg:
                self.orders.close_position(self.sym, tag="bounce")
            elif stopped:
                self.orders.close_position(self.sym, tag="stop")
            elif self.max_bars and self.bars_held >= self.max_bars:
                self.orders.close_position(self.sym, tag="time limit")
            return
        if rsi < self.entry and (self.trend is None or bar.close > trend):
            qty = self.sizing.percent_of_equity(self.allocation, self.sym, bar.close)
            self.orders.buy(self.sym, qty, tag=f"rsi {rsi:.0f}")

    def on_fill(self, fill: Fill) -> None:
        if fill.side == "buy":
            self.bars_held = 0
            self.entry_price = fill.price
