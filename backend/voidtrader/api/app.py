"""FastAPI application factory. Run with: ``uvicorn voidtrader.api.app:create_app --factory``."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from voidtrader import __version__
from voidtrader.api import bot_api, routes_auth
from voidtrader.api.bot_stream import router as bot_stream_router
from voidtrader.api.routes import protected, public
from voidtrader.api.routes_admin import router as admin_router
from voidtrader.api.routes_backtest import router as backtest_router
from voidtrader.api.routes_bots import router as bots_router
from voidtrader.api.routes_broker import router as broker_router
from voidtrader.api.routes_connect import router as connect_router
from voidtrader.api.routes_hooks import router as hooks_router
from voidtrader.api.routes_marketdata import router as marketdata_router
from voidtrader.api.routes_watchlists import router as watchlists_router
from voidtrader.api.stream import router as stream_router
from voidtrader.backtest.runner import BacktestRunner
from voidtrader.broker.config import BrokerConfig
from voidtrader.core.clock import Clock, LiveClock
from voidtrader.core.config import Settings, get_settings
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.marketdata.history import HistoryService
from voidtrader.marketdata.sources import SourceRegistry, build_registry
from voidtrader.markets import calendar

API_PREFIX = "/api/v1"


def create_app(
    settings: Settings | None = None,
    redis_factory: Callable[[], Redis] | None = None,
    registry_factory: Callable[[Settings], SourceRegistry] = build_registry,
    clock: Clock | None = None,
) -> FastAPI:
    """``redis_factory`` / ``registry_factory`` let tests inject fakes."""
    settings = settings or get_settings()
    calendar.configure(settings.extra_closure_dates)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine)
        if redis_factory is not None:
            app.state.redis = redis_factory()
        elif settings.redis_url:
            app.state.redis = Redis.from_url(settings.redis_url, decode_responses=True)
        else:
            app.state.redis = None
        registry = registry_factory(settings)
        app.state.registry = registry
        app.state.history = HistoryService(registry)
        app.state.backtests = BacktestRunner(
            app.state.sessionmaker,
            settings,
            registry,
            isolation=settings.backtest_isolation,
            max_concurrent=settings.backtest_max_concurrent,
        )
        await app.state.backtests.start()
        try:
            yield
        finally:
            await app.state.backtests.stop()
            await registry.aclose()
            if app.state.redis is not None:
                await app.state.redis.aclose()
            await engine.dispose()

    app = FastAPI(
        title="VoidTrader API",
        version=__version__,
        description=(
            "Paper-trading platform API. The web UI signs in with a session cookie; scripts "
            "can use `VT_API_KEY` as `X-API-Key` or a Bearer token (as the primary admin). "
            "External bots use the Alpaca-compatible API under `/api/bot` with a per-account "
            "API key (`APCA-API-KEY-ID` / `APCA-API-SECRET-KEY`)."
        ),
        lifespan=lifespan,
        docs_url=f"{API_PREFIX}/docs" if settings.docs_enabled else None,
        redoc_url=f"{API_PREFIX}/redoc" if settings.docs_enabled else None,
        openapi_url=f"{API_PREFIX}/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings
    app.state.clock = clock or LiveClock()
    app.state.broker_cfg = BrokerConfig.from_settings(settings)
    app.state.open_streams = {}
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=False,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    for router in (
        public,
        routes_auth.public,
        routes_auth.protected,
        admin_router,
        protected,
        marketdata_router,
        watchlists_router,
        broker_router,
        backtest_router,
        bots_router,
        connect_router,
        stream_router,
    ):
        app.include_router(router, prefix=API_PREFIX)
    # Ways in from outside: the Alpaca-compatible bot API and webhook URLs.
    app.include_router(bot_api.router, prefix=bot_api.PREFIX)
    app.include_router(bot_stream_router, prefix=bot_api.PREFIX)
    app.include_router(hooks_router, prefix="/api")
    app.add_exception_handler(bot_api.AlpacaError, bot_api.alpaca_error_handler)
    app.add_exception_handler(RequestValidationError, bot_api.validation_handler)
    logging.getLogger(__name__).info("VoidTrader %s starting (env=%s)", __version__, settings.env)
    return app
