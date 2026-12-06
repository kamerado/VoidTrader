"""Webhook signals: TradingView-style alert messages turned into orders.

A signal is a JSON object (TradingView sends it as text/plain, so the content type is
ignored), for example::

    {"symbol": "AAPL", "action": "buy", "qty": 10}
    {"symbol": "{{ticker}}", "action": "{{strategy.order.action}}",
     "qty": "{{strategy.order.contracts}}"}
    {"symbol": "BTCUSD", "action": "close"}

or one plain-text line such as ``buy 10 AAPL`` or ``close BTCUSD``.

Fields (names are case-insensitive; aliases in brackets):
  symbol [ticker]          AAPL, BTC-USD, BTCUSD, BTC/USD, NASDAQ:AAPL, COINBASE:BTCUSD
  action [side]            buy | sell | close (exit, flat, flatten) | cancel;
                           long = buy, short = sell
  qty [quantity, contracts, size]   optional when the webhook has a default quantity
  type [order_type]        market (default) | limit | stop | stop_limit
  limit_price              for limit orders; "price" is used only when type is limit
  stop_price               for stop orders
  tif [time_in_force]      day (default) | gtc | ioc | fok
  take_profit, stop_loss   prices; together they make a bracket order
  extended_hours           true: stocks may trade pre/post market (limit orders only)
  client_order_id          optional idempotency key: a repeat is ignored
Anything else (TradingView's "price", "time", comments …) is ignored.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

MAX_BODY = 10_000

_ACTIONS = {
    "buy": "buy",
    "long": "buy",
    "sell": "sell",
    "short": "sell",
    "close": "close",
    "exit": "close",
    "flat": "close",
    "flatten": "close",
    "cancel": "cancel",
}
_ALIASES = {
    "ticker": "symbol",
    "side": "action",
    "order_action": "action",
    "quantity": "qty",
    "contracts": "qty",
    "size": "qty",
    "order_type": "type",
    "time_in_force": "tif",
    "tp": "take_profit",
    "sl": "stop_loss",
}
_TYPES = ("market", "limit", "stop", "stop_limit")
_TIFS = ("day", "gtc", "ioc", "fok")


class SignalError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Signal:
    symbol: str
    action: str  # buy | sell | close | cancel
    qty: Decimal | None = None
    type: str = "market"
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    tif: str = "day"
    take_profit: Decimal | None = None
    stop_loss: Decimal | None = None
    extended_hours: bool = False
    client_order_id: str | None = None


def _placeholder(v: Any) -> bool:
    return isinstance(v, str) and "{{" in v


def _num(name: str, v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    if _placeholder(v):
        raise SignalError(f"{name} is {v!r}: the alert's placeholder wasn't filled in")
    if isinstance(v, bool):
        raise SignalError(f"{name} must be a number")
    try:
        d = Decimal(str(v).strip())
    except InvalidOperation:
        raise SignalError(f"{name} must be a number, not {v!r}") from None
    if not d.is_finite() or d <= 0:
        raise SignalError(f"{name} must be a positive number")
    return d


def _text(body: str) -> dict[str, Any]:
    """``buy 10 AAPL`` / ``sell AAPL 0.5`` / ``close BTCUSD``."""
    words = body.split()
    if not 2 <= len(words) <= 3:
        raise SignalError(
            'send JSON like {"symbol": "AAPL", "action": "buy", "qty": 10} '
            'or text like "buy 10 AAPL"'
        )
    out: dict[str, Any] = {"action": words[0]}
    for w in words[1:]:
        if re.fullmatch(r"\d+(\.\d+)?", w):
            out["qty"] = w
        else:
            out["symbol"] = w
    return out


def parse(body: bytes) -> Signal:
    if len(body) > MAX_BODY:
        raise SignalError(f"message too long (over {MAX_BODY} bytes)")
    text = body.decode("utf-8", "replace").strip()
    if not text:
        raise SignalError("empty message")
    if text.startswith(("{", "[")):
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SignalError(f"invalid JSON: {exc.msg} (line {exc.lineno})") from None
        if not isinstance(raw, dict):
            raise SignalError("the message must be a JSON object")
    else:
        raw = _text(text)
    d: dict[str, Any] = {}
    for k, v in raw.items():
        key = str(k).strip().lower()
        d.setdefault(_ALIASES.get(key, key), v)

    symbol = d.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        raise SignalError('"symbol" is missing')
    if _placeholder(symbol):
        raise SignalError(f"symbol is {symbol!r}: the alert's placeholder wasn't filled in")
    action_raw = str(d.get("action") or "").strip().lower()
    if _placeholder(action_raw):
        raise SignalError(f"action is {action_raw!r}: the alert's placeholder wasn't filled in")
    action = _ACTIONS.get(action_raw)
    if action is None:
        raise SignalError(
            f'"action" must be buy, sell, close or cancel (got {d.get("action")!r})'
            if action_raw
            else '"action" is missing'
        )
    otype = str(d.get("type") or "market").strip().lower().replace("-", "_")
    if otype not in _TYPES:
        raise SignalError(f'"type" must be one of {", ".join(_TYPES)}')
    tif = str(d.get("tif") or "day").strip().lower()
    if tif not in _TIFS:
        raise SignalError(f'"tif" must be one of {", ".join(_TIFS)}')
    limit = _num("limit_price", d.get("limit_price"))
    if limit is None and otype in ("limit", "stop_limit"):
        limit = _num("price", d.get("price"))
    stop = _num("stop_price", d.get("stop_price"))
    if otype in ("limit", "stop_limit") and limit is None:
        raise SignalError(f"a {otype} order needs limit_price")
    if otype in ("stop", "stop_limit") and stop is None:
        raise SignalError(f"a {otype} order needs stop_price")
    coid = d.get("client_order_id")
    if coid is not None and (not isinstance(coid, str | int) or _placeholder(coid)):
        raise SignalError("client_order_id must be a string")
    ext = d.get("extended_hours", False)
    return Signal(
        symbol=symbol.strip(),
        action=action,
        qty=_num("qty", d.get("qty")),
        type=otype,
        limit_price=limit,
        stop_price=stop,
        tif=tif,
        take_profit=_num("take_profit", d.get("take_profit")),
        stop_loss=_num("stop_loss", d.get("stop_loss")),
        extended_hours=ext is True or str(ext).lower() == "true",
        client_order_id=None if coid is None else str(coid)[:64],
    )
