"""Opening-range breakout: trade the day's first decisive move.

The first minutes after the 9:30 open set a range (the highest and lowest price). When a
bar closes above that range, buy, with a stop-loss just under the range's low and a
take-profit ``target`` times the range's height above the entry. Every position is closed
before the market closes, so nothing is held overnight. At most one trade a day.

    voidtrader backtest voidtrader/sdk/examples/opening_range.py --symbol SPY --tf 5m \
        --start 2025-01-01 --end 2026-01-01

The idea: early trading digests overnight news, and a break out of the opening range
often keeps going for a while. It is an intraday strategy, so use 1- or 5-minute bars.
With ``allow_short`` it also sells short below the range (needs a Margin account).
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from voidtrader.sdk import Bar, Strategy

NEW_YORK = ZoneInfo("America/New_York")
OPEN = time(9, 30)


class OpeningRangeBreakout(Strategy):
    symbol: str = "SPY"
    timeframe: str = "5m"
    #: Minutes after the open that make up the range.
    range_minutes: int = 30
    #: Take-profit distance as a multiple of the range height.
    target: float = 2.0
    #: Fraction of equity per trade.
    allocation: float = 0.95
    #: New York time when every position is closed.
    exit_time: str = "15:50"
    #: Also sell short when the price breaks below the range (Margin accounts only).
    allow_short: bool = False

    def initialize(self) -> None:
        if self.range_minutes <= 0:
            raise ValueError("range_minutes must be positive")
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.schedule.every_day(self.exit_time, self.flatten)
        self.day: date | None = None
        self.high = 0.0
        self.low = 0.0
        self.traded = False

    def on_bar(self, bar: Bar) -> None:
        start = bar.ts.astimezone(NEW_YORK)
        if start.date() != self.day:  # a new trading day: start a new range
            self.day, self.high, self.low, self.traded = start.date(), 0.0, 0.0, False
        opened = datetime.combine(start.date(), OPEN, NEW_YORK)
        range_end = opened + timedelta(minutes=self.range_minutes)
        if start < opened:
            return  # pre-market bar
        if start < range_end:
            self.high = max(self.high, bar.high)
            self.low = bar.low if self.low == 0 else min(self.low, bar.low)
            return
        if self.traded or self.high == 0 or not self.portfolio.position(self.sym).is_flat:
            return
        exit_h, exit_m = (int(x) for x in self.exit_time.split(":"))
        if bar.end.astimezone(NEW_YORK).time() >= time(exit_h, exit_m):
            return  # too late in the day to open a trade
        height = self.high - self.low
        self.plot("range high", self.high)
        self.plot("range low", self.low)
        qty = self.sizing.percent_of_equity(self.allocation, self.sym, bar.close)
        if bar.close > self.high:
            self.traded = True
            self.orders.bracket(
                self.sym, "buy", qty, take_profit=bar.close + self.target * height,
                stop_loss=self.low, tag="breakout up",
            )  # fmt: skip
        elif self.allow_short and bar.close < self.low:
            self.traded = True
            self.orders.bracket(
                self.sym, "sell", qty, take_profit=bar.close - self.target * height,
                stop_loss=self.high, tag="breakout down",
            )  # fmt: skip

    def flatten(self) -> None:
        self.orders.close_position(self.sym, tag="end of day")
