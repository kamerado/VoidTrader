"""Market data over HTTP: bar history, latest quotes, feed status."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel

from voidtrader.api.deps import SessionDep, require_api_key
from voidtrader.broker.sessions import uses_calendar
from voidtrader.marketdata import keys
from voidtrader.marketdata.history import MAX_BARS, HistoryService
from voidtrader.marketdata.types import Timeframe
from voidtrader.markets.calendar import session_at, trading_day
from voidtrader.refdata.service import get_instrument

router = APIRouter(dependencies=[Depends(require_api_key)], tags=["market data"])


class BarsOut(BaseModel):
    instrument_id: str
    symbol: str
    timeframe: Timeframe
    source: str | None
    #: Bars as {t, o, h, l, c, v, n}; prices/volumes are decimal strings.
    bars: list[dict[str, Any]]
    errors: list[str]


@router.get("/bars", response_model=BarsOut)
async def get_bars(
    request: Request,
    session: SessionDep,
    instrument_id: str,
    timeframe: Timeframe = Timeframe.M1,
    limit: Annotated[int, Query(ge=1, le=MAX_BARS)] = 500,
    end: datetime | None = None,
) -> BarsOut:
    """Historical OHLCV bars, oldest first, including the still-forming latest bar.
    Missing history is downloaded from the provider on demand and cached."""
    inst = await get_instrument(session, instrument_id)
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "instrument not found")
    if end is not None and end.tzinfo is None:
        raise HTTPException(422, "end must include a timezone")
    history: HistoryService = request.app.state.history
    result = await history.get_bars(session, inst, timeframe, limit, end)
    return BarsOut(
        instrument_id=inst.id,
        symbol=inst.symbol,
        timeframe=timeframe,
        source=result.source,
        bars=[b.to_dict() for b in result.bars],
        errors=result.errors,
    )


@router.get("/quotes")
async def get_quotes(
    request: Request, ids: Annotated[str, Query(description="Comma-separated instrument ids")]
) -> list[dict[str, Any]]:
    """Latest L1 snapshots (only for instruments the worker has streamed)."""
    redis = request.app.state.redis
    id_list = [i for i in ids.split(",") if i][:500]
    if redis is None or not id_list:
        return []
    raw = await redis.mget([keys.snapshot_key(i) for i in id_list])
    return [json.loads(r) for r in raw if r]


async def read_statuses(redis: Any) -> dict[str, dict[str, Any]]:
    statuses: dict[str, dict[str, Any]] = {}
    if redis is None:
        return statuses
    found = [k async for k in redis.scan_iter(match=keys.STATUS_PATTERN, count=100)]
    for raw in await redis.mget(found) if found else []:
        if raw:
            data = json.loads(raw)
            statuses[data["source"]] = data
    return statuses


@router.get("/marketdata/status")
async def marketdata_status(request: Request) -> dict[str, Any]:
    """Per-source feed state. ``worker`` is offline when no status heartbeat is present."""
    statuses = await read_statuses(request.app.state.redis)
    return {"worker": "online" if statuses else "offline", "sources": statuses}


class SessionOut(BaseModel):
    #: "regular" | "pre" | "post" | "closed" (crypto: always "regular")
    state: str
    calendar: str  # "us_equity" | "24/7"
    next_open: datetime | None
    next_close: datetime | None
    holiday: str | None
    early_close: bool


@router.get("/market/session", response_model=SessionOut)
async def market_session(request: Request, session: SessionDep, instrument_id: str) -> SessionOut:
    """Is this instrument's market open now? (US stocks follow the NYSE calendar.)"""
    inst = await get_instrument(session, instrument_id)
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "instrument not found")
    if not uses_calendar(inst.asset_class):
        return SessionOut(
            state="regular",
            calendar="24/7",
            next_open=None,
            next_close=None,
            holiday=None,
            early_close=False,
        )
    info = session_at(request.app.state.clock.now())
    nxt = trading_day(info.next_close.date())
    return SessionOut(
        state=info.state.value,
        calendar="us_equity",
        next_open=info.next_open,
        next_close=info.next_close,
        holiday=info.holiday,
        early_close=bool(nxt and nxt.early_close),
    )
