from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal

import fakeredis
import httpx
import pytest
from pydantic import SecretStr

from tests.broker_helpers import T0, Env
from tests.fakes import FakeSource, fake_registry
from voidtrader.api.app import create_app
from voidtrader.broker import accounts as acct_svc
from voidtrader.core.clock import SimClock
from voidtrader.core.config import Settings
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

TEST_KEY = "test-api-key"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        env="test",
        api_key=SecretStr(TEST_KEY),
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="",
        data_dir=tmp_path,
        backtest_isolation="inline",
    )


@pytest.fixture
def fake_source() -> FakeSource:
    return FakeSource()


@pytest.fixture
async def client(settings: Settings, fake_source: FakeSource) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        settings,
        redis_factory=lambda: fakeredis.FakeAsyncRedis(decode_responses=True),
        registry_factory=lambda _: fake_registry(fake_source),
    )
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with app.state.sessionmaker() as session:
            await seed(session, "fixture")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"X-API-Key": TEST_KEY}
        ) as c:
            c.app = app  # type: ignore[attr-defined]
            yield c


@pytest.fixture
async def env():
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = make_sessionmaker(engine)
    async with maker() as s:
        await seed(s, "fixture")
        account = await acct_svc.create_account(s, "Test", Decimal(100_000), T0)
    yield Env(maker, fakeredis.FakeAsyncRedis(decode_responses=True), SimClock(T0), account)
    await engine.dispose()
