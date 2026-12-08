"""Managing the ways in from outside: API keys for external bots and webhooks.

Keys and webhook tokens are secrets: they are returned once, when created (or rotated),
and stored only as hashes.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from voidtrader.api.deps import CurrentUser, SessionDep, require_api_key
from voidtrader.api.routes_bots import NewAccountIn
from voidtrader.auth import service as auth
from voidtrader.auth.models import User
from voidtrader.bots.guardrails import GuardrailError
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker.models import Account
from voidtrader.connect import keys
from voidtrader.connect.gate import parse_guardrails
from voidtrader.connect.models import ApiKey, Webhook, WebhookEvent
from voidtrader.connect.signals import SignalError, parse
from voidtrader.connect.webhooks import Outcome, record, run_signal
from voidtrader.core.money import decimal_to_str

router = APIRouter(dependencies=[Depends(require_api_key)], tags=["api keys & webhooks"])

HOOK_PATH = "/api/hooks/"


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    account_id: str | None = Field(default=None, max_length=64)
    new_account: NewAccountIn | None = None
    permission: Literal["trade", "read"] = "trade"
    guardrails: dict[str, Any] | None = None


class ApiKeyPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    permission: Literal["trade", "read"] | None = None
    guardrails: dict[str, Any] | None = None


class WebhookIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    account_id: str | None = Field(default=None, max_length=64)
    new_account: NewAccountIn | None = None
    default_qty: Decimal | None = Field(default=None, gt=0)
    symbols: list[str] | None = Field(default=None, max_length=100)
    guardrails: dict[str, Any] | None = None
    enabled: bool = True


class WebhookPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    enabled: bool | None = None
    default_qty: Decimal | None = Field(default=None, ge=0, description="0 clears it")
    symbols: list[str] | None = Field(default=None, max_length=100, description="[] clears it")
    guardrails: dict[str, Any] | None = None


class TestSignalIn(BaseModel):
    message: str = Field(min_length=1, max_length=10_000)


def _guard(raw: dict[str, Any] | None) -> dict[str, Any]:
    try:
        return parse_guardrails(raw).to_dict()
    except GuardrailError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


def _symbols(raw: list[str] | None) -> list[str] | None:
    if raw is None:
        return None
    out = sorted({s.strip().upper() for s in raw if s.strip()})
    if any(len(s) > 40 for s in out):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "symbol too long")
    return out or None


async def _target_account(
    request: Request,
    session: SessionDep,
    account_id: str | None,
    new: NewAccountIn | None,
    default_name: str,
    user: User,
) -> Account:
    if (account_id is None) == (new is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give account_id or new_account")
    if account_id is not None:
        acct = await session.get(Account, account_id)
        if acct is None or not auth.owns(acct.owner_id, user):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        return acct
    assert new is not None
    await _quota(session, user, "accounts")
    now: datetime = request.app.state.clock.now()
    return await acct_svc.create_account(
        session,
        new.name or default_name,
        Decimal(str(new.cash)),
        now,
        type_=new.type,
        owner_id=user.id,
    )


async def _quota(session: SessionDep, user: User, what: str) -> None:
    try:
        await auth.check_quota(session, user, what)
    except auth.QuotaExceeded as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


async def _names(session: SessionDep, user: User) -> dict[str, str]:
    return {a.id: a.name for a in await acct_svc.list_accounts(session, user)}


async def _key(session: SessionDep, key_id: str, user: User) -> ApiKey:
    k = await session.get(ApiKey, key_id)
    if k is None or not await auth.owns_account(session, user, k.account_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
    return k


def _key_out(k: ApiKey, names: dict[str, str], secret: str | None = None) -> dict[str, Any]:
    out = {
        "id": k.id,
        "name": k.name,
        "key_id": k.key_id,
        "account_id": k.account_id,
        "account_name": names.get(k.account_id),
        "permission": k.permission,
        "guardrails": k.guardrails,
        "created_at": k.created_at,
        "last_used_at": k.last_used_at,
    }
    if secret is not None:
        out["secret"] = secret
    return out


def _hook_out(h: Webhook, names: dict[str, str], token: str | None = None) -> dict[str, Any]:
    out = {
        "id": h.id,
        "name": h.name,
        "account_id": h.account_id,
        "account_name": names.get(h.account_id),
        "enabled": h.enabled,
        "token_hint": h.token_hint,
        "default_qty": None if h.default_qty is None else decimal_to_str(h.default_qty),
        "symbols": h.symbols,
        "guardrails": h.guardrails,
        "created_at": h.created_at,
        "last_signal_at": h.last_signal_at,
    }
    if token is not None:
        out["token"] = token
        out["path"] = HOOK_PATH + token
    return out


# --------------------------------------------------------------------------- API keys


@router.get("/api-keys")
async def list_keys(session: SessionDep, user: CurrentUser) -> list[dict[str, Any]]:
    names = await _names(session, user)
    rows = (
        await session.execute(
            select(ApiKey).where(ApiKey.account_id.in_(list(names))).order_by(ApiKey.created_at)
        )
    ).scalars()
    return [_key_out(k, names) for k in rows]


@router.post("/api-keys", status_code=status.HTTP_201_CREATED)
async def create_key(
    body: ApiKeyIn, request: Request, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    """The response holds the secret. It is not stored and can't be shown again."""
    guard = _guard(body.guardrails)
    await _quota(session, user, "API keys")
    acct = await _target_account(
        request, session, body.account_id, body.new_account, f"API: {body.name.strip()}", user
    )
    key_id, secret = keys.new_key_pair()
    k = ApiKey(
        name=body.name.strip(),
        key_id=key_id,
        secret_hash=keys.hash_secret(secret),
        account_id=acct.id,
        permission=body.permission,
        guardrails=guard,
    )
    session.add(k)
    await session.commit()
    return _key_out(k, {acct.id: acct.name}, secret)


