"""Users, sessions, site settings, ownership checks and per-user limits."""

from __future__ import annotations

import contextlib
import hashlib
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from voidtrader.auth import passwords
from voidtrader.auth.models import AppSetting, AuditEvent, Role, User, UserSession
from voidtrader.backtest.models import BacktestRun, RunStatus, StrategyCode
from voidtrader.bots.models import Bot
from voidtrader.broker.models import Account
from voidtrader.connect.models import ApiKey, Webhook
from voidtrader.watchlists.models import Watchlist

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
RESERVED = {"root", "system", "support", "voidtrader", "null", "undefined", "api"}

SESSION_DAYS = 7
SESSION_MAX_DAYS = 30
TOUCH_EVERY = timedelta(minutes=5)
MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)

#: Site settings the admin edits, with their defaults and types.
DEFAULTS: dict[str, Any] = {
    "signup_enabled": False,
    #: New sign-ups start disabled until an admin turns them on.
    "signup_requires_approval": False,
    #: New sign-ups may write their own strategy code (runs as Python on the server).
    "new_users_can_run_code": False,
    #: Shown at the top of every page when set.
    "site_notice": "",
    "max_accounts_per_user": 5,
    "max_strategies_per_user": 25,
    "max_watchlists_per_user": 10,
    "max_running_bots_per_user": 2,
    "max_active_backtests_per_user": 2,
    "max_api_keys_per_user": 5,
    "max_webhooks_per_user": 5,
}
LIMITS = {
    "accounts": "max_accounts_per_user",
    "strategies": "max_strategies_per_user",
    "watchlists": "max_watchlists_per_user",
    "running bots": "max_running_bots_per_user",
    "queued or running backtests": "max_active_backtests_per_user",
    "API keys": "max_api_keys_per_user",
    "webhooks": "max_webhooks_per_user",
}


class AuthError(ValueError):
    pass


class QuotaExceeded(Exception):
    pass


class CodeNotAllowed(Exception):
    pass


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_username(raw: str) -> str:
    return raw.strip().lower()


def username_problem(name: str) -> str | None:
    if not USERNAME_RE.match(name):
        return "3-32 characters: letters, digits, '.', '_' or '-', starting with a letter or digit"
    if name in RESERVED:
        return "that username is reserved"
    return None


# --------------------------------------------------------------------------- settings


def _coerce(key: str, value: Any) -> Any:
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10_000:
            raise ValueError(f"{key} must be a whole number from 0 to 10000")
        return value
    if not isinstance(value, str) or len(value) > 500:
        raise ValueError(f"{key} must be text of at most 500 characters")
    return value.strip()


async def get_settings(session: AsyncSession) -> dict[str, Any]:
    rows = (await session.execute(select(AppSetting))).scalars().all()
    out = dict(DEFAULTS)
    for r in rows:
        if r.key in DEFAULTS:
            with contextlib.suppress(ValueError):  # a bad stored value keeps the default
                out[r.key] = _coerce(r.key, r.value)
    return out


async def get_setting(session: AsyncSession, key: str) -> Any:
    return (await get_settings(session))[key]


