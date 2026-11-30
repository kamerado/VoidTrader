"""FastAPI application factory. Run with: ``uvicorn voidtrader.api.app:create_app --factory``."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from voidtrader import __version__
from voidtrader.api.routes import protected, public
from voidtrader.core.config import Settings, get_settings
from voidtrader.db import make_engine, make_sessionmaker

API_PREFIX = "/api/v1"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine)
        app.state.redis = Redis.from_url(settings.redis_url) if settings.redis_url else None
        try:
            yield
        finally:
            if app.state.redis is not None:
                await app.state.redis.aclose()
            await engine.dispose()

    app = FastAPI(
        title="VoidTrader API",
        version=__version__,
        description="Paper-trading platform API. Authenticate with `X-API-Key` or a Bearer token.",
        lifespan=lifespan,
        docs_url=f"{API_PREFIX}/docs",
        openapi_url=f"{API_PREFIX}/openapi.json",
    )
    app.state.settings = settings
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(public, prefix=API_PREFIX)
    app.include_router(protected, prefix=API_PREFIX)
    logging.getLogger(__name__).info("VoidTrader %s starting (env=%s)", __version__, settings.env)
    return app
