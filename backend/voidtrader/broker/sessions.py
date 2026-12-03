"""Session rules for orders, built on the trading calendar (``voidtrader.markets.calendar``).

Crypto trades 24/7; its DAY orders expire at midnight UTC. US stocks follow the NYSE
calendar: regular hours 09:30-16:00 New York (13:00 on early-close days), with optional
extended hours (04:00-09:30 and 16:00-20:00) for limit orders that opt in.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from voidtrader.broker.models import OrderType
from voidtrader.marketdata.types import Timeframe, bucket_end, bucket_start
from voidtrader.markets.calendar import SessionState, order_session_end, session_at
from voidtrader.refdata.models import AssetClass

CALENDAR_ASSETS = (AssetClass.EQUITY, AssetClass.ETF)


def uses_calendar(asset_class: AssetClass) -> bool:
    return asset_class in CALENDAR_ASSETS


def day_order_expiry(
    asset_class: AssetClass, exchange_tz: str, now: datetime, extended_hours: bool = False
) -> datetime:
    if not uses_calendar(asset_class):
        tz = ZoneInfo(exchange_tz)
        return bucket_end(bucket_start(now, Timeframe.D1, tz), Timeframe.D1, tz)
    return order_session_end(now, extended_hours)


def session_state(asset_class: AssetClass, now: datetime) -> SessionState:
    return session_at(now).state if uses_calendar(asset_class) else SessionState.REGULAR


def can_trade_now(
    asset_class: AssetClass, order_type: OrderType, extended_hours: bool, now: datetime
) -> bool:
    """Whether an order may execute at ``now`` (stocks: regular hours, or extended hours
    for opted-in limit orders)."""
    state = session_state(asset_class, now)
    if state is SessionState.REGULAR:
        return True
    return state.extended and extended_hours and order_type is OrderType.LIMIT
