"""Simulated broker over HTTP: accounts, orders, fills, positions, activity.

Order flow (like a real broker API): POST /orders validates and risk-checks, then returns
the accepted order (status "new"). The fill engine fills it moments later; the result
arrives on the WebSocket stream (``subscribe_account``) or via GET /orders/{id}.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import or_, select

from voidtrader.api.deps import CurrentUser, SessionDep, require_api_key
from voidtrader.api.schemas import DecimalStr, InstrumentOut
from voidtrader.auth import service as auth
from voidtrader.auth.models import User
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig, QuoteView
from voidtrader.broker.equity import day_start_baseline, equity_history
from voidtrader.broker.ledger import cash_round
from voidtrader.broker.margin import day_trade_count
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    AccountType,
    Fill,
    LedgerEntry,
    MarginCall,
    Order,
    OrderClass,
    OrderEvent,
    OrderType,
    Position,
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
from voidtrader.corporate.apply import describe
from voidtrader.corporate.models import CorporateAction, CorporateActionEntry
from voidtrader.marketdata import keys
from voidtrader.refdata.models import Instrument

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


async def _account(session: SessionDep, account_id: str, user: User) -> Account:
    acct = await session.get(Account, account_id)
    if acct is None or not auth.owns(acct.owner_id, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
    return acct


# --------------------------------------------------------------------------- schemas


class AccountIn(BaseModel):
    name: str = Field(default="Paper", min_length=1, max_length=64)
    starting_balance: Decimal = Field(default=Decimal(100_000), gt=0, le=1_000_000_000)
    type: AccountType = Field(
        default=AccountType.CASH,
        description="cash: spend only your cash; margin: borrow against positions, sell short",
    )


class AmountIn(BaseModel):
    amount: Decimal = Field(description="Positive to deposit, negative to withdraw")


class MarginCallOut(BaseModel):
    id: str
    kind: str = Field(description="maintenance | regt")
    amount: DecimalStr = Field(description="Deposit (or equity increase) needed")
    issued_at: datetime
    due_at: datetime = Field(description="Positions are sold for you after this")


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
    equity: DecimalStr = Field(
        description="Cash + dividends receivable + market value of positions"
    )
    dividends_receivable: DecimalStr = Field(
        description="Dividends earned (ex-date passed) but not paid yet; negative = owed on shorts"
    )
    capital: DecimalStr = Field(description="Net deposits")
    realized_pnl: DecimalStr
    unrealized_pnl: DecimalStr
    total_pnl: DecimalStr = Field(description="Equity - net deposits")
    day_pnl: DecimalStr | None = Field(
        description="P&L since midnight New York time, excluding deposits (None: no history yet)"
    )
    leverage: str = Field(description="cash | regt (2x) | intraday (~4x, maintenance only)")
    overnight_buying_power: DecimalStr = Field(
        description="Buying power for positions held past the close (Reg-T)"
    )
    non_marginable_buying_power: DecimalStr = Field(description="For crypto / non-marginable")
    long_market_value: DecimalStr
    short_market_value: DecimalStr = Field(description="Positive number")
    initial_margin: DecimalStr = Field(description="Reg-T requirement of current positions")
    maintenance_margin: DecimalStr = Field(description="Equity must stay above this")
    excess_liquidity: DecimalStr = Field(description="Equity - maintenance margin")
    margin_loan: DecimalStr = Field(description="Borrowed cash (negative cash balance)")
    day_trades: int = Field(description="Day trades in the last 5 trading days")
    margin_calls: list[MarginCallOut]


class CorporateEntryOut(BaseModel):
    id: str
    ts: datetime
    action_id: str
    type: str
    effective_date: date
    instrument: InstrumentOut
    qty: DecimalStr = Field(description="Position affected, before the event (negative: short)")
    cash: DecimalStr = Field(description="Cash in (+) or out (-)")
    status: str = Field(description="done | pending (dividend not paid yet) | paid | canceled")
    pay_date: date | None
    paid_at: datetime | None
    memo: str


class CorporateActionOut(BaseModel):
    id: str
    type: str
    symbol: str
    description: str
    effective_date: date
    record_date: date | None
    payable_date: date | None
    rate: DecimalStr | None
    cash: DecimalStr | None
    new_symbol: str | None
    special: bool
    status: str
    note: str | None


class AccountRenameIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    type: AccountType | None = None


class EquityPointOut(BaseModel):
    t: datetime
    equity: DecimalStr
    pnl: DecimalStr = Field(description="Equity - net deposits at that time")


class BrokerConfigOut(BaseModel):
    crypto_taker_bps: DecimalStr
    crypto_maker_bps: DecimalStr
    equity_per_share: DecimalStr
    equity_min_commission: DecimalStr
    max_quote_age: float
    max_spread_pct: DecimalStr
    market_buffer_pct: DecimalStr
    sec_fee_per_million: DecimalStr
    taf_per_share: DecimalStr
    taf_max: DecimalStr
    fill_model: str
    collar_pct: DecimalStr
    margin_initial_pct: DecimalStr
    margin_maint_long_pct: DecimalStr
    margin_maint_short_pct: DecimalStr
    margin_min_equity: DecimalStr
    day_trading_rules: str
    pdt_min_equity: DecimalStr
    margin_rate: DecimalStr
    borrow_rate_etb: DecimalStr
    borrow_rate_htb: DecimalStr


class PositionOut(BaseModel):
    instrument: InstrumentOut
    side: Literal["long", "short"]
    qty: DecimalStr = Field(description="Negative for shorts")
    avg_price: DecimalStr = Field(
        description="Per unit: cost incl. commissions (long), net proceeds (short)"
    )
    cost_basis: DecimalStr = Field(description="Negative for shorts (minus the proceeds)")
    mark_price: DecimalStr | None = Field(
        description="Bid for longs, ask for shorts (what closing would get / cost now)"
    )
    market_value: DecimalStr | None
    unrealized_pnl: DecimalStr | None
    unrealized_pnl_pct: DecimalStr | None
    opened_at: datetime


class TakeProfitIn(BaseModel):
    limit_price: Decimal = Field(gt=0)


class StopLossIn(BaseModel):
    stop_price: Decimal = Field(gt=0)
    limit_price: Decimal | None = Field(default=None, gt=0, description="Makes it a stop-limit")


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
    extended_hours: bool = Field(
        default=False,
        description="Stocks: also trade 04:00-09:30 and 16:00-20:00 ET (limit orders only)",
    )
    trail_amount: Decimal | None = Field(default=None, gt=0, description="Trailing stops")
    trail_percent: Decimal | None = Field(default=None, gt=0, le=50, description="Trailing stops")
    order_class: OrderClass = Field(
        default=OrderClass.SIMPLE,
        description="bracket: entry + take_profit + stop_loss; oto: entry + one exit; "
        "oco: this limit order (take-profit) + stop_loss for a position you hold",
    )
    take_profit: TakeProfitIn | None = None
    stop_loss: StopLossIn | None = None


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
    extended_hours: bool
    order_class: str
    parent_id: str | None
    oco_group: str | None
    trail_amount: str | None
    trail_percent: str | None
    hwm: str | None
    position_effect: str | None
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
    position_effect: str
    day_trade: bool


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


def _account_out(
    v: acct_svc.AccountValue,
    day_pnl: Decimal | None = None,
    day_trades: int = 0,
    calls: list[MarginCall] | None = None,
) -> AccountOut:
    a = v.account
    r = v.risk
    ccy = a.base_currency

    def c(x: Decimal) -> Decimal:
        return cash_round(x, ccy)

    return AccountOut(
        leverage=r.mode.value,
        overnight_buying_power=r.overnight_buying_power,
        non_marginable_buying_power=r.non_marginable_buying_power,
        long_market_value=c(r.exposure.long_value),
        short_market_value=c(r.exposure.short_value),
        initial_margin=c(r.exposure.initial),
        maintenance_margin=c(r.exposure.maintenance),
        excess_liquidity=c(r.equity - r.exposure.maintenance),
        margin_loan=c(max(Decimal(0), -r.cash)),
        day_trades=day_trades,
        margin_calls=[
            MarginCallOut(
                id=m.id, kind=m.kind.value, amount=m.amount, issued_at=m.issued_at, due_at=m.due_at
            )
            for m in calls or []
        ],
        day_pnl=day_pnl,
        id=a.id,
        name=a.name,
        type=a.type.value,
        base_currency=a.base_currency,
        starting_balance=a.starting_balance,
        cash=v.cash,
        dividends_receivable=c(v.receivable),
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
    quotes = await _position_quotes(request, session, acct.id)
    return await acct_svc.value_account(session, acct, quotes, _cfg(request))


async def _summary(request: Request, session: SessionDep, acct: Account) -> AccountOut:
    v = await _valued(request, session, acct)
    now = _clock(request).now()
    base = await day_start_baseline(session, acct, now)
    day = None if base is None else (v.equity - v.capital) - (base[0] - base[1])
    trades = await day_trade_count(session, acct.id, now)
    calls = await acct_svc.open_margin_calls(session, acct.id)
    return _account_out(v, day, trades, calls)


async def _position_quotes(
    request: Request, session: SessionDep, account_id: str
) -> dict[str, QuoteView]:
    """Quotes for everything the account holds (margin checks value the whole account)."""
    ids = list(
        (
            await session.execute(
                select(Position.instrument_id).where(Position.account_id == account_id)
            )
        ).scalars()
    )
    return await get_quotes(request.app.state.redis, ids)


# --------------------------------------------------------------------------- accounts


@router.get("/accounts", response_model=list[AccountOut])
async def list_accounts(
    request: Request, session: SessionDep, user: CurrentUser
) -> list[AccountOut]:
    return [
        await _summary(request, session, a) for a in await acct_svc.list_accounts(session, user)
    ]


@router.post("/accounts", response_model=AccountOut, status_code=status.HTTP_201_CREATED)
async def create_account(
    body: AccountIn, request: Request, session: SessionDep, user: CurrentUser
) -> AccountOut:
    try:
        await auth.check_quota(session, user, "accounts")
    except auth.QuotaExceeded as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    acct = await acct_svc.create_account(
        session,
        body.name,
        body.starting_balance,
        _clock(request).now(),
        type_=body.type,
        owner_id=user.id,
    )
    return await _summary(request, session, acct)


@router.get("/accounts/{account_id}", response_model=AccountOut)
async def get_account(
    account_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> AccountOut:
    return await _summary(request, session, await _account(session, account_id, user))


@router.patch("/accounts/{account_id}", response_model=AccountOut)
async def rename_account(
    account_id: str, body: AccountRenameIn, request: Request, session: SessionDep, user: CurrentUser
) -> AccountOut:
    """Rename the account and/or switch it between cash and margin."""
    acct = await _account(session, account_id, user)
    if body.name is not None:
        acct.name = body.name.strip()
        await session.commit()
    if body.type is not None:
        try:
            await acct_svc.set_account_type(session, account_id, body.type)
        except ValueError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        await publish_account_changed(request.app.state.redis, account_id)
    return await _summary(request, session, await _account(session, account_id, user))


@router.delete("/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    account_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> Response:
    """Permanently delete an account and all its orders, fills and history."""
    acct = await _account(session, account_id, user)
    if len(await acct_svc.list_accounts(session, user)) <= 1:
        raise HTTPException(status.HTTP_409_CONFLICT, "cannot delete the only account")
    open_ids = list(
        (
            await session.execute(
                select(Order.id).where(
                    Order.account_id == acct.id, Order.status.in_(PENDING_STATUSES)
                )
            )
        ).scalars()
    )
    await session.delete(acct)  # orders, fills, ledger, positions cascade in the database
    await session.commit()
    for oid in open_ids:  # let the fill engine drop them from its book
        await notify_engine(request.app.state.redis, oid)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/accounts/{account_id}/equity", response_model=list[EquityPointOut])
async def account_equity(
    account_id: str,
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    range_: Annotated[Literal["1d", "1w", "1m", "3m", "all"], Query(alias="range")] = "1w",
) -> list[EquityPointOut]:
    """Equity over time (one snapshot a minute, thinned to <=500 points), plus a live point."""
    acct = await _account(session, account_id, user)
    now = _clock(request).now()
    days = {"1d": 1, "1w": 7, "1m": 30, "3m": 90}.get(range_)
    since = now - timedelta(days=days) if days else None
    rows = await equity_history(session, acct.id, since)
    points = [EquityPointOut(t=r.ts, equity=r.equity, pnl=r.equity - r.capital) for r in rows]
    v = await _valued(request, session, acct)
    points.append(EquityPointOut(t=now, equity=v.equity, pnl=v.total_pnl))
    return points


@router.get("/broker/config", response_model=BrokerConfigOut)
async def broker_config(request: Request) -> BrokerConfigOut:
    """Fee schedule and order limits, so clients can estimate costs exactly as the engine."""
    cfg = _cfg(request)
    return BrokerConfigOut(
        crypto_taker_bps=cfg.fees.crypto_taker_bps,
        crypto_maker_bps=cfg.fees.crypto_maker_bps,
        equity_per_share=cfg.fees.equity_per_share,
        equity_min_commission=cfg.fees.equity_min,
        max_quote_age=cfg.max_quote_age,
        max_spread_pct=cfg.max_spread_pct,
        market_buffer_pct=cfg.market_buffer_pct,
        sec_fee_per_million=cfg.fees.sec_fee_per_million,
        taf_per_share=cfg.fees.taf_per_share,
        taf_max=cfg.fees.taf_max,
        fill_model=cfg.fill_model,
        collar_pct=cfg.collar_pct,
        margin_initial_pct=cfg.margin.initial_pct,
        margin_maint_long_pct=cfg.margin.maint_long_pct,
        margin_maint_short_pct=cfg.margin.maint_short_pct,
        margin_min_equity=cfg.margin.min_equity,
        day_trading_rules=cfg.margin.day_trading,
        pdt_min_equity=cfg.margin.pdt_min_equity,
        margin_rate=cfg.margin.margin_rate,
        borrow_rate_etb=cfg.margin.borrow_rate_etb,
        borrow_rate_htb=cfg.margin.borrow_rate_htb,
    )


@router.post("/accounts/{account_id}/deposit", response_model=AccountOut)
async def deposit(
    account_id: str, body: AmountIn, request: Request, session: SessionDep, user: CurrentUser
) -> AccountOut:
    await _account(session, account_id, user)
    try:
        await acct_svc.deposit(session, account_id, body.amount, _clock(request).now())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await publish_account_changed(request.app.state.redis, account_id)
    return await get_account(account_id, request, session, user)


@router.post("/accounts/{account_id}/reset", response_model=AccountOut)
async def reset(
    account_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> AccountOut:
    """Cancel working orders, close all positions without trading, restore the starting
    balance. Order and fill history is kept."""
    await _account(session, account_id, user)
    canceled = await acct_svc.reset_account(session, account_id, _clock(request).now())
    redis = request.app.state.redis
    for o in canceled:
        await notify_engine(redis, o.id)
        await publish_order(redis, o)
    await publish_account_changed(redis, account_id)
    return await get_account(account_id, request, session, user)


@router.get("/accounts/{account_id}/positions", response_model=list[PositionOut])
async def positions(
    account_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> list[PositionOut]:
    v = await _valued(request, session, await _account(session, account_id, user))
    out = []
    for pv in v.positions:
        p = pv.position
        pct = (
            (pv.unrealized_pnl / abs(p.cost_basis) * 100).quantize(Decimal("0.01"))
            if (pv.unrealized_pnl is not None and p.cost_basis)
            else None
        )
        out.append(
            PositionOut(
                instrument=InstrumentOut.model_validate(p.instrument),
                side="short" if p.qty < 0 else "long",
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
    account_id: str,
    session: SessionDep,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> list[ActivityOut]:
    """Ledger entries, newest first — every cash movement, with the trade that caused it."""
    await _account(session, account_id, user)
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


@router.get("/accounts/{account_id}/corporate-actions", response_model=list[CorporateEntryOut])
async def account_corporate_actions(
    account_id: str,
    session: SessionDep,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[CorporateEntryOut]:
    """Splits, dividends, symbol changes, mergers … applied to this account, newest first."""
    await _account(session, account_id, user)
    rows = (
        (
            await session.execute(
                select(CorporateActionEntry)
                .where(CorporateActionEntry.account_id == account_id)
                .order_by(CorporateActionEntry.ts.desc(), CorporateActionEntry.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        CorporateEntryOut(
            id=e.id,
            ts=e.ts,
            action_id=e.action_id,
            type=e.action.type.value,
            effective_date=e.action.effective_date,
            instrument=InstrumentOut.model_validate(e.instrument),
            qty=e.qty,
            cash=e.cash,
            status=e.status.value,
            pay_date=e.pay_date,
            paid_at=e.paid_at,
            memo=e.memo,
        )
        for e in rows
    ]


@router.get(
    "/instruments/{instrument_id}/corporate-actions", response_model=list[CorporateActionOut]
)
async def instrument_corporate_actions(
    instrument_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> list[CorporateActionOut]:
    """Announced and recent events for a stock: upcoming dividends, splits, mergers."""
    inst = await session.get(Instrument, instrument_id)
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "instrument not found")
    since = _clock(request).now().date() - timedelta(days=90)
    rows = (
        (
            await session.execute(
                select(CorporateAction)
                .where(
                    or_(
                        CorporateAction.symbol == inst.symbol,
                        CorporateAction.new_symbol == inst.symbol,
                    ),
                    CorporateAction.effective_date >= since,
                )
                .order_by(CorporateAction.effective_date)
            )
        )
        .scalars()
        .all()
    )
    return [
        CorporateActionOut(
            id=a.id,
            type=a.type.value,
            symbol=a.symbol,
            description=describe(a),
            effective_date=a.effective_date,
            record_date=a.record_date,
            payable_date=a.payable_date,
            rate=a.rate,
            cash=a.cash,
            new_symbol=a.new_symbol,
            special=a.special,
            status=a.status.value,
            note=a.note,
        )
        for a in rows
    ]


# --------------------------------------------------------------------------- orders


async def group_members(session: SessionDep, order: Order) -> list[Order]:
    """The other orders linked to ``order``: bracket/OTO legs or its OCO partner."""
    conds = [Order.parent_id == order.id]
    if order.oco_group:
        conds.append(Order.oco_group == order.oco_group)
    rows = (
        (
            await session.execute(
                select(Order).where(or_(*conds), Order.id != order.id).order_by(Order.created_at)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


class PlacedOut(OrderOut):
    legs: list[OrderOut] = Field(default_factory=list, description="Linked exit orders")


@router.post(
    "/orders",
    response_model=PlacedOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Duplicate client_order_id: existing order"},
        422: {"description": "Rejected (reason in `detail`)"},
    },
)
async def place_order(
    body: OrderIn, request: Request, response: Response, session: SessionDep, user: CurrentUser
) -> Any:
    await _account(session, body.account_id, user)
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
        extended_hours=body.extended_hours,
        trail_amount=body.trail_amount,
        trail_percent=body.trail_percent,
        order_class=body.order_class,
        take_profit=body.take_profit.limit_price if body.take_profit else None,
        stop_loss=body.stop_loss.stop_price if body.stop_loss else None,
        stop_loss_limit=body.stop_loss.limit_price if body.stop_loss else None,
    )
    try:
        order, created = await oms.place_order(
            session,
            req,
            quote,
            _clock(request).now(),
            _cfg(request),
            await _position_quotes(request, session, body.account_id),
        )
    except oms.NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except oms.OrderRejected as exc:
        await publish_order(redis, exc.order)
        return JSONResponse(
            status_code=422,
            content={"detail": exc.order.reject_reason, "order": order_dict(exc.order)},
        )
    legs = await group_members(session, order)
    if created:
        for o in (order, *legs):
            await notify_engine(redis, o.id)
            await publish_order(redis, o)
    else:
        response.status_code = status.HTTP_200_OK
    return {**order_dict(order), "legs": [order_dict(o) for o in legs]}


@router.get("/orders", response_model=list[OrderOut])
async def list_orders(
    session: SessionDep,
    user: CurrentUser,
    account_id: str,
    status_filter: Annotated[Literal["open", "closed", "all"], Query(alias="status")] = "all",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    await _account(session, account_id, user)
    stmt = select(Order).where(Order.account_id == account_id)
    if status_filter == "open":
        stmt = stmt.where(Order.status.in_(PENDING_STATUSES))  # incl. held bracket legs
    elif status_filter == "closed":
        stmt = stmt.where(Order.status.not_in(PENDING_STATUSES))
    rows = (await session.execute(stmt.order_by(Order.created_at.desc()).limit(limit))).scalars()
    return [order_dict(o) for o in rows]


@router.get("/orders/{order_id}", response_model=OrderDetailOut)
async def get_order(order_id: str, session: SessionDep, user: CurrentUser) -> dict[str, Any]:
    order = await session.get(Order, order_id)
    if order is None or not await auth.owns_account(session, user, order.account_id):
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


async def _owner(session: SessionDep, order_id: str, user: User) -> str:
    order = await session.get(Order, order_id)
    if order is None or not await auth.owns_account(session, user, order.account_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found")
    return order.account_id


@router.delete("/orders/{order_id}", response_model=OrderOut)
async def cancel_order(
    order_id: str, request: Request, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    account_id = await _owner(session, order_id, user)
    try:
        order, changed = await oms.cancel_order(
            session, account_id, order_id, _clock(request).now()
        )
    except oms.OrderNotOpen as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    redis = request.app.state.redis
    for o in (order, *changed):  # the order plus OCO partners / held legs it canceled
        await notify_engine(redis, o.id)
        await publish_order(redis, o)
    return order_dict(order)


@router.patch("/orders/{order_id}", response_model=OrderOut)
async def replace_order(
    order_id: str, body: ReplaceIn, request: Request, session: SessionDep, user: CurrentUser
) -> dict[str, Any]:
    account_id = await _owner(session, order_id, user)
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
            await _position_quotes(request, session, account_id),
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
    session: SessionDep,
    user: CurrentUser,
    account_id: str,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> list[dict[str, Any]]:
    await _account(session, account_id, user)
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
