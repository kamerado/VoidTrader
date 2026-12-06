"""Runs backtests requested through the API.

Each run executes in its own Python process (``python -m voidtrader.backtest.job <id>``):
a backtest is CPU-heavy for seconds or minutes and would otherwise slow the API down, and a
crashing or endless strategy can be stopped by killing its process without touching the
server. The process records progress and the result in the database; the report itself
is a JSON file under ``<data dir>/reports``. Tests use ``isolation="inline"`` (same
process, same in-memory database).

The strategy is the user's own Python code and runs with the server's permissions.
VoidTrader is a single-user, self-hosted app behind an API key; sandboxing bots properly
(separate users, resource limits) comes with live bots in Phase 6.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.backtest.data import BarCache
from voidtrader.backtest.engine import Backtester, BacktestSettings, Catalogue
from voidtrader.backtest.loader import describe_error, load_strategy_source
from voidtrader.backtest.models import BacktestRun, RunStatus
from voidtrader.backtest.optimize import (
    OptimizeError,
    OptimizeSpec,
    TrialsFailed,
    default_workers,
    inline_trials,
    optimize,
    pool_trials,
    summary_of_optimization,
    trial_count,
    validate,
    worker_pool,
)
from voidtrader.backtest.report import build_report, summary_of
from voidtrader.broker.config import BrokerConfig
from voidtrader.core.config import Settings
from voidtrader.marketdata.sources import SourceRegistry
from voidtrader.marketdata.types import Timeframe

log = logging.getLogger(__name__)

Isolation = Literal["process", "inline"]


def report_path(data_dir: Path, run_id: str) -> Path:
    return data_dir / "reports" / f"{run_id}.json"


def _now() -> datetime:
    return datetime.now(UTC)


def _day(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def backtest_settings(raw: dict[str, Any], broker: BrokerConfig) -> BacktestSettings:
    bench = raw.get("benchmark", "auto")
    return BacktestSettings(
        start=_day(raw["start"]),
        end=_day(raw["end"]),
        cash=Decimal(str(raw.get("cash", "100000"))),
        margin=bool(raw.get("margin", False)),
        spread_bps=float(raw.get("spread_bps", 2.0)),
        fill_model=str(raw.get("fill_model", "full")),
        extended_hours=bool(raw.get("extended_hours", False)),
        benchmark=None if bench in (None, "", "none") else str(bench),
        broker=broker,
        warmup_bars=int(raw.get("warmup_bars", 0)),
        initial_positions=tuple(
            (str(sym), Decimal(str(q)), Decimal(str(c)))
            for sym, q, c in raw.get("initial_positions") or []
        ),
    )


async def _update(
    maker: async_sessionmaker[AsyncSession], run_id: str, **fields: Any
) -> BacktestRun | None:
    async with maker() as s:
        run = await s.get(BacktestRun, run_id)
        if run is None:
            return None
        for k, v in fields.items():
            setattr(run, k, v)
        await s.commit()
        return run


async def _optimize(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    registry: SourceRegistry,
    run: BacktestRun,
    workers: int,
    on_progress: Callable[[float, str], None],
) -> dict[str, Any]:
    spec = OptimizeSpec.from_dict(run.spec or {})
    validate(spec)
    base = backtest_settings(run.settings, BrokerConfig.from_settings(settings))
    cat = await Catalogue.load(maker)
    cache = BarCache(settings.data_dir, registry)
    on_progress(0.0, "loading data")
    with contextlib.suppress(Exception):  # a broken strategy fails in the trials instead
        strategy = load_strategy_source(run.code, run.class_name)(**run.params)
        await Backtester(strategy, base, cache, catalogue=cat).prefetch()
    workers = min(default_workers(workers), trial_count(spec))
    if workers <= 1:
        trials = inline_trials(run.code, run.class_name, base, cache, cat)
        return await optimize(spec, dict(run.params), base, trials, progress=on_progress)
    pool = worker_pool(workers, run.code, run.class_name, base, cat, settings.data_dir)
    try:
        return await optimize(
            spec,
            dict(run.params),
            base,
            pool_trials(pool),
            concurrency=workers,
            progress=on_progress,
        )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


async def _replay(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    registry: SourceRegistry,
    run: BacktestRun,
    on_progress: Callable[[float, str], None],
) -> dict[str, Any]:
    """Backtest a live bot's period, then compare with what it really did."""
    from voidtrader.bots import consistency  # the bot side imports this module

    spec = run.spec or {}
    cls = load_strategy_source(run.code, run.class_name)
    base = backtest_settings(run.settings, BrokerConfig.from_settings(settings))
    bt = Backtester(
        cls(**run.params),
        base,
        BarCache(settings.data_dir, registry),
        refdata=maker,
        progress=lambda frac: on_progress(frac, "replaying"),
    )
    result = await bt.run()
    report = build_report(result)
    on_progress(1.0, "comparing with the live fills")
    finest = min((Timeframe(tf).seconds for _, tf in result.subscriptions), default=60)
    window = timedelta(seconds=max(finest, 60) + 120)
    async with maker() as s:
        live = await consistency.live_fills(s, spec["bot_id"], base.start, base.end)
        curve = await consistency.live_equity(s, spec["account_id"], base.start, base.end)
    replay = [
        {
            "order_id": f.order_id, "ts": f.ts, "symbol": f.symbol, "side": f.side,
            "qty": f.qty, "price": f.price, "commission": f.commission, "tag": f.tag,
        }
        for f in result.fills
    ]  # fmt: skip
    off = [(_day(a), _day(b)) for a, b in spec.get("gaps") or []]
    result_ = consistency.compare(
        live,
        replay,
        window=window,
        off=off,
        tolerance_bps=float(spec.get("tolerance_bps", consistency.DEFAULT_TOLERANCE_BPS)),
        spread_bps=base.spread_bps,
        marks=dict(bt.last),
        mult={sym: float(info.multiplier) for sym, info in bt.infos.items()},
    )
    report["consistency"] = result_ | {
        "bot_id": spec["bot_id"],
        "notes": spec.get("notes") or [],
        "gaps": spec.get("gaps") or [],
        "live_equity": consistency.downsample(curve),
        "initial_positions": run.settings.get("initial_positions") or [],
        "warmup_bars": base.warmup_bars,
    }
    return report


