from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from voidtrader.api.deps import SessionDep, require_api_key
from voidtrader.api.schemas import InstrumentOut
from voidtrader.marketdata import keys
from voidtrader.watchlists import service
from voidtrader.watchlists.models import Watchlist

router = APIRouter(dependencies=[Depends(require_api_key)], tags=["watchlists"])


class WatchlistItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    instrument: InstrumentOut


class WatchlistOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    items: list[WatchlistItemOut]


class WatchlistIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class ItemIn(BaseModel):
    instrument_id: str = Field(min_length=1, max_length=64)


async def _load(session: SessionDep, watchlist_id: str) -> Watchlist:
    wl = await service.get_watchlist(session, watchlist_id)
    if wl is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "watchlist not found")
    return wl


async def _notify_worker(request: Request) -> None:
    """Ask the market-data worker to pick up watchlist changes right away."""
    redis = request.app.state.redis
    if redis is not None:
        await redis.publish(keys.CONTROL_CHANNEL, "reconcile")


@router.get("/watchlists", response_model=list[WatchlistOut])
async def list_watchlists(session: SessionDep) -> list[WatchlistOut]:
    return [WatchlistOut.model_validate(w) for w in await service.list_watchlists(session)]


@router.post("/watchlists", response_model=WatchlistOut, status_code=status.HTTP_201_CREATED)
async def create_watchlist(body: WatchlistIn, session: SessionDep) -> WatchlistOut:
    return WatchlistOut.model_validate(await service.create_watchlist(session, body.name))


@router.patch("/watchlists/{watchlist_id}", response_model=WatchlistOut)
async def rename_watchlist(
    watchlist_id: str, body: WatchlistIn, session: SessionDep
) -> WatchlistOut:
    wl = await _load(session, watchlist_id)
    wl.name = body.name.strip()
    await session.commit()
    return WatchlistOut.model_validate(wl)


@router.delete("/watchlists/{watchlist_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_watchlist(watchlist_id: str, session: SessionDep, request: Request) -> Response:
    wl = await _load(session, watchlist_id)
    await session.delete(wl)
    await session.commit()
    await _notify_worker(request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/watchlists/{watchlist_id}/items", response_model=WatchlistOut)
async def add_item(
    watchlist_id: str, body: ItemIn, session: SessionDep, request: Request
) -> WatchlistOut:
    wl = await _load(session, watchlist_id)
    try:
        wl = await service.add_item(session, wl, body.instrument_id)
    except service.WatchlistError as exc:
        raise HTTPException(422, str(exc)) from exc
    await _notify_worker(request)
    return WatchlistOut.model_validate(wl)


@router.delete("/watchlists/{watchlist_id}/items/{instrument_id}", response_model=WatchlistOut)
async def remove_item(
    watchlist_id: str, instrument_id: str, session: SessionDep, request: Request
) -> WatchlistOut:
    wl = await service.remove_item(session, await _load(session, watchlist_id), instrument_id)
    await _notify_worker(request)
    return WatchlistOut.model_validate(wl)
