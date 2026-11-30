"""Small built-in instrument list for tests and offline development."""

from __future__ import annotations

from decimal import Decimal

from voidtrader.refdata.models import AssetClass
from voidtrader.refdata.seed import InstrumentSpec

_PENNY, _ONE, _SAT = Decimal("0.01"), Decimal(1), Decimal("0.00000001")


def _stock(symbol: str, name: str, exchange: str, etf: bool = False) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        exchange_code=exchange,
        asset_class=AssetClass.ETF if etf else AssetClass.EQUITY,
        name=name,
        currency="USD",
        tick_size=_PENNY,
        lot_size=_ONE,
        min_qty=_ONE,
        shortable=True,
        marginable=True,
    )


def _crypto(base: str, base_name: str, tick: str = "0.01") -> InstrumentSpec:
    return InstrumentSpec(
        symbol=f"{base}-USD",
        exchange_code="COINBASE",
        asset_class=AssetClass.CRYPTO,
        name=f"{base_name} / US Dollar",
        currency="USD",
        base_currency=base,
        tick_size=Decimal(tick),
        lot_size=_SAT,
        min_qty=_SAT,
    )


FIXTURE_INSTRUMENTS: list[InstrumentSpec] = [
    _stock("AAPL", "Apple Inc.", "XNAS"),
    _stock("MSFT", "Microsoft Corporation", "XNAS"),
    _stock("NVDA", "NVIDIA Corporation", "XNAS"),
    _stock("AMZN", "Amazon.com, Inc.", "XNAS"),
    _stock("GOOGL", "Alphabet Inc. Class A", "XNAS"),
    _stock("META", "Meta Platforms, Inc. Class A", "XNAS"),
    _stock("TSLA", "Tesla, Inc.", "XNAS"),
    _stock("AMD", "Advanced Micro Devices, Inc.", "XNAS"),
    _stock("NFLX", "Netflix, Inc.", "XNAS"),
    _stock("PEP", "PepsiCo, Inc.", "XNAS"),
    _stock("JPM", "JPMorgan Chase & Co.", "XNYS"),
    _stock("KO", "Coca-Cola Company (The)", "XNYS"),
    _stock("BRK.B", "Berkshire Hathaway Inc. Class B", "XNYS"),
    _stock("V", "Visa Inc.", "XNYS"),
    _stock("WMT", "Walmart Inc.", "XNYS"),
    _stock("XOM", "Exxon Mobil Corporation", "XNYS"),
    _stock("DIS", "Walt Disney Company (The)", "XNYS"),
    _stock("SPY", "SPDR S&P 500 ETF Trust", "ARCX", etf=True),
    _stock("QQQ", "Invesco QQQ Trust, Series 1", "XNAS", etf=True),
    _stock("IWM", "iShares Russell 2000 ETF", "ARCX", etf=True),
    _stock("GLD", "SPDR Gold Shares", "ARCX", etf=True),
    _stock("TLT", "iShares 20+ Year Treasury Bond ETF", "XNAS", etf=True),
    _crypto("BTC", "Bitcoin"),
    _crypto("ETH", "Ethereum"),
    _crypto("SOL", "Solana"),
    _crypto("XRP", "XRP", "0.0001"),
    _crypto("DOGE", "Dogecoin", "0.00001"),
    _crypto("ADA", "Cardano", "0.0001"),
    _crypto("LTC", "Litecoin"),
    _crypto("LINK", "Chainlink", "0.001"),
]