@router.patch("/api-keys/{key_id}")
async def update_key(
    key_id: str, body: ApiKeyPatch, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    k = await _key(session, key_id, user)
    if body.name is not None:
        k.name = body.name.strip()
    if body.permission is not None:
        k.permission = body.permission
    if body.guardrails is not None:
        k.guardrails = _guard(body.guardrails)
    await session.commit()
    return _key_out(k, await _names(session, user))


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_key(key_id: str, session: SessionDep, user: CurrentUser) -> Response:
    """Revoke: the key stops working at once."""
    k = await _key(session, key_id, user)
    await session.delete(k)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- webhooks


async def _hook(session: SessionDep, hook_id: str, user: User) -> Webhook:
    h = await session.get(Webhook, hook_id)
    if h is None or not await auth.owns_account(session, user, h.account_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "webhook not found")
    return h


@router.get("/webhooks")
async def list_hooks(session: SessionDep, user: CurrentUser) -> list[dict[str, Any]]:
    names = await _names(session, user)
    rows = (
        await session.execute(
            select(Webhook).where(Webhook.account_id.in_(list(names))).order_by(Webhook.created_at)
        )
    ).scalars()
    return [_hook_out(h, names) for h in rows]


@router.post("/webhooks", status_code=status.HTTP_201_CREATED)
async def create_hook(
    body: WebhookIn, request: Request, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    """The response holds the URL token. It is not stored and can't be shown again
    (rotate it to get a new one)."""
    guard = _guard(body.guardrails)
    symbols = _symbols(body.symbols)
    await _quota(session, user, "webhooks")
    acct = await _target_account(
        request, session, body.account_id, body.new_account, f"Webhook: {body.name.strip()}", user
    )
    token = keys.new_token()
    h = Webhook(
        name=body.name.strip(),
        token_hash=keys.hash_secret(token),
        token_hint=token[-4:],
        account_id=acct.id,
        enabled=body.enabled,
        default_qty=body.default_qty,
        symbols=symbols,
        guardrails=guard,
    )
    session.add(h)
    await session.commit()
    return _hook_out(h, {acct.id: acct.name}, token)


@router.patch("/webhooks/{hook_id}")
async def update_hook(
    hook_id: str, body: WebhookPatch, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    h = await _hook(session, hook_id, user)
    if body.name is not None:
        h.name = body.name.strip()
    if body.enabled is not None:
        h.enabled = body.enabled
    if body.default_qty is not None:
        h.default_qty = body.default_qty or None
    if body.symbols is not None:
        h.symbols = _symbols(body.symbols)
    if body.guardrails is not None:
        h.guardrails = _guard(body.guardrails)
    await session.commit()
    return _hook_out(h, await _names(session, user))


@router.post("/webhooks/{hook_id}/rotate")
async def rotate_hook(hook_id: str, session: SessionDep, user: CurrentUser) -> dict[str, Any]:
    """A new URL token; the old URL stops working at once."""
    h = await _hook(session, hook_id, user)
    token = keys.new_token()
    h.token_hash, h.token_hint = keys.hash_secret(token), token[-4:]
    await session.commit()
    return _hook_out(h, await _names(session, user), token)


@router.delete("/webhooks/{hook_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_hook(hook_id: str, session: SessionDep, user: CurrentUser) -> Response:
    h = await _hook(session, hook_id, user)
    await session.delete(h)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/webhooks/{hook_id}/events")
async def hook_events(
    hook_id: str,
    session: SessionDep,
    user: CurrentUser,
    limit: int = Query(default=100, ge=1, le=1000),
) -> list[dict[str, Any]]:
    await _hook(session, hook_id, user)
    rows = (
        await session.execute(
            select(WebhookEvent)
            .where(WebhookEvent.webhook_id == hook_id)
            .order_by(WebhookEvent.ts.desc(), WebhookEvent.id.desc())
            .limit(limit)
        )
    ).scalars()
    return [
        {
            "id": e.id,
            "ts": e.ts,
            "status": e.status,
            "message": e.message,
            "payload": e.payload,
            "order_id": e.order_id,
        }
        for e in rows
    ]


@router.post("/webhooks/{hook_id}/test")
async def test_hook(
    hook_id: str, body: TestSignalIn, request: Request, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    """Run a message exactly as if it had arrived at the webhook URL (orders are real
    paper orders), even while the webhook is paused."""
    h = await _hook(session, hook_id, user)
    now: datetime = request.app.state.clock.now()
    try:
        outcome = await run_signal(
            session,
            request.app.state.sessionmaker,
            request.app.state.redis,
            request.app.state.broker_cfg,
            now,
            h,
            parse(body.message.encode()),
        )
    except SignalError as exc:
        outcome = Outcome("error", str(exc), http_status=400)
    ev = await record(session, hook_id, now, outcome, body.message)
    return {
        "ok": outcome.status in ("ok", "ignored"),
        "status": outcome.status,
        "message": outcome.message,
        "order_id": outcome.order_id,
        "event_id": ev.id,
    }
