"""Parameter optimisation and walk-forward analysis.

An optimisation backtests one strategy many times with different parameter values and
ranks the results by an *objective* (Sharpe ratio, return, ...). Searching is easy to
fool yourself with: try enough combinations and one of them will look great on the past
by pure chance ("overfitting"). Two defences are built in:

* **Walk-forward analysis.** The period is cut into windows. In each, the parameters are
  optimised on the first part (*in-sample*) and the winner is then tested on the part
  that follows (*out-of-sample*), which the search never saw. Out-of-sample windows
  follow one another, so stitched together they show how "re-optimise, then trade" would
  have done. If in-sample results are great and out-of-sample ones are poor, the edge
  was probably luck.
* **A minimum number of trades.** A parameter set that traded twice can have a superb
  Sharpe ratio and mean nothing; such sets are not ranked.

Each out-of-sample test starts fresh (starting cash, no positions), and indicators warm
up inside the window, like any backtest. Make windows much longer than your indicators'
look-back, or the strategy spends much of each window waiting.

Trials run in a pool of worker processes (``optimize_workers``), each a normal
backtest through the real order system.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import math
import os
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Executor, ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from voidtrader.backtest.data import BarCache
from voidtrader.backtest.engine import Backtester, BacktestResult, BacktestSettings, Catalogue
from voidtrader.backtest.loader import describe_error, load_strategy_source
from voidtrader.backtest.metrics import compute
from voidtrader.backtest.report import downsample
from voidtrader.sdk.strategy import Strategy

REPORT_VERSION = 1

#: What can be optimised for. Higher is better for each (drawdowns are negative numbers,
#: so the "highest" drawdown is the smallest loss).
OBJECTIVES: dict[str, str] = {
    "sharpe": "Sharpe ratio",
    "sortino": "Sortino ratio",
    "calmar": "Calmar ratio",
    "total_return": "Total return",
    "cagr": "Return per year (CAGR)",
    "profit_factor": "Profit factor",
    "expectancy": "Expectancy per trade",
    "max_drawdown": "Smallest drawdown",
}

#: Most parameter sets one optimisation may try (per window), and most backtests in all.
MAX_TRIALS = 500
MAX_BACKTESTS = 2000
MAX_FOLDS = 20

#: Metrics kept for every trial (the full report is only built for single backtests).
TRIAL_METRICS = (
    "total_return", "cagr", "sharpe", "sortino", "calmar", "max_drawdown", "volatility",
    "trades", "win_rate", "profit_factor", "expectancy", "time_in_market", "fees",
    "end_value", "benchmark_return",
)  # fmt: skip


class OptimizeError(ValueError):
    """The optimisation cannot run as specified (bad space, period too short, ...)."""


class TrialsFailed(Exception):
    """Every trial raised: the strategy itself is broken. Carries the first error."""

    def __init__(self, message: str, line: int | None) -> None:
        super().__init__(message)
        self.message = message
        self.line = line


# --------------------------------------------------------------------------- spec


@dataclass(frozen=True, slots=True)
class WalkForward:
    #: Number of out-of-sample windows.
    folds: int = 4
    #: In-sample length as a multiple of the out-of-sample length (3 = 75% / 25%).
    ratio: float = 3.0
    #: In-sample windows all start at the beginning (growing) instead of rolling forward.
    anchored: bool = False


@dataclass(frozen=True, slots=True)
class OptimizeSpec:
    #: Values to try for each varied parameter (the others keep their base value).
    space: dict[str, list[Any]]
    method: str = "grid"  # grid | random
    #: Random search: how many parameter sets to draw from the grid.
    samples: int = 50
    objective: str = "sharpe"
    #: Parameter sets with fewer round-trip trades than this are not ranked.
    min_trades: int = 5
    seed: int = 0
    walk_forward: WalkForward | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> OptimizeSpec:
        wf = d.get("walk_forward")
        return cls(
            space={k: list(v) for k, v in d["space"].items()},
            method=str(d.get("method", "grid")),
            samples=int(d.get("samples", 50)),
            objective=str(d.get("objective", "sharpe")),
            min_trades=int(d.get("min_trades", 5)),
            seed=int(d.get("seed", 0)),
            walk_forward=None if not wf else WalkForward(**wf),
        )

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def grid_size(space: dict[str, list[Any]]) -> int:
    return math.prod(len(v) for v in space.values()) if space else 0


def trial_count(spec: OptimizeSpec) -> int:
    size = grid_size(spec.space)
    return size if spec.method == "grid" else min(size, spec.samples)


def validate(spec: OptimizeSpec) -> None:
    if spec.method not in ("grid", "random"):
        raise OptimizeError("method must be 'grid' or 'random'")
    if spec.objective not in OBJECTIVES:
        raise OptimizeError(f"unknown objective {spec.objective!r}")
    if not spec.space:
        raise OptimizeError("choose at least one parameter to vary")
    for name, values in spec.space.items():
        if not values:
            raise OptimizeError(f"{name}: give at least one value")
        if len(values) != len({repr(v) for v in values}):
            raise OptimizeError(f"{name}: values repeat")
    if spec.method == "random" and spec.samples < 1:
        raise OptimizeError("random search needs at least 1 sample")
    n = trial_count(spec)
    if n > MAX_TRIALS:
        raise OptimizeError(
            f"{n:,} parameter sets is too many (at most {MAX_TRIALS}); use fewer values or "
            "random search"
        )
    wf = spec.walk_forward
    if wf is not None:
        if not 1 <= wf.folds <= MAX_FOLDS:
            raise OptimizeError(f"walk-forward needs 1 to {MAX_FOLDS} windows")
        if not 0.25 <= wf.ratio <= 20:
            raise OptimizeError("in-sample / out-of-sample ratio must be between 0.25 and 20")
        if n * wf.folds + wf.folds > MAX_BACKTESTS:
            raise OptimizeError(
                f"{n} parameter sets x {wf.folds} windows is more than {MAX_BACKTESTS} "
                "backtests; use fewer of either"
            )


def combos(spec: OptimizeSpec) -> list[dict[str, Any]]:
    """The parameter sets to try, in a stable order."""
    names = list(spec.space)
    values = [spec.space[n] for n in names]
    size = grid_size(spec.space)
    if spec.method == "grid" or spec.samples >= size:
        return [dict(zip(names, vs, strict=True)) for vs in itertools.product(*values)]
    picks = sorted(random.Random(spec.seed).sample(range(size), spec.samples))
    out = []
    for index in picks:
        combo: dict[str, Any] = {}
        for name, vs in zip(reversed(names), reversed(values), strict=True):
            index, i = divmod(index, len(vs))
            combo[name] = vs[i]
        out.append({n: combo[n] for n in names})
    return out


@dataclass(frozen=True, slots=True)
class Window:
    is_start: datetime
    is_end: datetime
    oos_start: datetime | None = None
    oos_end: datetime | None = None


def _midnight(t: datetime) -> datetime:
    return datetime(t.year, t.month, t.day, tzinfo=UTC)


def windows(start: datetime, end: datetime, wf: WalkForward | None) -> list[Window]:
    """In-sample / out-of-sample windows, cut at UTC midnights. Without walk-forward, one
    window: the whole period, in-sample only."""
    if wf is None:
        return [Window(start, end)]
    unit = (end - start) / (wf.ratio + wf.folds)
    if unit < timedelta(days=5):
        raise OptimizeError(
            "the period is too short for this walk-forward setup: each out-of-sample window "
            f"would be {unit.total_seconds() / 86400:.1f} days (needs at least 5)"
        )
    out = []
    for i in range(wf.folds):
        oos_start = _midnight(start + unit * (wf.ratio + i))
        oos_end = end if i == wf.folds - 1 else _midnight(start + unit * (wf.ratio + i + 1))
        is_start = start if wf.anchored else _midnight(oos_start - unit * wf.ratio)
        out.append(Window(max(start, is_start), oos_start, oos_start, oos_end))
    return out


def score(metrics: dict[str, Any], objective: str, min_trades: int) -> float | None:
    """The trial's objective value, or None when it can't be ranked."""
    if (metrics.get("trades") or 0) < min_trades:
        return None
    v = metrics.get(objective)
    if not isinstance(v, int | float) or isinstance(v, bool) or not math.isfinite(v):
        return None
    return float(v)


# --------------------------------------------------------------------------- trials


@dataclass(frozen=True, slots=True)
class TrialJob:
    params: dict[str, Any]
    start: datetime
    end: datetime
    #: Out-of-sample tests compare with the benchmark and keep their equity curve.
    full: bool = False


def _first_line(text: str | None) -> str | None:
    return text.splitlines()[0] if text else None


def _clean(v: Any) -> Any:
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    return v


_CLASSES: dict[tuple[str, str | None], type[Strategy]] = {}


def _strategy_class(code: str, class_name: str | None) -> type[Strategy]:
    key = (code, class_name)
    if key not in _CLASSES:
        _CLASSES.clear()  # one strategy per optimisation; don't keep old code around
        _CLASSES[key] = load_strategy_source(code, class_name)
    return _CLASSES[key]


def _outcome(result: BacktestResult, full: bool) -> dict[str, Any]:
    m = compute(result)["metrics"]
    out: dict[str, Any] = {"metrics": {k: _clean(m.get(k)) for k in TRIAL_METRICS}}
    if full:
        out |= {
            "equity": result.equity,
            "exposure": result.exposure,
            "benchmark": result.benchmark,
            "benchmark_closes": result.benchmark_closes,
            "stocks": result.stocks,
        }
    return out


async def run_trial(
    code: str,
    class_name: str | None,
    base: BacktestSettings,
    cache: BarCache,
    catalogue: Catalogue,
    job: TrialJob,
) -> dict[str, Any]:
    """One backtest. Strategy errors are returned (``error``, ``line``), not raised."""
    try:
        strategy = _strategy_class(code, class_name)(**job.params)
        settings = dataclasses.replace(
            base, start=job.start, end=job.end, benchmark=base.benchmark if job.full else None
        )
        result = await Backtester(strategy, settings, cache, catalogue=catalogue).run()
    except Exception as exc:
        message, line = describe_error(exc)
        return {"error": message, "line": line}
    return _outcome(result, job.full)


TrialFn = Callable[[TrialJob], Awaitable[dict[str, Any]]]


def inline_trials(
    code: str, class_name: str | None, base: BacktestSettings, cache: BarCache, cat: Catalogue
) -> TrialFn:
    """Trials in this process, one at a time (tests, and ``optimize_workers = 1``)."""

    async def run(job: TrialJob) -> dict[str, Any]:
        return await run_trial(code, class_name, base, cache, cat, job)

    return run


# Worker-process state, set once per worker by ``_init_worker``.
_WORKER: dict[str, Any] = {}


def _init_worker(
    code: str, class_name: str | None, base: BacktestSettings, cat: Catalogue, data_dir: str
) -> None:
    from voidtrader.core.config import get_settings
    from voidtrader.markets import calendar

    settings = get_settings()
    calendar.configure(settings.extra_closure_dates)
    _WORKER.update(
        code=code, class_name=class_name, base=base, cat=cat, data_dir=Path(data_dir),
        settings=settings,
    )  # fmt: skip


async def _worker_trial_async(job: TrialJob) -> dict[str, Any]:
    from voidtrader.marketdata.sources import build_registry

    registry = build_registry(_WORKER["settings"])
    try:
        cache = BarCache(_WORKER["data_dir"], registry)
        return await run_trial(
            _WORKER["code"], _WORKER["class_name"], _WORKER["base"], cache, _WORKER["cat"], job
        )
    finally:
        await registry.aclose()


def _worker_trial(job: TrialJob) -> dict[str, Any]:
    return asyncio.run(_worker_trial_async(job))


def worker_pool(
    workers: int,
    code: str,
    class_name: str | None,
    base: BacktestSettings,
    cat: Catalogue,
    data_dir: Path,
) -> ProcessPoolExecutor:
    return ProcessPoolExecutor(
        max_workers=workers,
        initializer=_init_worker,
        initargs=(code, class_name, base, cat, str(Path(data_dir).resolve())),
    )


def pool_trials(pool: Executor) -> TrialFn:
    async def run(job: TrialJob) -> dict[str, Any]:
        return await asyncio.get_running_loop().run_in_executor(pool, _worker_trial, job)

    return run


def default_workers(configured: int) -> int:
    return max(1, min(configured, os.cpu_count() or 1))


# --------------------------------------------------------------------------- the search


Progress = Callable[[float, str], None]


def _ranked(trials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Best first; unranked (too few trades, failed) last in their original order."""
    return sorted(trials, key=lambda t: (t["score"] is None, -(t["score"] or 0.0)))


