"""Margin: what positions require, how much an account can still buy or short, and the
day-trade bookkeeping.

The numbers follow US retail rules:

* **Reg-T initial margin** (Federal Reserve Regulation T): new positions held overnight
  need 50% of their value in equity — $1 of your money buys $2 of stock.
* **Maintenance margin** (FINRA Rule 4210): equity must stay above 25% of long stock value
  and 30% of short stock value (with per-share minimums for cheap shorts), or a margin
  call is issued. Brokers may require more for particular stocks.
* **Intraday** (FINRA's 2026 standard, the default): during the day positions only need
  maintenance margin, which is roughly 4x leverage; what is still held at the close must
  fit Reg-T, or a Reg-T call follows.
* **Pattern day trader** (the pre-2026 rule, optional): 4x intraday only with $25,000+
  equity; below that, at most 3 day trades in any 5 trading days.
* A margin account needs $2,000 equity to borrow at all; below it, it acts like cash.

Crypto is not marginable at US brokers: it always needs 100% and can't be shorted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voidtrader.broker.models import Account, AccountType, Fill, PositionEffect, Side
from voidtrader.markets.calendar import previous_trading_day, trading_day
from voidtrader.refdata.models import AssetClass, Instrument

NEW_YORK = ZoneInfo("America/New_York")
HUNDRED = Decimal(100)


@dataclass(frozen=True, slots=True)
class MarginRules:
    initial_pct: Decimal = Decimal(50)
    maint_long_pct: Decimal = Decimal(25)
    maint_short_pct: Decimal = Decimal(30)
    min_equity: Decimal = Decimal(2000)
    day_trading: str = "intraday"  # intraday | pdt | none
    pdt_min_equity: Decimal = Decimal(25_000)
    pdt_max_day_trades: int = 3
    margin_rate: Decimal = Decimal(7)  # annual %
    borrow_rate_etb: Decimal = Decimal("0.3")
    borrow_rate_htb: Decimal = Decimal(15)
    maint_call_days: int = 2
    regt_call_days: int = 3
    liquidation_pct: Decimal = Decimal(75)


class Leverage(StrEnum):
    """Which requirement new positions must meet right now."""

    CASH = "cash"  # pay in full; no shorting
    REGT = "regt"  # 50% initial margin (2x)
    INTRADAY = "intraday"  # maintenance margin only (~4x)


# --------------------------------------------------------------------------- requirements


def _value(inst: Instrument, price: Decimal, qty: Decimal) -> Decimal:
    return abs(price * qty * inst.multiplier)


def is_marginable(inst: Instrument) -> bool:
    return inst.marginable and inst.asset_class is not AssetClass.CRYPTO


def can_short(inst: Instrument) -> str | None:
    """Why ``inst`` can't be sold short, if it can't."""
    if inst.asset_class is AssetClass.CRYPTO:
        return f"{inst.symbol}: US brokers don't allow short selling crypto"
    if not inst.shortable:
        return f"{inst.symbol} is not available to borrow, so it can't be sold short"
    if not inst.marginable:
        return f"{inst.symbol} is not marginable, so it can't be sold short"
    return None


def maintenance(inst: Instrument, qty: Decimal, price: Decimal, rules: MarginRules) -> Decimal:
    """Maintenance requirement of a position (``qty`` < 0 for shorts)."""
    value = _value(inst, price, qty)
    house = inst.maint_margin_pct or Decimal(0)
    if qty >= 0:
        if not is_marginable(inst):
            return value
        return value * max(rules.maint_long_pct, house) / HUNDRED
    # FINRA 4210(c): shorts under $5 need max($2.50/share, 100%); otherwise max($5/share, 30%).
    if price < 5:
        return max(value, Decimal("2.5") * abs(qty))
    return max(value * max(rules.maint_short_pct, house) / HUNDRED, 5 * abs(qty))


def initial(inst: Instrument, qty: Decimal, price: Decimal, rules: MarginRules) -> Decimal:
    """Reg-T initial requirement (never less than maintenance)."""
    value = _value(inst, price, qty)
    if qty >= 0 and not is_marginable(inst):
        return value
    return max(value * rules.initial_pct / HUNDRED, maintenance(inst, qty, price, rules))


def requirement(
    inst: Instrument, qty: Decimal, price: Decimal, rules: MarginRules, mode: Leverage
) -> Decimal:
    if mode is Leverage.INTRADAY:
        return maintenance(inst, qty, price, rules)
    if mode is Leverage.REGT:
        return initial(inst, qty, price, rules)
    return _value(inst, price, qty)


def leverage_mode(account: Account, equity: Decimal, rules: MarginRules) -> Leverage:
    if account.type is not AccountType.MARGIN or equity < rules.min_equity:
        return Leverage.CASH
    if rules.day_trading == "intraday" or (
        rules.day_trading == "pdt" and equity >= rules.pdt_min_equity
    ):
        return Leverage.INTRADAY
    return Leverage.REGT


def leverage_factor(mode: Leverage, rules: MarginRules) -> Decimal:
    """Dollars of ordinary marginable stock per dollar of excess equity."""
    if mode is Leverage.INTRADAY:
        return HUNDRED / rules.maint_long_pct
    if mode is Leverage.REGT:
        return HUNDRED / rules.initial_pct
    return Decimal(1)


@dataclass(slots=True)
class Exposure:
    """Requirements of the positions an account holds, at current marks."""

    long_value: Decimal = Decimal(0)
    short_value: Decimal = Decimal(0)  # positive number
    initial: Decimal = Decimal(0)  # Reg-T
    maintenance: Decimal = Decimal(0)

    def add(self, inst: Instrument, qty: Decimal, price: Decimal, rules: MarginRules) -> None:
        if qty >= 0:
            self.long_value += _value(inst, price, qty)
        else:
            self.short_value += _value(inst, price, qty)
        self.initial += initial(inst, qty, price, rules)
        self.maintenance += maintenance(inst, qty, price, rules)

    def base(self, mode: Leverage) -> Decimal:
        """Equity already spoken for by the positions, in this mode."""
        if mode is Leverage.INTRADAY:
            return self.maintenance
        if mode is Leverage.REGT:
            return self.initial
        return self.long_value + self.short_value


# --------------------------------------------------------------------------- financing


def borrow_rate(inst: Instrument, rules: MarginRules) -> Decimal:
    return rules.borrow_rate_etb if inst.easy_to_borrow else rules.borrow_rate_htb


def daily_charge(amount: Decimal, annual_pct: Decimal, days: int) -> Decimal:
    """Interest for ``days`` days at an annual rate, US money-market convention (360)."""
    return amount * annual_pct / HUNDRED / 360 * days


# --------------------------------------------------------------------------- day trades


def ny_date(ts: datetime) -> datetime:
    return ts.astimezone(NEW_YORK)


def start_of_ny_day(ts: datetime) -> datetime:
    local = ny_date(ts)
    return datetime.combine(local.date(), time(0), tzinfo=NEW_YORK).astimezone(UTC)


def window_start(now: datetime, days: int = 5) -> datetime:
    """Start (midnight NY) of the trading-day window of ``days`` days ending today."""
    d = ny_date(now).date()
    first = td.date if (td := trading_day(d)) else previous_trading_day(d).date
    for _ in range(days - 1):
        first = previous_trading_day(first).date
    return datetime.combine(first, time(0), tzinfo=NEW_YORK).astimezone(UTC)


async def day_trade_count(session: AsyncSession, account_id: str, now: datetime) -> int:
    """Day trades in the last 5 trading days (one per closing order, however many fills)."""
    stmt = select(func.count(func.distinct(Fill.order_id))).where(
        Fill.account_id == account_id,
        Fill.day_trade.is_(True),
        Fill.ts >= window_start(now),
    )
    return int((await session.execute(stmt)).scalar_one())


async def opened_today(
    session: AsyncSession, account_id: str, instrument_id: str, opening_side: Side, now: datetime
) -> bool:
    """Did the account open (or add to) a position in this instrument today?"""
    stmt = (
        select(Fill.id)
        .where(
            Fill.account_id == account_id,
            Fill.instrument_id == instrument_id,
            Fill.side == opening_side,
            Fill.position_effect.in_((PositionEffect.OPEN, PositionEffect.BOTH)),
            Fill.ts >= start_of_ny_day(now),
        )
        .limit(1)
    )
    return (await session.execute(stmt)).first() is not None