async def execute_run(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    registry: SourceRegistry,
    run_id: str,
    workers: int = 1,
) -> RunStatus:
    """Run one queued backtest or optimisation to completion, recording progress and the
    outcome. ``workers``: processes an optimisation may spread its backtests over."""
    async with maker() as s:
        run = await s.get(BacktestRun, run_id)
        if run is None or run.status is not RunStatus.QUEUED:
            return run.status if run else RunStatus.FAILED
        run.status, run.started_at, run.message = RunStatus.RUNNING, _now(), "loading data"
        run.progress = 0.0
        await s.commit()
        s.expunge(run)

    state: dict[str, Any] = {"progress": 0.0, "message": "replaying", "saved": None}

    def on_progress(frac: float, message: str = "replaying") -> None:
        state["progress"], state["message"] = frac, message

    async def saver() -> None:
        while True:
            await asyncio.sleep(1.0)
            now = (state["progress"], state["message"])
            if now != state["saved"]:
                state["saved"] = now
                await _update(maker, run_id, progress=now[0], message=now[1][:200])

    task = asyncio.create_task(saver())
    try:
        if run.kind == "optimize":
            report = await _optimize(maker, settings, registry, run, workers, on_progress)
            summary = summary_of_optimization(report)
        elif run.kind == "replay":
            report = await _replay(maker, settings, registry, run, on_progress)
            c = report["consistency"]
            summary = summary_of(report) | {
                "verdict": c["verdict"],
                "match_rate": c["summary"]["match_rate"],
                "live_orders": c["summary"]["live_orders"],
                "backtest_orders": c["summary"]["backtest_orders"],
            }
        else:
            cls = load_strategy_source(run.code, run.class_name)
            strategy = cls(**run.params)
            bt = Backtester(
                strategy,
                backtest_settings(run.settings, BrokerConfig.from_settings(settings)),
                BarCache(settings.data_dir, registry),
                refdata=maker,
                progress=on_progress,
            )
            report = build_report(await bt.run())
            summary = summary_of(report)
        path = report_path(settings.data_dir, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(report), encoding="utf-8")
        tmp.replace(path)
    except asyncio.CancelledError:
        await _update(
            maker, run_id, status=RunStatus.CANCELED, finished_at=_now(), message="canceled"
        )
        raise
    except Exception as exc:
        if isinstance(exc, TrialsFailed):
            message, line = f"every backtest failed; the first error:\n{exc.message}", exc.line
        elif isinstance(exc, OptimizeError):
            message, line = str(exc), None
        else:
            message, line = describe_error(exc)
        log.info("backtest %s failed: %s", run_id, message.splitlines()[0])
        await _update(
            maker,
            run_id,
            status=RunStatus.FAILED,
            error=message[:4000],
            error_line=line,
            finished_at=_now(),
            message=None,
        )
        return RunStatus.FAILED
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await _update(
        maker,
        run_id,
        status=RunStatus.DONE,
        progress=1.0,
        summary=summary,
        finished_at=_now(),
        message=None,
    )
    return RunStatus.DONE


