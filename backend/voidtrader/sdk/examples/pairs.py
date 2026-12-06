"""Pairs trading: bet that two related stocks drift back together.

Coca-Cola and PepsiCo sell similar things to similar people, so their prices tend to
move together. This strategy watches the ratio of the two prices. When it strays
unusually far from its recent average (measured in standard deviations: the *z-score*),
it buys the one that looks cheap and sells short the one that looks expensive, then
closes both when the ratio comes back near its average.

    voidtrader backtest voidtrader/sdk/examples/pairs.py --start 2023-01-01 \
        --end 2026-01-01 --margin

Because one side is a short sale, run it with a **Margin** account. Holding both sides
makes it roughly market-neutral: a market-wide fall hurts one leg and helps the other.
The risk is that the relationship breaks (one company changes) and the gap keeps
widening; ``stop_z`` closes the trade if that seems to be happening.
"""

import math
import statistics
from collections import deque
from datetime import datetime

from voidtrader.sdk import Bar, Strategy


class PairsTrading(Strategy):
    first: str = "KO"
    second: str = "PEP"
    timeframe: str = "1d"
    #: Bars used for the ratio's average and spread.
    lookback: int = 60
    #: Open a trade when the z-score is beyond this.
    entry_z: float = 2.0
    #: Close it when the z-score is back within this.
    exit_z: float = 0.5
    #: Give up when the z-score goes beyond this (the pair may have stopped moving together).
    stop_z: float = 4.0
    #: Fraction of equity in each leg.
    allocation: float = 0.4

    def initialize(self) -> None:
        if self.lookback < 3:
            raise ValueError("lookback must be at least 3")
        if not 0 <= self.exit_z < self.entry_z < self.stop_z:
            raise ValueError("need 0 <= exit_z < entry_z < stop_z")
        self.a = self.add_instrument(self.first)
        self.b = self.add_instrument(self.second)
        self.subscribe_bars(self.a, self.timeframe)
        self.subscribe_bars(self.b, self.timeframe)
        self.closes: dict[str, tuple[datetime, float]] = {}
        self.ratios: deque[float] = deque(maxlen=self.lookback)
        self.side = 0  # +1: long first / short second, -1: the opposite, 0: flat

    def on_bar(self, bar: Bar) -> None:
        self.closes[bar.symbol] = (bar.ts, bar.close)
        a, b = self.closes.get(self.a), self.closes.get(self.b)
        if a is None or b is None or a[0] != b[0]:
            return  # wait for both stocks' bar of the same period
        self.ratios.append(math.log(a[1] / b[1]))
        if len(self.ratios) < self.lookback:
            return
        mean, sd = statistics.fmean(self.ratios), statistics.stdev(self.ratios)
        if sd == 0:
            return
        z = (self.ratios[-1] - mean) / sd
        self.plot("z-score", z)
        if self.side != 0:
            if abs(z) < self.exit_z or abs(z) > self.stop_z:
                why = "converged" if abs(z) < self.exit_z else "stop"
                self.orders.close_position(self.a, tag=why)
                self.orders.close_position(self.b, tag=why)
                self.side = 0
            return
        if z > self.entry_z:  # first is expensive relative to second
            self.enter(-1)
        elif z < -self.entry_z:
            self.enter(+1)

    def enter(self, side: int) -> None:
        self.side = side
        self.orders.target_percent(self.a, side * self.allocation, tag="pair open")
        self.orders.target_percent(self.b, -side * self.allocation, tag="pair open")
