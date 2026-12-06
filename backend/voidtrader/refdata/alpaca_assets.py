"""Real borrow and margin flags for US stocks from Alpaca's assets API (same free keys
as the market data). Which stocks can be shorted, whether they're easy to borrow, whether
they're marginable, and the broker's maintenance margin for each — these change daily, so
the API container refreshes them on every start (``voidtrader assets``)."""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.core.config import Settings
from voidtrader.refdata.models import Instrument
from voidtrader.refdata.seed import US_EQUITY_EXCHANGES

log = logging.getLogger(__name__)


def parse_assets(rows: list[dict[str, Any]]) -> dict[str, tuple[bool, bool, bool, Decimal | None]]:
    """symbol -> (shortable, easy_to_borrow, marginable, maintenance margin %)."""
    out: dict[str, tuple[bool, bool, bool, Decimal | None]] = {}
    for r in rows:
        if r.get("class") != "us_equity" or not r.get("tradable"):
            continue
        maint = r.get("maintenance_margin_requirement")
        out[str(r["symbol"])] = (
            bool(r.get("shortable")),
            bool(r.get("easy_to_borrow")),
            bool(r.get("marginable")),
            Decimal(str(maint)) if maint not in (None, "") else None,
        )
    return out


async def sync_alpaca_assets(
    session: AsyncSession, settings: Settings, client: httpx.AsyncClient | None = None
) -> int:
    """Update borrow/margin flags of US stocks. Returns how many instruments changed."""
    key = settings.alpaca_key_id.get_secret_value() if settings.alpaca_key_id else ""
    secret = settings.alpaca_secret_key.get_secret_value() if settings.alpaca_secret_key else ""
    if not key or not secret:
        return 0
    http = client or httpx.AsyncClient(timeout=60)
    try:
        resp = await http.get(
            f"{settings.alpaca_trading_url}/v2/assets",
            params={"status": "active", "asset_class": "us_equity"},
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
        )
        resp.raise_for_status()
        flags = parse_assets(json.loads(resp.text))
    finally:
        if client is None:
            await http.aclose()
    rows = (
        await session.execute(
            select(Instrument).where(Instrument.exchange_code.in_(US_EQUITY_EXCHANGES))
        )
    ).scalars()
    changed = 0
    for inst in rows:
        f = flags.get(inst.symbol)
        if f is None:
            continue
        new = dict(
            zip(("shortable", "easy_to_borrow", "marginable", "maint_margin_pct"), f, strict=True)
        )
        if any(getattr(inst, k) != v for k, v in new.items()):
            for k, v in new.items():
                setattr(inst, k, v)
            changed += 1
    await session.commit()
    return changed
