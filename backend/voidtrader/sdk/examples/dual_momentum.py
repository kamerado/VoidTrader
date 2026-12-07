"""Dual momentum: once a month, hold whichever market has been rising most, or bonds.

Gary Antonacci's "Global Equities Momentum" (from his book "Dual Momentum Investing",
2014). Once a month it compares the last ``lookback`` days' return of a few stock
markets (default: US stocks, SPY, and international stocks, EFA):

- relative momentum: pick the one that went up most;
- absolute momentum: hold it only if it beat T-bills (``cash``) over the same period,
  otherwise move to bonds (``safe``), because a falling market tends to keep falling.

It holds one fund at a time and trades a few times a year. What people report: since
the 1970s about the stock market's return with roughly half the worst drawdown, as it
stepped aside in 2008 and early 2022. It is late at sharp V-shaped turns (2020) and has
had long dull stretches; much of its published record is from a time when the rule had
not been published yet.

    voidtrader backtest voidtrader/sdk/examples/dual_momentum.py --tf 1d \
        --start 2021-01-01 --end 2026-12-01 --warmup 300

It needs ``lookback`` days of history before its first decision: give the backtest a
warm-up of at least ``lookback`` + 10 bars (300 covers the classic 12 months), or it
waits that long after the start. A live bot needs the same warm-up.
"""

from datetime import date, datetime

from voidtrader.sdk import Bar, Order, Strategy


class DualMomentum(Strategy):
    #: The stock markets to choose from, comma-separated.
    risky: str = "SPY, EFA"
    #: Where to go when no stock market beats T-bills, e.g. "AGG" or "IEF". Empty: cash.
    safe: str = "AGG"
    #: The hurdle for absolute momentum: a T-bill fund. Empty: a 0% return.
    cash: str = "BIL"
    #: Momentum window, in trading days (252 = 12 months, 126 = 6 months).
    lookback: int = 252
    timeframe: str = "1d"
    #: Fraction of the account to invest.
    allocation: float = 0.99

    #: Settings worth testing. The strategy editor offers them as "Suggested settings".
    presets = {
        "Classic GEM: SPY or EFA, else AGG, 12 months": {
            "risky": "SPY, EFA",
            "safe": "AGG",
            "cash": "BIL",
            "lookback": 252,
        },
        "Same with 6-month momentum (reacts faster)": {
            "risky": "SPY, EFA",
            "safe": "AGG",
            "cash": "BIL",
            "lookback": 126,
        },
        "US stocks or gold, else cash, 12 months": {
            "risky": "SPY, GLD",
            "safe": "",
            "cash": "BIL",
            "lookback": 252,
        },
    }

    def initialize(self) -> None:
        if self.lookback < 5:
            raise ValueError("lookback must be at least 5 days")
        self.risky_syms = [
            self.add_instrument(s.strip()) for s in self.risky.split(",") if s.strip()
        ]
        if not self.risky_syms:
            raise ValueError("give at least one risky market, like 'SPY, EFA'")
        self.safe_sym = self.add_instrument(self.safe.strip()) if self.safe.strip() else ""
        self.cash_sym = self.add_instrument(self.cash.strip()) if self.cash.strip() else ""
        self.all_syms = list(dict.fromkeys([*self.risky_syms, self.safe_sym, self.cash_sym]))
        self.all_syms = [s for s in self.all_syms if s]
        for sym in self.all_syms:
            self.subscribe_bars(sym, self.timeframe)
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
        # The bars of all the funds close together: act once the last of them is in.
        self.latest[bar.symbol] = bar.end
        if self.is_warming_up or self.sells:
            return
        if any(self.latest.get(sym) != bar.end for sym in self.all_syms):
            return
        day: date = bar.end.date()
        if (day.year, day.month) == self.last_month:
            return
        scores = {sym: self.momentum(sym) for sym in [*self.risky_syms, self.cash_sym] if sym}
        if any(v is None for v in scores.values()):
            if not self.warned:
                self.warned = True
                self.log.warning(
                    f"waiting for {self.lookback + 1} bars of history; give the backtest "
                    f"(or the bot) a warm-up of at least {self.lookback + 10} bars"
                )
            return
        self.last_month = (day.year, day.month)
        best = max(self.risky_syms, key=lambda s: scores[s] or 0.0)
        hurdle = scores[self.cash_sym] if self.cash_sym else 0.0
        assert hurdle is not None
        want = best if (scores[best] or 0.0) > hurdle else self.safe_sym
        text = ", ".join(f"{s} {v * 100:+.1f}%" for s, v in scores.items() if v is not None)
        for sym, v in scores.items():
            if v is not None:
                self.plot(f"{sym} momentum %", v * 100)
        held = {p.symbol for p in self.portfolio.positions() if p.qty > 0}
        if held != ({want} if want else set()):
            self.log.info(f"{text} -> {want or 'cash'}")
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
