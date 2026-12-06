"""RSI mean reversion with a protective stop and a time exit.

Buys when RSI(14) drops below ``entry`` (the price has fallen unusually fast, and such
drops often partly bounce back), then exits when RSI recovers above ``exit``, the stop
loss is hit, or ``max_bars`` bars have passed. Each entry risks ``risk`` of equity:
the position is sized so that hitting the stop (``stop_atr`` x ATR below the entry)
loses about that much.

    voidtrader backtest voidtrader/sdk/examples/rsi_reversion.py --symbol SPY --tf 1h \
        --start 2024-01-01 --end 2026-01-01
"""

from voidtrader.sdk import Bar, Fill, Order, Strategy
from voidtrader.sdk.indicators import ATR, RSI


class RsiReversion(Strategy):
    symbol: str = "SPY"
    timeframe: str = "1h"
    entry: float = 30.0
    exit: float = 55.0
    stop_atr: float = 2.0
    risk: float = 0.01
    max_bars: int = 20

    def initialize(self) -> None:
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.rsi = RSI(14)
        self.atr = ATR(14)
        self.entry_order: Order | None = None
        self.bars_held = 0

    def on_bar(self, bar: Bar) -> None:
        rsi, atr = self.rsi.update(bar.close), self.atr.update(bar)
        if rsi is None or atr is None:
            return
        self.plot("rsi", rsi)
        pos = self.portfolio.position(self.sym)
        if pos.is_long:
            self.bars_held += 1
            if rsi > self.exit or self.bars_held >= self.max_bars:
                self.orders.close_position(self.sym, tag="exit")
            return
        if self.entry_order is not None and self.entry_order.is_open:
            return
        if rsi < self.entry:
            stop_distance = self.stop_atr * atr
            qty = self.sizing.risk_based(self.risk, stop_distance, self.sym, bar.close)
            self.entry_order = self.orders.bracket(
                self.sym, "buy", qty, stop_loss=bar.close - stop_distance, tag="oversold"
            )

    def on_fill(self, fill: Fill) -> None:
        if fill.side == "buy":
            self.bars_held = 0
            self.log.info(f"bought {fill.qty:g} {fill.symbol} at {fill.price:.2f}")
