"""Performance statistics for a backtest, using the standard industry definitions.

Returns-based figures (volatility, Sharpe, Sortino, beta) use *daily* returns — the
equity at the end of each day — annualized with 252 trading days for stocks or 365 for
crypto. The risk-free rate is taken as 0, which flatters Sharpe slightly when interest
rates are high. Drawdowns use every recorded point (each bar close).

A "trade" is a round trip: from flat to holding a position and back to flat. Its P&L is
the realized P&L of the closing fills, which already includes commissions.
"""

from __future__ import annotations

import itertools
import math
import statistics
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from voidtrader.backtest.engine import BacktestResult, FillRecord
from voidtrader.markets.calendar import NEW_YORK


@dataclass(slots=True)
class Trade:
    symbol: str
    direction: str  # long | short
    entry_ts: datetime
    entry_price: float
    qty: float  # largest size held during the trade
    exit_ts: datetime | None = None
    exit_price: float | None = None
    pnl: float = 0.0
    commission: float = 0.0
    fills: int = 0
    tags: list[str] = field(default_factory=list)

    @property
    def open(self) -> bool:
        return self.exit_ts is None

    @property
    def return_pct(self) -> float | None:
        cost = self.entry_price * self.qty
        return None if cost == 0 else self.pnl / cost * 100

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["entry_ts"] = self.entry_ts.isoformat()
        d["exit_ts"] = None if self.exit_ts is None else self.exit_ts.isoformat()
        d["return_pct"] = self.return_pct
        return d


def round_trips(
    fills: Sequence[FillRecord],
    opening: Sequence[tuple[str, float, float, datetime]] = (),
) -> list[Trade]:
    """Group fills into flat-to-flat trades per symbol (open trades come last).
    ``opening``: positions held before the first fill, as (symbol, qty, price, time)."""
    done: list[Trade] = []
    open_: dict[str, Trade] = {}
    held: dict[str, float] = {}
    # Running sums for average entry/exit prices.
    entry_val: dict[str, float] = {}
    entry_qty: dict[str, float] = {}
    exit_val: dict[str, float] = {}
    exit_qty: dict[str, float] = {}
    for sym, qty, price, ts in opening:
        if qty:
            open_[sym] = Trade(sym, "long" if qty > 0 else "short", ts, price, abs(qty))
            entry_val[sym], entry_qty[sym] = price * abs(qty), abs(qty)
            exit_val[sym] = exit_qty[sym] = 0.0
            held[sym] = qty

    def start(f: FillRecord, qty: float) -> None:
        open_[f.symbol] = Trade(f.symbol, "long" if qty > 0 else "short", f.ts, f.price, abs(qty))
        entry_val[f.symbol], entry_qty[f.symbol] = f.price * abs(qty), abs(qty)
        exit_val[f.symbol] = exit_qty[f.symbol] = 0.0

    for f in fills:
        signed = f.qty if f.side == "buy" else -f.qty
        before = held.get(f.symbol, 0.0)
        after = before + signed
        if abs(after) < 1e-12:
            after = 0.0
        t = open_.get(f.symbol)
        if t is None:
            start(f, signed)
            t = open_[f.symbol]
            t.commission += f.commission
        else:
            t.commission += f.commission
            if before * signed > 0:  # adding to the position
                entry_val[f.symbol] += f.price * abs(signed)
                entry_qty[f.symbol] += abs(signed)
                t.entry_price = entry_val[f.symbol] / entry_qty[f.symbol]
                t.qty = max(t.qty, abs(after))
            else:  # reducing, closing or flipping
                closed = min(abs(signed), abs(before))
                exit_val[f.symbol] += f.price * closed
                exit_qty[f.symbol] += closed
                t.pnl += f.realized_pnl or 0.0
        t.fills += 1
        if f.tag and f.tag not in t.tags:
            t.tags.append(f.tag)
        if before != 0 and (after == 0 or before * after < 0):
            t.exit_ts = f.ts
            t.exit_price = exit_val[f.symbol] / exit_qty[f.symbol] if exit_qty[f.symbol] else None
            done.append(open_.pop(f.symbol))
            if after != 0:  # flipped: the rest opens a new trade the other way
                start(f, after)
        held[f.symbol] = after
    return done + list(open_.values())


