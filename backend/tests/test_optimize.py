"""Optimisation and walk-forward analysis (Phase 5c), and the new example strategies."""

from __future__ import annotations

import itertools
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeSource, fake_registry
from tests.test_backtest import NOW, WalkSource
from tests.test_backtest_api import BOT, BROKEN, BROKEN_LINE, make_strategy, wait_done
from voidtrader.backtest.data import BarCache
from voidtrader.backtest.engine import Backtester, BacktestSettings, Catalogue
from voidtrader.backtest.loader import load_strategy
from voidtrader.backtest.optimize import (
    OptimizeError,
    OptimizeSpec,
    TrialsFailed,
    WalkForward,
    combos,
    inline_trials,
    optimize,
    pool_trials,
    score,
    summary_of_optimization,
    validate,
    windows,
    worker_pool,
)
from voidtrader.core.clock import SimClock
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.marketdata.sources import SourceRegistry
from voidtrader.marketdata.types import Timeframe
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

EXAMPLES = Path(__file__).resolve().parents[1] / "voidtrader" / "sdk" / "examples"


def day(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


async def catalogue() -> Catalogue:
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = make_sessionmaker(engine)
        async with maker() as s:
            await seed(s, "fixture")
        return await Catalogue.load(maker)
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------- the spec


def test_grid_and_random_combos() -> None:
    space = {"a": [1, 2, 3], "b": [True, False]}
    grid = combos(OptimizeSpec(space))
    assert len(grid) == 6 and grid[0] == {"a": 1, "b": True} and grid[-1] == {"a": 3, "b": False}
    rnd = OptimizeSpec(space, method="random", samples=4, seed=7)
    picked = combos(rnd)
    assert len(picked) == 4 and picked == combos(rnd)  # reproducible
    assert all(p in grid for p in picked) and len({repr(p) for p in picked}) == 4
    assert len(combos(OptimizeSpec(space, method="random", samples=99))) == 6


def test_validation() -> None:
    with pytest.raises(OptimizeError, match="at least one parameter"):
        validate(OptimizeSpec({}))
    with pytest.raises(OptimizeError, match="too many"):
        validate(OptimizeSpec({"a": list(range(30)), "b": list(range(30))}))
    validate(OptimizeSpec({"a": list(range(30)), "b": list(range(30))}, "random", samples=100))
    with pytest.raises(OptimizeError, match="repeat"):
        validate(OptimizeSpec({"a": [1, 1]}))
    with pytest.raises(OptimizeError, match="objective"):
        validate(OptimizeSpec({"a": [1]}, objective="luck"))
    with pytest.raises(OptimizeError, match="backtests"):
        validate(OptimizeSpec({"a": list(range(300))}, walk_forward=WalkForward(folds=10)))


def test_walk_forward_windows() -> None:
    start, end = day("2025-01-01"), day("2025-01-01") + (day("2025-01-31") - day("2025-01-01"))
    rolling = windows(day("2024-01-01"), day("2025-01-01"), WalkForward(folds=4, ratio=2))
    assert len(rolling) == 4
    assert rolling[0].is_start == day("2024-01-01") and rolling[-1].oos_end == day("2025-01-01")
    for a, b in itertools.pairwise(rolling):
        assert a.oos_end == b.oos_start  # out-of-sample windows follow one another
        assert b.is_start > a.is_start  # rolling: the in-sample window moves forward
    for w in rolling:
        assert w.is_end == w.oos_start and w.oos_start is not None and w.oos_end is not None
        assert abs((w.is_end - w.is_start) / (w.oos_end - w.oos_start) - 2) < 0.1
    anchored = windows(day("2024-01-01"), day("2025-01-01"), WalkForward(4, 2, anchored=True))
    assert {w.is_start for w in anchored} == {day("2024-01-01")}
    assert windows(start, end, None)[0].oos_start is None
    with pytest.raises(OptimizeError, match="too short"):
        windows(start, end, WalkForward(folds=6, ratio=3))


def test_score_needs_enough_trades() -> None:
    assert score({"trades": 10, "sharpe": 1.5}, "sharpe", 5) == 1.5
    assert score({"trades": 2, "sharpe": 9.0}, "sharpe", 5) is None
    assert score({"trades": 10, "sharpe": None}, "sharpe", 0) is None
    assert score({"trades": 10, "max_drawdown": -0.1}, "max_drawdown", 0) == -0.1


# --------------------------------------------------------------------------- the search


def _write_bot(tmp_path: Path, code: str = BOT) -> str:
    (tmp_path / "bot.py").write_text(code, encoding="utf-8")
    return code


async def _optimize(
    tmp_path: Path, spec: OptimizeSpec, code: str = BOT, **kw: Any
) -> tuple[dict[str, Any], list[float]]:
    cache = BarCache(tmp_path, SourceRegistry([WalkSource()]), SimClock(NOW))
    base = BacktestSettings(
        start=kw.pop("start", day("2026-10-01")), end=kw.pop("end", day("2026-10-29")),
        benchmark="auto",
    )  # fmt: skip
    seen: list[float] = []
    report = await optimize(
        spec,
        {"size": 0.2},
        base,
        inline_trials(code, "Flip", base, cache, await catalogue()),
        progress=lambda frac, _msg: seen.append(frac),
    )
    return report, seen


async def test_full_period_optimisation(tmp_path) -> None:
    spec = OptimizeSpec({"hold": [2, 5, 9]}, objective="total_return", min_trades=1)
    report, seen = await _optimize(tmp_path, spec)
    assert seen[-1] == 1.0 and len(seen) == 3
    (fold,) = report["folds"]
    assert fold["oos_start"] is None and report["oos"] is None
    trials = fold["trials"]
    assert [t["params"] for t in trials] == [{"hold": 2}, {"hold": 5}, {"hold": 9}]
    best = max(trials, key=lambda t: t["score"])
    assert fold["best_params"] == best["params"] and fold["is_score"] == best["score"]
    assert all(t["metrics"]["trades"] > 0 for t in trials)
    assert any("in-sample" in w for w in report["warnings"])
    summary = summary_of_optimization(report)
    assert summary["best_params"] == best["params"]
    assert summary["total_return"] == best["metrics"]["total_return"]


async def test_walk_forward(tmp_path) -> None:
    spec = OptimizeSpec(
        {"hold": [2, 4, 8]}, min_trades=1, walk_forward=WalkForward(folds=3, ratio=2)
    )
    report, seen = await _optimize(tmp_path, spec)
    assert seen[-1] == 1.0 and len(seen) == 3 * 3 + 3
    folds = report["folds"]
    assert len(folds) == 3
    for f in folds:
        assert f["best_params"]["hold"] in (2, 4, 8)
        assert f["oos_metrics"]["trades"] >= 0 and f["is_metrics"]["trades"] > 0
        assert f["is_end"] == f["oos_start"]
    oos = report["oos"]
    assert oos["equity"][0][0].startswith(folds[0]["oos_start"][:10])
    assert oos["benchmark"] == "BTC-USD" and oos["benchmark_equity"]
    # The stitched curve chains the windows: its return compounds theirs.
    chained = 1.0
    for f in folds:
        chained *= 1 + f["oos_metrics"]["total_return"]
    assert oos["metrics"]["total_return"] == pytest.approx(chained - 1, abs=1e-9)
    assert oos["metrics"]["trades"] == sum(f["oos_metrics"]["trades"] for f in folds)
    summary = summary_of_optimization(report)
    assert summary["walk_forward"] and summary["best_params"] == folds[-1]["best_params"]


async def test_too_few_trades_are_not_ranked(tmp_path) -> None:
    spec = OptimizeSpec({"hold": [2, 3]}, min_trades=10_000, walk_forward=WalkForward(2, 2))
    report, _ = await _optimize(tmp_path, spec)
    for f in report["folds"]:
        assert f["best_params"] is None and "at least 10000 trades" in f["note"]
        assert f["oos_metrics"] is None
    assert report["oos"] is None


async def test_every_trial_failing_raises_the_first_error(tmp_path) -> None:
    with pytest.raises(TrialsFailed) as err:
        await _optimize(tmp_path, OptimizeSpec({"hold": [2, 3]}), code=BROKEN)
    assert err.value.line == BROKEN_LINE and "ZeroDivisionError" in err.value.message


async def test_some_trials_failing_is_reported(tmp_path) -> None:
    code = BOT.replace(
        "        self.n = 0\n",
        "        self.n = 0\n        if self.hold == 3:\n            raise ValueError('no 3s')\n",
    )
    report, _ = await _optimize(tmp_path, OptimizeSpec({"hold": [2, 3]}, min_trades=1), code)
    by_hold = {t["params"]["hold"]: t for t in report["folds"][0]["trials"]}
    assert by_hold[3]["error"] == "ValueError: no 3s" and by_hold[3]["score"] is None
    assert by_hold[2]["score"] is not None and report["run"]["failed"] == 1


async def test_trials_in_worker_processes(tmp_path, monkeypatch) -> None:
    """The real path: trials in a process pool reading bars cached on disk."""
    cache = BarCache(tmp_path, fake_registry(FakeSource()), SimClock(NOW))
    start, end = day("2026-10-01"), day("2026-10-15")
    await cache.load("BTC-USD", "COINBASE", Timeframe.H1, start, end)
    # Workers build the live registry (Coinbase): the cache files must carry its name.
    (tmp_path / "bars" / "fake").rename(tmp_path / "bars" / "coinbase")
    monkeypatch.setenv("VT_API_KEY", "k")
    monkeypatch.setenv("VT_REDIS_URL", "")
    base = BacktestSettings(start=start, end=end, benchmark=None)
    pool = worker_pool(2, BOT, "Flip", base, await catalogue(), tmp_path)
    try:
        report = await optimize(
            OptimizeSpec({"hold": [2, 3, 4, 5]}, min_trades=1),
            {},
            base,
            pool_trials(pool),
            concurrency=2,
        )
    finally:
        pool.shutdown()
        os.environ.pop("VT_DATA_DIR", None)
    trials = report["folds"][0]["trials"]
    assert [t["error"] for t in trials] == [None] * 4
    assert all(t["metrics"]["trades"] > 0 for t in trials)
    assert report["run"]["workers"] == 2


# --------------------------------------------------------------------------- API


def _opt(strategy_id: str, **kw: Any) -> dict[str, Any]:
    return {
        "strategy_id": strategy_id, "start": "2026-10-01", "end": "2026-11-01",
        "params": {"size": 0.3}, "space": {"hold": [2, 4]}, "min_trades": 1, **kw,
    }  # fmt: skip


async def test_optimisation_through_the_api(client) -> None:
    s = await make_strategy(client)
    body = _opt(s["id"], walk_forward={"folds": 2, "ratio": 2})
    r = await client.post("/api/v1/optimizations", json=body)
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["kind"] == "optimize" and created["spec"]["space"] == {"hold": [2, 4]}
    assert created["params"] == {"size": 0.3}
    run = await wait_done(client, created["id"], timeout=60)
    assert run["status"] == "done", run["error"]
    assert run["summary"]["kind"] == "optimize" and run["summary"]["backtests"] == 2 * 2 + 2
    rep = (await client.get(f"/api/v1/backtests/{run['id']}/report")).json()
    assert rep["kind"] == "optimize" and len(rep["folds"]) == 2 and rep["oos"]["equity"]
    listed = (await client.get("/api/v1/backtests", params={"strategy_id": s["id"]})).json()
    assert [x["kind"] for x in listed] == ["optimize"]


async def test_optimisation_validation(client) -> None:
    s = await make_strategy(client)
    url = "/api/v1/optimizations"
    cases = [
        (_opt(s["id"], space={"nope": [1]}), "unknown parameter"),
        (_opt(s["id"], space={"hold": ["x"]}), "not a valid int"),
        (_opt(s["id"], space={"hold": [1.5]}), "not a valid int"),
        (_opt(s["id"], space={"hold": list(range(1, 200)), "size": [0.1, 0.2, 0.3]}), "too many"),
        (_opt(s["id"], objective="luck"), "unknown objective"),
        (_opt(s["id"], walk_forward={"folds": 8, "ratio": 3}), "too short"),
        (_opt(s["id"], space={}), "space"),
    ]
    for body, expected in cases:
        r = await client.post(url, json=body)
        assert r.status_code == 422 and expected in r.text, (body, r.text)
    r = await client.post(url, json=_opt(s["id"], space={"hold": [2.0, 3]}))
    assert r.status_code == 201 and r.json()["spec"]["space"]["hold"] == [2, 3]


async def test_failed_optimisation_points_at_the_line(client) -> None:
    s = await make_strategy(client, BROKEN)
    r = await client.post("/api/v1/optimizations", json=_opt(s["id"]))
    run = await wait_done(client, r.json()["id"], timeout=60)
    assert run["status"] == "failed" and run["error_line"] == BROKEN_LINE
    assert run["error"].startswith("every backtest failed")


# --------------------------------------------------------------------------- examples


@pytest.mark.parametrize(
    "file, params, start, end, margin",
    [
        ("opening_range.py", {"symbol": "AAPL"}, "2026-10-05", "2026-10-24", False),
        ("opening_range.py", {"allow_short": True}, "2026-10-05", "2026-10-24", True),
        ("pairs.py", {"lookback": 20, "entry_z": 1.0}, "2026-01-01", "2026-11-01", True),
        ("dca.py", {"frequency": "weekly"}, "2026-06-01", "2026-11-01", False),
        ("dca.py", {"frequency": "monthly", "amount": 5000}, "2026-01-01", "2026-11-01", False),
        ("grid.py", {"spacing": 2.0}, "2026-09-01", "2026-11-01", False),
        ("rebalance.py", {"band": 0.5}, "2026-01-01", "2026-11-01", False),
        (
            "rebalance.py",
            {"targets": "BTC-USD:50, ETH-USD:40", "frequency": "weekly"},
            "2026-06-01",
            "2026-11-01",
            False,
        ),
        (
            "twap.py",
            {"amount": 20_000, "slices": 6, "duration_minutes": 30},
            "2026-10-05",
            "2026-10-06",
            False,
        ),
        (
            "twap.py",
            {"symbol": "AAPL", "side": "sell", "quantity": 10, "start_at": "10:00"},
            "2026-10-05",
            "2026-10-07",
            True,
        ),  # selling short needs a margin account
    ],
)
async def test_examples_run_and_trade(
    tmp_path, file: str, params: dict[str, Any], start: str, end: str, margin: bool
) -> None:
    cls = load_strategy(EXAMPLES / file)
    cache = BarCache(tmp_path, SourceRegistry([WalkSource()]), SimClock(NOW))
    settings = BacktestSettings(start=day(start), end=day(end), margin=margin, benchmark=None)
    bt = Backtester(cls(**params), settings, cache)
    result = await bt.run()
    assert result.fills, f"{file} never traded"
    assert not [msg for _, lvl, msg in result.logs if lvl == "ERROR"]
    if file == "dca.py":
        assert {f.side for f in result.fills} == {"buy"}
    if file == "pairs.py":
        assert {f.symbol for f in result.fills} == {"KO", "PEP"}
    if file == "rebalance.py":  # several symbols, near their targets at the end
        held = {p.symbol: p.market_value for p in result.final_positions}
        assert len(held) >= 2
        equity = result.equity[-1][1]
        for sym, w in bt.strategy.weights.items():  # type: ignore[attr-defined]
            assert abs(held.get(sym, 0) / equity - w) < 0.15, (sym, held, equity)
    if file == "twap.py":
        if "quantity" in params:  # whole shares: slices smaller than one catch up later
            assert sum(f.qty for f in result.fills) == params["quantity"]
        else:
            assert len(result.fills) >= params["slices"] - 1
        assert any("TWAP done" in msg for _, _, msg in result.logs), result.logs[-3:]
    if file == "opening_range.py":  # flat every night
        assert not result.final_positions or result.final_positions[0].qty == 0


def test_every_preset_makes_a_valid_strategy() -> None:
    from voidtrader.backtest.introspect import inspect_code

    seen = 0
    for path in sorted(EXAMPLES.glob("*.py")):
        if path.name.startswith("_"):
            continue
        info = inspect_code(path.read_text(encoding="utf-8"))
        cls = load_strategy(path)
        declared = {p.name for p in info.classes[0].params}
        raw = getattr(cls, "presets", {})
        for preset in info.classes[0].presets:
            assert preset.params == raw[preset.name], (path.name, preset.name)  # nothing dropped
            assert set(preset.params) <= declared
            cls(**preset.params)  # names and types accepted
            seen += 1
    assert seen >= 20


@pytest.mark.parametrize(
    "file, params, symbols",
    [
        ("trend_filter.py", {"sma": 20, "band": 0.0, "safe": "TLT"}, {"SPY", "TLT"}),
        ("trend_filter.py", {"symbol": "BTC-USD", "sma": 20, "band": 2.0}, {"BTC-USD"}),
        (
            "dual_momentum.py",
            {"risky": "SPY, QQQ", "safe": "TLT", "cash": "", "lookback": 20},
            {"SPY", "QQQ", "TLT"},
        ),
        (
            "momentum_rotation.py",
            {"universe": "SPY, QQQ, IWM, GLD, TLT", "lookback": 20, "trend_sma": 0},
            {"SPY", "QQQ", "IWM", "GLD", "TLT"},
        ),
        ("rsi2_pullback.py", {"trend_sma": 0, "entry": 30.0}, {"SPY"}),
        ("donchian_breakout.py", {"entry": 20, "exit": 10, "stop_atr": 2.0}, {"BTC-USD"}),
    ],
)
async def test_daily_examples_trade_from_the_first_day(
    tmp_path, file: str, params: dict[str, Any], symbols: set[str]
) -> None:
    """Daily strategies with long look-backs: with a warm-up they trade from the start, buy
    only what they may (all of it in cash accounts) and never hold more than allowed."""
    cls = load_strategy(EXAMPLES / file)
    cache = BarCache(tmp_path, SourceRegistry([WalkSource()]), SimClock(NOW))
    start, end = day("2026-03-01"), day("2026-11-01")
    settings = BacktestSettings(start=start, end=end, benchmark=None, warmup_bars=60)
    bt = Backtester(cls(**params), settings, cache)
    result = await bt.run()
    assert result.fills, f"{file} never traded"
    errors = [msg for _, lvl, msg in result.logs if lvl in ("ERROR", "WARNING")]
    assert not errors, errors[:3]  # no rejected orders, no waiting for history
    assert {f.symbol for f in result.fills} <= symbols
    assert result.fills[0].ts - start < timedelta(days=45)
    held = [p for p in result.final_positions if p.qty]
    assert all(p.qty > 0 for p in held)
    top = params.get("top", 2) if file == "momentum_rotation.py" else 1
    assert len(held) <= top, held
