"""Phase 6b: API keys, the Alpaca-compatible bot API (REST and streams) and webhooks."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import fakeredis
import msgpack
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.conftest import TEST_KEY
from tests.fakes import fake_registry
from tests.test_api_broker import find, set_quote
from voidtrader.api import bot_api
from voidtrader.api.app import create_app
from voidtrader.broker.engine import SimExchange
from voidtrader.broker.models import Order
from voidtrader.connect.signals import SignalError, parse
from voidtrader.connect.symbols import candidates, resolve
from voidtrader.marketdata import keys
from voidtrader.marketdata.types import L1Snapshot, Timeframe
from voidtrader.models import Base
from voidtrader.refdata.seed import seed

D = Decimal


# --------------------------------------------------------------------------- signals


def test_parse_json_signals_and_aliases():
    s = parse(b'{"symbol": "AAPL", "action": "buy", "qty": 10}')
    assert (s.symbol, s.action, s.qty, s.type) == ("AAPL", "buy", D(10), "market")
    s = parse(b'{"Ticker": "BTCUSD", "Side": "SHORT", "contracts": "0.5", "price": 99}')
    assert (s.symbol, s.action, s.qty) == ("BTCUSD", "sell", D("0.5"))
    assert s.limit_price is None  # "price" is informational unless the type is limit
    s = parse(b'{"symbol": "AAPL", "action": "buy", "type": "limit", "price": "150.5"}')
    assert s.limit_price == D("150.5") and s.qty is None
    s = parse(b'{"symbol": "AAPL", "action": "exit"}')
    assert s.action == "close"
    s = parse(b'{"symbol": "AAPL", "action": "buy", "qty": 1, "tp": 200, "sl": 90, "tif": "GTC"}')
    assert (s.take_profit, s.stop_loss, s.tif) == (D(200), D(90), "gtc")


def test_parse_text_signals():
    s = parse(b"buy 10 AAPL")
    assert (s.action, s.qty, s.symbol) == ("buy", D(10), "AAPL")
    s = parse(b"sell BTCUSD 0.25\n")
    assert (s.action, s.qty, s.symbol) == ("sell", D("0.25"), "BTCUSD")
    assert parse(b"close BTC-USD").action == "close"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", "empty"),
        (b"{nope", "invalid JSON"),
        (b"[1, 2]", "JSON object"),
        (b'{"action": "buy"}', "symbol"),
        (b'{"symbol": "AAPL"}', "action"),
        (b'{"symbol": "AAPL", "action": "hold"}', "buy, sell, close or cancel"),
        (b'{"symbol": "{{ticker}}", "action": "buy"}', "placeholder"),
        (
            b'{"symbol": "AAPL", "action": "buy", "qty": "{{strategy.order.contracts}}"}',
            "placeholder",
        ),
        (b'{"symbol": "AAPL", "action": "buy", "qty": -1}', "positive"),
        (b'{"symbol": "AAPL", "action": "buy", "type": "limit"}', "limit_price"),
        (b'{"symbol": "AAPL", "action": "buy", "type": "stop"}', "stop_price"),
        (b"buy now please AAPL", "send JSON"),
    ],
)
def test_parse_errors(body, error):
    with pytest.raises(SignalError, match=error):
        parse(body)


async def test_symbol_spellings(client):
    assert candidates("COINBASE:BTCUSD") == ["BTCUSD", "BTC-USD"]
    assert candidates("btc/usd") == ["BTC/USD", "BTC-USD"]
    async with client.app.state.sessionmaker() as s:
        for text in ("BTC-USD", "BTCUSD", "BTC/USD", "COINBASE:BTCUSD", "btcusd", "BTCUSD.P"):
            inst = await resolve(s, text)
            assert inst is not None and inst.symbol == "BTC-USD", text
        assert (await resolve(s, "NASDAQ:AAPL")).symbol == "AAPL"
        aapl = await resolve(s, "AAPL")
        assert (await resolve(s, aapl.id)).symbol == "AAPL"  # instrument ids work too
        assert await resolve(s, "NOPE") is None


# --------------------------------------------------------------------------- managing keys


async def _key(client, **kw) -> dict:
    body = {"name": "My bot", "new_account": {"cash": 10_000}, **kw}
    r = await client.post("/api/v1/api-keys", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _auth(key: dict) -> dict:
    return {"APCA-API-KEY-ID": key["key_id"], "APCA-API-SECRET-KEY": key["secret"]}


async def test_manage_api_keys(client):
    key = await _key(client, guardrails={"max_order_value": 500})
    assert key["key_id"].startswith("VK") and len(key["key_id"]) == 20
    assert len(key["secret"]) == 40 and key["account_name"] == "API: My bot"
    assert key["guardrails"]["max_order_value"] == 500
    assert key["guardrails"]["max_drawdown_pct"] is None  # hosted bots only
    listed = (await client.get("/api/v1/api-keys")).json()
    assert [k["key_id"] for k in listed] == [key["key_id"]]
    assert "secret" not in listed[0]  # shown once only

    r = await client.patch(f"/api/v1/api-keys/{key['id']}", json={"permission": "read"})
    assert r.json()["permission"] == "read"
    r = await client.post(
        "/api/v1/api-keys",
        json={"name": "x", "new_account": {"cash": 1}, "guardrails": {"max_drawdown_pct": 10}},
    )
    assert r.status_code == 422 and "hosted bots" in r.json()["detail"]
    r = await client.post("/api/v1/api-keys", json={"name": "x"})
    assert r.status_code == 422  # needs an account

    assert (await client.get("/api/bot/v2/account", headers=_auth(key))).status_code == 200
    assert (await client.delete(f"/api/v1/api-keys/{key['id']}")).status_code == 204
    r = await client.get("/api/bot/v2/account", headers=_auth(key))
    assert r.status_code == 401  # revoked at once


# --------------------------------------------------------------------------- bot API: REST


async def test_bot_api_auth_errors(client, monkeypatch):
    r = await client.get("/api/bot/v2/account")
    assert r.status_code == 401 and r.json()["code"] == 40110000
    key = await _key(client)
    bad = {**_auth(key), "APCA-API-SECRET-KEY": "x" * 40}
    assert (await client.get("/api/bot/v2/account", headers=bad)).status_code == 401
    # The platform's own key is not a bot key.
    assert (
        await client.get("/api/bot/v2/account", headers={"X-API-Key": TEST_KEY})
    ).status_code == 401

    ro = await _key(client, permission="read")
    r = await client.post(
        "/api/bot/v2/orders",
        headers=_auth(ro),
        json={"symbol": "BTC/USD", "qty": "1", "side": "buy", "type": "market"},
    )
    assert r.status_code == 403 and "read-only" in r.json()["message"]
    assert (await client.get("/api/bot/v2/positions", headers=_auth(ro))).status_code == 200

    monkeypatch.setattr(bot_api, "_limiter", bot_api.RateLimiter(2))
    codes = [
        (await client.get("/api/bot/v2/clock", headers=_auth(key))).status_code for _ in range(3)
    ]
    assert codes == [200, 200, 429]


async def test_account_assets_clock_calendar(client):
    key = await _key(client)
    h = _auth(key)
    acct = (await client.get("/api/bot/v2/account", headers=h)).json()
    assert acct["id"] == key["account_id"] and acct["status"] == "ACTIVE"
    assert acct["cash"] == "10000" and acct["equity"] == "10000" and acct["multiplier"] == "1"
    assert acct["shorting_enabled"] is False

    assets = (
        await client.get("/api/bot/v2/assets", headers=h, params={"asset_class": "crypto"})
    ).json()
    btc = next(a for a in assets if a["symbol"] == "BTC/USD")
    assert btc["class"] == "crypto" and btc["exchange"] == "CRYPTO" and btc["fractionable"]
    aapl = (await client.get("/api/bot/v2/assets/AAPL", headers=h)).json()
    assert aapl["exchange"] == "NASDAQ" and aapl["class"] == "us_equity"
    assert (await client.get("/api/bot/v2/assets/BTCUSD", headers=h)).json()["symbol"] == "BTC/USD"
    assert (await client.get("/api/bot/v2/assets/NOPE", headers=h)).status_code == 404

    clock = (await client.get("/api/bot/v2/clock", headers=h)).json()
    assert set(clock) == {"timestamp", "is_open", "next_open", "next_close"}
    cal = (
        await client.get(
            "/api/bot/v2/calendar", headers=h, params={"start": "2026-11-25", "end": "2026-11-30"}
        )
    ).json()
    assert [d["date"] for d in cal] == ["2026-11-25", "2026-11-27", "2026-11-30"]  # Thanksgiving
    assert cal[1]["close"] == "13:00" and cal[0]["session_open"] == "0400"


async def test_orders_positions_and_close(client):
    key = await _key(client)
    h = _auth(key)
    btc = await find(client, "BTC-USD")
    snaps: dict = {}
    await set_quote(client, btc, "100", "101", snaps)

    body = {
        "symbol": "BTC/USD",
        "qty": 1,  # the test quote shows a size of 1
        "side": "buy",
        "type": "market",
        "time_in_force": "gtc",
        "client_order_id": "first",
    }
    r = await client.post("/api/bot/v2/orders", headers=h, json=body)
    assert r.status_code == 200, r.text
    o = r.json()
    assert (o["symbol"], o["qty"], o["side"], o["status"]) == ("BTC/USD", "1", "buy", "new")
    assert o["asset_class"] == "crypto" and o["order_class"] == "simple" and o["source"] == "api"
    again = (await client.post("/api/bot/v2/orders", headers=h, json=body)).json()
    assert again["id"] == o["id"]  # same client_order_id: the same order, not a second one

    app = client.app
    engine = SimExchange(
        app.state.sessionmaker, app.state.redis, app.state.broker_cfg, app.state.clock, snaps.get
    )
    await engine.process("arrive", o["id"], None)
    filled = (await client.get(f"/api/bot/v2/orders/{o['id']}", headers=h)).json()
    assert filled["status"] == "filled" and filled["filled_avg_price"] == "101"
    assert filled["filled_at"] is not None

    pos = (await client.get("/api/bot/v2/positions", headers=h)).json()
    assert len(pos) == 1
    p = pos[0]
    assert (p["symbol"], p["qty"], p["side"], p["exchange"]) == ("BTCUSD", "1", "long", "CRYPTO")
    assert D(p["current_price"]) == 100 and D(p["unrealized_pl"]) < 0
    one = (await client.get("/api/bot/v2/positions/BTCUSD", headers=h)).json()
    assert one["asset_id"] == btc["id"]

    # A limit order: list, look up by client id, replace, cancel.
    lim = {"symbol": "BTCUSD", "qty": "1", "side": "buy", "type": "limit", "limit_price": "50"}
    r = await client.post("/api/bot/v2/orders", headers=h, json={**lim, "client_order_id": "dip"})
    lo = r.json()
    assert lo["limit_price"] == "50" and lo["status"] == "new"
    open_ = (await client.get("/api/bot/v2/orders", headers=h)).json()
    assert [x["id"] for x in open_] == [lo["id"]]
    closed = (await client.get("/api/bot/v2/orders", headers=h, params={"status": "closed"})).json()
    assert [x["id"] for x in closed] == [o["id"]]
    by = await client.get(
        "/api/bot/v2/orders:by_client_order_id", headers=h, params={"client_order_id": "dip"}
    )
    assert by.json()["id"] == lo["id"]
    r = await client.patch(f"/api/bot/v2/orders/{lo['id']}", headers=h, json={"limit_price": "55"})
    assert r.status_code == 200 and r.json()["limit_price"] == "55"
    r = await client.patch(
        f"/api/bot/v2/orders/{lo['id']}", headers=h, json={"time_in_force": "ioc"}
    )
    assert r.status_code == 422
    assert (await client.delete(f"/api/bot/v2/orders/{lo['id']}", headers=h)).status_code == 204
    r = await client.delete(f"/api/bot/v2/orders/{lo['id']}", headers=h)
    assert r.status_code == 422 and "not cancelable" in r.json()["message"]

    # Cancel all (207, one entry per order).
    for price in ("40", "41"):
        await client.post("/api/bot/v2/orders", headers=h, json={**lim, "limit_price": price})
    r = await client.delete("/api/bot/v2/orders", headers=h)
    assert r.status_code == 207 and {x["status"] for x in r.json()} == {200} and len(r.json()) == 2

    # Close half, then the rest.
    r = await client.delete("/api/bot/v2/positions/BTCUSD", headers=h, params={"percentage": 50})
    half = r.json()
    assert (half["side"], half["qty"], half["type"]) == ("sell", "0.5", "market")
    await engine.process("arrive", half["id"], None)
    r = await client.delete("/api/bot/v2/positions", headers=h)
    assert r.status_code == 207 and r.json()[0]["symbol"] == "BTCUSD"
    assert r.json()[0]["body"]["qty"] == "0.5"


async def test_order_rejections_and_guardrails(client):
    key = await _key(client, guardrails={"max_order_value": 1000})
    h = _auth(key)
    btc = await find(client, "BTC-USD")
    await set_quote(client, btc, "100", "101")
    base = {"symbol": "BTC/USD", "side": "buy", "type": "market"}

    r = await client.post("/api/bot/v2/orders", headers=h, json={**base, "qty": 20})
    assert r.status_code == 403 and "guardrail" in r.json()["message"]
    r = await client.post(
        "/api/bot/v2/orders",
        headers=h,
        json={**base, "qty": 200, "type": "limit", "limit_price": 1},
    )
    assert r.status_code == 200  # 200 x 1 = 200: within the limit
    r = await client.post("/api/bot/v2/orders", headers=h, json={**base, "qty": "x"})
    assert r.status_code == 422 and r.json()["code"] == 40010001 and "qty" in r.json()["message"]
    r = await client.post(
        "/api/bot/v2/orders", headers=h, json={**base, "qty": 1, "time_in_force": "opg"}
    )
    assert r.status_code == 422 and "auction" in r.json()["message"]
    r = await client.post(
        "/api/bot/v2/orders", headers=h, json={**base, "symbol": "NOPE", "qty": 1}
    )
    assert r.status_code == 422 and "unknown symbol" in r.json()["message"]
    r = await client.post("/api/bot/v2/orders", headers=h, json=base)
    assert r.status_code == 422 and "qty or notional" in r.json()["message"]
    # Broker rejection (cash account, no shorting): 403 with the reason.
    r = await client.post("/api/bot/v2/orders", headers=h, json={**base, "side": "sell", "qty": 1})
    assert r.status_code == 403 and r.json()["code"] == 40310000

    # Notional: sized at the ask, rounded down to the lot size.
    r = await client.post("/api/bot/v2/orders", headers=h, json={**base, "notional": "505"})
    assert r.status_code == 200 and D(r.json()["qty"]) == D("505") / D("101")

    # Another account's order is invisible.
    other = await _key(client)
    oid = r.json()["id"]
    assert (await client.get(f"/api/bot/v2/orders/{oid}", headers=_auth(other))).status_code == 404
    assert (
        await client.delete(f"/api/bot/v2/orders/{oid}", headers=_auth(other))
    ).status_code == 404
    # The platform's own (non-bot) API still uses FastAPI's error shape.
    r = await client.post("/api/v1/orders", json={"qty": "x"})
    assert r.status_code == 422 and "detail" in r.json()


async def _deep_quote(client, inst, price, snaps):
    """A quote with plenty of size on both sides, so big orders fill at once."""
    snap = L1Snapshot(
        inst["id"],
        inst["symbol"],
        "fake",
        bid=D(price),
        ask=D(price),
        bid_size=D(1000),
        ask_size=D(1000),
        quote_ts=datetime.now(UTC),
    )
    await client.app.state.redis.set(
        keys.snapshot_key(inst["id"]), json.dumps({"type": "quote", **snap.to_dict()})
    )
    snaps[inst["id"]] = snap


async def test_daily_loss_gate_allows_only_reducing_orders(client):
    key = await _key(client, guardrails={"max_daily_loss_pct": 5})
    h = _auth(key)
    btc = await find(client, "BTC-USD")
    snaps: dict = {}
    await _deep_quote(client, btc, "100", snaps)
    app = client.app
    engine = SimExchange(
        app.state.sessionmaker, app.state.redis, app.state.broker_cfg, app.state.clock, snaps.get
    )
    o = (
        await client.post(
            "/api/bot/v2/orders",
            headers=h,
            json={"symbol": "BTC/USD", "qty": 50, "side": "buy", "type": "market"},
        )
    ).json()
    await engine.process("arrive", o["id"], None)
    # Equity history: the day started at 10,000; the price then halves (-25% today).
    from voidtrader.broker.models import EquitySnapshot

    async with app.state.sessionmaker() as s:
        s.add(
            EquitySnapshot(
                account_id=key["account_id"],
                ts=datetime.now(UTC) - timedelta(minutes=1),
                equity=D(10_000),
                cash=D(10_000),
                capital=D(10_000),
            )
        )
        await s.commit()
    await _deep_quote(client, btc, "50", snaps)
    r = await client.post(
        "/api/bot/v2/orders",
        headers=h,
        json={"symbol": "BTC/USD", "qty": 1, "side": "buy", "type": "market"},
    )
    assert r.status_code == 403 and "daily loss limit" in r.json()["message"]
    r = await client.delete("/api/bot/v2/positions/BTCUSD", headers=h)
    assert r.status_code == 200 and r.json()["side"] == "sell"  # getting out is allowed


async def test_market_data_bars_and_latest(client):
    key = await _key(client)
    h = _auth(key)
    end = datetime.now(UTC).replace(second=0, microsecond=0)
    start = end - timedelta(minutes=30)
    params = {
        "symbols": "BTC/USD",
        "timeframe": "1Min",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "limit": 10,
    }
    r = await client.get("/api/bot/v1beta3/crypto/us/bars", headers=h, params=params)
    assert r.status_code == 200, r.text
    page = r.json()
    bars = page["bars"]["BTC/USD"]
    assert len(bars) == 10 and page["next_page_token"]
    assert set(bars[0]) == {"t", "o", "h", "l", "c", "v", "n", "vw"}
    assert bars[0]["t"] == start.isoformat().replace("+00:00", "Z")
    r = await client.get(
        "/api/bot/v1beta3/crypto/us/bars",
        headers=h,
        params={**params, "page_token": page["next_page_token"], "limit": 1000},
    )
    rest = r.json()["bars"]["BTC/USD"]
    assert rest[0]["t"] > bars[-1]["t"] and r.json()["next_page_token"] is None
    assert len(bars) + len(rest) == 30  # the forming bar at `end` is left out

    r = await client.get(
        "/api/bot/v2/stocks/bars", headers=h, params={**params, "symbols": "BTCUSD"}
    )
    assert r.status_code == 422 and "stock" in r.json()["message"]  # crypto on the stock endpoint
    r = await client.get(
        "/api/bot/v1beta3/crypto/us/bars", headers=h, params={**params, "timeframe": "2Min"}
    )
    assert r.status_code == 422

    btc = await find(client, "BTC-USD")
    await set_quote(client, btc, "100", "101")
    q = (
        await client.get(
            "/api/bot/v1beta3/crypto/us/latest/quotes", headers=h, params={"symbols": "BTC/USD"}
        )
    ).json()
    assert q["quotes"]["BTC/USD"]["bp"] == 100.0 and q["quotes"]["BTC/USD"]["ap"] == 101.0
    lb = (
        await client.get(
            "/api/bot/v1beta3/crypto/us/latest/bars", headers=h, params={"symbols": "BTC/USD"}
        )
    ).json()
    assert "BTC/USD" in lb["bars"]


# --------------------------------------------------------------------------- webhooks


async def _hook(client, **kw) -> dict:
    body = {"name": "TV alerts", "new_account": {"cash": 10_000}, **kw}
    r = await client.post("/api/v1/webhooks", json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def _events(client, hook) -> list[dict]:
    return (await client.get(f"/api/v1/webhooks/{hook['id']}/events")).json()


async def test_webhook_signals(client):
    hook = await _hook(client, default_qty="0.5", symbols=["btcusd"])
    assert hook["path"] == "/api/hooks/" + hook["token"] and hook["symbols"] == ["BTCUSD"]
    assert "token" not in (await client.get("/api/v1/webhooks")).json()[0]
    btc = await find(client, "BTC-USD")
    snaps: dict = {}
    await set_quote(client, btc, "100", "101", snaps)
    url = hook["path"]
    text = {"Content-Type": "text/plain"}  # what TradingView sends

    r = await client.post(
        url, content='{"ticker": "COINBASE:BTCUSD", "action": "buy"}', headers=text
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and "buy 0.5 BTC-USD market" in r.json()["message"]
    async with client.app.state.sessionmaker() as s:
        order = await s.get(Order, r.json()["order_id"])
        assert order.source == "webhook" and order.qty == D("0.5")
        assert order.account_id == hook["account_id"]
    app = client.app
    engine = SimExchange(
        app.state.sessionmaker, app.state.redis, app.state.broker_cfg, app.state.clock, snaps.get
    )
    await engine.process("arrive", order.id, None)

    r = await client.post(url, content="buy 1 AAPL")
    assert r.status_code == 422 and "not one of this webhook's symbols" in r.json()["message"]
    r = await client.post(url, content="{oops")
    assert r.status_code == 400 and r.json()["status"] == "error"
    r = await client.post(url, content='{"symbol": "BTCUSD", "action": "close"}')
    assert r.json()["ok"] and "sell 0.5 BTC-USD" in r.json()["message"]
    events = await _events(client, hook)
    assert [e["status"] for e in events] == ["ok", "error", "rejected", "ok"]
    assert events[-1]["payload"].startswith('{"ticker"') and events[-1]["order_id"]

    # Unknown URL; paused; a test signal from the UI runs even while paused.
    assert (await client.post("/api/hooks/" + "x" * 32, content="buy 1 AAPL")).status_code == 404
    await client.patch(f"/api/v1/webhooks/{hook['id']}", json={"enabled": False})
    r = await client.post(url, content="buy BTCUSD")
    assert r.status_code == 409 and r.json()["status"] == "ignored"
    r = await client.post(f"/api/v1/webhooks/{hook['id']}/test", json={"message": "cancel BTCUSD"})
    # The close order above was never filled (no fill engine running), so it gets canceled.
    assert r.json()["status"] == "ok" and "canceled 1 order on BTC-USD" in r.json()["message"]
    r = await client.post(f"/api/v1/webhooks/{hook['id']}/test", json={"message": "cancel BTCUSD"})
    assert r.json()["status"] == "ignored" and "no open orders" in r.json()["message"]

    # Rotating the token kills the old URL.
    new = (await client.post(f"/api/v1/webhooks/{hook['id']}/rotate")).json()
    assert new["token"] != hook["token"] and new["token_hint"] == new["token"][-4:]
    assert (await client.post(url, content="buy BTCUSD")).status_code == 404
    assert (await client.delete(f"/api/v1/webhooks/{hook['id']}")).status_code == 204


async def test_webhook_quantity_guardrails_and_repeats(client):
    hook = await _hook(client, guardrails={"max_orders_per_day": 1})
    btc = await find(client, "BTC-USD")
    await set_quote(client, btc, "100", "101")
    url = hook["path"]
    r = await client.post(url, content='{"symbol": "BTCUSD", "action": "buy"}')
    assert r.status_code == 422 and "no quantity" in r.json()["message"]
    sig = '{"symbol": "BTCUSD", "action": "buy", "qty": 1, "client_order_id": "a1"}'
    assert (await client.post(url, content=sig)).json()["status"] == "ok"
    r = await client.post(url, content=sig)
    assert r.json()["status"] == "ignored" and "repeat" in r.json()["message"]
    r = await client.post(url, content='{"symbol": "BTCUSD", "action": "buy", "qty": 1}')
    assert r.status_code == 422 and "daily order limit" in r.json()["message"]


# --------------------------------------------------------------------------- streams


@pytest.fixture
def ws_app(settings):
    app = create_app(
        settings,
        redis_factory=lambda: fakeredis.FakeAsyncRedis(decode_responses=True),
        registry_factory=lambda _: fake_registry(),
    )
    with TestClient(app, headers={"X-API-Key": TEST_KEY}) as tc:

        async def setup():
            async with app.state.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with app.state.sessionmaker() as s:
                await seed(s, "fixture")

        tc.portal.call(setup)
        yield app, tc


def _sync_key(tc) -> dict:
    r = tc.post("/api/v1/api-keys", json={"name": "ws", "new_account": {"cash": 10_000}})
    assert r.status_code == 201
    return r.json()


def test_trade_updates_stream(ws_app):
    app, tc = ws_app
    key = _sync_key(tc)
    btc = next(
        i
        for i in tc.get("/api/v1/instruments", params={"q": "BTC-USD"}).json()
        if i["symbol"] == "BTC-USD"
    )
    with tc.websocket_connect("/api/bot/stream") as ws:
        ws.send_text(
            json.dumps(
                {"action": "authenticate", "data": {"key_id": key["key_id"], "secret_key": "no"}}
            )
        )
        assert ws.receive_json()["data"]["status"] == "unauthorized"
    with tc.websocket_connect("/api/bot/stream") as ws:
        ws.send_text(
            json.dumps(
                {
                    "action": "authenticate",
                    "data": {"key_id": key["key_id"], "secret_key": key["secret"]},
                }
            )
        )
        assert ws.receive_json() == {
            "stream": "authorization",
            "data": {"action": "authenticate", "status": "authorized"},
        }
        ws.send_text(json.dumps({"action": "listen", "data": {"streams": ["trade_updates"]}}))
        assert ws.receive_json() == {"stream": "listening", "data": {"streams": ["trade_updates"]}}
        h = _auth(key)
        r = tc.post(
            "/api/bot/v2/orders",
            headers=h,
            json={"symbol": "BTC/USD", "qty": 1, "side": "buy", "type": "limit", "limit_price": 50},
        )
        oid = r.json()["id"]
        msg = ws.receive_json()
        assert msg["stream"] == "trade_updates" and msg["data"]["event"] == "new"
        assert msg["data"]["order"]["id"] == oid and msg["data"]["order"]["symbol"] == "BTC/USD"
        tc.patch(f"/api/bot/v2/orders/{oid}", headers=h, json={"limit_price": "55"})
        assert ws.receive_json()["data"]["event"] == "replaced"
        tc.delete(f"/api/bot/v2/orders/{oid}", headers=h)
        assert ws.receive_json()["data"]["event"] == "canceled"

        # A fill: the fill message comes first, then the order update.
        async def fill():
            fill_msg = {
                "type": "fill",
                "fill": {
                    "id": "f1",
                    "order_id": oid,
                    "price": "50",
                    "qty": "1",
                    "ts": "2026-12-01T15:00:00Z",
                },
            }
            await app.state.redis.publish(f"acct:{key['account_id']}", json.dumps(fill_msg))
            order_msg = {"type": "order", "order": {"id": oid, "status": "filled"}}
            await app.state.redis.publish(f"acct:{key['account_id']}", json.dumps(order_msg))

        tc.portal.call(fill)
        data = ws.receive_json()["data"]
        assert data["event"] == "fill" and data["price"] == "50" and data["execution_id"] == "f1"
    del btc


@pytest.mark.parametrize("packed", [False, True])
def test_market_data_stream(ws_app, packed):
    app, tc = ws_app
    key = _sync_key(tc)
    btc = next(
        i
        for i in tc.get("/api/v1/instruments", params={"q": "BTC-USD"}).json()
        if i["symbol"] == "BTC-USD"
    )
    headers = {"content-type": "application/msgpack"} if packed else {}

    with tc.websocket_connect("/api/bot/v1beta3/crypto/us", headers=headers) as ws:

        def send(m):
            if packed:
                ws.send_bytes(msgpack.packb(m))
            else:
                ws.send_text(json.dumps(m))

        def recv():
            if not packed:
                return json.loads(ws.receive_text())
            msgs = msgpack.unpackb(ws.receive_bytes())
            for m in msgs:  # times arrive as msgpack Timestamps, as from Alpaca
                if isinstance(m.get("t"), msgpack.Timestamp):
                    m["t"] = m["t"].to_datetime().isoformat().replace("+00:00", "Z")
            return msgs

        assert recv() == [{"T": "success", "msg": "connected"}]
        send({"action": "auth", "key": key["key_id"], "secret": key["secret"]})
        assert recv() == [{"T": "success", "msg": "authenticated"}]
        send(
            {
                "action": "subscribe",
                "quotes": ["BTC/USD"],
                "trades": ["BTCUSD"],
                "bars": ["BTC/USD"],
            }
        )
        sub = recv()[0]
        assert (
            sub["T"] == "subscription"
            and sub["quotes"] == ["BTC/USD"]
            and sub["bars"] == ["BTC/USD"]
        )
        assert tc.portal.call(app.state.redis.exists, keys.want_key(btc["id"])) == 1
        send({"action": "subscribe", "quotes": ["AAPL"]})
        assert recv()[0]["T"] == "error"  # a stock on the crypto stream
        recv()  # the (unchanged) subscription list

        async def publish():
            r = app.state.redis
            snap = {
                "instrument_id": btc["id"],
                "bid": "100",
                "ask": "101",
                "bid_size": "2",
                "ask_size": "3",
                "last": "100.5",
                "last_size": "0.1",
                "quote_ts": "2026-12-01T15:00:00Z",
                "trade_ts": "2026-12-01T14:59:59Z",
            }
            await r.publish(keys.quote_channel(btc["id"]), json.dumps(snap))
            await r.publish(
                keys.quote_channel(btc["id"]),
                json.dumps({**snap, "trade_ts": "2026-12-01T15:00:01Z", "last": "100.7"}),
            )
            bar = {
                "type": "bar",
                "instrument_id": btc["id"],
                "timeframe": "1m",
                "closed": True,
                "bar": {
                    "t": "2026-12-01T14:59:00Z",
                    "o": "99",
                    "h": "101",
                    "l": "98",
                    "c": "100",
                    "v": "5",
                    "n": 7,
                },
            }
            await r.publish(keys.bar_channel(btc["id"], Timeframe.M1), json.dumps(bar))
            await r.publish(
                keys.bar_channel(btc["id"], Timeframe.M1), json.dumps({**bar, "closed": False})
            )

        tc.portal.call(publish)
        got: list[dict] = []
        while not ({"q", "t", "b"} <= {m["T"] for m in got}):
            got.extend(recv())
        q = next(m for m in got if m["T"] == "q")
        assert (q["S"], q["bp"], q["ap"], q["as"]) == ("BTC/USD", 100.0, 101.0, 3.0)
        t = next(m for m in got if m["T"] == "t")
        assert t["p"] == 100.7 and t["s"] == 0.1  # only the new trade, not the first snapshot
        bars = [m for m in got if m["T"] == "b"]
        assert len(bars) == 1 and bars[0]["c"] == 100.0 and bars[0]["n"] == 7  # closed bars only


def test_data_stream_rejects_bad_auth(ws_app):
    _, tc = ws_app
    with tc.websocket_connect("/api/bot/v2/iex") as ws:
        assert ws.receive_json() == [{"T": "success", "msg": "connected"}]
        ws.send_json({"action": "auth", "key": "VKNOPE", "secret": "nope"})
        assert ws.receive_json() == [{"T": "error", "code": 402, "msg": "auth failed"}]


async def test_cascade_on_account_delete(client):
    key = await _key(client)
    hook = await _hook(client, account_id=key["account_id"], new_account=None)
    other = await _key(client)  # another account, so this one isn't the only one
    assert (await client.delete(f"/api/v1/accounts/{key['account_id']}")).status_code == 204
    assert [k["id"] for k in (await client.get("/api/v1/api-keys")).json()] == [other["id"]]
    assert (await client.get("/api/v1/webhooks")).json() == []
    from voidtrader.connect.models import WebhookEvent

    async with client.app.state.sessionmaker() as s:
        assert (await s.execute(select(WebhookEvent))).scalars().all() == []
    del hook
