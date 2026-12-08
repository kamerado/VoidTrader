"""Strategies (code edited in the browser) and backtest runs."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from voidtrader.api.deps import CurrentUser, SessionDep, require_api_key
from voidtrader.auth import service as auth
from voidtrader.auth.models import User
from voidtrader.backtest.introspect import ParamInfo, inspect_code
from voidtrader.backtest.models import BacktestRun, RunStatus, StrategyCode
from voidtrader.backtest.optimize import (
    MAX_FOLDS,
    MAX_TRIALS,
    OptimizeError,
    OptimizeSpec,
    WalkForward,
    validate,
    windows,
)
from voidtrader.backtest.runner import BacktestRunner, report_path

router = APIRouter(dependencies=[Depends(require_api_key)], tags=["backtests"])

EXAMPLES = Path(__file__).resolve().parents[1] / "sdk" / "examples"
MAX_CODE = 200_000


# --------------------------------------------------------------------------- schemas


class StrategyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    code: str = Field(max_length=MAX_CODE)


class StrategyPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    code: str | None = Field(default=None, max_length=MAX_CODE)


class StrategyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    code: str
    created_at: datetime
    updated_at: datetime
    info: dict[str, Any] = {}


class StrategyListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    updated_at: datetime


class TemplateOut(BaseModel):
    id: str
    name: str
    description: str
    code: str


class InspectIn(BaseModel):
    code: str = Field(max_length=MAX_CODE)


class BacktestIn(BaseModel):
    strategy_id: str
    class_name: str | None = None
    params: dict[str, Any] = {}
    start: date
    end: date
    cash: float = Field(default=100_000, gt=0, le=1_000_000_000)
    margin: bool = False
    spread_bps: float = Field(default=2.0, ge=0, le=500)
    fill_model: Literal["full", "size_limited"] = "full"
    extended_hours: bool = False
    benchmark: str = Field(default="auto", max_length=32)
    #: Bars of history fed to the strategy before the start (orders ignored), so its
    #: indicators are ready on the first day, as a live bot's are.
    warmup_bars: int = Field(default=0, ge=0, le=5000)

    @model_validator(mode="after")
    def _period(self) -> BacktestIn:
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if (self.end - self.start).days > 366 * 20:
            raise ValueError("at most 20 years per backtest")
        return self


class WalkForwardIn(BaseModel):
    folds: int = Field(default=4, ge=1, le=MAX_FOLDS)
    ratio: float = Field(default=3.0, ge=0.25, le=20)
    anchored: bool = False


class OptimizeIn(BacktestIn):
    #: Values to try per varied parameter; the other parameters keep ``params``.
    space: dict[str, list[Any]] = Field(min_length=1, max_length=8)
    method: Literal["grid", "random"] = "grid"
    samples: int = Field(default=50, ge=1, le=MAX_TRIALS)
    objective: str = "sharpe"
    min_trades: int = Field(default=5, ge=0, le=10_000)
    seed: int = 0
    walk_forward: WalkForwardIn | None = None


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    strategy_id: str | None
    bot_id: str | None = None
    strategy_name: str
    class_name: str | None
    params: dict[str, Any]
    settings: dict[str, Any]
    spec: dict[str, Any] | None
    status: RunStatus
    progress: float
    message: str | None
    error: str | None
    error_line: int | None
    summary: dict[str, Any] | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunDetail(RunOut):
    code: str


# --------------------------------------------------------------------------- helpers


def _runner(request: Request) -> BacktestRunner:
    runner: BacktestRunner | None = getattr(request.app.state, "backtests", None)
    if runner is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "backtests are unavailable")
    return runner


async def _strategy(session: SessionDep, strategy_id: str, user: User) -> StrategyCode:
    s = await session.get(StrategyCode, strategy_id)
    if s is None or not auth.owns(s.owner_id, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "strategy not found")
    return s


async def _run(session: SessionDep, run_id: str, user: User) -> BacktestRun:
    r = await session.get(BacktestRun, run_id)
    if r is None or not auth.owns(r.owner_id, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "backtest not found")
    return r


def _benchmark(raw: str) -> str:
    b = raw.strip()
    return b.upper() if b.lower() not in ("", "auto", "none") else (b.lower() or "auto")


def _code_ok(user: User, code: str) -> None:
    try:
        auth.check_code(user, code)
    except auth.CodeNotAllowed as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None


async def _quota(session: SessionDep, user: User, what: str) -> None:
    try:
        await auth.check_quota(session, user, what)
    except auth.QuotaExceeded as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


def _out(s: StrategyCode) -> StrategyOut:
    out = StrategyOut.model_validate(s)
    out.info = inspect_code(s.code).to_dict()
    return out


def templates() -> list[TemplateOut]:
    out = []
    for path in sorted(EXAMPLES.glob("*.py")):
        if path.name.startswith("_"):
            continue
        code = path.read_text(encoding="utf-8")
        info = inspect_code(code)
        if not info.classes:
            continue
        doc = (info.classes[0].doc or "").strip()
        module_doc = code.split('"""')[1].strip() if code.startswith('"""') else doc
        first = module_doc.splitlines()[0] if module_doc else ""
        out.append(
            TemplateOut(id=path.stem, name=info.classes[0].name, description=first, code=code)
        )
    blank = (
        '"""My strategy."""\n\n'
        "from voidtrader.sdk import Bar, Strategy\n"
        "from voidtrader.sdk.indicators import SMA\n\n\n"
        "class MyStrategy(Strategy):\n"
        '    symbol: str = "AAPL"\n'
        '    timeframe: str = "1h"\n'
        "    period: int = 20\n\n"
        "    def initialize(self) -> None:\n"
        "        self.add_instrument(self.symbol)\n"
        "        self.subscribe_bars(self.symbol, self.timeframe)\n"
        "        self.sma = SMA(self.period)\n\n"
        "    def on_bar(self, bar: Bar) -> None:\n"
        "        avg = self.sma.update(bar.close)\n"
        "        if avg is None:\n"
        "            return\n"
        "        position = self.portfolio.position(self.symbol)\n"
        "        if bar.close > avg and position.is_flat:\n"
        "            self.orders.buy(self.symbol, self.sizing.percent_of_equity(0.5))\n"
        "        elif bar.close < avg and position.is_long:\n"
        "            self.orders.close_position(self.symbol)\n"
    )
    out.insert(
        0,
        TemplateOut(
            id="blank", name="MyStrategy", description="A minimal starting point", code=blank
        ),
    )
    return out


# --------------------------------------------------------------------------- strategies


@router.get("/strategy-templates", response_model=list[TemplateOut])
async def list_templates() -> list[TemplateOut]:
    return templates()


@router.post("/strategies/inspect")
async def inspect_strategy(body: InspectIn) -> dict[str, Any]:
    """Classes, parameters and syntax errors of a strategy file (parsed, never run)."""
    return inspect_code(body.code).to_dict()


@router.get("/strategies", response_model=list[StrategyListItem])
async def list_strategies(session: SessionDep, user: CurrentUser) -> list[StrategyCode]:
    stmt = (
        select(StrategyCode)
        .where(auth.owned(StrategyCode.owner_id, user))
        .order_by(StrategyCode.updated_at.desc())
    )
    return list((await session.execute(stmt)).scalars())


@router.post("/strategies", response_model=StrategyOut, status_code=status.HTTP_201_CREATED)
async def create_strategy(body: StrategyIn, session: SessionDep, user: CurrentUser) -> StrategyOut:
    _code_ok(user, body.code)
    await _quota(session, user, "strategies")
    s = StrategyCode(name=body.name.strip(), code=body.code, owner_id=user.id)
    session.add(s)
    await session.commit()
    return _out(s)


@router.get("/strategies/{strategy_id}", response_model=StrategyOut)
async def get_strategy(strategy_id: str, session: SessionDep, user: CurrentUser) -> StrategyOut:
    return _out(await _strategy(session, strategy_id, user))


@router.patch("/strategies/{strategy_id}", response_model=StrategyOut)
async def update_strategy(
    strategy_id: str, body: StrategyPatch, session: SessionDep, user: CurrentUser
) -> StrategyOut:
    s = await _strategy(session, strategy_id, user)
    if body.name is not None:
        s.name = body.name.strip()
    if body.code is not None:
        _code_ok(user, body.code)
        s.code = body.code
    await session.commit()
    await session.refresh(s)
    return _out(s)


@router.delete("/strategies/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_strategy(strategy_id: str, session: SessionDep, user: CurrentUser) -> Response:
    """Delete the code. Its backtests stay (each keeps a copy of the code it ran)."""
    await session.delete(await _strategy(session, strategy_id, user))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- backtests


@router.get("/backtests", response_model=list[RunOut])
async def list_backtests(
    session: SessionDep,
    user: CurrentUser,
    strategy_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[BacktestRun]:
    stmt = (
        select(BacktestRun)
        .where(BacktestRun.kind != "replay")  # consistency checks are listed with their bot
        .where(auth.owned(BacktestRun.owner_id, user))
        .order_by(BacktestRun.created_at.desc())
        .limit(limit)
    )
    if strategy_id:
        stmt = stmt.where(BacktestRun.strategy_id == strategy_id)
    return list((await session.execute(stmt)).scalars())


def _cast_value(name: str, typ: str, v: Any) -> Any:
    bad = HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT, f"{name}: {v!r} is not a valid {typ}"
    )
    if typ == "bool":
        if isinstance(v, bool):
            return v
        raise bad
    if isinstance(v, bool):
        raise bad
    if typ == "int":
        if isinstance(v, int) or (isinstance(v, float) and v.is_integer()):
            return int(v)
        raise bad
    if typ == "float":
        if isinstance(v, int | float) and math.isfinite(v):
            return float(v)
        raise bad
    if isinstance(v, str) and v.strip():
        return v.strip()
    raise bad


async def _prepare(
    body: BacktestIn, session: SessionDep, user: User
) -> tuple[StrategyCode, str, dict[str, ParamInfo]]:
    """Check the strategy compiles and the parameters exist; pick the class."""
    strat = await _strategy(session, body.strategy_id, user)
    _code_ok(user, strat.code)
    await _quota(session, user, "queued or running backtests")
    info = inspect_code(strat.code)
    if info.error is not None and not info.classes:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, info.error.message)
    if info.error is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"line {info.error.line}: {info.error.message}",
        )
    names = [c.name for c in info.classes]
    class_name = body.class_name or (names[0] if len(names) == 1 else None)
    if class_name not in names:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"choose a strategy class ({', '.join(names)})",
        )
    declared = {p.name: p for c in info.classes if c.name == class_name for p in c.params}
    unknown = sorted(set(body.params) - set(declared))
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"unknown parameter(s): {', '.join(unknown)}"
        )
    assert class_name is not None
    return strat, class_name, declared


def _run_settings(body: BacktestIn) -> dict[str, Any]:
    return {
        "start": body.start.isoformat(),
        "end": body.end.isoformat(),
        "cash": str(body.cash),
        "margin": body.margin,
        "spread_bps": body.spread_bps,
        "fill_model": body.fill_model,
        "extended_hours": body.extended_hours,
        "benchmark": _benchmark(body.benchmark),
        "warmup_bars": body.warmup_bars,
    }


async def _queue(run: BacktestRun, request: Request, session: SessionDep) -> BacktestRun:
    session.add(run)
    await session.commit()
    _runner(request).submit(run.id)
    return run


@router.post("/backtests", response_model=RunDetail, status_code=status.HTTP_201_CREATED)
async def create_backtest(
    body: BacktestIn, request: Request, session: SessionDep, user: CurrentUser
) -> BacktestRun:
    _runner(request)
    strat, class_name, _ = await _prepare(body, session, user)
    run = BacktestRun(
        strategy_id=strat.id,
        strategy_name=strat.name,
        class_name=class_name,
        code=strat.code,
        params=body.params,
        settings=_run_settings(body),
        status=RunStatus.QUEUED,
        owner_id=user.id,
    )
    return await _queue(run, request, session)


@router.post("/optimizations", response_model=RunDetail, status_code=status.HTTP_201_CREATED)
async def create_optimization(
    body: OptimizeIn, request: Request, session: SessionDep, user: CurrentUser
) -> BacktestRun:
    """Backtest every combination of the given parameter values (or a random sample of
    them), optionally walk-forward. One run in the list; its report ranks the results."""
    _runner(request)
    strat, class_name, declared = await _prepare(body, session, user)
    space: dict[str, list[Any]] = {}
    for name, values in body.space.items():
        if name not in declared:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"unknown parameter {name!r}"
            )
        if not 1 <= len(values) <= 200:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"{name}: give 1 to 200 values"
            )
        space[name] = [_cast_value(name, declared[name].type, v) for v in values]
    spec = OptimizeSpec(
        space=space,
        method=body.method,
        samples=body.samples,
        objective=body.objective,
        min_trades=body.min_trades,
        seed=body.seed,
        walk_forward=None
        if body.walk_forward is None
        else WalkForward(**body.walk_forward.model_dump()),
    )
    try:
        validate(spec)
        windows(
            datetime.combine(body.start, datetime.min.time(), UTC),
            datetime.combine(body.end, datetime.min.time(), UTC),
            spec.walk_forward,
        )
    except OptimizeError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    run = BacktestRun(
        strategy_id=strat.id,
        strategy_name=strat.name,
        class_name=class_name,
        kind="optimize",
        code=strat.code,
        params={k: v for k, v in body.params.items() if k not in space},
        settings=_run_settings(body),
        spec=spec.to_dict(),
        status=RunStatus.QUEUED,
        owner_id=user.id,
    )
    return await _queue(run, request, session)


@router.get("/backtests/{run_id}", response_model=RunDetail)
async def get_backtest(run_id: str, session: SessionDep, user: CurrentUser) -> BacktestRun:
    return await _run(session, run_id, user)


@router.get("/backtests/{run_id}/report")
async def get_report(
    run_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> FileResponse:
    run = await _run(session, run_id, user)
    path = report_path(request.app.state.settings.data_dir, run.id)
    if run.status is not RunStatus.DONE or not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this backtest has no report")
    return FileResponse(path, media_type="application/json")


@router.post("/backtests/{run_id}/cancel", response_model=RunOut)
async def cancel_backtest(
    run_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> BacktestRun:
    await _run(session, run_id, user)
    if not await _runner(request).cancel(run_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "this backtest has already finished")
    run = await _run(session, run_id, user)
    await session.refresh(run)  # the runner changed it in another session
    return run


@router.delete("/backtests/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_backtest(
    run_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> Response:
    run = await _run(session, run_id, user)
    if not run.status.finished:
        await _runner(request).cancel(run_id)
    report_path(request.app.state.settings.data_dir, run.id).unlink(missing_ok=True)
    await session.delete(run)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
