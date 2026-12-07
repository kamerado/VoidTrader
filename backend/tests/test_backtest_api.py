"""Strategies and backtest runs through the API (Phase 5b), plus the runner itself."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fakes import FakeSource, fake_registry
from voidtrader.backtest.data import BarCache
from voidtrader.backtest.introspect import inspect_code
from voidtrader.backtest.models import BacktestRun, RunStatus, StrategyCode
from voidtrader.backtest.runner import BacktestRunner, report_path
from voidtrader.core.clock import SimClock
from voidtrader.core.config import Settings
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.marketdata.types import Timeframe
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

BOT = '''"""Test bot."""
from voidtrader.sdk import Bar, Strategy


class Flip(Strategy):
    symbol: str = "BTC-USD"
    timeframe: str = "1h"
    #: Bars to hold each position.
    hold: int = 3
    size: float = 0.5  # coins per trade

    def initialize(self):
        self.add_instrument(self.symbol)
        self.subscribe_bars(self.symbol, self.timeframe)
        self.n = 0

    def on_bar(self, bar: Bar):
        self.n += 1
        self.plot("n", self.n)
        if self.n % (2 * self.hold) == 1:
            self.orders.buy(self.symbol, self.size)
        elif self.n % (2 * self.hold) == 1 + self.hold:
            self.orders.close_position(self.symbol)
'''

BROKEN = BOT.replace("        self.n += 1\n", "        self.n += 1\n        x = 1 / 0\n")
BROKEN_LINE = BROKEN.splitlines().index("        x = 1 / 0") + 1

RUN = {"start": "2026-11-02", "end": "2026-11-06", "params": {"hold": 2}}


async def make_strategy(client, code: str = BOT, name: str = "flip") -> dict:
    r = await client.post("/api/v1/strategies", json={"name": name, "code": code})
    assert r.status_code == 201, r.text
    return r.json()


async def wait_done(client, run_id: str, timeout: float = 30) -> dict:
    for _ in range(int(timeout * 20)):
        r = await client.get(f"/api/v1/backtests/{run_id}")
        run = r.json()
        if run["status"] in ("done", "failed", "canceled"):
            return run
        await asyncio.sleep(0.05)
    raise AssertionError(f"backtest still {run['status']}")


# --------------------------------------------------------------------------- introspection


def test_inspect_params_help_and_inheritance() -> None:
    code = (
        BOT + "\n\nclass Slow(Flip):\n    hold: int = 10\n    _hidden: int = 1\n    x: list = 3\n"
    )
    info = inspect_code(code)
    assert info.error is None
    flip, slow = info.classes
    assert flip.doc is None and flip.name == "Flip"
    params = {p.name: p for p in flip.params}
    assert [p.name for p in flip.params] == ["symbol", "timeframe", "hold", "size"]
    assert params["hold"].help == "Bars to hold each position." and params["hold"].type == "int"
    assert params["size"].help == "coins per trade" and params["size"].default == 0.5
    assert {p.name: p.default for p in slow.params}["hold"] == 10
    assert "_hidden" not in {p.name for p in slow.params}


def test_inspect_presets() -> None:
    extra = """
    presets = {
        "Fast": {"hold": 2, "size": 1},
        "Odd": {"hold": "x", "nope": 1, "size": True},
        "Not a dict": 3,
    }


class Slow(Flip):
    hold: int = 10


class Own(Flip):
    presets: ClassVar[dict] = {"Mine": {"symbol": "ETH-USD"}}
