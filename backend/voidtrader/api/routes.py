from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import text

from voidtrader import __version__
from voidtrader.api.deps import SessionDep, require_api_key
from voidtrader.api.schemas import CheckStatus, ExchangeOut, HealthOut, InstrumentOut
from voidtrader.refdata import service
from voidtrader.refdata.models import AssetClass

log = logging.getLogger(__name__)

public = APIRouter(tags=["system"])
protected = APIRouter(dependencies=[Depends(require_api_key)])


@public.get("/health", response_model=HealthOut)
async def health(request: Request, response: Response, session: SessionDep) -> HealthOut:
    checks: dict[str, CheckStatus] = {}
    try:
        await session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        log.exception("database health check failed")
        checks["database"] = "error"

    redis = request.app.state.redis
    if redis is None:
        checks["redis"] = "disabled"
    else:
        try:
            await redis.ping()
            checks["redis"] = "ok"
        except Exception:
            log.exception("redis health check failed")
            checks["redis"] = "error"

    healthy = all(v != "error" for v in checks.values())
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthOut(
        status="ok" if healthy else "degraded",
        version=__version__,
        env=request.app.state.settings.env,
        checks=checks,
    )


@protected.get("/auth/check", tags=["system"])
async def auth_check() -> dict[str, bool]:
    """Lets the UI verify an API key."""
    return {"ok": True}


@protected.get("/exchanges", response_model=list[ExchangeOut], tags=["reference data"])
async def list_exchanges(session: SessionDep) -> list[ExchangeOut]:
    return [ExchangeOut.model_validate(e) for e in await service.list_exchanges(session)]


@protected.get("/instruments", response_model=list[InstrumentOut], tags=["reference data"])
async def search_instruments(
    session: SessionDep,
    q: Annotated[str | None, Query(max_length=64, description="Symbol prefix or name")] = None,
    asset_class: AssetClass | None = None,
    exchange: Annotated[str | None, Query(max_length=16)] = None,
    include_inactive: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[InstrumentOut]:
    rows = await service.search_instruments(
        session, q, asset_class, exchange, include_inactive, limit
    )
    return [InstrumentOut.model_validate(r) for r in rows]


@protected.get(
    "/instruments/{instrument_id}", response_model=InstrumentOut, tags=["reference data"]
)
async def get_instrument(instrument_id: str, session: SessionDep) -> InstrumentOut:
    inst = await service.get_instrument(session, instrument_id)
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "instrument not found")
    return InstrumentOut.model_validate(inst)
