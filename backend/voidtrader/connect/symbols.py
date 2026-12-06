"""Symbols as other platforms write them.

Alpaca writes crypto pairs as ``BTC/USD`` (``BTCUSD`` in position URLs), TradingView as
``COINBASE:BTCUSD`` or ``NASDAQ:AAPL``; VoidTrader stores ``BTC-USD`` and ``AAPL``. Lookups
accept all of these; the Alpaca-compatible API answers in Alpaca's spelling.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.refdata.models import AssetClass, Instrument, InstrumentStatus

_QUOTES = ("USDT", "USDC", "USD", "EUR", "GBP", "BTC", "ETH")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

#: Our exchange codes (ISO MICs) → Alpaca's names.
ALPACA_EXCHANGES = {
    "XNAS": "NASDAQ",
    "XNYS": "NYSE",
    "XASE": "AMEX",
    "ARCX": "ARCA",
    "BATS": "BATS",
    "IEXG": "NASDAQ",  # Alpaca has no IEX listing venue; IEX-listed names are rare
}


def is_crypto(inst: Instrument) -> bool:
    return inst.asset_class is AssetClass.CRYPTO


def alpaca_symbol(inst: Instrument) -> str:
    if is_crypto(inst):
        return f"{inst.base_currency}/{inst.currency}" if inst.base_currency else inst.symbol
    return inst.symbol


def alpaca_exchange(inst: Instrument) -> str:
    if is_crypto(inst):
        return "CRYPTO"
    return ALPACA_EXCHANGES.get(inst.exchange_code, "OTC")


def alpaca_asset_class(inst: Instrument) -> str:
    return "crypto" if is_crypto(inst) else "us_equity"


def candidates(text: str) -> list[str]:
    """Our possible spellings of ``text``, most likely first."""
    t = text.strip().upper()
    if ":" in t:  # TradingView "EXCHANGE:SYMBOL"
        t = t.split(":", 1)[1]
    t = t.removesuffix(".P")  # TradingView perpetual suffix: same underlying pair
    out = [t]
    if "/" in t:
        out.append(t.replace("/", "-"))
    elif "-" not in t:
        for q in _QUOTES:
            if t.endswith(q) and len(t) > len(q) + 1:
                out.append(f"{t[: -len(q)]}-{q}")
    return out


async def resolve(session: AsyncSession, text: str) -> Instrument | None:
    """The instrument ``text`` names (any spelling above, or an instrument id)."""
    text = (text or "").strip()
    if not text or len(text) > 64:
        return None
    if _UUID.match(text):
        inst = await session.get(Instrument, text)
        if inst is not None:
            return inst
    names = candidates(text)
    rows = (
        (
            await session.execute(
                select(Instrument).where(
                    Instrument.symbol.in_(names), Instrument.status == InstrumentStatus.ACTIVE
                )
            )
        )
        .scalars()
        .all()
    )
    by_symbol: dict[str, Instrument] = {}
    for r in rows:
        by_symbol.setdefault(r.symbol, r)
    return next((by_symbol[n] for n in names if n in by_symbol), None)
