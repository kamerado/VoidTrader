"""Portfolio rebalancing: hold fixed weights and bring them back on a schedule.

You pick a mix, say 60% stocks (SPY), 30% bonds (TLT) and 10% gold (GLD). Prices move,
so the mix drifts: after a stock rally you hold more than 60% stocks. On every rebalance
date the bot sells what has grown past its target and buys what has fallen behind. That
means it regularly sells high and buys low, and it keeps the risk of the portfolio where
you chose it.

    voidtrader backtest voidtrader/sdk/examples/rebalance.py --tf 1d \
        --start 2022-01-01 --end 2026-01-01

``band`` avoids trading tiny differences: a holding is only adjusted when it is more than
``band`` percentage points away from its target. Weights may add up to less than 100;
the rest stays in cash. It works for crypto too (``targets="BTC-USD:50, ETH-USD:50"``).
"""

from datetime import datetime

from voidtrader.sdk import Bar, Order, Strategy


class Rebalance(Strategy):
    #: Symbols and their target weight in percent of the portfolio ("SYMBOL:percent, ...").
    targets: str = "SPY:60, TLT:30, GLD:10"
    timeframe: str = "1d"
    #: How often: daily, weekly, monthly or quarterly (on the first bar of each).
    frequency: str = "monthly"
    #: Only adjust holdings at least this many percentage points off target (0 = always).
    band: float = 2.0

    #: Settings worth testing. The strategy editor offers them as "Suggested settings".
    presets = {
        "60/40: US stocks and bonds": {"targets": "SPY:60, IEF:40", "frequency": "quarterly"},
        "Three-fund: US stocks, world stocks, bonds": {
            "targets": "SPY:50, EFA:20, IEF:30",
            "frequency": "quarterly",
        },
        "Permanent portfolio: stocks, long bonds, gold, T-bills": {
            "targets": "SPY:25, TLT:25, GLD:25, BIL:25",
            "frequency": "quarterly",
        },
        "Crypto pair: half Bitcoin, half Ethereum": {
            "targets": "BTC-USD:50, ETH-USD:50",
            "frequency": "monthly",
            "band": 5.0,
        },
    }

    def initialize(self) -> None:
        if self.frequency not in ("daily", "weekly", "monthly", "quarterly"):
            raise ValueError("frequency must be daily, weekly, monthly or quarterly")
        self.weights: dict[str, float] = {}
        for part in self.targets.split(","):
            if not part.strip():
                continue
            symbol, _, pct = part.partition(":")
            weight = float(pct) / 100
            if weight <= 0:
                raise ValueError(f"{part.strip()}: the weight must be positive")
            sym = self.add_instrument(symbol.strip())
            self.subscribe_bars(sym, self.timeframe)
            self.weights[sym] = weight
        if not self.weights:
            raise ValueError("give at least one target, like 'SPY:60, TLT:40'")
        if sum(self.weights.values()) > 1.0001:
            raise ValueError("the weights add up to more than 100%")
        self.latest: dict[str, datetime] = {}  # symbol -> end of its latest bar
        self.last_period: tuple[int, int] | None = None
        self.sells: set[str] = set()  # client order ids of sells still working

    def period(self, bar: Bar) -> tuple[int, int]:
        d = bar.end.date()
        if self.frequency == "daily":
            return (d.year, d.timetuple().tm_yday)
        if self.frequency == "weekly":
            return (d.isocalendar().year, d.isocalendar().week)
        if self.frequency == "monthly":
            return (d.year, d.month)
        return (d.year, (d.month - 1) // 3)

    def on_bar(self, bar: Bar) -> None:
        # Bars of all the symbols close together: act once the last of them has arrived.
        self.latest[bar.symbol] = bar.end
        if self.is_warming_up:  # a live bot replays history first; trade from the first live bar
            return
        if any(self.latest.get(sym) != bar.end for sym in self.weights):
            return
        period = self.period(bar)
        if period == self.last_period:
            return
        self.last_period = period
        self.sell_overweight()

    def drift(self) -> dict[str, float]:
        """Target value minus current value, in dollars, for holdings outside the band."""
        equity = self.portfolio.equity
        out = {}
        for sym, weight in self.weights.items():
            held = self.portfolio.position(sym).market_value
            if abs(held / equity - weight) * 100 >= self.band:
                out[sym] = equity * weight - held
        return out

    def sell_overweight(self) -> None:
        """Sell first, so the cash is there for the buys (they follow once sells fill)."""
        self.sells.clear()
        for sym, diff in self.drift().items():
            price = self.price(sym)
            if diff < 0 and price:
                order = self.orders.sell(sym, min(-diff / price, self.portfolio.position(sym).qty))
                if order is not None:
                    self.sells.add(order.client_order_id)
        if not self.sells:
            self.buy_underweight()

    def buy_underweight(self) -> None:
        # What the broker holds back on a market order (fees, a price buffer) stays free.
        cash = self.portfolio.buying_power / (1 + self._broker.order_headroom())
        for sym, diff in sorted(self.drift().items(), key=lambda x: -x[1]):
            price = self.price(sym)
            if diff <= 0 or not price or cash <= 0:
                continue
            spend = min(diff, cash)
            if self.orders.buy(sym, spend / price) is not None:
                cash -= spend
        weights = {sym: self.portfolio.position(sym).market_value for sym in self.weights}
        for sym, value in weights.items():
            self.plot(f"{sym} %", value / self.portfolio.equity * 100)

    def on_order(self, order: Order) -> None:
        if order.client_order_id in self.sells and not order.is_open:
            self.sells.discard(order.client_order_id)
            if not self.sells:
                self.buy_underweight()