def _stitch(
    folds: Sequence[dict[str, Any]], cash: float
) -> tuple[list[tuple[datetime, float]], list[float], list[tuple[datetime, float]]]:
    """Chain the out-of-sample equity curves: each window starts with what the previous
    one ended with. Benchmark closes are the real prices, simply concatenated."""
    equity: list[tuple[datetime, float]] = []
    exposure: list[float] = []
    bench: list[tuple[datetime, float]] = []
    value = cash
    for f in folds:
        out = f["oos_outcome"]
        scale = value / cash
        equity += [(ts, v * scale) for ts, v in out["equity"]]
        exposure += out["exposure"]
        last = bench[-1][0] if bench else None
        bench += [(ts, c) for ts, c in out["benchmark_closes"] if last is None or ts > last]
        if equity:
            value = equity[-1][1]
    return equity, exposure, bench


def _oos_summary(
    folds: list[dict[str, Any]], base: BacktestSettings, objective: str
) -> dict[str, Any] | None:
    tested = [f for f in folds if f.get("oos_outcome")]
    if not tested:
        return None
    cash = float(base.cash)
    equity, exposure, bench = _stitch(tested, cash)
    first = tested[0]["oos_outcome"]
    result = BacktestResult(
        strategy="", params={}, settings=dataclasses.replace(
            base, start=datetime.fromisoformat(tested[0]["oos_start"]),
            end=datetime.fromisoformat(tested[-1]["oos_end"]),
        ),
        symbols=[], stocks=first["stocks"], subscriptions=[], equity=equity,
        exposure=exposure, fills=[], orders=0, rejected=0, final_positions=[],
        benchmark=first["benchmark"], benchmark_closes=bench, prices={}, plots={}, logs=[],
        warnings=[], bars=0, ticks=0, elapsed=0.0,
    )  # fmt: skip
    m = {k: _clean(v) for k, v in compute(result)["metrics"].items() if k in TRIAL_METRICS}
    # Trade statistics come from the windows (each started flat).
    oos = [f["oos_metrics"] for f in tested]
    trades = sum(x.get("trades") or 0 for x in oos)
    wins = sum((x.get("win_rate") or 0) * (x.get("trades") or 0) for x in oos)
    m["trades"] = trades
    m["win_rate"] = wins / trades if trades else None
    m["fees"] = sum(x.get("fees") or 0 for x in oos)
    for k in ("profit_factor", "expectancy"):
        m[k] = None
    is_cagr = [f["is_metrics"].get("cagr") for f in tested]
    oos_cagr = [f["oos_metrics"].get("cagr") for f in tested]
    efficiency = None
    if all(isinstance(x, float) for x in is_cagr + oos_cagr):
        mean_is = sum(is_cagr) / len(is_cagr)
        mean_oos = sum(oos_cagr) / len(oos_cagr)
        efficiency = mean_oos / mean_is if mean_is > 0 else None
    base_bench = bench[0][1] if bench else 0.0
    return {
        "metrics": m,
        "score": score(m, objective, 0),
        "efficiency": efficiency,
        "equity": downsample(equity),
        "benchmark_equity": downsample(
            [(ts, c * cash / base_bench) for ts, c in bench] if base_bench else []
        ),
        "benchmark": first["benchmark"],
    }


