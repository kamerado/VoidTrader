import json
from datetime import UTC, datetime
from decimal import Decimal

from voidtrader.broker.engine import SimExchange
from voidtrader.marketdata import keys
from voidtrader.marketdata.types import L1Snapshot

D = Decimal


async def find(client, symbol):
    rows = (await client.get("/api/v1/instruments", params={"q": symbol})).json()
    return next(r for r in rows if r["symbol"] == symbol)


async def set_quote(client, inst, bid, ask, snaps=None):
    """Put a live-looking snapshot where the worker would (Redis), and for the engine."""
    now = datetime.now(UTC)
    snap = L1Snapshot(
        inst["id"],
        inst["symbol"],
        "fake",
        bid=D(bid),
        ask=D(ask),
        bid_size=D(1),
        ask_size=D(1),
        quote_ts=now,
    )
    await client.app.state.redis.set(
        keys.snapshot_key(inst["id"]), json.dumps({"type": "quote", **snap.to_dict()})
    )
    if snaps is not None:
        snaps[inst["id"]] = snap


def engine_for(client, snaps):
    app = client.app
    return SimExchange(
        app.state.sessionmaker, app.state.redis, app.state.broker_cfg, app.state.clock, snaps.get
    )


async def new_account(client, balance="100000"):
    r = await client.post("/api/v1/accounts", json={"name": "Test", "starting_balance": balance})
    assert r.status_code == 201
    return r.json()


async def test_account_lifecycle(client):
    acct = await new_account(client, "25000")
    assert (acct["cash"], acct["equity"], acct["buying_power"], acct["total_pnl"]) == (
        "25000",
        "25000",
        "25000",
        "0",
    )
    url = f"/api/v1/accounts/{acct['id']}"
    assert (await client.post(f"{url}/deposit", json={"amount": "500.50"})).json()[
        "cash"
    ] == "25500.5"
    assert (await client.post(f"{url}/deposit", json={"amount": "-99999"})).status_code == 422
    reset = (await client.post(f"{url}/reset")).json()
    assert reset["cash"] == "25000" and reset["total_pnl"] == "0"
    activity = (await client.get(f"{url}/activity")).json()
    assert [a["kind"] for a in activity if a["ledger"] == "cash"] == ["reset", "deposit", "deposit"]
    assert (await client.get("/api/v1/accounts/nope")).status_code == 404


async def test_limit_order_crud(client):
    acct = await new_account(client)
    aapl = await find(client, "AAPL")
    body = {
        "account_id": acct["id"],
        "instrument_id": aapl["id"],
        "side": "buy",
        "type": "limit",
        "qty": "10",
        "limit_price": "150",
        "tif": "gtc",
        "client_order_id": "my-1",
    }
    r = await client.post("/api/v1/orders", json=body)
    assert r.status_code == 201
    order = r.json()
    assert order["status"] == "new" and order["limit_price"] == "150"

    again = await client.post("/api/v1/orders", json=body)  # retry with same client id
    assert again.status_code == 200 and again.json()["id"] == order["id"]

    acct_now = (await client.get(f"/api/v1/accounts/{acct['id']}")).json()
    assert acct_now["reserved"] == "1500" and acct_now["buying_power"] == "98500"

    r = await client.patch(f"/api/v1/orders/{order['id']}", json={"limit_price": "149.5"})
    assert r.json()["limit_price"] == "149.5"
    assert (
        await client.patch(f"/api/v1/orders/{order['id']}", json={"limit_price": "149.555"})
    ).status_code == 422
    opened = (
        await client.get("/api/v1/orders", params={"account_id": acct["id"], "status": "open"})
    ).json()
    assert [o["id"] for o in opened] == [order["id"]]

    assert (await client.delete(f"/api/v1/orders/{order['id']}")).json()["status"] == "canceled"
    assert (await client.delete(f"/api/v1/orders/{order['id']}")).status_code == 409
    detail = (await client.get(f"/api/v1/orders/{order['id']}")).json()
    assert [e["exec_type"] for e in detail["events"]] == ["new", "replaced", "canceled"]


