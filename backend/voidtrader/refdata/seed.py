"""Populate exchanges and instruments.

Sources (no API keys needed):
- US stocks/ETFs: Nasdaq Trader symbol directory (every security listed on US exchanges).
- Crypto: Coinbase Exchange public products endpoint.
- Fixture: a small built-in list, for tests and offline use.

Live seeding is an upsert keyed on (symbol, exchange). Instruments that disappear from a
source are marked INACTIVE rather than deleted, so history (and backtests) keep them —
deleting delisted symbols is how survivorship bias creeps in.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader import __version__
from voidtrader.core.money import to_decimal
from voidtrader.refdata.models import AssetClass, Exchange, Instrument, InstrumentStatus

log = logging.getLogger(__name__)

NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
COINBASE_PRODUCTS_URL = "https://api.exchange.coinbase.com/products"
COINBASE_CURRENCIES_URL = "https://api.exchange.coinbase.com/currencies"
USER_AGENT = f"VoidTrader/{__version__}"

_NY = "America/New_York"
# (code, ISO 10383 MIC, name, IANA timezone, country)
EXCHANGES: list[tuple[str, str | None, str, str, str | None]] = [
    ("XNAS", "XNAS", "Nasdaq", _NY, "US"),
    ("XNYS", "XNYS", "New York Stock Exchange", _NY, "US"),
    ("XASE", "XASE", "NYSE American", _NY, "US"),
    ("ARCX", "ARCX", "NYSE Arca", _NY, "US"),
    ("BATS", "BATS", "Cboe BZX Exchange", _NY, "US"),
    ("IEXG", "IEXG", "Investors Exchange (IEX)", _NY, "US"),
    ("COINBASE", None, "Coinbase Exchange", "UTC", "US"),
]

US_EQUITY_EXCHANGES = frozenset({"XNAS", "XNYS", "XASE", "ARCX", "BATS", "IEXG"})
# Exchange letter codes used in otherlisted.txt
_OTHER_LISTED_EXCHANGE = {"A": "XASE", "N": "XNYS", "P": "ARCX", "Z": "BATS", "V": "IEXG"}

PENNY = Decimal("0.01")
ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    symbol: str
    exchange_code: str
    asset_class: AssetClass
    name: str
    currency: str
    tick_size: Decimal
    lot_size: Decimal
    min_qty: Decimal
    base_currency: str | None = None
    multiplier: Decimal = ONE
    shortable: bool = False
    marginable: bool = False
    status: InstrumentStatus = InstrumentStatus.ACTIVE


@dataclass(slots=True)
class SeedReport:
    inserted: int = 0
    updated: int = 0
    deactivated: int = 0
    sources: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def merge(self, other: SeedReport) -> None:
        self.inserted += other.inserted
        self.updated += other.updated
        self.deactivated += other.deactivated


# --------------------------------------------------------------------------- parsing


def _us_equity(symbol: str, name: str, exchange: str, is_etf: bool) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        exchange_code=exchange,
        asset_class=AssetClass.ETF if is_etf else AssetClass.EQUITY,
        name=_clean_name(name),
        currency="USD",
        tick_size=PENNY,  # sub-$1 stocks quote in $0.0001; handled by price rules later
        lot_size=ONE,
        min_qty=ONE,
        # Real shortable/marginable flags come from a broker feed (Alpaca assets) later.
        shortable=True,
        marginable=True,
    )


_SHARE_SUFFIX = re.compile(r"\s+(New\s+)?(Common Stock|Common Shares|Ordinary Shares)$", re.I)


def _clean_name(name: str) -> str:
    # "Apple Inc. - Common Stock" -> "Apple Inc."; "Bruker Corporation Common Stock" -> "...ion"
    name = name.split(" - ")[0].strip()
    return _SHARE_SUFFIX.sub("", name)[:256] or name[:256]


def _pipe_rows(text: str) -> Iterable[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text), delimiter="|")
    for row in reader:
        first = next(iter(row.values()), "") or ""
        if first.startswith("File Creation Time"):
            continue
        yield row


def _usable_symbol(symbol: str) -> bool:
    # Skip preferreds ("ABR$D") and other non-standard notations.
    return bool(symbol) and not any(c in symbol for c in "$^=#~")


def parse_nasdaq_listed(text: str) -> list[InstrumentSpec]:
    out = []
    for row in _pipe_rows(text):
        symbol = (row.get("Symbol") or "").strip()
        if row.get("Test Issue") == "Y" or not _usable_symbol(symbol):
            continue
        out.append(
            _us_equity(symbol, row.get("Security Name") or symbol, "XNAS", row.get("ETF") == "Y")
        )
    return out


def parse_other_listed(text: str) -> list[InstrumentSpec]:
    out = []
    for row in _pipe_rows(text):
        symbol = (row.get("ACT Symbol") or "").strip()
        exchange = _OTHER_LISTED_EXCHANGE.get((row.get("Exchange") or "").strip())
        if row.get("Test Issue") == "Y" or exchange is None or not _usable_symbol(symbol):
            continue
        out.append(
            _us_equity(symbol, row.get("Security Name") or symbol, exchange, row.get("ETF") == "Y")
        )
    return out


def parse_coinbase_products(
    products: Sequence[dict[str, Any]], currency_names: dict[str, str]
) -> list[InstrumentSpec]:
    out = []
    for p in products:
        try:
            base, quote = str(p["base_currency"]), str(p["quote_currency"])
            base_inc = to_decimal(str(p["base_increment"]))
            active = p.get("status") == "online" and not p.get("trading_disabled", False)
            base_name = currency_names.get(base, base)
            quote_name = currency_names.get(quote, quote)
            out.append(
                InstrumentSpec(
                    symbol=str(p["id"]),
                    exchange_code="COINBASE",
                    asset_class=AssetClass.CRYPTO,
                    name=f"{base_name} / {quote_name}"[:256],
                    currency=quote,
                    base_currency=base,
                    tick_size=to_decimal(str(p["quote_increment"])),
                    lot_size=base_inc,
                    min_qty=base_inc,
                    status=InstrumentStatus.ACTIVE if active else InstrumentStatus.INACTIVE,
                )
            )
        except (KeyError, ValueError, TypeError) as exc:
            log.warning("skipping malformed Coinbase product %r: %s", p.get("id"), exc)
    return out


# --------------------------------------------------------------------------- fetching


async def fetch_us_equities(client: httpx.AsyncClient) -> list[InstrumentSpec]:
    nasdaq = await client.get(NASDAQ_LISTED_URL)
    nasdaq.raise_for_status()
    other = await client.get(OTHER_LISTED_URL)
    other.raise_for_status()
    specs = parse_nasdaq_listed(nasdaq.text) + parse_other_listed(other.text)
    if len(specs) < 1000:  # sanity check: there are ~10k US listings
        raise ValueError(f"suspiciously few US listings parsed ({len(specs)})")
    return specs


async def fetch_coinbase(client: httpx.AsyncClient) -> list[InstrumentSpec]:
    products = await client.get(COINBASE_PRODUCTS_URL)
    products.raise_for_status()
    names: dict[str, str] = {}
    try:
        currencies = await client.get(COINBASE_CURRENCIES_URL)
        currencies.raise_for_status()
        names = {str(c["id"]): str(c["name"]) for c in currencies.json() if "id" in c}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("could not fetch Coinbase currency names: %s", exc)
    return parse_coinbase_products(products.json(), names)


# --------------------------------------------------------------------------- writing


async def ensure_exchanges(session: AsyncSession) -> None:
    existing = {e.code: e for e in (await session.execute(select(Exchange))).scalars()}
    for code, mic, name, tz, country in EXCHANGES:
        exch = existing.get(code)
        if exch is None:
            session.add(Exchange(code=code, mic=mic, name=name, timezone=tz, country=country))
        else:
            exch.mic, exch.name, exch.timezone, exch.country = mic, name, tz, country
    await session.flush()


_UPDATABLE = (
    "asset_class",
    "name",
    "currency",
    "base_currency",
    "tick_size",
    "lot_size",
    "min_qty",
    "multiplier",
    "shortable",
    "marginable",
    "status",
)


async def upsert_instruments(
    session: AsyncSession,
    specs: Sequence[InstrumentSpec],
    deactivate_missing_on: frozenset[str] = frozenset(),
) -> SeedReport:
    """Insert or update ``specs``. Active instruments on ``deactivate_missing_on`` exchanges
    that are absent from ``specs`` are marked inactive."""
    report = SeedReport()
    rows = (await session.execute(select(Instrument))).scalars()
    existing = {(i.symbol, i.exchange_code): i for i in rows}
    seen: set[tuple[str, str]] = set()
    for spec in specs:
        key = (spec.symbol, spec.exchange_code)
        if key in seen:
            continue
        seen.add(key)
        inst = existing.get(key)
        if inst is None:
            session.add(Instrument(**{f: getattr(spec, f) for f in spec.__dataclass_fields__}))
            report.inserted += 1
            continue
        changed = False
        for f in _UPDATABLE:
            if getattr(inst, f) != getattr(spec, f):
                setattr(inst, f, getattr(spec, f))
                changed = True
        report.updated += changed
    for key, inst in existing.items():
        if (
            key not in seen
            and inst.exchange_code in deactivate_missing_on
            and inst.status == InstrumentStatus.ACTIVE
        ):
            inst.status = InstrumentStatus.INACTIVE
            report.deactivated += 1
    await session.flush()
    return report


type Source = Literal["live", "fixture", "auto"]
type Fetcher = Callable[[httpx.AsyncClient], Awaitable[list[InstrumentSpec]]]


async def seed(
    session: AsyncSession, source: Source = "auto", client: httpx.AsyncClient | None = None
) -> SeedReport:
    """Seed exchanges + instruments and commit.

    ``live`` fetches from the internet, ``fixture`` uses the built-in list, ``auto`` tries
    live and falls back to the fixture if every live source fails.
    """
    from voidtrader.refdata.fixtures import FIXTURE_INSTRUMENTS

    report = SeedReport()
    await ensure_exchanges(session)

    if source in ("live", "auto"):
        own_client = client is None
        http = client or httpx.AsyncClient(
            timeout=30, headers={"User-Agent": USER_AGENT}, follow_redirects=True
        )
        fetchers: list[tuple[str, Fetcher, frozenset[str]]] = [
            ("nasdaqtrader", fetch_us_equities, US_EQUITY_EXCHANGES),
            ("coinbase", fetch_coinbase, frozenset({"COINBASE"})),
        ]
        try:
            for name, fetch, exchanges in fetchers:
                try:
                    specs = await fetch(http)
                except (httpx.HTTPError, ValueError) as exc:
                    log.warning("seed source %s failed: %s", name, exc)
                    report.errors.append(f"{name}: {exc}")
                    continue
                report.merge(await upsert_instruments(session, specs, exchanges))
                report.sources.append(name)
        finally:
            if own_client:
                await http.aclose()
        if source == "live" and not report.sources:
            await session.rollback()
            raise RuntimeError("all live seed sources failed: " + "; ".join(report.errors))

    if source == "fixture" or (source == "auto" and not report.sources):
        report.merge(await upsert_instruments(session, FIXTURE_INSTRUMENTS))
        report.sources.append("fixture")

    await session.commit()
    return report
