"""alpaca-py, Alpaca's official SDK, pointed at a running VoidTrader server.

The proof that "code written for Alpaca runs here": the SDK parses every response into
its own models and would fail on a missing or wrongly typed field. Needs the optional
``compat`` dependency group (``uv sync --group compat``); skipped otherwise.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import fakeredis
import httpx
import pytest
import uvicorn
from pydantic import SecretStr

from tests.fakes import fake_registry
from voidtrader.api.app import create_app
from voidtrader.core.config import Settings
from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.marketdata import keys
from voidtrader.marketdata.types import L1Snapshot
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

alpaca = pytest.importorskip("alpaca")

from alpaca.common.exceptions import APIError  # noqa: E402
from alpaca.data.historical import CryptoHistoricalDataClient  # noqa: E402
from alpaca.data.live import CryptoDataStream  # noqa: E402
from alpaca.data.requests import CryptoBarsRequest, CryptoLatestQuoteRequest  # noqa: E402
from alpaca.data.timeframe import TimeFrame  # noqa: E402
from alpaca.trading.client import TradingClient  # noqa: E402
from alpaca.trading.enums import AssetClass, OrderSide, OrderStatus, TimeInForce  # noqa: E402
from alpaca.trading.requests import (  # noqa: E402
    GetAssetsRequest,
    GetCalendarRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    ReplaceOrderRequest,
)
from alpaca.trading.stream import TradingStream  # noqa: E402

KEY = "compat-test-key"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def server(tmp_path):
    db = f"sqlite+aiosqlite:///{(tmp_path / 'vt.db').as_posix()}"

    async def prepare() -> None:
        engine = make_engine(db)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with make_sessionmaker(engine)() as s:
            await seed(s, "fixture")
        await engine.dispose()

    asyncio.run(prepare())
    redis_server = fakeredis.FakeServer()
    settings = Settings(
        env="test",
        api_key=SecretStr(KEY),
        database_url=db,
        redis_url="",
        data_dir=tmp_path,
        backtest_isolation="inline",
    )
    app = create_app(
        settings,
        redis_factory=lambda: fakeredis.FakeAsyncRedis(server=redis_server, decode_responses=True),
        registry_factory=lambda _: fake_registry(),
    )
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(f"{base}/api/v1/health", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    sync_redis = fakeredis.FakeRedis(server=redis_server, decode_responses=True)
    yield base, sync_redis
    srv.should_exit = True
    thread.join(10)


def _quote(redis, inst_id: str, symbol: str, bid: str, ask: str) -> dict:
    snap = L1Snapshot(
        inst_id,
        symbol,
        "fake",
        bid=Decimal(bid),
        ask=Decimal(ask),
        bid_size=Decimal(5),
        ask_size=Decimal(5),
        quote_ts=datetime.now(UTC),
    )
    data = {"type": "quote", **snap.to_dict()}
    redis.set(keys.snapshot_key(inst_id), json.dumps(data))
    return data


def test_alpaca_py_against_voidtrader(server):
    base, redis = server
    admin = httpx.Client(base_url=base, headers={"X-API-Key": KEY})
    key = admin.post(
        "/api/v1/api-keys", json={"name": "alpaca-py", "new_account": {"cash": 50_000}}
    ).json()
    btc = next(
        i
        for i in admin.get("/api/v1/instruments", params={"q": "BTC-USD"}).json()
        if i["symbol"] == "BTC-USD"
    )
    _quote(redis, btc["id"], "BTC-USD", "100", "101")

    trading = TradingClient(key["key_id"], key["secret"], url_override=f"{base}/api/bot")
    acct = trading.get_account()
    assert str(acct.id) == key["account_id"] and float(acct.cash) == 50_000
    clock = trading.get_clock()
    assert clock.next_open > clock.timestamp - timedelta(days=7)
    cal = trading.get_calendar(GetCalendarRequest(start="2026-11-25", end="2026-11-30"))
    assert [d.date.isoformat() for d in cal] == ["2026-11-25", "2026-11-27", "2026-11-30"]
    assert trading.get_asset("AAPL").symbol == "AAPL"
    cryptos = trading.get_all_assets(GetAssetsRequest(asset_class=AssetClass.CRYPTO))
    assert "BTC/USD" in {a.symbol for a in cryptos}

    # Trade updates over the stream while we place, replace and cancel.
    updates: list = []
    stream = TradingStream(
        key["key_id"],
        key["secret"],
        url_override=f"ws://127.0.0.1:{base.rsplit(':', 1)[1]}/api/bot/stream",
    )

    async def on_update(u) -> None:
        updates.append(u)

    stream.subscribe_trade_updates(on_update)
    t = threading.Thread(target=stream.run, daemon=True)
    t.start()
    time.sleep(1.5)

    mkt = trading.submit_order(
        MarketOrderRequest(
            symbol="BTC/USD",
            qty=1,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.GTC,
            client_order_id="compat-1",
        )
    )
    assert mkt.symbol == "BTC/USD" and mkt.status == OrderStatus.NEW and float(mkt.qty) == 1
    lim = trading.submit_order(
        LimitOrderRequest(
            symbol="BTCUSD",
            qty=0.5,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.GTC,
            limit_price=50,
        )
    )
    lim = trading.replace_order_by_id(lim.id, ReplaceOrderRequest(limit_price=55))
    assert float(lim.limit_price) == 55
    assert trading.get_order_by_client_id("compat-1").id == mkt.id
    assert trading.get_order_by_id(lim.id).id == lim.id
    trading.cancel_order_by_id(lim.id)
    orders = trading.get_orders(GetOrdersRequest(status="all"))
    assert {o.id for o in orders} == {mkt.id, lim.id}
    cancels = trading.cancel_orders()
    assert {str(c.id) for c in cancels} == {str(mkt.id)}
    assert trading.get_all_positions() == []
    with pytest.raises(APIError):
        trading.close_position("BTCUSD")  # nothing held
    with pytest.raises(APIError):
        trading.submit_order(
            MarketOrderRequest(
                symbol="NOPE", qty=1, side=OrderSide.BUY, time_in_force=TimeInForce.DAY
            )
        )

    deadline = time.time() + 10
    while time.time() < deadline and len(updates) < 5:
        time.sleep(0.1)
    stream.stop()
    events = [(str(u.order.id), str(u.event)) for u in updates]
    assert (str(mkt.id), "new") in [(i, e.split(".")[-1].lower()) for i, e in events]
    assert any("replaced" in e.lower() for _, e in events)
    assert any("canceled" in e.lower() for _, e in events)

    # Market data: historical bars, the latest quote, and the live stream (msgpack).
    data = CryptoHistoricalDataClient(key["key_id"], key["secret"], url_override=f"{base}/api/bot")
    end = datetime.now(UTC).replace(second=0, microsecond=0)
    bars = data.get_crypto_bars(
        CryptoBarsRequest(
            symbol_or_symbols="BTC/USD",
            timeframe=TimeFrame.Minute,
            start=end - timedelta(minutes=20),
            end=end,
        )
    )
    assert len(bars["BTC/USD"]) == 20 and bars["BTC/USD"][0].close > 0
    q = data.get_crypto_latest_quote(CryptoLatestQuoteRequest(symbol_or_symbols="BTC/USD"))
    assert q["BTC/USD"].bid_price == 100 and q["BTC/USD"].ask_price == 101

    quotes: list = []
    live = CryptoDataStream(
        key["key_id"],
        key["secret"],
        url_override=f"ws://127.0.0.1:{base.rsplit(':', 1)[1]}/api/bot/v1beta3/crypto/us",
    )

    async def on_quote(qq) -> None:
        quotes.append(qq)

    live.subscribe_quotes(on_quote, "BTC/USD")
    lt = threading.Thread(target=live.run, daemon=True)
    lt.start()
    deadline = time.time() + 10
    while time.time() < deadline and not quotes:
        snap = _quote(redis, btc["id"], "BTC-USD", "102", "103")
        redis.publish(keys.quote_channel(btc["id"]), json.dumps(snap))
        time.sleep(0.5)
    live.stop()
    assert quotes and quotes[-1].symbol == "BTC/USD" and quotes[-1].ask_price == 103