def _kill(proc: asyncio.subprocess.Process) -> None:
    """Kill a job process and, on POSIX, the worker processes it started."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if sys.platform != "win32":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()


class BacktestRunner:
    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        settings: Settings,
        registry: SourceRegistry,
        isolation: Isolation = "process",
        max_concurrent: int = 2,
        on_finished: Callable[[str], None] | None = None,
    ) -> None:
        self.maker = maker
        self.settings = settings
        self.registry = registry
        self.isolation = isolation
        self.max_concurrent = max(1, max_concurrent)
        self.on_finished = on_finished
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.workers: list[asyncio.Task[None]] = []
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.inline: dict[str, asyncio.Task[RunStatus]] = {}

    async def start(self) -> None:
        """Recover after a restart: runs that were executing are lost, queued ones resume."""
        try:
            await self._recover()
        except DBAPIError as exc:  # tables not created yet (fresh test database)
            log.warning("backtest recovery skipped: %s", type(exc).__name__)
        self.workers = [asyncio.create_task(self._worker()) for _ in range(self.max_concurrent)]

    async def _recover(self) -> None:
        async with self.maker() as s:
            rows = (
                await s.execute(
                    select(BacktestRun)
                    .where(BacktestRun.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
                    .order_by(BacktestRun.created_at)
                )
            ).scalars()
            for run in rows:
                if run.status is RunStatus.RUNNING:
                    run.status, run.finished_at = RunStatus.FAILED, _now()
                    run.error = "interrupted: the server restarted while this backtest ran"
                else:
                    self.queue.put_nowait(run.id)
            await s.commit()

    async def stop(self) -> None:
        for w in self.workers:
            w.cancel()
        for task in self.inline.values():
            task.cancel()
        for proc in self.procs.values():
            _kill(proc)
        for w in self.workers:
            with contextlib.suppress(asyncio.CancelledError):
                await w

    def submit(self, run_id: str) -> None:
        self.queue.put_nowait(run_id)

    async def cancel(self, run_id: str) -> bool:
        """Stop a queued or running backtest. False if it had already finished."""
        async with self.maker() as s:
            run = await s.get(BacktestRun, run_id)
            if run is None or run.status.finished:
                return False
            if run.status is RunStatus.QUEUED:
                run.status, run.finished_at, run.message = RunStatus.CANCELED, _now(), "canceled"
                await s.commit()
                return True
        if (proc := self.procs.get(run_id)) is not None:
            _kill(proc)
        elif (task := self.inline.get(run_id)) is not None:
            task.cancel()
        await _update(
            self.maker, run_id, status=RunStatus.CANCELED, finished_at=_now(), message="canceled"
        )
        return True

    async def _worker(self) -> None:
        while True:
            run_id = await self.queue.get()
            try:
                if self.isolation == "inline":
                    task = asyncio.create_task(
                        execute_run(self.maker, self.settings, self.registry, run_id)
                    )
                    self.inline[run_id] = task
                    try:
                        await task
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            task.cancel()  # the runner itself is stopping
                            raise
                        # otherwise only the run was canceled (cancel()); keep working
                else:
                    await self._run_process(run_id)
            except Exception:
                log.exception("backtest %s crashed", run_id)
                await _update(
                    self.maker,
                    run_id,
                    status=RunStatus.FAILED,
                    error="the backtest crashed (see the server log)",
                    finished_at=_now(),
                )
            finally:
                self.inline.pop(run_id, None)
                self.procs.pop(run_id, None)
                if self.on_finished is not None:
                    self.on_finished(run_id)

    async def _run_process(self, run_id: str) -> None:
        async with self.maker() as s:
            run = await s.get(BacktestRun, run_id)
            if run is None or run.status is not RunStatus.QUEUED:
                return
        env = {
            **os.environ,
            "VT_DATABASE_URL": self.settings.database_url,
            "VT_DATA_DIR": str(Path(self.settings.data_dir).resolve()),
        }
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "voidtrader.backtest.job",
            run_id,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            # Its own process group, so canceling also stops an optimisation's workers.
            start_new_session=sys.platform != "win32",
        )
        self.procs[run_id] = proc
        _, err = await proc.communicate()
        if proc.returncode != 0:
            async with self.maker() as s:
                run = await s.get(BacktestRun, run_id)
                if run is not None and not run.status.finished:
                    tail = err.decode(errors="replace").strip().splitlines()[-8:]
                    run.status, run.finished_at = RunStatus.FAILED, _now()
                    run.error = "the backtest process stopped unexpectedly\n" + "\n".join(tail)
                    await s.commit()
        log.info(
            "backtest %s finished in %.1fs (exit %s)",
            run_id,
            time.monotonic() - started,
            proc.returncode,
        )
