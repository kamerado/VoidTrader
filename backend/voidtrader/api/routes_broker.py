"""Simulated broker over HTTP: accounts, orders, fills, positions, activity.

Order flow (like a real broker API): POST /orders validates and risk-checks, then returns
the accepted order (status "new"). The fill engine fills it moments later; the result
arrives on the WebSocket stream (``subscribe_account``) or via GET /orders/{id}.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import select

from voidtrader.api.deps import SessionDep, require_api_key
from voidtrader.api.schemas import DecimalStr, InstrumentOut
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.models import (
    OPEN_STATUSES,
    Account,
    Fill,
    LedgerEntry,
    Order,
    OrderEvent,
    OrderType,
    Side,
    TimeInForce,
)
from voidtrader.broker.notify import (
    fill_dict,
    notify_engine,
    order_dict,
    publish_account_changed,
    publish_order,
)
from voidtrader.core.clock import Clock
from voidtrader.marketdata import keys

router = APIRouter(dependencies=[Depends(require_api_key)], tags=["broker"])

QUOTE_WAIT_SECONDS = 3.0


# --------------------------------------------------------------------------- helpers


def _clock(request: Request) -> Clock:
    clock: Clock = request.app.state.clock
    return clock


def _cfg(request: Request) -> BrokerConfig:
    cfg: BrokerConfig = request.app.state.broker_cfg
    return cfg


async def get_quotes(redis: Redis | None, instrument_ids: list[str]) -> dict[str, QuoteView]:
    if redis is None or not instrument_ids:
        return {}
    raw = await redis.mget([keys.snapshot_key(i) for i in instrument_ids])
    return {
        iid: QuoteView.from_dict(json.loads(r))
        for iid, r in zip(instrument_ids, raw, strict=True)
        if r
    }


async def wait_for_quote(
    redis: Redis | None, instrument_id: str, wait: float = QUOTE_WAIT_SECONDS
) -> QuoteView | None:
    """Latest quote; if the worker isn't streaming this instrument yet, ask it to and wait."""
    if redis is None:
        return None
    if q := (await get_quotes(redis, [instrument_id])).get(instrument_id):
        return q
    await redis.set(keys.want_key(instrument_id), "1", ex=keys.WANT_TTL_SECONDS)
    await redis.publish(keys.CONTROL_CHANNEL, "reconcile")
    for _ in range(int(wait / 0.2)):
        await asyncio.sleep(0.2)
        if q := (await get_quotes(redis, [instrument_id])).get(instrument_id):
            return q
    return None


async def _account(session: SessionDep, account_id: str) -> Account:
    acct = await session.get(Account, account_id)
    if acct is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
    return acct


# --------------------------------------------------------------------------- schemas


class AccountIn(BaseModel):
    name: str = Field(default="Paper", min_length=1, max_length=64)
    starting_balance: Decimal = Field(default=Decimal(100_000), gt=0, le=1_000_000_000)


class AmountIn(BaseModel):
    amount: Decimal = Field(description="Positive to deposit, negative to withdraw")


class AccountOut(BaseModel):
    id: str
    name: str
    type: str
    base_currency: str
    starting_balance: DecimalStr
    cash: DecimalStr
    reserved: DecimalStr = Field(description="Cash held for working buy orders")
    buying_power: DecimalStr
    positions_value: DecimalStr
    equity: DecimalStr = Field(description="Cash + market value of positions")
    capital: DecimalStr = Field(description="Net deposits")
    realized_pnl: DecimalStr
    unrealized_pnl: DecimalStr
    total_pnl: DecimalStr = Field(description="Equity - net deposits")


class PositionOut(BaseModel):
    instrument: InstrumentOut
    qty: DecimalStr
    avg_price: DecimalStr = Field(description="Cost basis per unit, incl. buy commissions")
    cost_basis: DecimalStr
    mark_price: DecimalStr | None = Field(description="Bid (what you could sell for now)")
    market_value: DecimalStr | None
    unrealized_pnl: DecimalStr | None
    unrealized_pnl_pct: DecimalStr | None
    opened_at: datetime


class OrderIn(BaseModel):
    account_id: str = Field(max_length=64)
    instrument_id: str = Field(max_length=64)
    side: Side
    type: OrderType = OrderType.MARKET
    qty: Decimal = Field(gt=0)
    tif: TimeInForce = TimeInForce.DAY
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    client_order_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Your id; retries with it are idempotent",
    )
    source: Literal["ui", "api", "bot"] = "api"


class ReplaceIn(BaseModel):
    qty: Decimal | None = Field(default=None, gt=0)
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None


class OrderOut(BaseModel):
    id: str
    client_order_id: str
    account_id: str
    instrument_id: str
    symbol: str
    side: str
    type: str
    tif: str
    qty: str
    filled_qty: str
    limit_price: str | None
    stop_price: str | None
    avg_fill_price: str | None
    status: str
    triggered: bool
    reject_reason: str | None
    source: str
    created_at: str | None
    updated_at: str | None
    expires_at: str | None
    closed_at: str | None