"""
    flip, slow, own = inspect_code(BOT + extra).classes
    # An int for a float parameter is fine; wrong types and unknown names are dropped.
    assert [(p.name, p.params) for p in flip.presets] == [
        ("Fast", {"hold": 2, "size": 1.0}),
        ("Odd", {}),
    ]
    assert isinstance(flip.presets[0].params["size"], float)
    assert [p.name for p in slow.presets] == ["Fast", "Odd"]  # inherited
    assert [(p.name, p.params) for p in own.presets] == [("Mine", {"symbol": "ETH-USD"})]
    assert inspect_code(BOT).classes[0].presets == []
    assert inspect_code(BOT + "\n    presets = make()\n").classes[0].presets == []


def test_inspect_errors() -> None:
    err = inspect_code("class A(Strategy):\n    def f(:\n").error
    assert err is not None and err.line == 2
    assert inspect_code("x = 1\n").error.message.startswith("no Strategy subclass")  # type: ignore[union-attr]


# --------------------------------------------------------------------------- strategies


async def test_templates_and_crud(client) -> None:
    r = await client.get("/api/v1/strategy-templates")
    ids = [t["id"] for t in r.json()]
    assert ids[0] == "blank" and {"sma_cross", "rsi_reversion"} <= set(ids)
    for t in r.json():
        assert inspect_code(t["code"]).classes, t["id"]

    s = await make_strategy(client)
    assert s["info"]["classes"][0]["name"] == "Flip"
    r = await client.patch(
        f"/api/v1/strategies/{s['id']}", json={"name": "renamed", "code": "x = ("}
    )
    assert r.json()["name"] == "renamed" and r.json()["info"]["error"]["line"] == 1
    assert [x["name"] for x in (await client.get("/api/v1/strategies")).json()] == ["renamed"]
    r = await client.post("/api/v1/strategies/inspect", json={"code": BOT})
    assert r.json()["classes"][0]["params"][2]["default"] == 3
    assert (await client.delete(f"/api/v1/strategies/{s['id']}")).status_code == 204
    assert (await client.get(f"/api/v1/strategies/{s['id']}")).status_code == 404


# --------------------------------------------------------------------------- backtests


async def test_backtest_warm_up(client) -> None:
    """The strategy sees ``warmup_bars`` of history before the start, like a live bot."""
    s = await make_strategy(client)
    r = await client.post(
        "/api/v1/backtests", json={"strategy_id": s["id"], **RUN, "warmup_bars": 30}
    )
    assert r.status_code == 201, r.text
    assert r.json()["settings"]["warmup_bars"] == 30
    run = await wait_done(client, r.json()["id"])
    assert run["status"] == "done", run["error"]
    rep = (await client.get(f"/api/v1/backtests/{run['id']}/report")).json()
    assert rep["plots"]["n"][0][1] == 31  # 30 bars seen before the first one plotted
    bad = await client.post(
        "/api/v1/backtests", json={"strategy_id": s["id"], **RUN, "warmup_bars": 9000}
    )
    assert bad.status_code == 422


async def test_backtest_runs_and_reports(client) -> None:
    s = await make_strategy(client)
    r = await client.post("/api/v1/backtests", json={"strategy_id": s["id"], **RUN})
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["status"] == "queued" and created["class_name"] == "Flip"
    assert created["code"] == BOT
    run = await wait_done(client, created["id"])
    assert run["status"] == "done", run["error"]
    assert run["progress"] == 1 and run["summary"]["trades"] > 0

    # The run keeps its copy of the code: editing the strategy doesn't change it.
    await client.patch(f"/api/v1/strategies/{s['id']}", json={"code": BOT + "\n# edited\n"})
    assert (await client.get(f"/api/v1/backtests/{run['id']}")).json()["code"] == BOT

    rep = (await client.get(f"/api/v1/backtests/{run['id']}/report")).json()
    assert rep["params"]["hold"] == 2 and rep["symbols"] == ["BTC-USD"]
    assert rep["prices"]["BTC-USD"][0][0].startswith("2026-11-02T00:00")
    assert len(rep["prices"]["BTC-USD"]) == 4 * 24 and rep["plots"]["n"]
    assert rep["metrics"]["trades"] == run["summary"]["trades"]

    listed = (await client.get("/api/v1/backtests", params={"strategy_id": s["id"]})).json()
    assert [x["id"] for x in listed] == [run["id"]]
    assert (await client.post(f"/api/v1/backtests/{run['id']}/cancel")).status_code == 409

    path = report_path(client.app.state.settings.data_dir, run["id"])
    assert path.exists()
    assert (await client.delete(f"/api/v1/backtests/{run['id']}")).status_code == 204
    assert not path.exists()
    assert (await client.get(f"/api/v1/backtests/{run['id']}/report")).status_code == 404


async def test_failed_run_points_at_the_line(client) -> None:
    s = await make_strategy(client, BROKEN)
    r = await client.post("/api/v1/backtests", json={"strategy_id": s["id"], **RUN})
    run = await wait_done(client, r.json()["id"])
    assert run["status"] == "failed"
    assert run["error"].startswith("ZeroDivisionError") and "in on_bar" in run["error"]
    assert run["error_line"] == BROKEN_LINE
    assert (await client.get(f"/api/v1/backtests/{run['id']}/report")).status_code == 404


async def test_backtest_validation(client) -> None:
    s = await make_strategy(client, BOT + "\n\nclass Other(Flip):\n    pass\n")
    url = "/api/v1/backtests"
    r = await client.post(url, json={"strategy_id": s["id"], **RUN})
    assert r.status_code == 422 and "choose a strategy class" in r.text
    r = await client.post(url, json={"strategy_id": s["id"], **RUN, "class_name": "Other",
                                     "params": {"nope": 1}})  # fmt: skip
    assert r.status_code == 422 and "nope" in r.text
    bad = {**RUN, "end": "2026-11-01"}
    r = await client.post(url, json={"strategy_id": s["id"], "class_name": "Flip", **bad})
    assert r.status_code == 422
    r = await client.post(url, json={"strategy_id": "missing", **RUN})
    assert r.status_code == 404


async def test_cancel_a_running_backtest(client) -> None:
    s = await make_strategy(client, BOT.replace('"1h"', '"1m"'))
    long_run = {**RUN, "start": "2026-10-01", "end": "2026-11-01"}  # ~45k one-minute bars
    r = await client.post("/api/v1/backtests", json={"strategy_id": s["id"], **long_run})
    run_id = r.json()["id"]
    for _ in range(400):
        if (await client.get(f"/api/v1/backtests/{run_id}")).json()["status"] == "running":
            break
        await asyncio.sleep(0.01)
    r = await client.post(f"/api/v1/backtests/{run_id}/cancel")
    assert r.status_code == 200
    run = await wait_done(client, run_id)
    assert run["status"] == "canceled"


# --------------------------------------------------------------------------- runner


async def _file_db(tmp_path: Path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'vt.db').as_posix()}"
    engine = make_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = make_sessionmaker(engine)
    async with maker() as s:
        await seed(s, "fixture")
    return url, engine, maker


def _run_row(strategy: StrategyCode, status: RunStatus = RunStatus.QUEUED) -> BacktestRun:
    return BacktestRun(
        strategy_id=strategy.id, strategy_name=strategy.name, class_name="Flip", code=BOT,
        params={"hold": 2}, settings={"start": "2026-10-05", "end": "2026-10-08",
                                      "benchmark": "auto"},
        status=status,
    )  # fmt: skip


async def test_runner_recovers_after_restart(tmp_path, settings) -> None:
    _url, engine, maker = await _file_db(tmp_path)
    try:
        async with maker() as s:
            strat = StrategyCode(name="flip", code=BOT)
            s.add(strat)
            await s.flush()
            lost, waiting = _run_row(strat, RunStatus.RUNNING), _run_row(strat)
            s.add_all([lost, waiting])
            await s.commit()
        done: list[str] = []
        runner = BacktestRunner(maker, settings, fake_registry(FakeSource()), "inline",
                                on_finished=done.append)  # fmt: skip
        await runner.start()
        for _ in range(600):
            if done:
                break
            await asyncio.sleep(0.05)
        await runner.stop()
        async with maker() as s:
            lost_now = await s.get(BacktestRun, lost.id)
            waiting_now = await s.get(BacktestRun, waiting.id)
        assert lost_now.status is RunStatus.FAILED and "restarted" in lost_now.error
        assert waiting_now.status is RunStatus.DONE
    finally:
        await engine.dispose()


async def test_backtest_in_a_separate_process(tmp_path, monkeypatch) -> None:
    """The real path: ``python -m voidtrader.backtest.job`` with a file database. History
    is pre-cached so the child process never needs the network."""
    url, engine, maker = await _file_db(tmp_path)
    try:
        cache = BarCache(
            tmp_path, fake_registry(FakeSource()), SimClock(datetime(2027, 1, 1, tzinfo=UTC))
        )
        await cache.load("BTC-USD", "COINBASE", Timeframe.H1, datetime(2026, 10, 1, tzinfo=UTC),
                         datetime(2026, 10, 31, tzinfo=UTC))  # fmt: skip
        # The child's live registry would be Coinbase; the cache file must match its name.
        src = tmp_path / "bars" / "fake"
        src.rename(tmp_path / "bars" / "coinbase")
        async with maker() as s:
            strat = StrategyCode(name="flip", code=BOT)
            s.add(strat)
            await s.flush()
            run = _run_row(strat)
            run.settings = {**run.settings, "benchmark": "none"}  # no daily bars cached
            s.add(run)
            await s.commit()
        monkeypatch.setenv("VT_API_KEY", "k")
        monkeypatch.setenv("VT_REDIS_URL", "")
        monkeypatch.delenv("VT_ALPACA_KEY_ID", raising=False)
        settings = Settings(api_key="k", database_url=url, redis_url="", data_dir=tmp_path)
        runner = BacktestRunner(maker, settings, fake_registry(FakeSource()), "process")
        await runner._run_process(run.id)
        async with maker() as s:
            got = await s.get(BacktestRun, run.id)
        assert got.status is RunStatus.DONE, got.error
        assert got.summary["trades"] > 0 and report_path(tmp_path, run.id).exists()
        assert got.started_at is not None and got.finished_at - got.started_at < timedelta(
            minutes=1
        )
    finally:
        await engine.dispose()
        os.environ.pop("VT_DATA_DIR", None)


@pytest.mark.parametrize("bench, expected", [("spy", "SPY"), ("auto", "auto"), ("None", "none")])
def test_benchmark_normalised(bench: str, expected: str) -> None:
    from voidtrader.api.routes_backtest import _benchmark

    assert _benchmark(bench) == expected
