"""Live bots: create, start/stop (and the kill switch), and what they're doing.

The API never runs a bot itself: it records what should happen (``Bot.desired``) and pokes
the bot supervisor (``voidtrader bots``), which does it. Closing positions on a stop is
done here, though, so the kill switch works even when the supervisor is down.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from voidtrader.api.deps import CurrentUser, SessionDep, require_api_key
from voidtrader.api.routes_backtest import RunDetail, RunOut, _cast_value, _runner
from voidtrader.api.routes_broker import get_quotes
from voidtrader.auth import service as auth
from voidtrader.auth.models import User
from voidtrader.backtest.introspect import inspect_code
from voidtrader.backtest.models import BacktestRun, RunStatus, StrategyCode
from voidtrader.backtest.runner import report_path
from voidtrader.bots import consistency, service
from voidtrader.bots.guardrails import GuardrailError, Guardrails
from voidtrader.bots.models import Bot, BotLog, BotOrder, BotPlot, BotStatus
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.models import PENDING_STATUSES, Account, AccountType, Order, Position
from voidtrader.broker.notify import order_dict
from voidtrader.core.clock import Clock

router = APIRouter(dependencies=[Depends(require_api_key)], tags=["bots"])

ACTIVE = (BotStatus.STARTING.value, BotStatus.RUNNING.value, BotStatus.STOPPING.value)


class NewAccountIn(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    cash: float = Field(default=100_000, gt=0, le=1_000_000_000)
    type: AccountType = AccountType.CASH


class BotIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    #: Where the code comes from: a saved strategy, or a backtest (its code and parameters).
    strategy_id: str | None = None
    run_id: str | None = None
    class_name: str | None = None
    params: dict[str, Any] | None = None
    #: An existing account (no other bot may be running on it) …
    account_id: str | None = None
    #: … or a new one just for this bot.
    new_account: NewAccountIn | None = None
    guardrails: dict[str, Any] | None = None
    warmup_bars: int = Field(default=200, ge=0, le=5000)
    extended_hours: bool = False
    start: bool = False


class BotPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    params: dict[str, Any] | None = None
    guardrails: dict[str, Any] | None = None
    warmup_bars: int | None = Field(default=None, ge=0, le=5000)
    extended_hours: bool | None = None
    #: Take the latest code of the saved strategy the bot was made from.
    refresh_code: bool = False


class StopIn(BaseModel):
    #: Also close every position (at market) once the bot has stopped.
    flatten: bool = False


class BotOut(BaseModel):
    id: str
    name: str
    strategy_id: str | None
    class_name: str | None
    params: dict[str, Any]
    account_id: str
    account_name: str | None
    guardrails: dict[str, Any]
    warmup_bars: int
    extended_hours: bool
    desired: str
    status: str
    #: Should be running but the supervisor hasn't reported for a minute.
    stale: bool
    stop_reason: str | None
    error_line: int | None
    symbols: list[str]
    subscriptions: list[list[str]]
    started_at: datetime | None
    stopped_at: datetime | None
    heartbeat_at: datetime | None
    created_at: datetime
    equity: Decimal | None = None
    pnl: Decimal | None = None
    capital: Decimal | None = None


class BotDetailOut(BotOut):
    code: str


class LogOut(BaseModel):
    id: int
    ts: datetime
    level: str
    source: str
    message: str


class CheckIn(BaseModel):
    #: The period to replay; both empty: the bot's latest run.
    start: datetime | None = None
    end: datetime | None = None
    #: Spread the replay models, in basis points (as in a backtest).
    spread_bps: float = Field(default=2.0, ge=0, le=500)
    #: A matched fill this much worse live than in the replay counts as a difference.
    tolerance_bps: float = Field(default=consistency.DEFAULT_TOLERANCE_BPS, gt=0, le=1000)


class StopAllOut(BaseModel):
    stopped: int
    closed: list[str]


def _clock(request: Request) -> Clock:
    clock: Clock = request.app.state.clock
    return clock


def _cfg(request: Request) -> BrokerConfig:
    cfg: BrokerConfig = request.app.state.broker_cfg
    return cfg


async def _bot(session: SessionDep, bot_id: str, user: User) -> Bot:
    bot = await session.get(Bot, bot_id)
    if bot is None or not await auth.owns_account(session, user, bot.account_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "bot not found")
    return bot


def _check_code(
    code: str, class_name: str | None, params: dict[str, Any], user: User
) -> tuple[str, dict[str, Any]]:
    """The class to run and the parameters cast to their declared types."""
    _code_ok(user, code)
    info = inspect_code(code)
    if info.error is not None:
        where = f"line {info.error.line}: " if info.error.line else ""
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, where + info.error.message)
    names = [c.name for c in info.classes]
    chosen = class_name or (names[0] if len(names) == 1 else None)
    if chosen not in names:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"choose a strategy class ({', '.join(names)})" if names else "no Strategy class found",
        )
    declared = {p.name: p for c in info.classes if c.name == chosen for p in c.params}
    unknown = sorted(set(params) - set(declared))
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"unknown parameter(s): {', '.join(unknown)}"
        )
    assert chosen is not None
    return chosen, {k: _cast_value(k, declared[k].type, v) for k, v in params.items()}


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


def _guardrails(raw: dict[str, Any] | None) -> dict[str, Any]:
    try:
        return Guardrails.from_dict(raw).to_dict()
    except GuardrailError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


async def _out(request: Request, session: SessionDep, bot: Bot, detail: bool = False) -> BotOut:
    acct = await session.get(Account, bot.account_id)
    data = {
        c: getattr(bot, c)
        for c in BotOut.model_fields
        if hasattr(bot, c) and c not in ("stale", "account_name", "equity", "pnl", "capital")
    }
    data["stale"] = service.is_stale(bot, _clock(request).now())
    data["account_name"] = acct.name if acct else None
    if acct is not None:
        held = list(
            (
                await session.execute(
                    select(Position.instrument_id).where(Position.account_id == acct.id)
                )
            ).scalars()
        )
        quotes = await get_quotes(request.app.state.redis, held)
        v = await acct_svc.value_account(session, acct, quotes, _cfg(request))
        data.update(equity=v.equity, pnl=v.total_pnl, capital=v.capital)
    if detail:
        return BotDetailOut(**data, code=bot.code)
    return BotOut(**data)


async def _busy_account(
    session: SessionDep, account_id: str, except_bot: str | None = None
) -> Bot | None:
    """Another bot that is (or should be) running on this account."""
    rows = (
        await session.execute(
            select(Bot).where(Bot.account_id == account_id, Bot.id != (except_bot or ""))
        )
    ).scalars()
    return next((b for b in rows if b.desired == "running" or b.status in ACTIVE), None)


async def _start(request: Request, session: SessionDep, bot: Bot, user: User) -> None:
    settings = request.app.state.settings
    if bot.desired == "running" and bot.status in ACTIVE:
        return
    _code_ok(user, bot.code)
    await _quota(session, user, "running bots")
    other = await _busy_account(session, bot.account_id, bot.id)
    if other is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"bot {other.name!r} is already running on this account"
        )
    running = (
        await session.execute(select(Bot.id).where(Bot.desired == "running", Bot.id != bot.id))
    ).all()
    if len(running) >= settings.bots_max_running:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"at most {settings.bots_max_running} bots can run at once (VT_BOTS_MAX_RUNNING)",
        )
    now = _clock(request).now()
    bot.desired = "running"
    bot.status = BotStatus.STARTING.value
    bot.stop_reason = None
    bot.error_line = None
    bot.heartbeat_at = now
    bot.started_at = now
    service.add_log(session, bot.id, "INFO", "Start requested", now)
    await session.commit()
    await service.notify_supervisor(request.app.state.redis, bot.id)


async def _stop(
    request: Request, session: SessionDep, bot: Bot, flatten: bool, why: str
) -> list[str]:
    now = _clock(request).now()
    was_active = bot.status in ACTIVE
    bot.desired = "stopped"
    if not was_active or service.is_stale(bot, now):
        # Nothing is running it (or the supervisor is down): record the stop ourselves.
        bot.status = BotStatus.STOPPED.value if bot.status != BotStatus.ERROR.value else bot.status
        bot.stopped_at = bot.stopped_at if not was_active else now
    elif bot.status != BotStatus.STOPPING.value:
        bot.status = BotStatus.STOPPING.value
    bot.stop_reason = why if was_active else bot.stop_reason
    service.add_log(
        session,
        bot.id,
        "INFO",
        f"Stop requested{' (and close all positions)' if flatten else ''}",
        now,
    )
    await session.commit()
    redis = request.app.state.redis
    await service.notify_supervisor(redis, bot.id)
    if not flatten:
        return []
    notes = await service.flatten_account(
        request.app.state.sessionmaker, redis, _cfg(request), bot.account_id, now, bot.id
    )
    service.add_log(
        session, bot.id, "WARNING", "Closing out: " + ("; ".join(notes) or "nothing to close"), now
    )
    await session.commit()
    return notes


# --------------------------------------------------------------------------- routes


@router.get("/bots", response_model=list[BotOut])
async def list_bots(request: Request, session: SessionDep, user: CurrentUser) -> list[BotOut]:
    bots = (
        (
            await session.execute(
                select(Bot)
                .join(Account, Account.id == Bot.account_id)
                .where(auth.owned(Account.owner_id, user))
                .order_by(Bot.created_at)
            )
        )
        .scalars()
        .all()
    )
    return [await _out(request, session, b) for b in bots]


@router.post("/bots", response_model=BotDetailOut, status_code=status.HTTP_201_CREATED)
async def create_bot(
    body: BotIn, request: Request, session: SessionDep, user: CurrentUser
) -> BotOut:
    if (body.strategy_id is None) == (body.run_id is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give strategy_id or run_id")
    params: dict[str, Any] = {}
    class_name = body.class_name
    strategy_id: str | None = None
    if body.run_id is not None:
        run = await session.get(BacktestRun, body.run_id)
        if run is None or not auth.owns(run.owner_id, user):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "backtest not found")
        code, strategy_id = run.code, run.strategy_id
        class_name = class_name or run.class_name
        params = dict(run.params)
    else:
        strat = await session.get(StrategyCode, body.strategy_id)
        if strat is None or not auth.owns(strat.owner_id, user):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "strategy not found")
        code, strategy_id = strat.code, strat.id
    if body.params is not None:
        params = {**params, **body.params}
    class_name, params = _check_code(code, class_name, params, user)
    guardrails = _guardrails(body.guardrails)

    now = _clock(request).now()
    if (body.account_id is None) == (body.new_account is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give account_id or new_account")
    if body.account_id is not None:
        acct = await session.get(Account, body.account_id)
        if acct is None or not auth.owns(acct.owner_id, user):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        if (other := await _busy_account(session, acct.id)) is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"bot {other.name!r} is already running on this account"
            )
    else:
        assert body.new_account is not None
        na = body.new_account
        await _quota(session, user, "accounts")
        acct = await acct_svc.create_account(
            session,
            na.name or f"Bot: {body.name}",
            Decimal(str(na.cash)),
            now,
            type_=na.type,
            owner_id=user.id,
        )
    bot = Bot(
        name=body.name.strip(),
        strategy_id=strategy_id,
        code=code,
        class_name=class_name,
        params=params,
        account_id=acct.id,
        guardrails=guardrails,
        warmup_bars=body.warmup_bars,
        extended_hours=body.extended_hours,
        desired="stopped",
        status=BotStatus.STOPPED.value,
        symbols=[],
        subscriptions=[],
    )
    session.add(bot)
    await session.commit()
    if body.start:
        await _start(request, session, bot, user)
    return await _out(request, session, bot, detail=True)


@router.get("/bots/{bot_id}", response_model=BotDetailOut)
async def get_bot(bot_id: str, request: Request, session: SessionDep, user: CurrentUser) -> BotOut:
    return await _out(request, session, await _bot(session, bot_id, user), detail=True)


@router.patch("/bots/{bot_id}", response_model=BotDetailOut)
async def update_bot(
    bot_id: str, body: BotPatch, request: Request, session: SessionDep, user: CurrentUser
) -> BotOut:
    bot = await _bot(session, bot_id, user)
    changes_run = (
        body.params is not None
        or body.guardrails is not None
        or body.warmup_bars is not None
        or body.extended_hours is not None
        or body.refresh_code
    )
    if changes_run and (bot.desired == "running" or bot.status in ACTIVE):
        raise HTTPException(status.HTTP_409_CONFLICT, "stop the bot before changing how it runs")
    if body.name is not None:
        bot.name = body.name.strip()
    code = bot.code
    if body.refresh_code:
        strat = await session.get(StrategyCode, bot.strategy_id) if bot.strategy_id else None
        if strat is None or not auth.owns(strat.owner_id, user):
            raise HTTPException(status.HTTP_409_CONFLICT, "the saved strategy no longer exists")
        code = strat.code
    if body.params is not None or body.refresh_code:
        params = body.params if body.params is not None else bot.params
        bot.class_name, bot.params = _check_code(code, bot.class_name, params, user)
        bot.code = code
    if body.guardrails is not None:
        bot.guardrails = _guardrails(body.guardrails)
    if body.warmup_bars is not None:
        bot.warmup_bars = body.warmup_bars
    if body.extended_hours is not None:
        bot.extended_hours = body.extended_hours
    await session.commit()
    return await _out(request, session, bot, detail=True)


@router.delete("/bots/{bot_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bot(
    bot_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> Response:
    """Delete a stopped bot and its logs. Its account (and trade history) stays."""
    bot = await _bot(session, bot_id, user)
    gone = service.is_stale(bot, _clock(request).now())  # nothing is running it any more
    if bot.desired == "running" or (bot.status in ACTIVE and not gone):
        raise HTTPException(status.HTTP_409_CONFLICT, "stop the bot first")
    checks = (
        (await session.execute(select(BacktestRun).where(BacktestRun.bot_id == bot.id)))
        .scalars()
        .all()
    )
    for run in checks:
        if not run.status.finished:
            await _runner(request).cancel(run.id)
        report_path(request.app.state.settings.data_dir, run.id).unlink(missing_ok=True)
        await session.delete(run)
    await session.delete(bot)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/bots/{bot_id}/start", response_model=BotDetailOut)
async def start_bot(
    bot_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> BotOut:
    bot = await _bot(session, bot_id, user)
    await _start(request, session, bot, user)
    return await _out(request, session, bot, detail=True)


@router.post("/bots/{bot_id}/stop", response_model=BotDetailOut)
async def stop_bot(
    bot_id: str,
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    body: StopIn | None = None,
) -> BotOut:
    bot = await _bot(session, bot_id, user)
    flatten = bool(body and body.flatten)
    await _stop(
        request, session, bot, flatten, "Stopped by you" + (", positions closed" if flatten else "")
    )
    await session.refresh(bot)
    return await _out(request, session, bot, detail=True)


@router.post("/bots/stop-all", response_model=StopAllOut)
async def stop_all(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    body: StopIn | None = None,
    everyone: bool = False,
) -> StopAllOut:
    """The kill switch: stop every bot of yours (and optionally close all their positions).
    Admins can pass ``everyone=true`` to stop every bot on the server."""
    flatten = bool(body and body.flatten)
    if everyone and not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admins only")
    stmt = select(Bot)
    if not everyone:
        stmt = stmt.join(Account, Account.id == Bot.account_id).where(
            auth.owned(Account.owner_id, user)
        )
    bots = (await session.execute(stmt)).scalars().all()
    stopped, closed = 0, []
    for bot in bots:
        active = bot.desired == "running" or bot.status in ACTIVE
        if not active and not flatten:
            continue
        stopped += int(active)
        notes = await _stop(request, session, bot, flatten, "Stopped by the kill switch")
        closed += [f"{bot.name}: {n}" for n in notes]
    return StopAllOut(stopped=stopped, closed=closed)


@router.get("/bots/{bot_id}/logs", response_model=list[LogOut])
async def bot_logs(
    bot_id: str,
    session: SessionDep,
    user: CurrentUser,
    after: Annotated[int | None, Query(description="only lines with a larger id")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 300,
) -> list[BotLog]:
    await _bot(session, bot_id, user)
    stmt = select(BotLog).where(BotLog.bot_id == bot_id)
    if after is not None:
        stmt = stmt.where(BotLog.id > after).order_by(BotLog.id).limit(limit)
        return list((await session.execute(stmt)).scalars())
    rows = list((await session.execute(stmt.order_by(BotLog.id.desc()).limit(limit))).scalars())
    return rows[::-1]


@router.get("/bots/{bot_id}/plots")
async def bot_plots(
    bot_id: str,
    session: SessionDep,
    user: CurrentUser,
    since: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=10_000)] = 2000,
) -> dict[str, list[tuple[datetime, float]]]:
    """Custom series the bot recorded with ``self.plot`` (newest ``limit`` points each)."""
    await _bot(session, bot_id, user)
    names = list(
        (
            await session.execute(select(BotPlot.name).where(BotPlot.bot_id == bot_id).distinct())
        ).scalars()
    )
    out: dict[str, list[tuple[datetime, float]]] = {}
    for name in sorted(names):
        stmt = select(BotPlot.ts, BotPlot.value).where(
            BotPlot.bot_id == bot_id, BotPlot.name == name
        )
        if since is not None:
            stmt = stmt.where(BotPlot.ts >= since)
        rows = (await session.execute(stmt.order_by(BotPlot.ts.desc()).limit(limit))).all()
        out[name] = [(ts, v) for ts, v in reversed(rows)]
    return out


@router.get("/bots/{bot_id}/orders")
async def bot_orders(
    bot_id: str,
    session: SessionDep,
    user: CurrentUser,
    status_filter: Annotated[Literal["open", "all"], Query(alias="status")] = "all",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    """The bot's own orders, newest first, with the tag its code gave each."""
    await _bot(session, bot_id, user)
    stmt = (
        select(Order, BotOrder.tag)
        .join(BotOrder, BotOrder.order_id == Order.id)
        .where(BotOrder.bot_id == bot_id)
    )
    if status_filter == "open":
        stmt = stmt.where(Order.status.in_(PENDING_STATUSES))
    rows = (await session.execute(stmt.order_by(Order.created_at.desc()).limit(limit))).all()
    return [{**order_dict(o), "tag": tag} for o, tag in rows]


