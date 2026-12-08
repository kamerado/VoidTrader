"""The public bot API: Alpaca's Trading API v2 and Market Data API, served for one paper
account per API key.

Code written for Alpaca runs here by changing its base URL to ``http://<host>/api/bot``
(for alpaca-py: ``TradingClient(key, secret, url_override=...)``, and the same for the
data clients). Authenticate with the ``APCA-API-KEY-ID`` and ``APCA-API-SECRET-KEY``
headers. Errors come back as ``{"code": ..., "message": ...}`` like Alpaca's.

Not supported (rejected with a clear message): auction orders (opg/cls), changing an
order's time in force or trail, options, transfers, watchlists, portfolio history,
account activities, news, corporate-action endpoints and the trade-level data history.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from voidtrader.api.deps import SessionDep
from voidtrader.api.routes_broker import group_members
from voidtrader.auth.service import owner_active
from voidtrader.backtest.data import BarCache, DataUnavailable
from voidtrader.bots.service import cancel_open_orders
from voidtrader.broker import accounts as acct_svc
from voidtrader.broker import oms
from voidtrader.broker.config import BrokerConfig
from voidtrader.broker.equity import day_start_baseline
from voidtrader.broker.margin import day_trade_count
from voidtrader.broker.models import (
    PENDING_STATUSES,
    Account,
    Order,
    OrderClass,
    OrderType,
    Side,
    TimeInForce,
)
from voidtrader.broker.notify import notify_engine, publish_order
from voidtrader.connect import alpaca, keys, orders
from voidtrader.connect.gate import parse_guardrails
from voidtrader.connect.models import ApiKey
from voidtrader.connect.ratelimit import RateLimiter
from voidtrader.connect.symbols import alpaca_symbol, is_crypto, resolve
from voidtrader.core.clock import Clock
from voidtrader.marketdata import keys as md_keys
from voidtrader.marketdata.history import MAX_BARS, HistoryService
from voidtrader.marketdata.types import Timeframe
from voidtrader.markets.calendar import NEW_YORK, add_trading_days, session_at, trading_day
from voidtrader.refdata.models import AssetClass, Instrument, InstrumentStatus

PREFIX = "/api/bot"
SOURCE = "api"
#: Requests per key per minute, as on Alpaca.
REQUESTS_PER_MINUTE = 200

router = APIRouter(tags=["bot API (Alpaca-compatible)"])
_limiter = RateLimiter(REQUESTS_PER_MINUTE)


# --------------------------------------------------------------------------- errors


class AlpacaError(Exception):
    def __init__(
        self, status: int, code: int, message: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers


def _invalid(message: str) -> AlpacaError:
    return AlpacaError(422, 42210000, message)


def _not_found(message: str) -> AlpacaError:
    return AlpacaError(404, 40410000, message)


def _forbidden(message: str) -> AlpacaError:
    return AlpacaError(403, 40310000, message)


async def alpaca_error_handler(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, AlpacaError)
    return JSONResponse(
        status_code=exc.status,
        content={"code": exc.code, "message": exc.message},
        headers=exc.headers,
    )


async def validation_handler(request: Request, exc: Exception) -> Response:
    """Alpaca-style errors for the bot API; the usual FastAPI ones everywhere else."""
    assert isinstance(exc, RequestValidationError)
    if not request.url.path.startswith(PREFIX):
        return await request_validation_exception_handler(request, exc)
    parts = []
    for e in exc.errors():
        loc = ".".join(str(x) for x in e.get("loc", ()) if x not in ("body", "query", "path"))
        parts.append(f"{loc}: {e.get('msg')}" if loc else str(e.get("msg")))
    return JSONResponse(status_code=422, content={"code": 40010001, "message": "; ".join(parts)})


# --------------------------------------------------------------------------- auth


@dataclass(slots=True)
class Caller:
    key: ApiKey
    account: Account


def _clock(request: Request) -> Clock:
    clock: Clock = request.app.state.clock
    return clock


def _cfg(request: Request) -> BrokerConfig:
    cfg: BrokerConfig = request.app.state.broker_cfg
    return cfg


async def authenticate(session: SessionDep, key_id: str | None, secret: str | None) -> ApiKey:
    if not key_id or not secret:
        raise AlpacaError(
            401, 40110000, "send your key in the APCA-API-KEY-ID and APCA-API-SECRET-KEY headers"
        )
    k = (
        await session.execute(select(ApiKey).where(ApiKey.key_id == key_id[:32]))
    ).scalar_one_or_none()
    if k is None or not keys.matches(secret, k.secret_hash):
        raise AlpacaError(401, 40110000, "invalid API key or secret")
    acct = await session.get(Account, k.account_id)
    if acct is not None and not await owner_active(session, acct.owner_id):
        raise AlpacaError(403, 40310000, "the account that owns this key is disabled")
    return k


async def caller(request: Request, session: SessionDep) -> Caller:
    k = await authenticate(
        session,
        request.headers.get("APCA-API-KEY-ID"),
        request.headers.get("APCA-API-SECRET-KEY"),
    )
    if (wait := _limiter.hit(k.key_id)) is not None:
        raise AlpacaError(
            429, 42910000, "rate limit exceeded", {"Retry-After": str(math.ceil(wait))}
        )
    now = _clock(request).now()
    if k.last_used_at is None or now - k.last_used_at > timedelta(minutes=1):
        k.last_used_at = now
        await session.commit()
    acct = await session.get(Account, k.account_id)
    if acct is None:  # deleted along with its keys; only a race gets here
        raise AlpacaError(401, 40110000, "the key's account no longer exists")
    return Caller(k, acct)


def trader(c: Annotated[Caller, Depends(caller)]) -> Caller:
    if c.key.permission != "trade":
        raise _forbidden("this API key is read-only")
    return c


ReadDep = Annotated[Caller, Depends(caller)]
TradeDep = Annotated[Caller, Depends(trader)]


# --------------------------------------------------------------------------- account


@router.get("/v2/account")
async def get_account(c: ReadDep, request: Request, session: SessionDep) -> dict[str, Any]:
    now = _clock(request).now()
    quotes = await orders.held_quotes(session, request.app.state.redis, c.account.id)
    v = await acct_svc.value_account(session, c.account, quotes, _cfg(request))
    base = await day_start_baseline(session, c.account, now)
    return alpaca.account(
        v,
        last_equity=None if base is None else base[0],
        daytrade_count=await day_trade_count(session, c.account.id, now),
    )


@router.get("/v2/account/configurations")
async def get_configurations(c: ReadDep) -> dict[str, Any]:
    return {
        "dtbp_check": "entry",
        "trade_confirm_email": "none",
        "suspend_trade": False,
        "no_shorting": c.account.type.value == "cash",
        "fractional_trading": True,
        "max_margin_multiplier": "1" if c.account.type.value == "cash" else "4",
        "max_options_trading_level": 0,
        "pdt_check": "entry",
        "ptp_no_exception_entry": False,
    }


@router.get("/v2/clock")
async def get_clock(c: ReadDep, request: Request) -> dict[str, Any]:
    now = _clock(request).now()
    info = session_at(now)
    return {
        "timestamp": now.astimezone(NEW_YORK).isoformat(),
        "is_open": info.state.value == "regular",
        "next_open": info.next_open.astimezone(NEW_YORK).isoformat(),
        "next_close": info.next_close.astimezone(NEW_YORK).isoformat(),
    }


@router.get("/v2/calendar")
async def get_calendar(
    c: ReadDep, request: Request, start: date | None = None, end: date | None = None
) -> list[dict[str, Any]]:
    today = _clock(request).now().astimezone(NEW_YORK).date()
    start = start or today
    end = end or start + timedelta(days=365)
    if (end - start).days > 3660:
        raise _invalid("ask for at most ten years at a time")
    out = []
    d = start
    while d <= end:
        if (td := trading_day(d)) is not None:
            out.append(
                {
                    "date": d.isoformat(),
                    "open": td.open.astimezone(NEW_YORK).strftime("%H:%M"),
                    "close": td.close.astimezone(NEW_YORK).strftime("%H:%M"),
                    "session_open": td.pre_open.astimezone(NEW_YORK).strftime("%H%M"),
                    "session_close": td.post_close.astimezone(NEW_YORK).strftime("%H%M"),
                    "settlement_date": add_trading_days(d, 1).date.isoformat(),
                }
            )
        d += timedelta(days=1)
    return out


# --------------------------------------------------------------------------- assets


@router.get("/v2/assets")
async def list_assets(
    c: ReadDep,
    session: SessionDep,
    status: Literal["active", "inactive"] | None = None,
    asset_class: Literal["us_equity", "crypto"] | None = None,
    exchange: str | None = None,
) -> list[dict[str, Any]]:
    stmt = select(Instrument)
    if status is not None:
        stmt = stmt.where(Instrument.status == InstrumentStatus(status))
    if asset_class == "crypto":
        stmt = stmt.where(Instrument.asset_class == AssetClass.CRYPTO)
    elif asset_class == "us_equity":
        stmt = stmt.where(Instrument.asset_class.in_((AssetClass.EQUITY, AssetClass.ETF)))
    rows = [
        alpaca.asset(i) for i in (await session.execute(stmt.order_by(Instrument.symbol))).scalars()
    ]
    if exchange:
        rows = [r for r in rows if r["exchange"] == exchange.upper()]
    return rows


@router.get("/v2/assets/{symbol_or_id:path}")
async def get_asset(symbol_or_id: str, c: ReadDep, session: SessionDep) -> dict[str, Any]:
    inst = await resolve(session, symbol_or_id)
    if inst is None:
        raise _not_found(f"asset not found: {symbol_or_id}")
    return alpaca.asset(inst)


# --------------------------------------------------------------------------- orders


class TakeProfitIn(BaseModel):
    limit_price: Decimal = Field(gt=0)


class StopLossIn(BaseModel):
    stop_price: Decimal = Field(gt=0)
    limit_price: Decimal | None = Field(default=None, gt=0)


class AlpacaOrderIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(min_length=1, max_length=64)
    qty: Decimal | None = Field(default=None, gt=0)
    notional: Decimal | None = Field(default=None, gt=0)
    side: Literal["buy", "sell"]
    type: Literal["market", "limit", "stop", "stop_limit", "trailing_stop"] = "market"
    time_in_force: Literal["day", "gtc", "ioc", "fok", "opg", "cls"] = "day"
    limit_price: Decimal | None = Field(default=None, gt=0)
    stop_price: Decimal | None = Field(default=None, gt=0)
    trail_price: Decimal | None = Field(default=None, gt=0)
    trail_percent: Decimal | None = Field(default=None, gt=0, le=50)
    extended_hours: bool = False
    client_order_id: str | None = Field(default=None, min_length=1, max_length=64)
    order_class: Literal["simple", "bracket", "oco", "oto", ""] | None = None
    take_profit: TakeProfitIn | None = None
    stop_loss: StopLossIn | None = None


class AlpacaReplaceIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    qty: Decimal | None = Field(default=None, gt=0)
    limit_price: Decimal | None = Field(default=None, gt=0)
    stop_price: Decimal | None = Field(default=None, gt=0)
    trail: Decimal | None = None
    time_in_force: str | None = None
    client_order_id: str | None = None


def _refused(exc: orders.Refused) -> AlpacaError:
    if exc.kind == "not_found":
        return _not_found(exc.reason)
    if exc.kind == "invalid":
        return _invalid(exc.reason)
    return _forbidden(exc.reason)


async def _instrument(session: SessionDep, symbol: str) -> Instrument:
    inst = await resolve(session, symbol)
    if inst is None:
        raise _invalid(f"unknown symbol {symbol!r}")
    return inst


@router.post("/v2/orders")
async def place_order(
    body: AlpacaOrderIn, c: TradeDep, request: Request, session: SessionDep
) -> dict[str, Any]:
    if body.time_in_force in ("opg", "cls"):
        raise _invalid("auction orders (opg/cls) are not supported")
    if (body.qty is None) == (body.notional is None):
        raise _invalid("give qty or notional")
    inst = await _instrument(session, body.symbol)
    side, otype = Side(body.side), OrderType(body.type)
    redis = request.app.state.redis
    quote = await orders.market_quote(redis, inst, otype)
    qty = body.qty
    if body.notional is not None:
        if otype is not OrderType.MARKET:
            raise _invalid("notional orders must be market orders")
        price = orders.quote_price(quote, side)
        if price is None:
            raise _forbidden(f"no price for {inst.symbol} right now, so notional can't be sized")
        qty = orders.qty_for_notional(body.notional, price, inst)
        if qty <= 0:
            raise _forbidden(f"notional {body.notional} buys less than one lot of {inst.symbol}")
    assert qty is not None
    oclass = OrderClass(body.order_class or "simple")
    spec = orders.OrderSpec(
        side=side,
        type=otype,
        qty=qty,
        tif=TimeInForce(body.time_in_force),
        limit_price=body.limit_price,
        stop_price=body.stop_price,
        trail_amount=body.trail_price,
        trail_percent=body.trail_percent,
        order_class=oclass,
        take_profit=body.take_profit.limit_price if body.take_profit else None,
        stop_loss=body.stop_loss.stop_price if body.stop_loss else None,
        stop_loss_limit=body.stop_loss.limit_price if body.stop_loss else None,
        extended_hours=body.extended_hours,
        client_order_id=body.client_order_id,
    )
    try:
        order, legs, _created = await orders.submit(
            session,
            redis=redis,
            cfg=_cfg(request),
            now=_clock(request).now(),
            account=c.account,
            inst=inst,
            spec=spec,
            guard=parse_guardrails(c.key.guardrails),
            source=SOURCE,
            quote=quote,
        )
    except orders.Refused as exc:
        raise _refused(exc) from exc
    return alpaca.order(order, legs or None)


async def _own_order(session: SessionDep, c: Caller, order_id: str) -> Order:
    order = await session.get(Order, order_id[:64])
    if order is None or order.account_id != c.account.id:
        raise _not_found("order not found")
    return order


async def _with_legs(session: SessionDep, o: Order, nested: bool) -> dict[str, Any]:
    if not nested:
        return alpaca.order(o)
    legs = await group_members(session, o)
    return alpaca.order(o, legs or None)


@router.get("/v2/orders")
async def list_orders(
    c: ReadDep,
    session: SessionDep,
    status: Literal["open", "closed", "all"] = "open",
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    after: datetime | None = None,
    until: datetime | None = None,
    direction: Literal["asc", "desc"] = "desc",
    nested: bool = False,
    side: Literal["buy", "sell"] | None = None,
    symbols: str | None = None,
) -> list[dict[str, Any]]:
    stmt = select(Order).where(Order.account_id == c.account.id)
    if status == "open":
        stmt = stmt.where(Order.status.in_(PENDING_STATUSES))
    elif status == "closed":
        stmt = stmt.where(Order.status.not_in(PENDING_STATUSES))
    if after is not None:
        stmt = stmt.where(Order.created_at > after)
    if until is not None:
        stmt = stmt.where(Order.created_at <= until)
    if side is not None:
        stmt = stmt.where(Order.side == Side(side))
    if symbols:
        ids = []
        for s in symbols.split(",")[:100]:
            if s.strip() and (inst := await resolve(session, s)) is not None:
                ids.append(inst.id)
        stmt = stmt.where(Order.instrument_id.in_(ids))
    if nested:  # legs come inside their parent
        stmt = stmt.where(Order.parent_id.is_(None))
    order_by = Order.created_at.asc() if direction == "asc" else Order.created_at.desc()
    rows = (await session.execute(stmt.order_by(order_by).limit(limit))).scalars().all()
    out = []
    seen: set[str] = set()
    for o in rows:
        if o.id in seen:
            continue
        d = await _with_legs(session, o, nested)
        seen.update(leg["id"] for leg in d.get("legs") or [])
        out.append(d)
    return out


@router.get("/v2/orders:by_client_order_id")
async def order_by_client_id(
    c: ReadDep, session: SessionDep, client_order_id: str
) -> dict[str, Any]:
    o = (
        await session.execute(
            select(Order).where(
                Order.account_id == c.account.id, Order.client_order_id == client_order_id[:64]
            )
        )
    ).scalar_one_or_none()
    if o is None:
        raise _not_found("order not found")
    return await _with_legs(session, o, True)


@router.get("/v2/orders/{order_id}")
async def get_order(
    order_id: str, c: ReadDep, session: SessionDep, nested: bool = False
) -> dict[str, Any]:
    return await _with_legs(session, await _own_order(session, c, order_id), nested)


@router.patch("/v2/orders/{order_id}")
async def replace_order(
    order_id: str, body: AlpacaReplaceIn, c: TradeDep, request: Request, session: SessionDep
) -> dict[str, Any]:
    if body.trail is not None:
        raise _invalid("changing a trailing stop's trail is not supported: cancel and re-place")
    order = await _own_order(session, c, order_id)
    if body.time_in_force is not None and body.time_in_force != order.tif.value:
        raise _invalid("changing time_in_force is not supported: cancel and re-place")
    redis = request.app.state.redis
    quote = await orders.market_quote(redis, order.instrument, OrderType.LIMIT)
    try:
        order = await oms.replace_order(
            session,
            c.account.id,
            order.id,
            _clock(request).now(),
            _cfg(request),
            quote,
            body.qty,
            body.limit_price,
            body.stop_price,
            await orders.held_quotes(session, redis, c.account.id),
        )
    except oms.OrderNotOpen as exc:
        raise _invalid(f"order is not open: {exc}") from exc
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    await notify_engine(redis, order.id)
    await publish_order(redis, order)
    return alpaca.order(order)


@router.delete("/v2/orders/{order_id}", status_code=204)
async def cancel_order(
    order_id: str, c: TradeDep, request: Request, session: SessionDep
) -> Response:
    order = await _own_order(session, c, order_id)
    try:
        await orders.cancel(
            session, request.app.state.redis, c.account.id, order.id, _clock(request).now()
        )
    except oms.OrderNotOpen as exc:
        raise _invalid(f"order is not cancelable: {exc}") from exc
    return Response(status_code=204)


@router.delete("/v2/orders")
async def cancel_all_orders(c: TradeDep, request: Request, session: SessionDep) -> Response:
    ids = list(
        (
            await session.execute(
                select(Order.id)
                .where(Order.account_id == c.account.id, Order.status.in_(PENDING_STATUSES))
                .order_by(Order.parent_id.is_not(None))  # parents first: they take legs along
            )
        ).scalars()
    )
    maker = request.app.state.sessionmaker
    out = []
    for oid in ids:
        async with maker() as s:
            try:
                o = await orders.cancel(
                    s, request.app.state.redis, c.account.id, oid, _clock(request).now()
                )
            except (oms.OrderNotOpen, oms.NotFound):
                continue  # canceled along with its parent, or filled meanwhile
            out.append({"id": oid, "status": 200, "body": alpaca.order(o)})
    return JSONResponse(status_code=207, content=jsonable_encoder(out))


# --------------------------------------------------------------------------- positions


async def _positions(c: Caller, request: Request, session: SessionDep) -> list[Any]:
    quotes = await orders.held_quotes(session, request.app.state.redis, c.account.id)
    v = await acct_svc.value_account(session, c.account, quotes, _cfg(request))
    return [pv for pv in v.positions if pv.position.qty != 0]


@router.get("/v2/positions")
async def list_positions(c: ReadDep, request: Request, session: SessionDep) -> list[dict[str, Any]]:
    return [alpaca.position(pv) for pv in await _positions(c, request, session)]


@router.get("/v2/positions/{symbol_or_asset_id:path}")
async def get_position(
    symbol_or_asset_id: str, c: ReadDep, request: Request, session: SessionDep
) -> dict[str, Any]:
    inst = await resolve(session, symbol_or_asset_id)
    for pv in await _positions(c, request, session) if inst else []:
        if pv.position.instrument_id == inst.id:  # type: ignore[union-attr]
            return alpaca.position(pv)
    raise _not_found("position does not exist")


async def _close(
    c: Caller,
    request: Request,
    session: SessionDep,
    inst: Instrument,
    qty: Decimal | None = None,
    percentage: Decimal | None = None,
) -> Order:
    held = await orders.position_qty(session, c.account.id, inst.id)
    if held == 0:
        raise _not_found("position does not exist")
    if percentage is not None:
        lots = (abs(held) * percentage / 100 / inst.lot_size).to_integral_value()
        qty = min(abs(held), lots * inst.lot_size)
        if qty <= 0:
            raise _invalid("that percentage is less than one lot")
    spec = orders.closing_spec(held, qty)
    try:
        order, _legs, _ = await orders.submit(
            session,
            redis=request.app.state.redis,
            cfg=_cfg(request),
            now=_clock(request).now(),
            account=c.account,
            inst=inst,
            spec=spec,
            guard=parse_guardrails(c.key.guardrails),
            source=SOURCE,
        )
    except orders.Refused as exc:
        raise _refused(exc) from exc
    return order


@router.delete("/v2/positions/{symbol_or_asset_id:path}")
async def close_position(
    symbol_or_asset_id: str,
    c: TradeDep,
    request: Request,
    session: SessionDep,
    qty: Annotated[Decimal | None, Query(gt=0)] = None,
    percentage: Annotated[Decimal | None, Query(gt=0, le=100)] = None,
) -> dict[str, Any]:
    if qty is not None and percentage is not None:
        raise _invalid("give qty or percentage, not both")
    inst = await resolve(session, symbol_or_asset_id)
    if inst is None:
        raise _not_found("position does not exist")
    return alpaca.order(await _close(c, request, session, inst, qty, percentage))


@router.delete("/v2/positions")
async def close_all_positions(
    c: TradeDep, request: Request, session: SessionDep, cancel_orders: bool = False
) -> Response:
    redis = request.app.state.redis
    maker = request.app.state.sessionmaker
    if cancel_orders:
        await cancel_open_orders(
            maker, redis, c.account.id, _clock(request).now(), "canceled: closing all positions"
        )
    out = []
    for pv in await _positions(c, request, session):
        inst = pv.position.instrument
        sym = alpaca.position(pv)["symbol"]
        async with maker() as s:
            try:
                o = await _close(c, request, s, inst)
                out.append({"symbol": sym, "status": 200, "body": alpaca.order(o)})
            except AlpacaError as exc:
                out.append(
                    {
                        "symbol": sym,
                        "status": exc.status,
                        "body": {"code": exc.code, "message": exc.message},
                    }
                )
    return JSONResponse(status_code=207, content=jsonable_encoder(out))


# --------------------------------------------------------------------------- market data

_TIMEFRAMES = {
    "1min": Timeframe.M1,
    "1t": Timeframe.M1,
    "5min": Timeframe.M5,
    "5t": Timeframe.M5,
    "15min": Timeframe.M15,
    "15t": Timeframe.M15,
    "1hour": Timeframe.H1,
    "1h": Timeframe.H1,
    "60min": Timeframe.H1,
    "1day": Timeframe.D1,
    "1d": Timeframe.D1,
}
MAX_DATA_LIMIT = 10_000
RECENT = timedelta(days=2)


def _timeframe(text: str) -> Timeframe:
    tf = _TIMEFRAMES.get(text.strip().lower())
    if tf is None:
        raise _invalid("timeframe must be 1Min, 5Min, 15Min, 1Hour or 1Day")
    return tf


def _complete(inst: Instrument, tf: Timeframe, ts: datetime, now: datetime) -> bool:
    """Has this bar closed? (A stock's daily bar closes at 4pm New York.)"""
    if tf is Timeframe.D1 and not is_crypto(inst):
        return now >= ts + timedelta(hours=16)
    return now >= ts + timedelta(seconds=tf.seconds)


def _bar(
    ts: datetime, o: float, h: float, lo: float, c: float, v: float, n: int | None
) -> dict[str, Any]:
    return {"t": alpaca.t(ts), "o": o, "h": h, "l": lo, "c": c, "v": v, "n": n, "vw": None}


async def _bar_range(
    request: Request,
    session: SessionDep,
    inst: Instrument,
    tf: Timeframe,
    start: datetime,
    end: datetime,
    now: datetime,
) -> list[dict[str, Any]]:
    """Complete bars with start <= t <= end, oldest first."""
    history: HistoryService = request.app.state.history
    rows: dict[datetime, dict[str, Any]] = {}
    periods = math.ceil((end - start).total_seconds() / tf.seconds) + 2
    if (now - start).total_seconds() / tf.seconds > MAX_BARS:
        # Far back: the backtester's Parquet cache (whole months, fetched once).
        cache: BarCache | None = getattr(request.app.state, "bar_cache", None)
        if cache is None:
            cache = BarCache(request.app.state.settings.data_dir, request.app.state.registry)
            request.app.state.bar_cache = cache
        try:
            df = await cache.load(
                inst.symbol, inst.exchange_code, tf, start, end + timedelta(seconds=1)
            )
        except DataUnavailable as exc:
            raise _forbidden(str(exc)) from exc
        for ts, o, h, lo, c, v in df.iter_rows():
            rows[ts] = _bar(ts, o, h, lo, c, v, None)
        periods = math.ceil((end - max(start, now - RECENT)).total_seconds() / tf.seconds) + 2
        if end < now - RECENT:
            periods = 0
    if periods > 0:  # recent bars from the live database (kept current by the worker)
        res = await history.get_bars(session, inst, tf, min(MAX_BARS, periods), end)
        for b in res.bars:
            rows[b.ts] = _bar(
                b.ts,
                float(b.open),
                float(b.high),
                float(b.low),
                float(b.close),
                float(b.volume),
                b.trade_count,
            )
    return [rows[ts] for ts in sorted(rows) if start <= ts <= end and _complete(inst, tf, ts, now)]


def _token(index: int, ts: str | None) -> str:
    return base64.urlsafe_b64encode(json.dumps([index, ts]).encode()).decode()


def _untoken(token: str | None) -> tuple[int, datetime | None]:
    if not token:
        return 0, None
    try:
        index, ts = json.loads(base64.urlsafe_b64decode(token.encode()))
        return int(index), (
            None if ts is None else datetime.fromisoformat(ts.replace("Z", "+00:00"))
        )
    except (ValueError, TypeError, binascii.Error) as exc:
        raise _invalid("invalid page_token") from exc


async def _symbols(session: SessionDep, text: str, crypto: bool) -> list[Instrument]:
    out: list[Instrument] = []
    for s in dict.fromkeys(x.strip() for x in text.split(",") if x.strip()):
        inst = await resolve(session, s)
        if inst is None or is_crypto(inst) != crypto:
            kind = "crypto pair" if crypto else "stock"
            raise _invalid(f"unknown {kind} {s!r}")
        out.append(inst)
    if not out:
        raise _invalid("give one or more symbols")
    if len(out) > 100:
        raise _invalid("at most 100 symbols per request")
    return out


async def _bars(
    request: Request,
    session: SessionDep,
    crypto: bool,
    symbols: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
    limit: int,
    page_token: str | None,
    sort: str,
) -> dict[str, Any]:
    tf = _timeframe(timeframe)
    insts = await _symbols(session, symbols, crypto)
    now = _clock(request).now()
    for name, v in (("start", start), ("end", end)):
        if v is not None and v.tzinfo is None:
            raise _invalid(f"{name} must include a timezone (e.g. 2024-01-02T00:00:00Z)")
    end = min(end or now, now)
    if start is None:  # Alpaca's default: the start of today
        tz = UTC if crypto else NEW_YORK
        start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    index, after = _untoken(page_token)
    remaining = limit
    out: dict[str, list[dict[str, Any]]] = {}
    next_token = None
    for i, inst in enumerate(insts):
        if i < index:
            continue
        lo = start
        if i == index and after is not None:
            lo = after + timedelta(microseconds=1)
        rows = await _bar_range(request, session, inst, tf, lo, end, now) if lo <= end else []
        sym = alpaca_symbol(inst)
        if len(rows) > remaining:
            out[sym] = rows[:remaining]
            next_token = _token(i, rows[remaining - 1]["t"])
            break
        out[sym] = rows
        remaining -= len(rows)
        if remaining == 0 and i + 1 < len(insts):
            next_token = _token(i + 1, None)
            break
    if sort == "desc":
        out = {k: v[::-1] for k, v in out.items()}
    return {"bars": out, "next_page_token": next_token}


Limit = Annotated[int, Query(ge=1, le=MAX_DATA_LIMIT)]


@router.get("/v2/stocks/bars")
async def stock_bars(
    c: ReadDep,
    request: Request,
    session: SessionDep,
    symbols: str,
    timeframe: str = "1Day",
    start: datetime | None = None,
    end: datetime | None = None,
    limit: Limit = 1000,
    page_token: str | None = None,
    sort: Literal["asc", "desc"] = "asc",
) -> dict[str, Any]:
    return await _bars(
        request, session, False, symbols, timeframe, start, end, limit, page_token, sort
    )


@router.get("/v1beta3/crypto/{loc}/bars")
async def crypto_bars(
    loc: str,
    c: ReadDep,
    request: Request,
    session: SessionDep,
    symbols: str,
    timeframe: str = "1Day",
    start: datetime | None = None,
    end: datetime | None = None,
    limit: Limit = 1000,
    page_token: str | None = None,
    sort: Literal["asc", "desc"] = "asc",
) -> dict[str, Any]:
    return await _bars(
        request, session, True, symbols, timeframe, start, end, limit, page_token, sort
    )


async def _snapshots(request: Request, insts: list[Instrument]) -> dict[str, dict[str, Any]]:
    """Latest L1 snapshots; asks the worker to stream any it doesn't have and waits briefly."""
    redis = request.app.state.redis
    if redis is None:
        raise _forbidden("live data is unavailable (no Redis)")
    ids = [i.id for i in insts]

    async def read() -> dict[str, dict[str, Any]]:
        raw = await redis.mget([md_keys.snapshot_key(i) for i in ids])
        return {i: json.loads(r) for i, r in zip(ids, raw, strict=True) if r}

    snaps = await read()
    missing = [i for i in ids if i not in snaps]
    if missing:
        pipe = redis.pipeline(transaction=False)
        for i in missing:
            pipe.set(md_keys.want_key(i), "1", ex=md_keys.WANT_TTL_SECONDS)
        pipe.publish(md_keys.CONTROL_CHANNEL, "reconcile")
        await pipe.execute()
        for _ in range(15):
            await asyncio.sleep(0.2)
            snaps = await read()
            if len(snaps) == len(ids):
                break
    return snaps


def _f(v: Any) -> float:
    return 0.0 if v in (None, "") else float(v)


def quote_json(snap: dict[str, Any], crypto: bool) -> dict[str, Any]:
    q = {
        "t": snap.get("quote_ts"),
        "bp": _f(snap.get("bid")),
        "bs": _f(snap.get("bid_size")),
        "ap": _f(snap.get("ask")),
        "as": _f(snap.get("ask_size")),
    }
    if not crypto:
        q.update({"bx": "", "ax": "", "c": [], "z": ""})
    return q


def trade_json(snap: dict[str, Any], crypto: bool) -> dict[str, Any]:
    tr = {
        "t": snap.get("trade_ts"),
        "p": _f(snap.get("last")),
        "s": _f(snap.get("last_size")),
        "i": 0,
    }
    if not crypto:
        tr.update({"x": "", "c": [], "z": ""})
    return tr


async def _latest(
    request: Request, session: SessionDep, symbols: str, crypto: bool, kind: str
) -> dict[str, Any]:
    insts = await _symbols(session, symbols, crypto)
    if kind == "bars":
        history: HistoryService = request.app.state.history
        now = _clock(request).now()
        bars: dict[str, Any] = {}
        for inst in insts:
            res = await history.get_bars(session, inst, Timeframe.M1, 5)
            done = [b for b in res.bars if _complete(inst, Timeframe.M1, b.ts, now)]
            if done:
                b = done[-1]
                bars[alpaca_symbol(inst)] = _bar(
                    b.ts,
                    float(b.open),
                    float(b.high),
                    float(b.low),
                    float(b.close),
                    float(b.volume),
                    b.trade_count,
                )
        return {"bars": bars}
    snaps = await _snapshots(request, insts)
    out: dict[str, Any] = {}
    for inst in insts:
        snap = snaps.get(inst.id)
        if snap is None:
            continue
        if kind == "quotes" and snap.get("quote_ts"):
            out[alpaca_symbol(inst)] = quote_json(snap, crypto)
        elif kind == "trades" and snap.get("trade_ts"):
            out[alpaca_symbol(inst)] = trade_json(snap, crypto)
    return {kind: out}


@router.get("/v2/stocks/{kind}/latest")
async def stock_latest(
    kind: Literal["quotes", "trades", "bars"],
    c: ReadDep,
    request: Request,
    session: SessionDep,
    symbols: str,
) -> dict[str, Any]:
    return await _latest(request, session, symbols, False, kind)


@router.get("/v1beta3/crypto/{loc}/latest/{kind}")
async def crypto_latest(
    loc: str,
    kind: Literal["quotes", "trades", "bars"],
    c: ReadDep,
    request: Request,
    session: SessionDep,
    symbols: str,
) -> dict[str, Any]:
    return await _latest(request, session, symbols, True, kind)
