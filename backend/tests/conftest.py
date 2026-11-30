from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr

from voidtrader.api.app import create_app
from voidtrader.core.config import Settings
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

TEST_KEY = "test-api-key"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        env="test",
        api_key=SecretStr(TEST_KEY),
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="",
    )


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with app.state.sessionmaker() as session:
            await seed(session, "fixture")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"X-API-Key": TEST_KEY}
        ) as c:
            yield c