class FillOut(BaseModel):
    id: str
    order_id: str
    account_id: str
    instrument_id: str
    symbol: str
    ts: str | None
    side: str
    qty: str
    price: str
    notional: str
    commission: str
    liquidity: str
    realized_pnl: str | None


class OrderEventOut(BaseModel):
    ts: datetime
    exec_type: str
    status: str
    fill_id: str | None
    details: dict[str, Any]


class OrderDetailOut(OrderOut):
    events: list[OrderEventOut]
    fills: list[FillOut]


class ActivityOut(BaseModel):
    ts: datetime
    kind: str
    ledger: str
    amount: DecimalStr
    currency: str
    memo: str | None
    instrument_id: str | None
    order_id: str | None
    fill_id: str | None


def _account_out(v: acct_svc.AccountValue) -> AccountOut:
    a = v.account
    return AccountOut(
        id=a.id,
        name=a.name,
        type=a.type.value,
        base_currency=a.base_currency,
        starting_balance=a.starting_balance,
        cash=v.cash,
        reserved=v.reserved,
        buying_power=v.buying_power,
        positions_value=v.positions_value,
        equity=v.equity,
        capital=v.capital,
        realized_pnl=v.realized_pnl,
        unrealized_pnl=v.unrealized_pnl,
        total_pnl=v.total_pnl,
    )


async def _valued(request: Request, session: SessionDep, acct: Account) -> acct_svc.AccountValue:
    from voidtrader.broker.models import Position

    ids = list(
        (
            await session.execute(
                select(Position.instrument_id).where(Position.account_id == acct.id)
            )
        ).scalars()
    )
    quotes = await get_quotes(request.app.state.redis, ids)
    return await acct_svc.value_account(session, acct, quotes, _cfg(request))


# --------------------------------------------------------------------------- accounts


@router.get("/accounts", response_model=list[AccountOut])
async def list_accounts(request: Request, session: SessionDep) -> list[AccountOut]:
    return [
        _account_out(await _valued(request, session, a))
        for a in await acct_svc.list_accounts(session)
    ]


@router.post("/accounts", response_model=AccountOut, status_code=status.HTTP_201_CREATED)
async def create_account(body: AccountIn, request: Request, session: SessionDep) -> AccountOut:
    acct = await acct_svc.create_account(
        session, body.name, body.starting_balance, _clock(request).now()
    )
    return _account_out(await _valued(request, session, acct))


@router.get("/accounts/{account_id}", response_model=AccountOut)
async def get_account(account_id: str, request: Request, session: SessionDep) -> AccountOut:
    return _account_out(await _valued(request, session, await _account(session, account_id)))


@router.post("/accounts/{account_id}/deposit", response_model=AccountOut)
async def deposit(
    account_id: str, body: AmountIn, request: Request, session: SessionDep
) -> AccountOut:
    await _account(session, account_id)
    try:
        await acct_svc.deposit(session, account_id, body.amount, _clock(request).now())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await publish_account_changed(request.app.state.redis, account_id)
    return await get_account(account_id, request, session)


@router.post("/accounts/{account_id}/reset", response_model=AccountOut)
async def reset(account_id: str, request: Request, session: SessionDep) -> AccountOut:
    """Cancel working orders, close all positions without trading, restore the starting
    balance. Order and fill history is kept."""
    await _account(session, account_id)
    canceled = await acct_svc.reset_account(session, account_id, _clock(request).now())
    redis = request.app.state.redis
    for o in canceled:
        await notify_engine(redis, o.id)
        await publish_order(redis, o)
    await publish_account_changed(redis, account_id)
    return await get_account(account_id, request, session)


@router.get("/accounts/{account_id}/positions", response_model=list[PositionOut])
async def positions(account_id: str, request: Request, session: SessionDep) -> list[PositionOut]:
    v = await _valued(request, session, await _account(session, account_id))
    out = []
    for pv in v.positions:
        p = pv.position
        pct = (
            (pv.unrealized_pnl / p.cost_basis * 100).quantize(Decimal("0.01"))
            if (pv.unrealized_pnl is not None and p.cost_basis)
            else None
        )
        out.append(
            PositionOut(
                instrument=InstrumentOut.model_validate(p.instrument),
                qty=p.qty,
                avg_price=(p.cost_basis / p.qty).quantize(Decimal("1e-8")),
                cost_basis=p.cost_basis,
                mark_price=pv.price,
                market_value=pv.market_value,
                unrealized_pnl=pv.unrealized_pnl,
                unrealized_pnl_pct=pct,
                opened_at=p.opened_at,
            )
        )
    return out