# --------------------------------------------------------------------------- series

_TINY = timedelta(microseconds=1)


def daily_closes(points: Sequence[tuple[datetime, float]], tz: tzinfo) -> list[tuple[date, float]]:
    """Last value of each day (in ``tz``). A value stamped exactly at midnight closes the
    day before (it is the close of the day's last bar)."""
    out: dict[date, float] = {}
    for ts, v in points:
        out[(ts - _TINY).astimezone(tz).date()] = v
    return sorted(out.items())


def returns(values: Sequence[float]) -> list[float]:
    return [b / a - 1 for a, b in itertools.pairwise(values) if a > 0]


def drawdown(points: Sequence[tuple[datetime, float]]) -> tuple[float, float, list[float]]:
    """(max drawdown as a negative fraction, longest time under water in days, the
    drawdown series)."""
    peak = -math.inf
    peak_ts: datetime | None = None
    worst = 0.0
    longest = 0.0
    series: list[float] = []
    for ts, v in points:
        if v >= peak:
            if peak_ts is not None:
                longest = max(longest, (ts - peak_ts).total_seconds() / 86400)
            peak, peak_ts = v, ts
            series.append(0.0)
            continue
        dd = v / peak - 1 if peak > 0 else 0.0
        worst = min(worst, dd)
        series.append(dd)
    if points and peak_ts is not None and series and series[-1] < 0:
        longest = max(longest, (points[-1][0] - peak_ts).total_seconds() / 86400)
    return worst, longest, series


def _ratio(a: float, b: float) -> float | None:
    return None if b == 0 or math.isnan(b) else a / b


def _std(xs: Sequence[float]) -> float:
    return statistics.stdev(xs) if len(xs) > 1 else 0.0


def period_returns(
    daily: Sequence[tuple[date, float]], start_value: float, key: str
) -> dict[str, float]:
    """Return per calendar month ("2025-03") or year ("2025")."""
    out: dict[str, float] = {}
    prev = start_value
    last: dict[str, float] = {}
    for d, v in daily:
        last[f"{d:%Y-%m}" if key == "month" else f"{d:%Y}"] = v
    for k, v in last.items():
        out[k] = v / prev - 1 if prev > 0 else 0.0
        prev = v
    return out


# --------------------------------------------------------------------------- metrics


