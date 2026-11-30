from tests.conftest import TEST_KEY


async def test_health_is_public(client):
    r = await client.get("/api/v1/health", headers={"X-API-Key": ""})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["checks"] == {"database": "ok", "redis": "disabled"}


async def test_auth_required(client):
    r = await client.get("/api/v1/instruments", headers={"X-API-Key": "wrong"})
    assert r.status_code == 401
    r = await client.get("/api/v1/auth/check")
    assert r.status_code == 200


async def test_bearer_auth(client):
    r = await client.get(
        "/api/v1/auth/check",
        headers={"X-API-Key": "", "Authorization": f"Bearer {TEST_KEY}"},
    )
    assert r.status_code == 200


async def test_search_ranks_exact_symbol_first(client):
    r = await client.get("/api/v1/instruments", params={"q": "aapl"})
    assert r.status_code == 200
    rows = r.json()
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["tick_size"] == "0.01"  # decimals are strings, normalised


async def test_search_by_name_and_filters(client):
    r = await client.get("/api/v1/instruments", params={"q": "bitcoin"})
    assert [i["symbol"] for i in r.json()] == ["BTC-USD"]
    assert r.json()[0]["lot_size"] == "0.00000001"

    r = await client.get("/api/v1/instruments", params={"asset_class": "etf", "limit": 100})
    symbols = {i["symbol"] for i in r.json()}
    assert {"SPY", "QQQ"} <= symbols
    assert "AAPL" not in symbols


async def test_search_ranking_with_decoys(client, settings):
    from decimal import Decimal

    from voidtrader.refdata.models import AssetClass
    from voidtrader.refdata.seed import InstrumentSpec, upsert_instruments

    def spec(symbol, name, ac=AssetClass.ETF, exch="ARCX", ccy="USD"):
        one = Decimal(1)
        return InstrumentSpec(symbol, exch, ac, name, ccy, Decimal("0.01"), one, one)

    decoys = [
        spec("BRKC", "YieldMax BRK.B Option Income ETF"),
        spec("BTC", "Grayscale Bitcoin Mini Trust"),
        spec("BBB", "S&P 500 and Bitcoin ETF"),
        spec("BIXI", "Bitcoin Infrastructure Acquisition", AssetClass.EQUITY, "XNAS"),
        spec("BTC-EUR", "Bitcoin / Euro", AssetClass.CRYPTO, "COINBASE", "EUR"),
    ]
    app = client._transport.app
    async with app.state.sessionmaker() as session:
        await upsert_instruments(session, decoys)
        await session.commit()

    async def top(q, n=3):
        rows = (await client.get("/api/v1/instruments", params={"q": q})).json()
        return [r["symbol"] for r in rows[:n]]

    assert (await top("BRK"))[0] == "BRK.B"  # share class beats longer-prefix decoy
    assert await top("bitcoin", 2) == ["BTC-USD", "BTC-EUR"]  # name-starts, USD first
    assert await top("btc", 2) == ["BTC", "BTC-USD"]  # exact symbol still wins


async def test_search_escapes_wildcards(client):
    r = await client.get("/api/v1/instruments", params={"q": "%"})
    assert r.json() == []


async def test_get_instrument_and_404(client):
    rows = (await client.get("/api/v1/instruments", params={"q": "MSFT"})).json()
    r = await client.get(f"/api/v1/instruments/{rows[0]['id']}")
    assert r.json()["name"] == "Microsoft Corporation"
    r = await client.get("/api/v1/instruments/nope")
    assert r.status_code == 404


async def test_exchanges(client):
    codes = {e["code"] for e in (await client.get("/api/v1/exchanges")).json()}
    assert {"XNAS", "XNYS", "COINBASE"} <= codes
