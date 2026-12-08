"""Signing in and out, signing up (when the admin allows it) and your own profile."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from voidtrader.api.deps import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    CurrentUser,
    SessionDep,
    client_ip,
    current_user,
    get_settings_dep,
    origin_ok,
)
from voidtrader.auth import passwords
from voidtrader.auth import service as auth
from voidtrader.auth.models import User, UserSession
from voidtrader.connect.ratelimit import RateLimiter
from voidtrader.core.config import Settings

public = APIRouter(prefix="/auth", tags=["sign-in"])
protected = APIRouter(prefix="/auth", tags=["sign-in"], dependencies=[Depends(current_user)])

#: Sign-in attempts per address per minute, sign-ups per address per hour.
LOGINS_PER_MINUTE = 10
SIGNUPS_PER_HOUR = 5


def _limiters(request: Request) -> tuple[RateLimiter, RateLimiter]:
    """(sign-ins, sign-ups), one pair per app."""
    state = request.app.state
    pair: tuple[RateLimiter, RateLimiter] | None = getattr(state, "auth_limiters", None)
    if pair is None:
        pair = state.auth_limiters = (
            RateLimiter(LOGINS_PER_MINUTE, 60),
            RateLimiter(SIGNUPS_PER_HOUR, 3600),
        )
    return pair


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=passwords.MAX_LENGTH)


class SignupIn(LoginIn):
    display_name: str | None = Field(default=None, max_length=64)


class PasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=passwords.MAX_LENGTH)
    new_password: str = Field(min_length=1, max_length=passwords.MAX_LENGTH)


class MeOut(BaseModel):
    id: str
    username: str
    display_name: str | None
    role: str
    is_admin: bool
    can_run_code: bool
    created_at: datetime
    last_login_at: datetime | None


class ConfigOut(BaseModel):
    signup_enabled: bool
    signup_requires_approval: bool
    site_notice: str
    password_min_length: int


def me_out(user: User) -> MeOut:
    return MeOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        is_admin=user.is_admin,
        can_run_code=user.may_run_code,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def _now(request: Request) -> datetime:
    now: datetime = request.app.state.clock.now()
    return now


def _check_origin(request: Request) -> None:
    if not origin_ok(request.app.state.settings, request.headers.get("origin")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "request from another site")


def _limit(limiter: RateLimiter, key: str) -> None:
    if (wait := limiter.hit(key)) is not None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "too many attempts, try again later",
            headers={"Retry-After": str(math.ceil(wait))},
        )


async def _sign_in(
    request: Request, response: Response, session: SessionDep, user: User, settings: Settings
) -> None:
    now = _now(request)
    new = await auth.start_session(
        session, user, now, client_ip(request), request.headers.get("user-agent")
    )
    user.last_login_at, user.last_login_ip = now, client_ip(request)
    user.failed_logins, user.locked_until = 0, None
    await session.commit()
    common: dict[str, Any] = {
        "max_age": auth.SESSION_MAX_DAYS * 86400,
        "secure": settings.secure_cookies,
        "samesite": "strict",
        "path": "/",
    }
    response.set_cookie(SESSION_COOKIE, new.token, httponly=True, **common)
    # Readable by the page, which echoes it in the X-CSRF-Token header.
    response.set_cookie(CSRF_COOKIE, new.csrf, httponly=False, **common)


def _clear(response: Response, settings: Settings) -> None:
    for name in (SESSION_COOKIE, CSRF_COOKIE):
        response.delete_cookie(name, path="/", secure=settings.secure_cookies, samesite="strict")


@public.get("/config", response_model=ConfigOut)
async def auth_config(session: SessionDep) -> ConfigOut:
    s = await auth.get_settings(session)
    return ConfigOut(
        signup_enabled=s["signup_enabled"],
        signup_requires_approval=s["signup_requires_approval"],
        site_notice=s["site_notice"],
        password_min_length=passwords.MIN_LENGTH,
    )


@public.post("/login", response_model=MeOut)
async def login(
    body: LoginIn,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> MeOut:
    _check_origin(request)
    ip = client_ip(request)
    _limit(_limiters(request)[0], ip)
    now = _now(request)
    user = await auth.by_username(session, body.username)
    bad = HTTPException(status.HTTP_401_UNAUTHORIZED, "wrong username or password")
    if user is None:
        await anyio.to_thread.run_sync(passwords.burn_time)
        await auth.audit(session, "login_failed", target=body.username[:32], ip=ip)
        await session.commit()
        raise bad
    if user.locked_until is not None and user.locked_until > now:
        await anyio.to_thread.run_sync(passwords.burn_time)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "too many wrong passwords: this account is locked for a few minutes",
        )
    ok = await anyio.to_thread.run_sync(
        passwords.verify_password, body.password, user.password_hash
    )
    if not ok:
        user.failed_logins += 1
        if user.failed_logins >= auth.MAX_FAILED_LOGINS:
            user.locked_until, user.failed_logins = now + auth.LOCKOUT, 0
            await auth.audit(session, "account_locked", target=user.username, ip=ip)
        await auth.audit(session, "login_failed", target=user.username, ip=ip)
        await session.commit()
        raise bad
    if not user.is_active:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "this account is not active yet, or has been disabled by the admin",
        )
    await auth.audit(session, "login", actor=user, ip=ip)
    await _sign_in(request, response, session, user, settings)
    return me_out(user)


@public.post("/signup", response_model=MeOut, status_code=status.HTTP_201_CREATED)
async def signup(
    body: SignupIn,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> MeOut:
    _check_origin(request)
    site = await auth.get_settings(session)
    if not site["signup_enabled"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign-ups are closed")
    ip = client_ip(request)
    name = auth.normalize_username(body.username)
    if (problem := auth.username_problem(name)) is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
    if (problem := passwords.password_problem(body.password, name)) is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
    _limit(_limiters(request)[1], ip)
    hashed = await anyio.to_thread.run_sync(passwords.hash_password, body.password)
    now = _now(request)
    approval = bool(site["signup_requires_approval"])
    try:
        user = await auth.create_user(
            session,
            name,
            None,
            now=now,
            is_active=not approval,
            can_run_code=bool(site["new_users_can_run_code"]),
            display_name=body.display_name,
            password_hash=hashed,
        )
    except auth.AuthError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    await auth.audit(session, "signup", actor=user, ip=ip, needs_approval=approval)
    await auth.provision(session, user, now, request.app.state.broker_cfg.starting_balance)
    if approval:
        response.status_code = status.HTTP_202_ACCEPTED
        return me_out(user)
    await _sign_in(request, response, session, user, settings)
    return me_out(user)


@public.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    session: SessionDep,
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> Response:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        row = (
            await session.execute(
                select(UserSession).where(UserSession.token_hash == auth.hash_token(token))
            )
        ).scalar_one_or_none()
        if row is not None:
            await session.delete(row)
            await session.commit()
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear(response, settings)
    return response


@protected.get("/check")
async def auth_check() -> dict[str, bool]:
    """Lets the UI or a script verify it is signed in."""
    return {"ok": True}


@protected.get("/me", response_model=MeOut)
async def me(user: CurrentUser) -> MeOut:
    return me_out(user)


@protected.post("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: PasswordIn, request: Request, session: SessionDep, user: CurrentUser
) -> Response:
    ok = await anyio.to_thread.run_sync(
        passwords.verify_password, body.current_password, user.password_hash
    )
    if not ok:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "the current password is wrong")
    if (problem := passwords.password_problem(body.new_password, user.username)) is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
    hashed = await anyio.to_thread.run_sync(passwords.hash_password, body.new_password)
    await auth.set_password(session, user, hashed, _now(request))
    # Sign out every other browser.
    await auth.revoke_sessions(session, user.id, keep=getattr(request.state, "session_id", None))
    await auth.audit(session, "password_changed", actor=user, ip=client_ip(request))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@protected.post("/logout-everywhere", status_code=status.HTTP_204_NO_CONTENT)
async def logout_everywhere(request: Request, session: SessionDep, user: CurrentUser) -> Response:
    """Sign out every other browser."""
    await auth.revoke_sessions(session, user.id, keep=getattr(request.state, "session_id", None))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
