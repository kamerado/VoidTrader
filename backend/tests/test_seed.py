from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from voidtrader.db import make_engine, make_sessionmaker
from voidtrader.models import Base
from voidtrader.refdata.models import AssetClass, Instrument, InstrumentStatus
from voidtrader.refdata.seed import (
    COINBASE_CURRENCIES_URL,
    COINBASE_PRODUCTS_URL,
    NASDAQ_LISTED_URL,
    OTHER_LISTED_URL,
    parse_coinbase_products,
    parse_nasdaq_listed,
    parse_other_listed,
    seed,
)

NASDAQ_TXT = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N
QQQ|Invesco QQQ Trust, Series 1|G|N|N|100|Y|N
ZXZZT|NASDAQ TEST STOCK|G|Y|N|100|N|N
File Creation Time: 1130202618:00|||||||
"""

OTHER_TXT = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
BRK.B|Berkshire Hathaway Inc. New Common Stock|N|BRK.B|N|100|N|BRK.B
SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY
ABR$D|Arbor Realty Trust Preferred|N|ABRpD|N|100|N|ABR-D
XYZ|Unknown venue|Q|XYZ|N|100|N|XYZ
File Creation Time: 1130202618:00|||||||
"""

PRODUCTS = [
    {
        "id": "BTC-USD",
        "base_currency": "BTC",
        "quote_currency": "USD",
        "quote_increment": "0.01",
        "base_increment": "0.00000001",
        "status": "online",
        "trading_disabled": False,
    },
    {
        "id": "OLD-USD",
        "base_currency": "OLD",
        "quote_currency": "USD",
        "quote_increment": "0.001",
        "base_increment": "1",
        "status": "delisted",
        "trading_disabled": True,
    },
    {"id": "BROKEN"},
]


def test_parse_nasdaq_listed():
    specs = parse_nasdaq_listed(NASDAQ_TXT)
    assert [(s.symbol, s.asset_class, s.name) for s in specs] == [
        ("AAPL", AssetClass.EQUITY, "Apple Inc."),
        ("QQQ", AssetClass.ETF, "Invesco QQQ Trust, Series 1"),
    ]


def test_parse_other_listed_maps_exchanges_and_skips_preferreds():
    specs = parse_other_listed(OTHER_TXT)
    assert [(s.symbol, s.exchange_code, s.asset_class) for s in specs] == [
        ("BRK.B", "XNYS", AssetClass.EQUITY),
        ("SPY", "ARCX", AssetClass.ETF),
    ]
    assert specs[0].name == "Berkshire Hathaway Inc."


def test_parse_coinbase_products():
    specs = parse_coinbase_products(PRODUCTS, {"BTC": "Bitcoin", "USD": "US Dollar"})
    assert len(specs) == 2
    btc = specs[0]
    assert btc.name == "Bitcoin / US Dollar"
    assert btc.tick_size == Decimal("0.01")
    assert btc.lot_size == Decimal("0.00000001")
    assert btc.status == InstrumentStatus.ACTIVE
    assert specs[1].status == InstrumentStatus.INACTIVE


@pytest.fixture
async def session():
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with make_sessionmaker(engine)() as s:
        yield s
    await engine.dispose()


def _mock_client(nasdaq: str, other: str, products: list) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == NASDAQ_LISTED_URL:
            return httpx.Response(200, text=nasdaq)
        if url == OTHER_LISTED_URL:
            return httpx.Response(200, text=other)
        if url == COINBASE_PRODUCTS_URL:
            return httpx.Response(200, json=products)
        if url == COINBASE_CURRENCIES_URL:
            return httpx.Response(200, json=[{"id": "BTC", "name": "Bitcoin"}])
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_fixture_seed_is_idempotent(session):
    first = await seed(session, "fixture")
    second = await seed(session, "fixture")
    assert first.inserted > 20
    assert second.inserted == 0
    assert second.updated == 0


async def test_live_seed_too_few_listings_falls_back_per_source(session):
    # The tiny US files fail the sanity check; Coinbase succeeds.
    async with _mock_client(NASDAQ_TXT, OTHER_TXT, PRODUCTS) as client:
        report = await seed(session, "auto", client)
    assert report.sources == ["coinbase"]
    assert any("nasdaqtrader" in e for e in report.errors)


async def test_live_seed_deactivates_missing_instruments(session):
    async with _mock_client("", "", PRODUCTS) as client:
        await seed(session, "auto", client)
    async with _mock_client("", "", PRODUCTS[:1]) as client:  # OLD-USD vanished... and BTC stays
        await seed(session, "auto", client)
    rows = {i.symbol: i.status for i in (await session.execute(select(Instrument))).scalars()}
    assert rows["BTC-USD"] == InstrumentStatus.ACTIVE
    assert rows["OLD-USD"] == InstrumentStatus.INACTIVE


async def test_live_mode_raises_when_everything_fails(session):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    ) as client:
        with pytest.raises(RuntimeError):
            await seed(session, "live", client)


async def test_auto_mode_falls_back_to_fixture(session):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    ) as client:
        report = await seed(session, "auto", client)
    assert report.sources == ["fixture"]
    assert report.inserted > 20
