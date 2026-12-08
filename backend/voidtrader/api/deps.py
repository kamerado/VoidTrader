"""Shared FastAPI dependencies: settings, DB sessions, signing in.

A request is signed in either by a browser session (an HttpOnly cookie, plus a CSRF token
header on anything that changes data) or, for scripts, by ``VT_API_KEY`` as
``X-API-Key: <key>`` / ``Authorization: Bearer <key>``, which acts as the primary admin.
"""

from __future__ import annotations

import math
import secrets
from collections.abc import AsyncIterator
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voidtrader.auth import service as auth
from voidtrader.auth.models import User
from voidtrader.connect.ratelimit import RateLimiter
from voidtrader.core.config import Settings

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_bearer = HTTPBearer(auto_error=False)

SESSION_COOKIE = "vt_session"
CSRF_COOKIE = "vt_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    maker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with maker() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]


def client_ip(request: Request) -> str:
    settings: Settings = request.app.state.settings
    if settings.client_ip_header:
        value = request.headers.get(settings.client_ip_header, "").split(",")[0].strip()
        if value:
            return value[:64]
    return request.client.host if request.client else "?"


def origin_ok(settings: Settings, origin: str | None) -> bool:
    """With VT_PUBLIC_ORIGIN set, a browser request must come from a page on it."""
    if not settings.public_origin or origin is None:
        return True  # not configured, or not a browser (browsers send Origin on writes)
    want = urlsplit(settings.public_origin.rstrip("/"))
    got = urlsplit(origin)
    return (got.scheme, got.netloc) == (want.scheme, want.netloc)


def _limiter(request: Request) -> RateLimiter:
    lim: RateLimiter | None = getattr(request.app.state, "user_limiter", None)
    if lim is None:
        lim = request.app.state.user_limiter = RateLimiter(
            request.app.state.settings.rate_limit_per_minute
        )
    return lim


async def current_user(
    request: Request,
    session: SessionDep,
    settings: Annotated[Settings, Depends(get_settings_dep)],
    header_key: Annotated[str | None, Security(_api_key_header)] = None,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)] = None,
) -> User:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="sign in first",
        headers={"WWW-Authenticate": "Bearer"},
    )
    now = request.app.state.clock.now()
    supplied = header_key or (bearer.credentials if bearer else None)
    user: User | None = None
    if supplied:
        expected = settings.api_key.get_secret_value()
        if not settings.allow_api_key_auth or not secrets.compare_digest(
            supplied.encode(), expected.encode()
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or missing API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        pw = settings.admin_password.get_secret_value() if settings.admin_password else None
        user, _ = await auth.ensure_primary_admin(session, settings.admin_username, pw, now)
        await session.commit()
    else:
        token = request.cookies.get(SESSION_COOKIE)
        found = await auth.resolve_session(session, token, now) if token else None
        if found is None:
            raise unauthorized
        sess, user = found
        if request.method not in SAFE_METHODS:
            csrf_cookie = request.cookies.get(CSRF_COOKIE, "")
            csrf_header = request.headers.get(CSRF_HEADER, "")
            if (
                not csrf_cookie
                or not secrets.compare_digest(csrf_cookie.encode(), csrf_header.encode())
                or not origin_ok(settings, request.headers.get("origin"))
            ):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "missing or wrong CSRF token")
        request.state.session_id = sess.id
    if (wait := _limiter(request).hit(user.id)) is not None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "too many requests, slow down",
            headers={"Retry-After": str(math.ceil(wait))},
        )
    request.state.user = user
    return user


def require_admin(user: Annotated[User, Depends(current_user)]) -> User:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admins only")
    return user


#: Kept for routers that only need "signed in"; same as ``current_user``.
require_api_key = current_user

CurrentUser = Annotated[User, Depends(current_user)]
AdminUser = Annotated[User, Depends(require_admin)]