async def test_rejection_returns_422_with_reason(client):
    acct = await new_account(client)
    btc = await find(client, "BTC-USD")  # crypto: always "in session"
    await set_quote(client, btc, "341.08", "370.18")  # absurdly wide spread
    r = await client.post(
        "/api/v1/orders",
        json={"account_id": acct["id"], "instrument_id": btc["id"], "side": "buy", "qty": "1"},
    )
    assert r.status_code == 422
    assert "spread is 8.2%" in r.json()["detail"]
    assert r.json()["order"]["status"] == "rejected"


async def test_trade_round_trip_through_api_and_engine(client):
    acct = await new_account(client)
    btc = await find(client, "BTC-USD")
    snaps: dict[str, L1Snapshot] = {}
    engine = engine_for(client, snaps)
    await set_quote(client, btc, "49999.99", "50000", snaps)

    r = await client.post(
        "/api/v1/orders",
        json={"account_id": acct["id"], "instrument_id": btc["id"], "side": "buy", "qty": "0.1"},
    )
    assert r.status_code == 201 and r.json()["status"] == "new"  # accepted; engine fills next
    await engine.process("arrive", r.json()["id"], None)

    order = (await client.get(f"/api/v1/orders/{r.json()['id']}")).json()
    assert order["status"] == "filled" and order["avg_fill_price"] == "50000"
    assert order["fills"][0]["commission"] == "30"

    await set_quote(client, btc, "51000", "51000.01", snaps)  # price rises
    pos = (await client.get(f"/api/v1/accounts/{acct['id']}/positions")).json()
    assert len(pos) == 1
    p = pos[0]
    assert (p["qty"], p["avg_price"], p["mark_price"], p["unrealized_pnl"]) == (
        "0.1",
        "50300",
        "51000",
        "70",
    )
    summary = (await client.get(f"/api/v1/accounts/{acct['id']}")).json()
    assert summary["cash"] == "94970" and summary["equity"] == "100070"

    r = await client.post(
        "/api/v1/orders",
        json={"account_id": acct["id"], "instrument_id": btc["id"], "side": "sell", "qty": "0.1"},
    )
    await engine.process("arrive", r.json()["id"], None)
    fills = (await client.get("/api/v1/fills", params={"account_id": acct["id"]})).json()
    assert [(f["side"], f["price"], f["realized_pnl"]) for f in fills] == [
        ("sell", "51000", "39.4"),
        ("buy", "50000", None),
    ]
    summary = (await client.get(f"/api/v1/accounts/{acct['id']}")).json()
    assert (summary["cash"], summary["realized_pnl"], summary["total_pnl"]) == (
        "100039.4",
        "39.4",
        "39.4",
    )
    assert (await client.get(f"/api/v1/accounts/{acct['id']}/positions")).json() == []


async def test_rename_and_delete_accounts(client):
    a = await new_account(client)
    b = await new_account(client)
    r = await client.patch(f"/api/v1/accounts/{a['id']}", json={"name": "Swing trades"})
    assert r.json()["name"] == "Swing trades"

    aapl = await find(client, "AAPL")
    order = (
        await client.post(
            "/api/v1/orders",
            json={
                "account_id": b["id"],
                "instrument_id": aapl["id"],
                "side": "buy",
                "type": "limit",
                "qty": "1",
                "limit_price": "100",
            },
        )
    ).json()
    assert (await client.delete(f"/api/v1/accounts/{b['id']}")).status_code == 204
    assert (await client.get(f"/api/v1/accounts/{b['id']}")).status_code == 404
    assert (await client.get(f"/api/v1/orders/{order['id']}")).status_code == 404  # cascaded
    assert (await client.delete(f"/api/v1/accounts/{a['id']}")).status_code == 409  # last one


