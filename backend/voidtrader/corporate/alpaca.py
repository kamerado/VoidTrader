"""Corporate action announcements from Alpaca (``/v1/corporate-actions``, same free keys
as the market data). Each type has its own field names; ``parse`` normalizes them to
``ActionSpec``: rate = resulting shares per share held, cash = cash per share held."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

import httpx

from voidtrader.core.config import Settings
from voidtrader.corporate.models import ActionType

log = logging.getLogger(__name__)

#: Alpaca type parameter -> response key and our type.
TYPES: dict[str, tuple[str, ActionType]] = {
    "forward_split": ("forward_splits", ActionType.FORWARD_SPLIT),
    "reverse_split": ("reverse_splits", ActionType.REVERSE_SPLIT),
    "stock_dividend": ("stock_dividends", ActionType.STOCK_DIVIDEND),
    "cash_dividend": ("cash_dividends", ActionType.CASH_DIVIDEND),
    "name_change": ("name_changes", ActionType.NAME_CHANGE),
    "cash_merger": ("cash_mergers", ActionType.CASH_MERGER),
    "stock_merger": ("stock_mergers", ActionType.STOCK_MERGER),
    "stock_and_cash_merger": ("stock_and_cash_mergers", ActionType.STOCK_AND_CASH_MERGER),
    "spin_off": ("spin_offs", ActionType.SPIN_OFF),
    "worthless_removal": ("worthless_removals", ActionType.WORTHLESS),
}
_BY_KEY = {key: t for key, t in TYPES.values()}


@dataclass(frozen=True, slots=True)
class ActionSpec:
    id: str
    type: ActionType
    symbol: str
    effective_date: date
    record_date: date | None = None
    payable_date: date | None = None
    rate: Decimal | None = None
    cash: Decimal | None = None
    new_symbol: str | None = None
    special: bool = False


def _d(v: Any) -> Decimal | None:
    return None if v in (None, "") else Decimal(str(v))


def _date(v: Any) -> date | None:
    return date.fromisoformat(str(v)) if v else None


def _ratio(new: Any, old: Any) -> Decimal | None:
    n, o = _d(new), _d(old)
    return n / o if n and o else None


def parse_one(t: ActionType, r: dict[str, Any]) -> ActionSpec | None:
    """One announcement, or None if it lacks what we need."""
    when = _date(r.get("ex_date") or r.get("effective_date") or r.get("process_date"))
    if when is None:
        return None
    common: dict[str, Any] = {
        "id": str(r["id"]),
        "type": t,
        "effective_date": when,
        "record_date": _date(r.get("record_date")),
        "payable_date": _date(r.get("payable_date")),
    }
    match t:
        case ActionType.FORWARD_SPLIT | ActionType.REVERSE_SPLIT:
            return ActionSpec(
                symbol=r["symbol"], rate=_ratio(r.get("new_rate"), r.get("old_rate")), **common
            )
        case ActionType.STOCK_DIVIDEND:  # "rate" = shares held afterwards per share before
            return ActionSpec(symbol=r["symbol"], rate=_d(r.get("rate")), **common)
        case ActionType.CASH_DIVIDEND:
            return ActionSpec(
                symbol=r["symbol"],
                cash=_d(r.get("rate")),
                special=bool(r.get("special")),
                **common,
            )
        case ActionType.NAME_CHANGE:
            return ActionSpec(symbol=r["old_symbol"], new_symbol=r["new_symbol"], **common)
        case ActionType.CASH_MERGER:
            return ActionSpec(symbol=r["acquiree_symbol"], cash=_d(r.get("rate")), **common)
        case ActionType.STOCK_MERGER | ActionType.STOCK_AND_CASH_MERGER:
            return ActionSpec(
                symbol=r["acquiree_symbol"],
                new_symbol=r.get("acquirer_symbol"),
                rate=_ratio(r.get("acquirer_rate"), r.get("acquiree_rate")),
                cash=_d(r.get("cash_rate")),
                **common,
            )
        case ActionType.SPIN_OFF:
            return ActionSpec(
                symbol=r["source_symbol"],
                new_symbol=r.get("new_symbol"),
                rate=_ratio(r.get("new_rate"), r.get("source_rate")),
                **common,
            )
        case ActionType.WORTHLESS:
            return ActionSpec(symbol=r["symbol"], **common)


def parse(data: dict[str, Any]) -> list[ActionSpec]:
    out: list[ActionSpec] = []
    for key, rows in (data.get("corporate_actions") or {}).items():
        t = _BY_KEY.get(key)
        if t is None:
            continue  # rights, unit splits, redemptions: not simulated
        for r in rows:
            try:
                spec = parse_one(t, r)
            except (KeyError, ArithmeticError, ValueError):
                log.warning("unreadable %s: %r", key, r)
                continue
            if spec is not None:
                out.append(spec)
    return out


class ActionSource(Protocol):
    async def fetch(self, start: date, end: date) -> list[ActionSpec]: ...


class AlpacaActionSource:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        key = settings.alpaca_key_id.get_secret_value() if settings.alpaca_key_id else ""
        secret = settings.alpaca_secret_key.get_secret_value() if settings.alpaca_secret_key else ""
        self.url = f"{settings.alpaca_data_url}/v1/corporate-actions"
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self.client = client or httpx.AsyncClient(timeout=60)

    async def fetch(self, start: date, end: date) -> list[ActionSpec]:
        out: list[ActionSpec] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "types": ",".join(TYPES),
                "limit": 1000,
                "sort": "asc",
            }
            if token:
                params["page_token"] = token
            resp = await self.client.get(self.url, params=params, headers=self.headers)
            resp.raise_for_status()
            data = json.loads(resp.text)
            out.extend(parse(data))
            token = data.get("next_page_token")
            if not token:
                return out

    async def aclose(self) -> None:
        await self.client.aclose()


def symbols_of(specs: Iterable[ActionSpec]) -> set[str]:
    return {s for spec in specs for s in (spec.symbol, spec.new_symbol) if s}
