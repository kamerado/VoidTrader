import json

import fakeredis
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import TEST_KEY
from tests.fakes import fake_registry
from voidtrader.api.app import create_app
from voidtrader.api.stream import StreamSession
from voidtrader.marketdata import keys
from voidtrader.marketdata.types import Timeframe
from voidtrader.models import Base
from voidtrader.refdata.seed import seed


async def find(client, symbol):
    rows = (await client.get("/api/v1/instruments", params={"q": symbol})).json()
    return next(r for r in rows if r["symbol"] == symbol)


# --------------------------------------------------------------------------- HTTP


async def test_bars_for_crypto(client, fake_source):
    btc = await find(client, "BTC-USD")
    r = await client.get(
        "/api/v1/bars", params={"instrument_id": btc["id"], "timeframe": "5m", "limit": 50}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["source"] == "fake" and body["errors"] == [] and len(body["bars"]) == 50
    bar = body["bars"][-1]
    assert set(bar) == {"t", "o", "h", "l", "c", "v", "n"} and isinstance(bar["c"], str)
    assert fake_source.calls  # fetched from the provider


async def test_bars_for_stock_without_source_explains(client):
    aapl = await find(client, "AAPL")
    body = (await client.get("/api/v1/bars", params={"instrument_id": aapl["id"]})).json()
    assert body["bars"] == [] and body["source"] is None and "ALPACA" in body["errors"][0]


async def test_bars_validation(client):
    assert (await client.get("/api/v1/bars", params={"instrument_id": "x"})).status_code == 404
    btc = await find(client, "BTC-USD")
    r = await client.get(
        "/api/v1/bars", params={"instrument_id": btc["id"], "end": "2026-01-01T00:00:00"}
    )
    assert r.status_code == 422
    r = await client.get("/api/v1/bars", params={"instrument_id": btc["id"], "timeframe": "7m"})
    assert r.status_code == 422


async def test_quotes_and_status(client):
    redis = client.app.state.redis
    assert (await client.get("/api/v1/marketdata/status")).json() == {
        "worker": "offline",
        "sources": {},
    }
    await redis.set(
        keys.status_key("coinbase"),
        json.dumps(
            {
                "type": "status",
                "source": "coinbase",
                "state": "connected",
                "since": "x",
                "detail": None,
            }
        ),
    )
    status = (await client.get("/api/v1/marketdata/status")).json()
    assert status["worker"] == "online" and status["sources"]["coinbase"]["state"] == "connected"

    await redis.set(keys.snapshot_key("abc"), json.dumps({"type": "quote", "bid": "1"}))
    quotes = (await client.get("/api/v1/quotes", params={"ids": "abc,missing"})).json()
    assert quotes == [{"type": "quote", "bid": "1"}]


async def test_watchlist_crud(client):
    btc, eth = await find(client, "BTC-USD"), await find(client, "ETH-USD")
    assert (await client.get("/api/v1/watchlists")).json() == []

    wl = (await client.post("/api/v1/watchlists", json={"name": "Crypto"})).json()
    url = f"/api/v1/watchlists/{wl['id']}"
    await client.post(f"{url}/items", json={"instrument_id": btc["id"]})
    await client.post(f"{url}/items", json={"instrument_id": btc["id"]})  # idempotent
    wl = (await client.post(f"{url}/items", json={"instrument_id": eth["id"]})).json()
    assert [i["instrument"]["symbol"] for i in wl["items"]] == ["BTC-USD", "ETH-USD"]

    r = await client.post(f"{url}/items", json={"instrument_id": "nope"})
    assert r.status_code == 422

    wl = (await client.delete(f"{url}/items/{btc['id']}")).json()
    assert [i["instrument"]["symbol"] for i in wl["items"]] == ["ETH-USD"]
    assert (await client.patch(url, json={"name": "Coins"})).json()["name"] == "Coins"
    assert (await client.delete(url)).status_code == 204
    assert (await client.get(url + "/items/x")).status_code == 405
    assert (await client.get("/api/v1/watchlists")).json() == []


# --------------------------------------------------------------------------- WebSocket


@pytest.fixture
def ws_app(settings):
    app = create_app(
        settings,
        redis_factory=lambda: fakeredis.FakeAsyncRedis(decode_responses=True),
        registry_factory=lambda _: fake_registry(),
    )
    with TestClient(app) as tc:

        async def setup():
            async with app.state.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with app.state.sessionmaker() as s:
                await seed(s, "fixture")

        tc.portal.call(setup)
        yield app, tc


def test_stream_rejects_bad_key(ws_app):
    _, tc = ws_app
    with tc.websocket_connect("/api/v1/stream") as ws:
        ws.send_json({"action": "auth", "key": "wrong"})
        assert ws.receive_json() == {"type": "error", "error": "unauthorized"}
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_conflation_keeps_latest_per_slot_and_every_bar():
    session = StreamSession.__new__(StreamSession)
    session.pending = {}
    q = keys.quote_channel("a")
    b = keys.bar_channel("a", Timeframe.M1)

    def bar(t, c, closed=False):
        return json.dumps({"type": "bar", "closed": closed, "bar": {"t": t, "c": c}})

    for i in range(5):
        session.enqueue(q, json.dumps({"bid": str(i)}))
    session.enqueue(b, bar("T1", "1"))
    session.enqueue(b, bar("T1", "2", closed=True))
    session.enqueue(b, bar("T2", "3"))
    out = [json.loads(v) for v in session.pending.values()]
    assert out == [
        {"bid": "4"},
        {"type": "bar", "closed": True, "bar": {"t": "T1", "c": "2"}},
        {"type": "bar", "closed": False, "bar": {"t": "T2", "c": "3"}},
    ]


def test_stream_quotes_bars_and_conflation(ws_app):
    app, tc = ws_app
    redis = app.state.redis
    iid = "inst-1"
    snapshot = json.dumps({"type": "quote", "instrument_id": iid, "bid": "1"})
    tc.portal.call(redis.set, keys.snapshot_key(iid), snapshot)

    with tc.websocket_connect("/api/v1/stream") as ws:
        ws.send_json({"action": "auth", "key": TEST_KEY})
        assert ws.receive_json() == {"type": "auth", "ok": True}

        ws.send_json({"action": "subscribe", "instruments": [iid]})
        assert ws.receive_json() == json.loads(snapshot)  # current snapshot sent immediately
        ws.send_json({"action": "subscribe_bars", "instrument_id": iid, "timeframe": "1m"})
        ws.send_json({"action": "ping"})
        assert ws.receive_json() == {"type": "pong"}  # both subscriptions are now active
        assert tc.portal.call(redis.exists, keys.want_key(iid)) == 1  # worker asked to stream

        def bar(t, c, closed):
            return json.dumps(
                {
                    "type": "bar",
                    "instrument_id": iid,
                    "timeframe": "1m",
                    "closed": closed,
                    "bar": {"t": t, "c": c},
                }
            )

        async def burst():
            for i in range(10):
                await redis.publish(
                    keys.quote_channel(iid),
                    json.dumps({"type": "quote", "instrument_id": iid, "bid": str(i)}),
                )
            ch = keys.bar_channel(iid, Timeframe.M1)
            await redis.publish(ch, bar("T1", "5", False))
            await redis.publish(ch, bar("T1", "6", True))
            await redis.publish(ch, bar("T2", "7", False))

        tc.portal.call(burst)
        got = []
        while not any(m.get("bar", {}).get("t") == "T2" for m in got) or not any(
            m.get("bid") == "9" for m in got
        ):
            got.append(ws.receive_json())
        quotes = [m["bid"] for m in got if m["type"] == "quote"]
        bars = [(m["bar"]["t"], m["bar"]["c"], m["closed"]) for m in got if m["type"] == "bar"]
        assert quotes[-1] == "9" and len(quotes) < 10  # conflated, latest value delivered
        assert ("T1", "6", True) in bars and bars[-1] == ("T2", "7", False)

        ws.send_json({"action": "subscribe_bars", "instrument_id": iid, "timeframe": "2m"})
        assert ws.receive_json() == {"type": "error", "error": "invalid timeframe"}
        ws.send_json({"action": "dance"})
        assert ws.receive_json()["type"] == "error"


def test_stream_account_updates_are_never_conflated(ws_app):
    app, tc = ws_app
    redis = app.state.redis
    acct = tc.post(
        "/api/v1/accounts",
        json={"name": "Mine", "starting_balance": "1000"},
        headers={"X-API-Key": TEST_KEY},
    ).json()["id"]
    with tc.websocket_connect("/api/v1/stream") as ws:
        ws.send_json({"action": "auth", "key": TEST_KEY})
        assert ws.receive_json()["type"] == "auth"
        ws.send_json({"action": "subscribe_account", "account_id": "someone-elses"})
        assert ws.receive_json() == {"type": "error", "error": "account not found"}
        ws.send_json({"action": "subscribe_account", "account_id": acct})
        ws.send_json({"action": "ping"})
        assert ws.receive_json() == {"type": "pong"}

        async def burst():
            for status in ("new", "partially_filled", "filled"):
                await redis.publish(
                    f"acct:{acct}",
                    json.dumps({"type": "order", "order": {"id": "o1", "status": status}}),
                )

        tc.portal.call(burst)
        got = [ws.receive_json()["order"]["status"] for _ in range(3)]
        assert got == ["new", "partially_filled", "filled"]  # every state change delivered
