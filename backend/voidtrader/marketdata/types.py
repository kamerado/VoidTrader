"""Normalised market-data types. Every provider adapter converts into these, so nothing
outside an adapter knows which vendor the data came from."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from voidtrader.core.money import decimal_to_str, to_decimal

# --------------------------------------------------------------------------- timeframes


class Timeframe(StrEnum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    D1 = "1d"

    @property
    def seconds(self) -> int:
        return _TF_SECONDS[self]


_TF_SECONDS = {
    Timeframe.M1: 60,
    Timeframe.M5: 300,
    Timeframe.M15: 900,
    Timeframe.H1: 3600,
    Timeframe.D1: 86400,
}


def bucket_start(ts: datetime, tf: Timeframe, tz: ZoneInfo) -> datetime:
    """Start (UTC) of the bar containing ``ts``.

    Intraday bars align to UTC multiples of their length. Daily bars align to midnight in
    the exchange's timezone (midnight New York for US stocks, midnight UTC for crypto),
    which matches how providers stamp daily bars.
    """
    if tf is Timeframe.D1:
        local = ts.astimezone(tz)
        return datetime(local.year, local.month, local.day, tzinfo=tz).astimezone(UTC)
    epoch = int(ts.timestamp())
    return datetime.fromtimestamp(epoch - epoch % tf.seconds, UTC)


def bucket_end(start: datetime, tf: Timeframe, tz: ZoneInfo) -> datetime:
    """End (exclusive, UTC) of the bar starting at ``start``. DST-safe for daily bars."""
    if tf is Timeframe.D1:
        local = start.astimezone(tz)
        nxt = local.date() + timedelta(days=1)
        return datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).astimezone(UTC)
    return start + timedelta(seconds=tf.seconds)


# --------------------------------------------------------------------------- parsing helpers

_FRACTION = re.compile(r"\.(\d+)")


def parse_ts(value: str) -> datetime:
    """Parse an RFC 3339 timestamp; nanosecond fractions are truncated to microseconds."""
    text = value.strip().replace("Z", "+00:00")
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def dec_or_none(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal | int | str):
        return to_decimal(value)
    raise TypeError(f"expected decimal-compatible value, got {type(value).__name__}")


def _s(value: Decimal | None) -> str | None:
    return None if value is None else decimal_to_str(value)


def _t(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- events


@dataclass(frozen=True, slots=True)
class Quote:
    """Top of book (Level 1): best bid and ask."""

    symbol: str
    ts: datetime
    bid: Decimal | None
    bid_size: Decimal | None
    ask: Decimal | None
    ask_size: Decimal | None


@dataclass(frozen=True, slots=True)
class Trade:
    """A print. ``snapshot`` trades are historical (e.g. "last trade" sent on subscribe):
    they update the last price but must not be counted into live bars."""

    symbol: str
    ts: datetime
    price: Decimal
    size: Decimal
    trade_id: str | None = None
    snapshot: bool = False


@dataclass(frozen=True, slots=True)
class Reference:
    """Reference price for "change %": previous close (stocks) or 24h open (crypto)."""

    symbol: str
    ts: datetime
    price: Decimal
    kind: str  # "prev_close" | "open_24h"


type MarketEvent = Quote | Trade | Reference


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime  # bucket start, UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    trade_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "t": _t(self.ts),
            "o": _s(self.open),
            "h": _s(self.high),
            "l": _s(self.low),
            "c": _s(self.close),
            "v": _s(self.volume),
            "n": self.trade_count,
        }

    def with_trade(self, price: Decimal, size: Decimal) -> Bar:
        return replace(
            self,
            high=max(self.high, price),
            low=min(self.low, price),
            close=price,
            volume=self.volume + size,
            trade_count=(self.trade_count or 0) + 1,
        )


class FeedState(StrEnum):
    DISABLED = "disabled"  # not configured (e.g. no API keys)
    IDLE = "idle"  # configured, nothing subscribed, so not connected
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"  # lost connection; reconnecting with backoff


@dataclass(frozen=True, slots=True)
class FeedStatus:
    source: str
    state: FeedState
    since: datetime
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "state": self.state.value,
            "since": _t(self.since),
            "detail": self.detail,
        }


# --------------------------------------------------------------------------- L1 snapshot


@dataclass(slots=True)
class L1Snapshot:
    """Latest known top-of-book + last trade for one instrument (merged from events)."""

    instrument_id: str
    symbol: str
    source: str
    bid: Decimal | None = None
    bid_size: Decimal | None = None
    ask: Decimal | None = None
    ask_size: Decimal | None = None
    last: Decimal | None = None
    last_size: Decimal | None = None
    ref_price: Decimal | None = None
    ref_kind: str | None = None
    quote_ts: datetime | None = None
    trade_ts: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def apply(self, event: MarketEvent) -> bool:
        """Merge ``event``. Returns True if anything changed. Older data never overwrites newer."""
        match event:
            case Quote():
                if self.quote_ts is not None and event.ts < self.quote_ts:
                    return False
                self.bid, self.bid_size = event.bid, event.bid_size
                self.ask, self.ask_size = event.ask, event.ask_size
                self.quote_ts = event.ts
                return True
            case Trade():
                if self.trade_ts is not None and event.ts < self.trade_ts:
                    return False
                self.last, self.last_size, self.trade_ts = event.price, event.size, event.ts
                return True
            case Reference():
                changed = (self.ref_price, self.ref_kind) != (event.price, event.kind)
                self.ref_price, self.ref_kind = event.price, event.kind
                return changed

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "symbol": self.symbol,
            "source": self.source,
            "bid": _s(self.bid),
            "bid_size": _s(self.bid_size),
            "ask": _s(self.ask),
            "ask_size": _s(self.ask_size),
            "last": _s(self.last),
            "last_size": _s(self.last_size),
            "ref_price": _s(self.ref_price),
            "ref_kind": self.ref_kind,
            "quote_ts": _t(self.quote_ts),
            "trade_ts": _t(self.trade_ts),
        }
