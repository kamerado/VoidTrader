"""The webhook URL itself: POST /api/hooks/{token}. No API key — the token in the URL is
the secret, because TradingView (and most alert senders) can't set headers."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from voidtrader.api.deps import SessionDep, client_ip
from voidtrader.auth.service import owner_active
from voidtrader.broker.models import Account
from voidtrader.connect import keys
from voidtrader.connect.models import Webhook
from voidtrader.connect.ratelimit import RateLimiter
from voidtrader.connect.signals import MAX_BODY, SignalError, parse
from voidtrader.connect.webhooks import Outcome, record, run_signal

router = APIRouter(tags=["webhooks"])

#: Signals per webhook per minute; more are rejected (and logged).
SIGNALS_PER_MINUTE = 30
_limiter = RateLimiter(SIGNALS_PER_MINUTE)
_misses = RateLimiter(60)  # unknown tokens, per client address


def _reply(outcome: Outcome) -> JSONResponse:
    return JSONResponse(
        status_code=outcome.http_status,
        content={
            "ok": outcome.status in ("ok", "ignored"),
            "status": outcome.status,
            "message": outcome.message,
            "order_id": outcome.order_id,
        },
    )


@router.post("/hooks/{token}", include_in_schema=False)
async def receive(token: str, request: Request, session: SessionDep) -> JSONResponse:
    client = client_ip(request)
    hook = None
    if 16 <= len(token) <= 64:
        hook = (
            await session.execute(
                select(Webhook).where(Webhook.token_hash == keys.hash_secret(token))
            )
        ).scalar_one_or_none()
    if hook is None:
        if _misses.hit(client) is not None:
            return JSONResponse(status_code=429, content={"ok": False, "message": "slow down"})
        return JSONResponse(status_code=404, content={"ok": False, "message": "unknown webhook"})
    body = await request.body()
    payload = body[:MAX_BODY].decode("utf-8", "replace")
    now: datetime = request.app.state.clock.now()
    acct = await session.get(Account, hook.account_id)
    if acct is not None and not await owner_active(session, acct.owner_id):
        outcome = Outcome(
            "ignored", "the account that owns this webhook is disabled", http_status=403
        )
    elif not hook.enabled:
        outcome = Outcome("ignored", "the webhook is paused", http_status=409)
    elif _limiter.hit(hook.id) is not None:
        outcome = Outcome(
            "rejected", f"too many signals (over {SIGNALS_PER_MINUTE} a minute)", http_status=429
        )
    else:
        try:
            outcome = await run_signal(
                session,
                request.app.state.sessionmaker,
                request.app.state.redis,
                request.app.state.broker_cfg,
                now,
                hook,
                parse(body),
            )
        except SignalError as exc:
            outcome = Outcome("error", str(exc), http_status=400)
    await record(session, hook.id, now, outcome, payload)
    return _reply(outcome)