async def optimize(
    spec: OptimizeSpec,
    base_params: dict[str, Any],
    base: BacktestSettings,
    trials: TrialFn,
    *,
    concurrency: int = 1,
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Run the whole search and return the report (a JSON-ready dict)."""
    validate(spec)
    started = time.perf_counter()
    sets = combos(spec)
    wins = windows(base.start, base.end, spec.walk_forward)
    wf = spec.walk_forward is not None
    total = len(sets) * len(wins) + (len(wins) if wf else 0)
    done = 0
    sem = asyncio.Semaphore(max(1, concurrency))
    first_error: tuple[str, int | None] | None = None
    failed = 0

    def tick(label: str) -> None:
        nonlocal done
        done += 1
        if progress is not None:
            progress(done / total, label)

    async def one(job: TrialJob, label: str) -> dict[str, Any]:
        nonlocal first_error, failed
        async with sem:
            out = await trials(job)
        if out.get("error"):
            failed += 1
            if first_error is None:
                first_error = (out["error"], out.get("line"))
        tick(label)
        return out

    folds: list[dict[str, Any]] = []
    for w_i, w in enumerate(wins):
        where = f"window {w_i + 1}/{len(wins)}: " if wf else ""
        outs = await asyncio.gather(
            *(
                one(TrialJob({**base_params, **combo}, w.is_start, w.is_end), f"{where}searching")
                for combo in sets
            )
        )
        rows = []
        for combo, out in zip(sets, outs, strict=True):
            metrics = out.get("metrics") or {}
            rows.append(
                {
                    "params": combo,
                    "metrics": metrics,
                    "score": score(metrics, spec.objective, spec.min_trades) if metrics else None,
                    "error": _first_line(out.get("error")),
                }
            )
        ranked = _ranked(rows)
        best = ranked[0] if ranked and ranked[0]["score"] is not None else None
        fold: dict[str, Any] = {
            "is_start": w.is_start.isoformat(),
            "is_end": w.is_end.isoformat(),
            "oos_start": None if w.oos_start is None else w.oos_start.isoformat(),
            "oos_end": None if w.oos_end is None else w.oos_end.isoformat(),
            "trials": rows,
            "best_params": None if best is None else best["params"],
            "is_score": None if best is None else best["score"],
            "is_metrics": None if best is None else best["metrics"],
            "oos_metrics": None,
            "oos_score": None,
            "note": None,
        }
        if best is None:
            fold["note"] = (
                f"no parameter set made at least {spec.min_trades} trades in-sample"
                if any(r["metrics"] for r in rows)
                else "every parameter set failed"
            )
        if wf:
            if best is not None and w.oos_start is not None and w.oos_end is not None:
                job = TrialJob({**base_params, **best["params"]}, w.oos_start, w.oos_end, True)
                out = await one(job, f"{where}out-of-sample test")
                if out.get("error"):
                    fold["note"] = f"out-of-sample test failed: {_first_line(out['error'])}"
                else:
                    fold["oos_outcome"] = out
                    fold["oos_metrics"] = out["metrics"]
                    fold["oos_score"] = score(out["metrics"], spec.objective, 0)
            else:
                tick(f"{where}out-of-sample test skipped")
        folds.append(fold)

    if failed == done and first_error is not None:
        raise TrialsFailed(*first_error)

    oos = _oos_summary(folds, base, spec.objective) if wf else None
    for f in folds:
        f.pop("oos_outcome", None)
    report: dict[str, Any] = {
        "version": REPORT_VERSION,
        "kind": "optimize",
        "objective": spec.objective,
        "objective_label": OBJECTIVES[spec.objective],
        "spec": spec.to_dict(),
        "varied": list(spec.space),
        "base_params": base_params,
        "settings": {
            "start": base.start.isoformat(),
            "end": base.end.isoformat(),
            "cash": str(base.cash),
            "margin": base.margin,
            "spread_bps": base.spread_bps,
            "fill_model": base.fill_model,
            "extended_hours": base.extended_hours,
            "benchmark": base.benchmark,
            "warmup_bars": base.warmup_bars,
        },
        "folds": folds,
        "oos": oos,
        "warnings": _warnings(spec, folds, failed),
        "run": {
            "backtests": done,
            "failed": failed,
            "seconds": round(time.perf_counter() - started, 3),
            "workers": concurrency,
        },
    }
    if first_error is not None:
        report["first_error"] = {"message": first_error[0], "line": first_error[1]}
    return report


def _warnings(spec: OptimizeSpec, folds: list[dict[str, Any]], failed: int) -> list[str]:
    out = []
    n = trial_count(spec)
    if failed:
        out.append(f"{failed} backtest(s) failed; see the error column for the first line.")
    if spec.walk_forward is None:
        out.append(
            f"These results are in-sample: the best of {n} parameter sets on the same data it "
            "was picked on, so it looks better than it would going forward. Use walk-forward "
            "to check it on data the search did not see."
        )
    unranked = sum(1 for f in folds for t in f["trials"] if t["score"] is None and not t["error"])
    if unranked:
        out.append(
            f"{unranked} result(s) made fewer than {spec.min_trades} trades and are not ranked."
        )
    return out


def summary_of_optimization(report: dict[str, Any]) -> dict[str, Any]:
    """Headline numbers stored with the run (for the runs list)."""
    folds = report["folds"]
    out: dict[str, Any] = {
        "kind": "optimize",
        "objective": report["objective"],
        "backtests": report["run"]["backtests"],
        "walk_forward": report["oos"] is not None,
    }
    if report["oos"] is not None:
        m = report["oos"]["metrics"]
        out |= {
            "efficiency": report["oos"]["efficiency"],
            "best_params": folds[-1]["best_params"],
        }
    else:
        best = folds[0]["trials"] and _ranked(folds[0]["trials"])[0]
        m = best["metrics"] if best and best["score"] is not None else {}
        out |= {"best_params": best["params"] if m else None, "best_score": folds[0]["is_score"]}
    for k in ("total_return", "sharpe", "max_drawdown", "trades", "win_rate"):
        out[k] = m.get(k)
    return out