def compute(result: BacktestResult) -> dict[str, Any]:
    s = result.settings
    crypto_only = not result.stocks
    tz: tzinfo = UTC if crypto_only else NEW_YORK
    periods = 365 if crypto_only else 252
    start_value = float(s.cash)
    curve = result.equity
    final = curve[-1][1] if curve else start_value

    daily = daily_closes(curve, tz)
    values = [start_value, *(v for _, v in daily)]
    rets = returns(values)
    first_ts = s.start
    last_ts = curve[-1][0] if curve else s.start
    years = max((last_ts - first_ts).total_seconds() / (365.25 * 86400), 1e-9)

    total = final / start_value - 1
    cagr = (final / start_value) ** (1 / years) - 1 if final > 0 and years >= 1 / 365 else None
    mean, sd = (statistics.fmean(rets), _std(rets)) if rets else (0.0, 0.0)
    downside = math.sqrt(statistics.fmean([min(r, 0.0) ** 2 for r in rets])) if rets else 0.0
    max_dd, dd_days, _ = drawdown(curve)

    opening = [(sym, float(q), float(c / q), s.start) for sym, q, c in s.initial_positions if q]
    trades = round_trips(result.fills, opening)
    closed = [t for t in trades if not t.open]
    wins = [t.pnl for t in closed if t.pnl > 0]
    losses = [t.pnl for t in closed if t.pnl <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    holding = [
        (t.exit_ts - t.entry_ts).total_seconds() / 3600 for t in closed if t.exit_ts is not None
    ]
    traded = sum(f.qty * f.price for f in result.fills)
    avg_equity = statistics.fmean(v for _, v in curve) if curve else start_value

    m: dict[str, Any] = {
        "start_value": start_value,
        "end_value": final,
        "total_return": total,
        "cagr": cagr,
        "volatility": sd * math.sqrt(periods) if rets else None,
        "sharpe": None if sd == 0 else mean / sd * math.sqrt(periods),
        "sortino": None if downside == 0 else mean / downside * math.sqrt(periods),
        "max_drawdown": max_dd,
        "max_drawdown_days": dd_days,
        "calmar": None if cagr is None or max_dd == 0 else cagr / abs(max_dd),
        "best_day": max(rets) if rets else None,
        "worst_day": min(rets) if rets else None,
        "trades": len(closed),
        "open_trades": len(trades) - len(closed),
        "win_rate": _ratio(len(wins), len(closed)),
        "profit_factor": _ratio(gross_win, gross_loss),
        "avg_win": statistics.fmean(wins) if wins else None,
        "avg_loss": statistics.fmean(losses) if losses else None,
        "largest_win": max(wins) if wins else None,
        "largest_loss": min(losses) if losses else None,
        "expectancy": statistics.fmean([t.pnl for t in closed]) if closed else None,
        "avg_holding_hours": statistics.fmean(holding) if holding else None,
        "time_in_market": (
            sum(1 for x in result.exposure if x > 0) / len(result.exposure)
            if result.exposure
            else 0.0
        ),
        "avg_exposure": statistics.fmean(result.exposure) if result.exposure else 0.0,
        "traded_value": traded,
        "turnover": traded / avg_equity / years if avg_equity > 0 else None,
        "fees": sum(f.commission for f in result.fills),
        "orders": result.orders,
        "rejected_orders": result.rejected,
        "periods_per_year": periods,
    }
    m.update(_benchmark(result, daily, rets, start_value, years, tz, periods))
    return {
        "metrics": m,
        "monthly_returns": period_returns(daily, start_value, "month"),
        "yearly_returns": period_returns(daily, start_value, "year"),
        "trades": trades,
        "daily": daily,
    }


def _benchmark(
    result: BacktestResult,
    daily: Sequence[tuple[date, float]],
    rets: Sequence[float],
    start_value: float,
    years: float,
    tz: tzinfo,
    periods: int,
) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "benchmark": result.benchmark,
        "benchmark_return": None,
        "benchmark_cagr": None,
        "benchmark_max_drawdown": None,
        "alpha": None,
        "beta": None,
        "correlation": None,
    }
    if not result.benchmark_closes or len(daily) < 3:
        return empty
    bench = dict(daily_closes(result.benchmark_closes, tz))
    first = result.benchmark_closes[0][1]
    last = result.benchmark_closes[-1][1]
    empty["benchmark_return"] = last / first - 1
    empty["benchmark_cagr"] = (last / first) ** (1 / years) - 1 if years >= 1 / 365 else None
    empty["benchmark_max_drawdown"] = drawdown(result.benchmark_closes)[0]
    # Daily returns of both on the days both have a value.
    pairs: list[tuple[float, float]] = []
    prev_s: float | None = None
    prev_b: float | None = None
    for d, v in daily:
        b = bench.get(d)
        if b is None:
            continue
        if prev_s is not None and prev_b is not None and prev_s > 0 and prev_b > 0:
            pairs.append((v / prev_s - 1, b / prev_b - 1))
        prev_s, prev_b = v, b
    if len(pairs) < 3:
        return empty
    xs, ys = [p[1] for p in pairs], [p[0] for p in pairs]
    var_b = statistics.variance(xs)
    if var_b == 0:
        return empty
    cov = statistics.covariance(ys, xs)
    beta = cov / var_b
    empty["beta"] = beta
    empty["alpha"] = (statistics.fmean(ys) - beta * statistics.fmean(xs)) * periods
    sy = _std(ys)
    empty["correlation"] = None if sy == 0 else cov / (sy * math.sqrt(var_b))
    return empty
