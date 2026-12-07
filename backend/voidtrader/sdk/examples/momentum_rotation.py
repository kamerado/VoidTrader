"""Momentum rotation: each month, hold the few funds that have risen most lately.

Assets that have done well over the past months tend to keep doing well for a while
(momentum, one of the most studied effects in finance). Once a month this ranks a list
of funds by their return over the last ``lookback`` days and holds the ``top`` best, in
equal parts. With ``trend_sma`` set, a fund is only held while it is above its own
moving average (Mebane Faber's "GTAA" rule); an empty slot waits in ``safe`` or in cash.

The default list holds one fund per asset class: US stocks (SPY), foreign stocks (EFA),
bonds (IEF), gold (GLD) and real estate (VNQ). Swap in sector funds (XLK, XLF, XLE...)
for a sector rotation.

What people report: over decades, returns near the stock market's with smaller
drawdowns, by drifting into whatever is working (bonds and gold in a crash, stocks in
a boom). It suffers when leadership flips quickly, buying last month's winner just
before it turns. Turnover is low: a few trades a month.

    voidtrader backtest voidtrader/sdk/examples/momentum_rotation.py --tf 1d \
        --start 2021-01-01 --end 2026-12-01 --warmup 300

Give the backtest (and a live bot) a warm-up of at least max(``lookback``,
``trend_sma``) + 10 bars, or it waits that long before its first trade.
"""

from datetime import datetime

from voidtrader.sdk import Bar, Order, Strategy
from voidtrader.sdk.indicators import SMA


class MomentumRotation(Strategy):
    #: The funds to rank, comma-separated.
    universe: str = "SPY, EFA, IEF, GLD, VNQ"
    #: How many of the best to hold, in equal parts.
    top: int = 2
    #: Momentum window, in trading days (63 = 3 months, 126 = 6, 252 = 12).
    lookback: int = 126
    #: Hold a fund only while it is above this moving average (0 = no filter).
    trend_sma: int = 200
    #: Where an empty slot waits, e.g. "BIL" (T-bills). Empty: cash.
    safe: str = ""
    timeframe: str = "1d"
    #: Fraction of the account to invest.
    allocation: float = 0.99

    #: Settings worth testing. The strategy editor offers them as "Suggested settings".
    presets = {
        "Asset classes: best 2 of 5, 6 months, trend filter": {
            "universe": "SPY, EFA, IEF, GLD, VNQ",
            "top": 2,
            "lookback": 126,
            "trend_sma": 200,
        },
        "Asset classes: best 2 of 5, 3 months, no filter": {
            "universe": "SPY, EFA, IEF, GLD, VNQ",
            "top": 2,
            "lookback": 63,
            "trend_sma": 0,
        },
        "US sectors: best 3 of 9, 12 months, trend filter": {
            "universe": "XLK, XLF, XLV, XLY, XLP, XLE, XLI, XLU, XLB",
            "top": 3,
            "lookback": 252,
            "trend_sma": 200,
        },
    }

    def initialize(self) -> None:
        self.funds = [self.add_instrument(s.strip()) for s in self.universe.split(",") if s.strip()]
        if not self.funds:
            raise ValueError("give at least one fund, like 'SPY, EFA, IEF'")
        if not 1 <= self.top <= len(self.funds):
            raise ValueError(f"top must be between 1 and {len(self.funds)}")
        if self.lookback < 5:
            raise ValueError("lookback must be at least 5 days")
        self.safe_sym = self.add_instrument(self.safe.strip()) if self.safe.strip() else ""
        self.all_syms = list(dict.fromkeys([*self.funds, self.safe_sym]))
        self.all_syms = [s for s in self.all_syms if s]
        for sym in self.all_syms:
            self.subscribe_bars(sym, self.timeframe)
        self.averages = {sym: SMA(self.trend_sma) for sym in self.funds} if self.trend_sma else {}
        self.latest: dict[str, datetime] = {}  # symbol -> end of its latest bar
        self.last_month: tuple[int, int] | None = None
        self.warned = False
        self.sells: set[str] = set()
        self.targets: dict[str, float] = {}

    def momentum(self, sym: str) -> float | None:
        bars = self.history(sym, self.lookback + 1)
        if len(bars) < self.lookback + 1:
            return None
        return bars[-1].close / bars[0].close - 1

    def on_bar(self, bar: Bar) -> None:
        if bar.symbol in self.averages:
            self.averages[bar.symbol].update(bar.close)
        # The bars of all the funds close together: act once the last of them is in.
        self.latest[bar.symbol] = bar.end
        if self.is_warming_up or self.sells:
            return
        if any(self.latest.get(sym) != bar.end for sym in self.all_syms):
            return
        month = (bar.end.year, bar.end.month)
        if month == self.last_month:
            return
        scores = {sym: self.momentum(sym) for sym in self.funds}
        trend_ready = all(a.value is not None for a in self.averages.values())
        if any(v is None for v in scores.values()) or not trend_ready:
            if not self.warned:
                self.warned = True
                need = max(self.lookback, self.trend_sma) + 10
                self.log.warning(
                    f"waiting for enough history; give the backtest (or the bot) a warm-up "
                    f"of at least {need} bars"
                )
            return
        self.last_month = month
        ranked = sorted(self.funds, key=lambda s: scores[s] or 0.0, reverse=True)
        picks = []
        for sym in ranked[: self.top]:
            avg = self.averages[sym].value if self.averages else None
            if (scores[sym] or 0.0) > 0 and (avg is None or (self.price(sym) or 0) > avg):
                picks.append(sym)
        slot = self.allocation / self.top
        targets: dict[str, float] = {sym: slot for sym in picks}
        if self.safe_sym and len(picks) < self.top:
            targets[self.safe_sym] = targets.get(self.safe_sym, 0.0) + slot * (
                self.top - len(picks)
            )
        text = ", ".join(f"{s} {(scores[s] or 0) * 100:+.1f}%" for s in ranked)
        self.log.info(f"{text} -> {', '.join(targets) or 'cash'}")
        self.rebalance(targets)

    # ------------------------------------------------------------- holdings

    def rebalance(self, targets: dict[str, float]) -> None:
        """Hold ``targets`` (symbol -> fraction of the account). Sell first; buy once the
        sells have filled, so the cash is there. Holdings within 2% of their target are
        left alone."""
        self.targets = targets
        self.sells.clear()
        equity = self.portfolio.equity
        for pos in self.portfolio.positions():
            price = self.price(pos.symbol)
            if pos.qty <= 0 or not price:
                continue
            excess = pos.market_value - equity * targets.get(pos.symbol, 0.0)
            if pos.symbol not in targets:
                order = self.orders.close_position(pos.symbol, tag="rotate out")
            elif excess > equity * 0.02:
                order = self.orders.sell(pos.symbol, min(excess / price, pos.qty), tag="trim")
            else:
                continue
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
            if not price or missing < equity * 0.02 or cash <= 0:
                continue
            spend = min(missing, cash)
            if self.orders.buy(sym, spend / price, tag="rotate in") is not None:
                cash -= spend
        for sym in self.funds:
            self.plot(f"{sym} %", self.portfolio.position(sym).market_value / equity * 100)

    def on_order(self, order: Order) -> None:
        if order.client_order_id in self.sells and not order.is_open:
            self.sells.discard(order.client_order_id)
            if not self.sells:
                self.buy_targets()