@router.get("/accounts/{account_id}/activity", response_model=list[ActivityOut])
async def activity(
    account_id: str, session: SessionDep, limit: Annotated[int, Query(ge=1, le=1000)] = 200
) -> list[ActivityOut]:
    """Ledger entries, newest first — every cash movement, with the trade that caused it."""
    await _account(session, account_id)
    rows = (
        (
            await session.execute(
                select(LedgerEntry)
                .where(LedgerEntry.account_id == account_id)
                .order_by(LedgerEntry.ts.desc(), LedgerEntry.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        ActivityOut(
            ts=r.ts,
            kind=r.kind,
            ledger=r.ledger.value,
            amount=r.amount,
            currency=r.currency,
            memo=r.memo,
            instrument_id=r.instrument_id,
            order_id=r.order_id,
            fill_id=r.fill_id,
        )
        for r in rows
    ]


# --------------------------------------------------------------------------- orders


@router.post(
    "/orders",
    response_model=OrderOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Duplicate client_order_id: existing order"},
        422: {"description": "Rejected (reason in `detail`)"},
    },
)
async def place_order(
    body: OrderIn, request: Request, response: Response, session: SessionDep
) -> Any:
    await _account(session, body.account_id)
    redis = request.app.state.redis
    if body.type is OrderType.MARKET:
        quote = await wait_for_quote(redis, body.instrument_id)
    else:
        quote = (await get_quotes(redis, [body.instrument_id])).get(body.instrument_id)
    req = oms.OrderRequest(
        account_id=body.account_id,
        instrument_id=body.instrument_id,
        side=body.side,
        type=body.type,
        qty=body.qty,
        tif=body.tif,
        limit_price=body.limit_price,
        stop_price=body.stop_price,
        client_order_id=body.client_order_id,
        source=body.source,
    )
    try:
        order, created = await oms.place_order(
            session, req, quote, _clock(request).now(), _cfg(request)
        )
    except oms.NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except oms.OrderRejected as exc:
        await publish_order(redis, exc.order)
        return JSONResponse(
            status_code=422,
            content={"detail": exc.order.reject_reason, "order": order_dict(exc.order)},
        )
    if created:
        await notify_engine(redis, order.id)
        await publish_order(redis, order)
    else:
        response.status_code = status.HTTP_200_OK
    return order_dict(order)


@router.get("/orders", response_model=list[OrderOut])
async def list_orders(
    session: SessionDep,
    account_id: str,
    status_filter: Annotated[Literal["open", "closed", "all"], Query(alias="status")] = "all",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    stmt = select(Order).where(Order.account_id == account_id)
    if status_filter == "open":
        stmt = stmt.where(Order.status.in_(OPEN_STATUSES))
    elif status_filter == "closed":
        stmt = stmt.where(Order.status.not_in(OPEN_STATUSES))
    rows = (await session.execute(stmt.order_by(Order.created_at.desc()).limit(limit))).scalars()
    return [order_dict(o) for o in rows]


@router.get("/orders/{order_id}", response_model=OrderDetailOut)
async def get_order(order_id: str, session: SessionDep) -> dict[str, Any]:
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    events = (
        (
            await session.execute(
                select(OrderEvent).where(OrderEvent.order_id == order_id).order_by(OrderEvent.ts)
            )
        )
        .scalars()
        .all()
    )
    fills = (
        (await session.execute(select(Fill).where(Fill.order_id == order_id).order_by(Fill.ts)))
        .scalars()
        .all()
    )
    return {
        **order_dict(order),
        "events": [
            {
                "ts": e.ts,
                "exec_type": e.exec_type.value,
                "status": e.status.value,
                "fill_id": e.fill_id,
                "details": e.details,
            }
            for e in events
        ],
        "fills": [fill_dict(f, order.instrument.symbol) for f in fills],
    }


async def _owner(session: SessionDep, order_id: str) -> str:
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    return order.account_id


@router.delete("/orders/{order_id}", response_model=OrderOut)
async def cancel_order(order_id: str, request: Request, session: SessionDep) -> dict[str, Any]:
    account_id = await _owner(session, order_id)
    try:
        order = await oms.cancel_order(session, account_id, order_id, _clock(request).now())
    except oms.OrderNotOpen as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await notify_engine(request.app.state.redis, order.id)
    await publish_order(request.app.state.redis, order)
    return order_dict(order)


@router.patch("/orders/{order_id}", response_model=OrderOut)
async def replace_order(
    order_id: str, body: ReplaceIn, request: Request, session: SessionDep
) -> dict[str, Any]:
    account_id = await _owner(session, order_id)
    redis = request.app.state.redis
    order = await session.get(Order, order_id)
    assert order is not None
    quote = (await get_quotes(redis, [order.instrument_id])).get(order.instrument_id)
    try:
        order = await oms.replace_order(
            session,
            account_id,
            order_id,
            _clock(request).now(),
            _cfg(request),
            quote,
            body.qty,
            body.limit_price,
            body.stop_price,
        )
    except oms.OrderNotOpen as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await notify_engine(redis, order.id)
    await publish_order(redis, order)
    return order_dict(order)


@router.get("/fills", response_model=list[FillOut])
async def list_fills(
    session: SessionDep, account_id: str, limit: Annotated[int, Query(ge=1, le=1000)] = 200
) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(Fill, Order)
            .join(Order, Order.id == Fill.order_id)
            .where(Fill.account_id == account_id)
            .order_by(Fill.ts.desc())
            .limit(limit)
        )
    ).all()
    return [fill_dict(f, o.instrument.symbol) for f, o in rows]
