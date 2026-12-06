"""TWAP: buy or sell a large amount in small slices spread evenly over time.

A big market order moves the price against you (it eats through the order book). Funds
and trading desks therefore split large orders into slices sent at regular intervals:
the time-weighted average price strategy. Each slice is small enough not to matter, and
the average price you get is close to the average price over the period.

    voidtrader backtest voidtrader/sdk/examples/twap.py --symbol BTC-USD --tf 1m \
        --start 2026-11-02 --end 2026-11-03

When it is done it logs how it did against two yardsticks: the price when it started
(the "arrival price", what one big order would have paid, before its own impact) and the
average of the bar closes over the period (the TWAP itself). Run it live with a small
amount to see real execution; restart it and it starts over, so let it finish.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from voidtrader.sdk import Bar, Fill, Strategy

NEW_YORK = ZoneInfo("America/New_York")


class Twap(Strategy):
    symbol: str = "BTC-USD"
    timeframe: str = "1m"
    #: buy or sell.
    side: str = "buy"
    #: Total quantity (shares or coins). 0: use ``amount`` instead.
    quantity: float = 0.0
    #: Total in dollars, when ``quantity`` is 0.
    amount: float = 10_000.0
    #: Spread the slices over this many minutes.
    duration_minutes: int = 60
    #: Number of slices (one market order each).
    slices: int = 12
    #: Start at this New York time ("HH:MM"), e.g. "10:00"; empty: start right away.
    start_at: str = ""
    #: Skip slices while the price is above this (buys) or below it (sells). 0: no limit.
    limit_price: float = 0.0

    def initialize(self) -> None:
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        if self.slices < 1 or self.duration_minutes < 1:
            raise ValueError("slices and duration_minutes must be at least 1")
        if self.quantity <= 0 and self.amount <= 0:
            raise ValueError("give a quantity or an amount")
        self.sym = self.add_instrument(self.symbol)
        self.subscribe_bars(self.sym, self.timeframe)
        self.step = timedelta(minutes=self.duration_minutes / self.slices)
        self.next_at: datetime | None = None
        self.sent = 0
        self.done = False
        self.filled_qty = 0.0
        self.filled_value = 0.0
        self.spent = 0.0
        self.arrival: float | None = None
        self.closes: list[float] = []
        self.report_at: datetime | None = None

    def ready_to_start(self, bar: Bar) -> bool:
        if not self.start_at:
            return True
        hh, mm = (int(x) for x in self.start_at.split(":"))
        local = bar.end.astimezone(NEW_YORK)
        return local.time() >= time(hh, mm)

    def on_bar(self, bar: Bar) -> None:
        if self.is_warming_up:  # a live bot replays history first: skip it
            return
        if self.done:
            if self.report_at is not None and bar.end >= self.report_at:
                self.report_at = None  # once the last slice has had time to fill
                self.report()
            return
        if self.next_at is None:
            if not self.ready_to_start(bar):
                return
            self.next_at = bar.end
            self.arrival = bar.close
            self.log.info(f"TWAP {self.side} starts at {bar.close:.2f}")
        self.closes.append(bar.close)
        if bar.end < self.next_at:
            return
        self.next_at += self.step
        left = self.slices - self.sent
        self.sent += 1
        too_far = self.limit_price and (
            bar.close > self.limit_price if self.side == "buy" else bar.close < self.limit_price
        )
        if too_far:
            self.log.info(f"slice {self.sent} skipped: price {bar.close:.2f} past the limit")
        else:
            self.send_slice(bar.close, left)
        if self.sent >= self.slices:
            self.done = True
            self.report_at = bar.end + self.step

    def send_slice(self, price: float, left: int) -> None:
        """An equal share of what is still to do, so skipped or partial slices catch up."""
        if self.quantity > 0:
            qty = (self.quantity - self.filled_qty) / left
        else:
            qty = (self.amount - self.spent) / left / price
        if qty > 0:
            self.orders.market(self.sym, self.side, qty, tag=f"slice {self.sent}")

    def on_fill(self, fill: Fill) -> None:
        self.filled_qty += fill.qty
        self.filled_value += fill.qty * fill.price
        self.spent += fill.qty * fill.price + fill.commission
        self.plot("average fill", self.filled_value / self.filled_qty)

    def report(self) -> None:
        if not self.filled_qty or self.arrival is None:
            self.log.warning("TWAP finished without any fills")
            return
        avg = self.filled_value / self.filled_qty
        twap = sum(self.closes) / len(self.closes)
        sign = 1 if self.side == "buy" else -1
        vs_arrival = sign * (avg - self.arrival) / self.arrival * 10_000
        vs_twap = sign * (avg - twap) / twap * 10_000
        self.log.info(
            f"TWAP done: {self.filled_qty:g} {self.sym} at {avg:.2f} on average; "
            f"{vs_arrival:+.1f} bp vs the arrival price {self.arrival:.2f}, "
            f"{vs_twap:+.1f} bp vs the period's average {twap:.2f} (positive = worse)"
        )