# --------------------------------------------------------------------------- consistency


@router.post("/bots/{bot_id}/checks", response_model=RunDetail, status_code=status.HTTP_201_CREATED)
async def create_check(
    bot_id: str, body: CheckIn, request: Request, session: SessionDep, user: CurrentUser
) -> BacktestRun:
    """Replay a period of the bot's live trading in the backtester and compare the fills
    (runs in the background like a backtest; the result is in its report)."""
    bot = await _bot(session, bot_id, user)
    runner = _runner(request)
    _code_ok(user, bot.code)
    await _quota(session, user, "queued or running backtests")
    try:
        prep = await consistency.prepare(
            session,
            bot,
            now=_clock(request).now(),
            start=body.start,
            end=body.end,
            spread_bps=body.spread_bps,
            tolerance_bps=body.tolerance_bps,
        )
    except consistency.CheckError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    run = BacktestRun(
        kind="replay",
        bot_id=bot.id,
        strategy_name=prep["name"],
        class_name=prep["class_name"],
        code=prep["code"],
        params=prep["params"],
        settings=prep["settings"],
        spec=prep["spec"],
        status=RunStatus.QUEUED,
        owner_id=user.id,
    )
    session.add(run)
    await session.commit()
    runner.submit(run.id)
    return run


@router.get("/bots/{bot_id}/checks", response_model=list[RunOut])
async def list_checks(
    bot_id: str,
    session: SessionDep,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[BacktestRun]:
    await _bot(session, bot_id, user)
    stmt = (
        select(BacktestRun)
        .where(BacktestRun.bot_id == bot_id, BacktestRun.kind == "replay")
        .order_by(BacktestRun.created_at.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())