async def test_equity_history_day_pnl_and_snapshots(client):
    from datetime import timedelta

    from voidtrader.broker.config import QuoteView
    from voidtrader.broker.equity import record_snapshots
    from voidtrader.broker.models import EquitySnapshot

    acct = await new_account(client)
    assert acct["day_pnl"] is None  # no history yet

    app = client.app
    now = app.state.clock.now()
    async with app.state.sessionmaker() as s:
        for hours_ago, equity in ((30, "99000"), (20, "99500"), (2, "100200")):
            s.add(
                EquitySnapshot(
                    account_id=acct["id"],
                    ts=now - timedelta(hours=hours_ago),
                    equity=D(equity),
                    cash=D(equity),
                    capital=D(100_000),
                )
            )
        await s.commit()
        n = await record_snapshots(
            s, lambda iid: QuoteView(None, None, None, None), app.state.broker_cfg, now
        )
    assert n == 1

    pts = (await client.get(f"/api/v1/accounts/{acct['id']}/equity", params={"range": "1d"})).json()
    assert [p["equity"] for p in pts] == ["99500", "100200", "100000", "100000"]  # + live point
    assert pts[1]["pnl"] == "200"
    all_pts = (
        await client.get(f"/api/v1/accounts/{acct['id']}/equity", params={"range": "all"})
    ).json()
    assert len(all_pts) == 5
    summary = (await client.get(f"/api/v1/accounts/{acct['id']}")).json()
    assert summary["day_pnl"] is not None
    listed = next(a for a in (await client.get("/api/v1/accounts")).json() if a["id"] == acct["id"])
    assert listed["day_pnl"] == summary["day_pnl"]  # the list endpoint (used by the UI) too


async def test_broker_config(client):
    cfg = (await client.get("/api/v1/broker/config")).json()
    assert cfg["crypto_taker_bps"] == "60" and cfg["max_spread_pct"] == "5"


async def test_market_session_endpoint(client):
    from datetime import UTC, datetime

    from voidtrader.core.clock import SimClock

    aapl, btc = await find(client, "AAPL"), await find(client, "BTC-USD")
    client.app.state.clock = SimClock(datetime(2026, 11, 26, 15, tzinfo=UTC))  # Thanksgiving
    r = (await client.get("/api/v1/market/session", params={"instrument_id": aapl["id"]})).json()
    assert r["state"] == "closed" and r["holiday"] == "Thanksgiving Day"
    assert r["next_open"].startswith("2026-11-27T09:30:00") and r["early_close"] is True
    r = (await client.get("/api/v1/market/session", params={"instrument_id": btc["id"]})).json()
    assert r == {
        "state": "regular",
        "calendar": "24/7",
        "next_open": None,
        "next_close": None,
        "holiday": None,
        "early_close": False,
    }


async def test_extended_hours_flag_round_trips(client):
    acct = await new_account(client)
    aapl = await find(client, "AAPL")
    r = await client.post(
        "/api/v1/orders",
        json={
            "account_id": acct["id"],
            "instrument_id": aapl["id"],
            "side": "buy",
            "type": "limit",
            "qty": "1",
            "limit_price": "100",
            "extended_hours": True,
        },
    )
    assert r.status_code == 201 and r.json()["extended_hours"] is True
    cfg = (await client.get("/api/v1/broker/config")).json()
    assert cfg["fill_model"] == "size_limited" and cfg["taf_per_share"] == "0.000166"


async def test_bracket_via_api_returns_held_legs(client):
    acct = await new_account(client)
    btc = await find(client, "BTC-USD")
    await set_quote(client, btc, "99.99", "100")
    r = await client.post(
        "/api/v1/orders",
        json={
            "account_id": acct["id"],
            "instrument_id": btc["id"],
            "side": "buy",
            "type": "limit",
            "qty": "1",
            "limit_price": "98",
            "tif": "gtc",
            "order_class": "bracket",
            "take_profit": {"limit_price": "105"},
            "stop_loss": {"stop_price": "95", "limit_price": "94.5"},
        },
    )
    assert r.status_code == 201
    body = r.json()
    assert body["order_class"] == "bracket" and len(body["legs"]) == 2
    legs = {leg["type"]: leg for leg in body["legs"]}
    assert legs["limit"]["limit_price"] == "105" and legs["limit"]["status"] == "held"
    assert legs["stop_limit"]["stop_price"] == "95" and legs["stop_limit"]["limit_price"] == "94.5"
    assert legs["limit"]["parent_id"] == body["id"]
    opened = (
        await client.get("/api/v1/orders", params={"account_id": acct["id"], "status": "open"})
    ).json()
    assert len(opened) == 3  # entry + 2 held legs

    r = await client.post(
        "/api/v1/orders",
        json={
            "account_id": acct["id"],
            "instrument_id": btc["id"],
            "side": "sell",
            "type": "trailing_stop",
            "qty": "1",
            "trail_percent": "5",
            "trail_amount": "1",
        },
    )
    assert r.status_code == 422 and "exactly one" in r.json()["detail"]
