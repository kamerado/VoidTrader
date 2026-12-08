"""The admin area: site settings (sign-ups on or off, per-user limits) and managing users."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from voidtrader.api.deps import AdminUser, SessionDep, client_ip, require_admin
from voidtrader.auth import passwords
from voidtrader.auth import service as auth
from voidtrader.auth.models import AuditEvent, Role, User, UserSession
from voidtrader.backtest.models import BacktestRun, RunStatus
from voidtrader.bots.models import Bot
from voidtrader.broker.models import Account

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class UserOut(BaseModel):
    id: str
    username: str
    display_name: str | None
    role: str
    is_active: bool
    can_run_code: bool
    is_primary: bool
    has_password: bool
    created_at: datetime
    last_login_at: datetime | None
    last_login_ip: str | None
    locked_until: datetime | None
    notes: str | None
    sessions: int = 0
    usage: dict[str, int] = {}


class UserIn(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=1, max_length=passwords.MAX_LENGTH)
    display_name: str | None = Field(default=None, max_length=64)
    role: Literal["admin", "user"] = "user"
    is_active: bool = True
    can_run_code: bool = False
    notes: str | None = Field(default=None, max_length=2000)
    #: Give them a starter paper account and watchlist.
    provision: bool = True


class UserPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    role: Literal["admin", "user"] | None = None
    is_active: bool | None = None
    can_run_code: bool | None = None
    notes: str | None = Field(default=None, max_length=2000)
    #: Set a new password (signs them out everywhere).
    password: str | None = Field(default=None, min_length=1, max_length=passwords.MAX_LENGTH)
    unlock: bool = False


class AuditOut(BaseModel):
    id: str
    ts: datetime
    actor: str | None
    action: str
    target: str | None
    detail: dict[str, Any]
    ip: str | None


def _now(request: Request) -> datetime:
    now: datetime = request.app.state.clock.now()
    return now


async def _session_counts(session: SessionDep, now: datetime) -> dict[str, int]:
    rows = (
        await session.execute(
            select(UserSession.user_id, func.count())
            .where(UserSession.expires_at > now)
            .group_by(UserSession.user_id)
        )
    ).all()
    return {uid: int(n) for uid, n in rows}


def _out(u: User, sessions: dict[str, int], usage: dict[str, dict[str, int]]) -> UserOut:
    return UserOut(
        id=u.id,
        username=u.username,
        display_name=u.display_name,
        role=u.role,
        is_active=u.is_active,
        can_run_code=u.can_run_code,
        is_primary=u.is_primary,
        has_password=u.password_hash != passwords.UNUSABLE,
        created_at=u.created_at,
        last_login_at=u.last_login_at,
        last_login_ip=u.last_login_ip,
        locked_until=u.locked_until,
        notes=u.notes,
        sessions=sessions.get(u.id, 0),
        usage=usage.get(u.id, {}),
    )


async def _user(session: SessionDep, user_id: str) -> User:
    u = await auth.get_user(session, user_id)
    if u is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    return u


async def _one(session: SessionDep, u: User, now: datetime) -> UserOut:
    return _out(u, await _session_counts(session, now), await auth.counts(session))


async def _stop_bots(request: Request, session: SessionDep, u: User, why: str) -> int:
    """Ask every running bot of ``u`` to stop. Returns how many are still active."""
    from voidtrader.api.routes_bots import ACTIVE, _stop

    bots = (
        (
            await session.execute(
                select(Bot)
                .join(Account, Account.id == Bot.account_id)
                .where(auth.owned(Account.owner_id, u))
            )
        )
        .scalars()
        .all()
    )
    active = 0
    for bot in bots:
        if bot.desired == "running" or bot.status in ACTIVE:
            await _stop(request, session, bot, False, why)
            await session.refresh(bot)
            active += int(bot.status in ACTIVE)
    return active


# --------------------------------------------------------------------------- settings


@router.get("/settings")
async def get_site_settings(session: SessionDep) -> dict[str, Any]:
    return await auth.get_settings(session)


@router.patch("/settings")
async def update_site_settings(
    body: dict[str, Any], request: Request, session: SessionDep, admin: AdminUser
) -> dict[str, Any]:
    try:
        out = await auth.update_settings(session, body)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    await auth.audit(session, "settings_changed", actor=admin, ip=client_ip(request), **body)
    await session.commit()
    return out


# --------------------------------------------------------------------------- overview


@router.get("/stats")
async def stats(request: Request, session: SessionDep) -> dict[str, int]:
    now = _now(request)

    async def count(stmt: Any) -> int:
        return int((await session.execute(stmt)).scalar_one())

    return {
        "users": await count(select(func.count()).select_from(User)),
        "active_users": await count(select(func.count()).select_from(User).where(User.is_active)),
        "pending_users": await count(
            select(func.count())
            .select_from(User)
            .where(~User.is_active, User.last_login_at.is_(None))
        ),
        "sessions": await count(
            select(func.count()).select_from(UserSession).where(UserSession.expires_at > now)
        ),
        "accounts": await count(select(func.count()).select_from(Account)),
        "running_bots": await count(
            select(func.count()).select_from(Bot).where(Bot.desired == "running")
        ),
        "active_backtests": await count(
            select(func.count())
            .select_from(BacktestRun)
            .where(BacktestRun.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
        ),
    }


@router.get("/audit", response_model=list[AuditOut])
async def audit_log(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    action: Annotated[str | None, Query(max_length=40)] = None,
) -> list[AuditEvent]:
    stmt = select(AuditEvent).order_by(AuditEvent.ts.desc()).limit(limit)
    if action:
        stmt = stmt.where(AuditEvent.action == action)
    return list((await session.execute(stmt)).scalars())


# --------------------------------------------------------------------------- users


@router.get("/users", response_model=list[UserOut])
async def list_users(request: Request, session: SessionDep) -> list[UserOut]:
    sessions = await _session_counts(session, _now(request))
    usage = await auth.counts(session)
    return [_out(u, sessions, usage) for u in await auth.list_users(session)]


@router.get("/users/{user_id}", response_model=UserOut)
async def get_user(user_id: str, request: Request, session: SessionDep) -> UserOut:
    return await _one(session, await _user(session, user_id), _now(request))


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserIn, request: Request, session: SessionDep, admin: AdminUser
) -> UserOut:
    name = auth.normalize_username(body.username)
    if (problem := passwords.password_problem(body.password, name)) is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
    hashed = await anyio.to_thread.run_sync(passwords.hash_password, body.password)
    now = _now(request)
    try:
        u = await auth.create_user(
            session,
            name,
            None,
            now=now,
            role=Role(body.role),
            is_active=body.is_active,
            can_run_code=body.can_run_code,
            display_name=body.display_name,
            password_hash=hashed,
        )
    except auth.AuthError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    u.notes = body.notes
    await auth.audit(
        session,
        "user_created",
        actor=admin,
        target=u.username,
        ip=client_ip(request),
        role=body.role,
    )
    if body.provision:
        await auth.provision(session, u, now, request.app.state.broker_cfg.starting_balance)
    await session.commit()
    return await _one(session, u, now)


@router.patch("/users/{user_id}", response_model=UserOut)
async def update_user(
    user_id: str, body: UserPatch, request: Request, session: SessionDep, admin: AdminUser
) -> UserOut:
    u = await _user(session, user_id)
    now = _now(request)
    changes: dict[str, Any] = {}
    if u.is_primary and (body.role == "user" or body.is_active is False):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "the primary admin can't be demoted or disabled"
        )
    if u.id == admin.id and (body.role == "user" or body.is_active is False):
        raise HTTPException(status.HTTP_409_CONFLICT, "you can't demote or disable yourself")
    if body.display_name is not None:
        u.display_name = body.display_name.strip() or None
    if body.notes is not None:
        u.notes = body.notes.strip() or None
    if body.role is not None and body.role != u.role:
        u.role = body.role
        changes["role"] = body.role
    if body.can_run_code is not None and body.can_run_code != u.can_run_code:
        u.can_run_code = body.can_run_code
        changes["can_run_code"] = body.can_run_code
    if body.unlock:
        u.locked_until, u.failed_logins = None, 0
        changes["unlocked"] = True
    if body.password is not None:
        if (problem := passwords.password_problem(body.password, u.username)) is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
        hashed = await anyio.to_thread.run_sync(passwords.hash_password, body.password)
        await auth.set_password(session, u, hashed, now)
        await auth.revoke_sessions(session, u.id)
        changes["password_reset"] = True
    disabling = body.is_active is False and u.is_active
    if body.is_active is not None and body.is_active != u.is_active:
        u.is_active = body.is_active
        changes["is_active"] = body.is_active
    if changes:
        await auth.audit(
            session,
            "user_updated",
            actor=admin,
            target=u.username,
            ip=client_ip(request),
            **changes,
        )
    await session.commit()
    if disabling:
        await auth.revoke_sessions(session, u.id)
        await session.commit()
        await _stop_bots(request, session, u, "Stopped: the account was disabled by the admin")
    return await _one(session, u, now)


@router.post("/users/{user_id}/logout", status_code=status.HTTP_204_NO_CONTENT)
async def sign_out_user(
    user_id: str, request: Request, session: SessionDep, admin: AdminUser
) -> Response:
    u = await _user(session, user_id)
    n = await auth.revoke_sessions(session, u.id)
    await auth.audit(
        session,
        "user_signed_out",
        actor=admin,
        target=u.username,
        ip=client_ip(request),
        sessions=n,
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: str, request: Request, session: SessionDep, admin: AdminUser
) -> Response:
    """Delete a user and everything they own (paper accounts, bots, strategies, backtests).
    Running bots are stopped first; if any is still shutting down, try again shortly."""
    u = await _user(session, user_id)
    if u.is_primary:
        raise HTTPException(status.HTTP_409_CONFLICT, "the primary admin can't be deleted")
    if u.id == admin.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "you can't delete yourself")
    u.is_active = False
    await auth.revoke_sessions(session, u.id)
    await session.commit()
    still = await _stop_bots(request, session, u, "Stopped: the account is being deleted")
    if still:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{still} bot(s) are still stopping; the user is disabled — try again in a few seconds",
        )
    from voidtrader.backtest.runner import report_path

    runs = (
        (await session.execute(select(BacktestRun).where(BacktestRun.owner_id == u.id)))
        .scalars()
        .all()
    )
    runner = getattr(request.app.state, "backtests", None)
    for run in runs:
        if not run.status.finished and runner is not None:
            await runner.cancel(run.id)
        report_path(request.app.state.settings.data_dir, run.id).unlink(missing_ok=True)
    from voidtrader.broker.models import PENDING_STATUSES, Order

    open_ids = list(
        (
            await session.execute(
                select(Order.id)
                .join(Account, Account.id == Order.account_id)
                .where(Account.owner_id == u.id, Order.status.in_(PENDING_STATUSES))
            )
        ).scalars()
    )
    name = u.username
    await session.delete(u)  # accounts, strategies, backtests, watchlists cascade in the DB
    await auth.audit(session, "user_deleted", actor=admin, target=name, ip=client_ip(request))
    await session.commit()
    redis = request.app.state.redis
    if redis is not None:
        from voidtrader.broker.notify import notify_engine
        from voidtrader.marketdata import keys

        for oid in open_ids:  # let the fill engine drop them from its book
            await notify_engine(redis, oid)
        await redis.publish(keys.CONTROL_CHANNEL, "reconcile")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
