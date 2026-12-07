"""Trend filter: own the market only while it is above its long-term average.

The best-known market-timing rule (Mebane Faber, "A Quantitative Approach to Tactical
Asset Allocation", 2007, used the 10-month average; the 200-day average is the daily
version). Hold ``symbol`` while it closes above its ``sma``-day moving average. When it
closes below, sell and wait in ``safe`` (a bond or T-bill fund) or in cash.

What people report: over long histories it earns roughly what buy-and-hold earns, with
much smaller crashes, because it was out of the market for most of 2000-02, 2008 and
2022. The costs are lag and whipsaw: it sells after the fall has started, buys back
after the recovery has, and loses a little every time the price hovers around the
average. In a steady bull market it trails buy-and-hold. ``band``
cuts the whipsaw: it switches only once the close is that many percent past the average.

    voidtrader backtest voidtrader/sdk/examples/trend_filter.py --tf 1d \
        --start 2017-03-01 --end 2026-12-01 --warmup 300

Give the backtest a warm-up of at least ``sma`` bars so the average is ready on day one.
Judge it on the drawdown and the Sharpe ratio against the benchmark, not on the return
in a rising market.
"""

from voidtrader.sdk import Bar, Order, Strategy
from voidtrader.sdk.indicators import SMA


class TrendFilter(Strategy):
    symbol: str = "SPY"
    #: Where to wait while the trend is down, e.g. "IEF" (bonds) or "BIL" (T-bills).
    #: Empty: cash.
    safe: str = ""
    timeframe: str = "1d"
    #: Length of the moving average, in bars.
    sma: int = 200
    #: Switch only when the close is this many percent past the average (0 = at once).
    band: float = 1.0
    #: Fraction of the account to invest.
    allocation: float = 0.99

    #: Settings worth testing. The strategy editor offers them as "Suggested settings".
    presets = {
        "Classic: S&P 500 (SPY) vs its 200-day average": {"symbol": "SPY", "sma": 200},
        "Same, earning T-bill interest while out (BIL)": {"symbol": "SPY", "safe": "BIL"},
        "Nasdaq 100 (QQQ) vs its 200-day average": {"symbol": "QQQ", "sma": 200},
        "Bitcoin vs its 100-day average": {"symbol": "BTC-USD", "sma": 100, "band": 2.0},
        "Ethereum vs its 100-day average": {"symbol": "ETH-USD", "sma": 100, "band": 2.0},
    }

    def initialize(self) -> None:
        if self.sma < 2:
            raise ValueError("sma must be at least 2")
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.safe_sym = ""
        if self.safe.strip():
            self.safe_sym = self.add_instrument(self.safe.strip())
            self.subscribe_bars(self.safe_sym, self.timeframe)
        self.avg = SMA(self.sma)
        self.uptrend: bool | None = None
        self.sells: set[str] = set()
        self.targets: dict[str, float] = {}

    def on_bar(self, bar: Bar) -> None:
        if bar.symbol != self.sym:
            return  # the safe asset's bars only keep its price current
        avg = self.avg.update(bar.close)
        if avg is None:
            return
        self.plot("average", avg)
        if bar.close > avg * (1 + self.band / 100):
            self.uptrend = True
        elif bar.close < avg * (1 - self.band / 100):
            self.uptrend = False
        elif self.uptrend is None:
            self.uptrend = bar.close > avg
        if self.is_warming_up or self.sells:
            return
        want = self.sym if self.uptrend else self.safe_sym
        held = {p.symbol for p in self.portfolio.positions() if p.qty > 0}
        if held != ({want} if want else set()):
            if want == self.sym:
                self.log.info(f"uptrend: {bar.close:.2f} is above the average {avg:.2f}")
            else:
                self.log.info(f"downtrend: {bar.close:.2f} is below the average {avg:.2f}")
            self.switch({want: self.allocation} if want else {})

    # ------------------------------------------------------------- holdings

    def switch(self, targets: dict[str, float]) -> None:
        """Hold ``targets`` (symbol -> fraction of the account). Sell first; buy once the
        sells have filled, so the cash is there."""
        self.targets = targets
        self.sells.clear()
        for pos in self.portfolio.positions():
            if pos.qty > 0 and pos.symbol not in targets:
                order = self.orders.close_position(pos.symbol, tag="switch out")
                if order is not None:
                    self.sells.add(order.client_order_id)
        if not self.sells:
            self.buy_targets()

    def buy_targets(self) -> None:
        # What the broker holds back on a market order (fees, a price buffer) stays free.
        cash = self.portfolio.buying_power / (1 + self._broker.order_headroom())
        equity = self.portfolio.equity
        for sym, weight in self.targets.items():
            price = self.price(sym)
            missing = equity * weight - self.portfolio.position(sym).market_value
            if not price or missing < equity * 0.01 or cash <= 0:
                continue
            spend = min(missing, cash)
            if self.orders.buy(sym, spend / price, tag="switch in") is not None:
                cash -= spend

    def on_order(self, order: Order) -> None:
        if order.client_order_id in self.sells and not order.is_open:
            self.sells.discard(order.client_order_id)
            if not self.sells:
                self.buy_targets()
