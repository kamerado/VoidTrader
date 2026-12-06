"""Backtest reports: a JSON document (for the UI and for comparing runs) and a plain-text
summary (for the terminal)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from voidtrader.backtest.engine import BacktestResult
from voidtrader.backtest.metrics import compute, drawdown

REPORT_VERSION = 1
MAX_POINTS = 2000


def downsample(points: Sequence[tuple[datetime, float]], n: int = MAX_POINTS) -> list[Any]:
    """At most ``n`` evenly spaced points (always keeping the last)."""
    if len(points) <= n:
        idx: Sequence[int] = range(len(points))
    else:
        step = len(points) / n
        idx = sorted({int(i * step) for i in range(n)} | {len(points) - 1})
    return [[points[i][0].isoformat(), _num(points[i][1])] for i in idx]


def _num(x: float | None) -> float | None:
    if x is None or math.isnan(x) or math.isinf(x):
        return None
    return round(x, 6)


MAX_CANDLES = 2500


def candles(
    bars: Sequence[tuple[datetime, float, float, float, float]], n: int = MAX_CANDLES
) -> list[list[Any]]:
    """At most ``n`` candles: consecutive bars merged in equal groups (so 2 years of
    5-minute bars become ~2-hour candles), each ``[start, open, high, low, close]``."""
    if not bars:
        return []
    size = max(1, math.ceil(len(bars) / n))
    out = []
    for i in range(0, len(bars), size):
        group = bars[i : i + size]
        out.append(
            [
                group[0][0].isoformat(),
                group[0][1],
                max(b[2] for b in group),
                min(b[3] for b in group),
                group[-1][4],
            ]
        )
    return out


def summary_of(report: dict[str, Any]) -> dict[str, Any]:
    """The headline numbers stored with a run (for lists and comparisons)."""
    keys = (
        "total_return", "cagr", "sharpe", "sortino", "max_drawdown", "trades", "win_rate",
        "profit_factor", "end_value", "benchmark_return", "fees", "time_in_market",
    )  # fmt: skip
    m = report["metrics"]
    return {k: m.get(k) for k in keys} | {"bars": report["run"]["bars"]}


def build_report(result: BacktestResult) -> dict[str, Any]:
    s = result.settings
    stats = compute(result)
    _, _, dd = drawdown(result.equity)
    dd_points = [(ts, v) for (ts, _), v in zip(result.equity, dd, strict=True)]
    bench: list[Any] = []
    if result.benchmark_closes:
        base = result.benchmark_closes[0][1]
        scale = float(s.cash) / base if base else 0.0
        bench = downsample([(ts, v * scale) for ts, v in result.benchmark_closes])
    return {
        "version": REPORT_VERSION,
        "strategy": result.strategy,
        "params": result.params,
        "symbols": result.symbols,
        "subscriptions": [{"symbol": sym, "timeframe": tf} for sym, tf in result.subscriptions],
        "settings": {
            "start": s.start.isoformat(),
            "end": s.end.isoformat(),
            "cash": str(s.cash),
            "margin": s.margin,
            "spread_bps": s.spread_bps,
            "fill_model": s.fill_model,
            "extended_hours": s.extended_hours,
            "benchmark": result.benchmark,
        },
        "metrics": {k: _num(v) if isinstance(v, float) else v for k, v in stats["metrics"].items()},
        "monthly_returns": {k: _num(v) for k, v in stats["monthly_returns"].items()},
        "yearly_returns": {k: _num(v) for k, v in stats["yearly_returns"].items()},
        "equity": downsample(result.equity),
        "drawdown": downsample(dd_points),
        "benchmark_equity": bench,
        "daily_equity": [[d.isoformat(), _num(v)] for d, v in stats["daily"]],
        "trades": [t.to_dict() for t in stats["trades"]],
        "fills": [
            {
                "ts": f.ts.isoformat(),
                "symbol": f.symbol,
                "side": f.side,
                "qty": f.qty,
                "price": f.price,
                "commission": f.commission,
                "realized_pnl": f.realized_pnl,
                "tag": f.tag,
            }
            for f in result.fills
        ],
        "final_positions": [
            {"symbol": p.symbol, "qty": p.qty, "avg_price": p.avg_price, "last": p.last_price}
            for p in result.final_positions
        ],
        "plots": {name: downsample(pts) for name, pts in result.plots.items()},
        "prices": {sym: candles(bars) for sym, bars in result.prices.items()},
        "logs": [[ts.isoformat(), lvl, msg] for ts, lvl, msg in result.logs[:2000]],
        "warnings": result.warnings,
        "run": {"bars": result.bars, "ticks": result.ticks, "seconds": round(result.elapsed, 3)},
    }


# --------------------------------------------------------------------------- text


def _pct(x: Any) -> str:
    return "-" if x is None else f"{x * 100:+.2f}%"


def _money(x: Any) -> str:
    if x is None:
        return "-"
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def _f(x: Any, digits: int = 2) -> str:
    return "-" if x is None else f"{x:.{digits}f}"


def summary_text(report: dict[str, Any]) -> str:
    m = report["metrics"]
    s = report["settings"]
    subs = ", ".join(f"{x['symbol']} {x['timeframe']}" for x in report["subscriptions"])
    still_open = f" (+{m['open_trades']} open)" if m["open_trades"] else ""
    params = ", ".join(f"{k}={v}" for k, v in report["params"].items()) or "none"
    bench = m.get("benchmark")
    rows: list[tuple[str, str]] = [
        ("Period", f"{s['start'][:10]} to {s['end'][:10]}"),
        ("Starting value", _money(m["start_value"])),
        ("Final value", _money(m["end_value"])),
        ("Total return", _pct(m["total_return"])),
        ("CAGR (per year)", _pct(m["cagr"])),
        ("Volatility (per year)", _pct(m["volatility"]).lstrip("+")),
        ("Sharpe ratio", _f(m["sharpe"])),
        ("Sortino ratio", _f(m["sortino"])),
        ("Max drawdown", _pct(m["max_drawdown"])),
        ("Longest drawdown", f"{_f(m['max_drawdown_days'], 0)} days"),
        ("Calmar ratio", _f(m["calmar"])),
        ("", ""),
        ("Trades (round trips)", f"{m['trades']}{still_open}"),
        ("Win rate", _pct(m["win_rate"]).lstrip("+")),
        ("Profit factor", _f(m["profit_factor"])),
        ("Average win / loss", f"{_money(m['avg_win'])} / {_money(m['avg_loss'])}"),
        ("Expectancy per trade", _money(m["expectancy"])),
        ("Average holding time", f"{_f(m['avg_holding_hours'], 1)} h"),
        ("Time in market", _pct(m["time_in_market"]).lstrip("+")),
        ("Fees paid", _money(m["fees"])),
        ("Orders (rejected)", f"{m['orders']} ({m['rejected_orders']})"),
    ]  # fmt: skip
    if bench:
        rows += [
            ("", ""),
            (f"{bench} buy & hold", _pct(m["benchmark_return"])),
            (f"{bench} max drawdown", _pct(m["benchmark_max_drawdown"])),
            ("Beta", _f(m["beta"])),
            ("Alpha (per year)", _pct(m["alpha"])),
        ]
    width = max(len(k) for k, _ in rows)
    lines = [
        f"{report['strategy']}  |  {subs}",
        f"parameters: {params}",
        "",
        *(f"  {k.ljust(width)}  {v}" if k else "" for k, v in rows),
    ]
    years = report["yearly_returns"]
    if len(years) > 1:
        lines += ["", "  Returns by year: " + "  ".join(f"{y} {_pct(r)}" for y, r in years.items())]
    if report["warnings"]:
        lines += ["", "Keep in mind:", *(f"  - {w}" for w in report["warnings"])]
    run = report["run"]
    lines += ["", f"({run['bars']:,} bars, {run['ticks']:,} ticks in {run['seconds']:.1f}s)"]
    return "\n".join(lines)