async def update_settings(session: AsyncSession, changes: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in changes.items():
        if key not in DEFAULTS:
            raise ValueError(f"unknown setting {key!r}")
        clean[key] = _coerce(key, value)
    for key, value in clean.items():
        row = await session.get(AppSetting, key)
        if row is None:
            session.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    await session.flush()
    return await get_settings(session)


# --------------------------------------------------------------------------- audit


async def audit(
    session: AsyncSession,
    action: str,
    actor: User | None = None,
    target: str | None = None,
    ip: str | None = None,
    **detail: Any,
) -> None:
    session.add(
        AuditEvent(
            action=action,
            actor_id=actor.id if actor else None,
            actor=actor.username if actor else None,
            target=target[:80] if target else None,
            detail=detail,
            ip=ip,
        )
    )


# --------------------------------------------------------------------------- users


async def get_user(session: AsyncSession, user_id: str) -> User | None:
    return await session.get(User, user_id)


async def by_username(session: AsyncSession, username: str) -> User | None:
    return (
        await session.execute(select(User).where(User.username == normalize_username(username)))
    ).scalar_one_or_none()


async def list_users(session: AsyncSession) -> Sequence[User]:
    return (await session.execute(select(User).order_by(User.created_at))).scalars().all()


async def create_user(
    session: AsyncSession,
    username: str,
    password: str | None,
    *,
    now: datetime,
    role: Role = Role.USER,
    is_active: bool = True,
    can_run_code: bool = False,
    display_name: str | None = None,
    password_hash: str | None = None,
) -> User:
    """``password_hash`` lets callers hash off the event loop (scrypt takes ~0.1 s)."""
    name = normalize_username(username)
    if (problem := username_problem(name)) is not None:
        raise AuthError(problem)
    if await by_username(session, name) is not None:
        raise AuthError("that username is taken")
    if password_hash is None:
        if password is None:
            password_hash = passwords.UNUSABLE
        else:
            if (problem := passwords.password_problem(password, name)) is not None:
                raise AuthError(problem)
            password_hash = passwords.hash_password(password)
    user = User(
        username=name,
        display_name=(display_name or "").strip()[:64] or None,
        password_hash=password_hash,
        role=role.value,
        is_active=is_active,
        can_run_code=can_run_code,
        password_changed_at=now if password_hash != passwords.UNUSABLE else None,
    )
    session.add(user)
    await session.flush()
    return user


async def provision(session: AsyncSession, user: User, now: datetime, balance: Decimal) -> None:
    """A starter paper account and watchlist for a new user."""
    from voidtrader.broker import accounts as acct_svc
    from voidtrader.watchlists import service as wl_svc

    await acct_svc.create_account(session, "Paper", balance, now, owner_id=user.id)
    await wl_svc.create_default_watchlist(session, user.id)


async def revoke_sessions(session: AsyncSession, user_id: str, keep: str | None = None) -> int:
    stmt = delete(UserSession).where(UserSession.user_id == user_id)
    if keep is not None:
        stmt = stmt.where(UserSession.id != keep)
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def set_password(session: AsyncSession, user: User, new_hash: str, now: datetime) -> None:
    user.password_hash = new_hash
    user.password_changed_at = now
    user.failed_logins = 0
    user.locked_until = None


async def counts(session: AsyncSession) -> dict[str, dict[str, int]]:
    """Accounts, strategies, bots and backtests per user."""
    out: dict[str, dict[str, int]] = {}

    async def tally(label: str, stmt: Any) -> None:
        for owner, n in (await session.execute(stmt)).all():
            if owner is not None:
                out.setdefault(owner, {})[label] = int(n)

    await tally("accounts", select(Account.owner_id, func.count()).group_by(Account.owner_id))
    await tally(
        "strategies", select(StrategyCode.owner_id, func.count()).group_by(StrategyCode.owner_id)
    )
    await tally(
        "backtests", select(BacktestRun.owner_id, func.count()).group_by(BacktestRun.owner_id)
    )
    await tally(
        "bots",
        select(Account.owner_id, func.count())
        .select_from(Bot)
        .join(Account, Account.id == Bot.account_id)
        .group_by(Account.owner_id),
    )
    await tally(
        "running_bots",
        select(Account.owner_id, func.count())
        .select_from(Bot)
        .join(Account, Account.id == Bot.account_id)
        .where(Bot.desired == "running")
        .group_by(Account.owner_id),
    )
    return out


# --------------------------------------------------------------------------- sessions


@dataclass
class NewSession:
    token: str
    csrf: str
    row: UserSession


async def start_session(
    session: AsyncSession, user: User, now: datetime, ip: str | None, user_agent: str | None
) -> NewSession:
    token = secrets.token_urlsafe(32)
    row = UserSession(
        token_hash=hash_token(token),
        user_id=user.id,
        created_at=now,
        expires_at=now + timedelta(days=SESSION_DAYS),
        last_seen_at=now,
        ip=ip,
        user_agent=(user_agent or "")[:200] or None,
    )
    session.add(row)
    # Forget long-expired sessions now and then.
    await session.execute(delete(UserSession).where(UserSession.expires_at < now))
    await session.flush()
    return NewSession(token, secrets.token_urlsafe(24), row)


async def resolve_session(
    session: AsyncSession, token: str, now: datetime
) -> tuple[UserSession, User] | None:
    if not 20 <= len(token) <= 100:
        return None
    row = (
        await session.execute(
            select(UserSession).where(UserSession.token_hash == hash_token(token))
        )
    ).scalar_one_or_none()
    if row is None or row.expires_at <= now:
        return None
    user = await session.get(User, row.user_id)
    if user is None or not user.is_active:
        return None
    if now - row.last_seen_at >= TOUCH_EVERY:
        row.last_seen_at = now
        # Sliding expiry, capped at SESSION_MAX_DAYS after sign-in.
        row.expires_at = min(
            now + timedelta(days=SESSION_DAYS), row.created_at + timedelta(days=SESSION_MAX_DAYS)
        )
        await session.commit()
    return row, user


# --------------------------------------------------------------------------- primary admin


async def ensure_primary_admin(
    session: AsyncSession,
    username: str,
    password: str | None,
    now: datetime,
    generate_password: bool = False,
) -> tuple[User, str | None]:
    """The primary admin, created on first use. Returns (user, generated password), the
    password only when one was made up here because none was configured. Without a
    password and without ``generate_password`` it can't sign in with one until it is set."""
    user = (await session.execute(select(User).where(User.is_primary))).scalar_one_or_none()
    if user is not None:
        return user, None
    name = normalize_username(username) or "admin"
    existing = await by_username(session, name)
    if existing is not None:
        existing.is_primary, existing.role, existing.is_active = True, Role.ADMIN.value, True
        await session.flush()
        return existing, None
    generated = None
    if not password and generate_password:
        generated = password = secrets.token_urlsafe(18)
    user = User(
        username=name,
        password_hash=passwords.hash_password(password) if password else passwords.UNUSABLE,
        role=Role.ADMIN.value,
        is_active=True,
        can_run_code=True,
        is_primary=True,
        password_changed_at=now if password else None,
    )
    session.add(user)
    await session.flush()
    return user, generated


async def claim_orphans(session: AsyncSession, user: User) -> None:
    """Give rows from before user accounts existed to the primary admin."""
    for model in (Account, StrategyCode, BacktestRun, Watchlist):
        await session.execute(
            update(model).where(model.owner_id.is_(None)).values(owner_id=user.id)
        )


# --------------------------------------------------------------------------- ownership


def owned(col: InstrumentedAttribute[str | None], user: User) -> ColumnElement[bool]:
    """WHERE clause: rows this user owns."""
    if user.is_primary:
        return or_(col == user.id, col.is_(None))
    return col == user.id


def owns(owner_id: str | None, user: User) -> bool:
    return owner_id == user.id or (owner_id is None and user.is_primary)


async def owns_account(session: AsyncSession, user: User, account_id: str) -> bool:
    acct = await session.get(Account, account_id)
    return acct is not None and owns(acct.owner_id, user)


async def owner_active(session: AsyncSession, owner_id: str | None) -> bool:
    """Whether a row's owner may still use it (rows without an owner: yes)."""
    if owner_id is None:
        return True
    owner = await session.get(User, owner_id)
    return owner is not None and owner.is_active


# --------------------------------------------------------------------------- limits


async def _usage(session: AsyncSession, user: User, what: str) -> int:
    stmt: Any
    if what == "accounts":
        stmt = select(func.count()).select_from(Account).where(owned(Account.owner_id, user))
    elif what == "strategies":
        stmt = (
            select(func.count()).select_from(StrategyCode).where(owned(StrategyCode.owner_id, user))
        )
    elif what == "watchlists":
        stmt = select(func.count()).select_from(Watchlist).where(owned(Watchlist.owner_id, user))
    elif what == "queued or running backtests":
        stmt = (
            select(func.count())
            .select_from(BacktestRun)
            .where(
                owned(BacktestRun.owner_id, user),
                BacktestRun.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]),
            )
        )
    elif what == "running bots":
        stmt = (
            select(func.count())
            .select_from(Bot)
            .join(Account, Account.id == Bot.account_id)
            .where(owned(Account.owner_id, user), Bot.desired == "running")
        )
    elif what == "API keys":
        stmt = (
            select(func.count())
            .select_from(ApiKey)
            .join(Account, Account.id == ApiKey.account_id)
            .where(owned(Account.owner_id, user))
        )
    elif what == "webhooks":
        stmt = (
            select(func.count())
            .select_from(Webhook)
            .join(Account, Account.id == Webhook.account_id)
            .where(owned(Account.owner_id, user))
        )
    else:  # pragma: no cover
        raise KeyError(what)
    return int((await session.execute(stmt)).scalar_one())


async def check_quota(session: AsyncSession, user: User, what: str, adding: int = 1) -> None:
    """Raise QuotaExceeded if ``user`` may not have ``adding`` more of ``what``.
    Admins have no limits."""
    if user.is_admin:
        return
    limit = int(await get_setting(session, LIMITS[what]))
    used = await _usage(session, user, what)
    if used + adding > limit:
        raise QuotaExceeded(f"limit reached: at most {limit} {what} per user")


# --------------------------------------------------------------------------- strategy code


def library_code() -> set[str]:
    from voidtrader.api.routes_backtest import templates

    return {_canon(t.code) for t in templates()}


def _canon(code: str) -> str:
    return code.replace("\r\n", "\n").strip()


def check_code(user: User, code: str) -> None:
    """Raise CodeNotAllowed unless ``user`` may run ``code``: anything for admins and
    users allowed to write code, otherwise only the built-in strategy library unchanged."""
    if user.may_run_code:
        return
    if _canon(code) not in library_code():
        raise CodeNotAllowed(
            "custom strategy code is turned off for your account: use a strategy from the "
            "library as it is (you can change its parameters)"
        )
