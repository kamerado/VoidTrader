"""Minimal session rules until the full trading calendar arrives (Phase 4).

DAY orders expire at the end of the trading day: 16:00 New York for US stocks (next
weekday if placed after the close or on a weekend — holidays are not modelled yet), and
midnight UTC for crypto, which trades 24/7.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from voidtrader.marketdata.types import Timeframe, bucket_end, bucket_start
from voidtrader.refdata.models import AssetClass

US_CLOSE = time(16, 0)


def day_order_expiry(asset_class: AssetClass, exchange_tz: str, now: datetime) -> datetime:
    tz = ZoneInfo(exchange_tz)
    if asset_class is AssetClass.CRYPTO:
        return bucket_end(bucket_start(now, Timeframe.D1, tz), Timeframe.D1, tz)
    local = now.astimezone(tz)
    day = local.date()
    if local.time() >= US_CLOSE:
        day += timedelta(days=1)
    while day.weekday() >= 5:  # Saturday/Sunday
        day += timedelta(days=1)
    return datetime.combine(day, US_CLOSE, tzinfo=tz).astimezone(now.tzinfo)
