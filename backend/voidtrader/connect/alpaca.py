"""VoidTrader objects in the shapes of Alpaca's Trading API v2, so code written for Alpaca
(alpaca-py, or plain HTTP) runs against a paper account here unchanged.

Numbers are decimal strings and times ISO-8601 in UTC, as Alpaca sends them. Fields that
have no meaning in the simulator (transfers, options levels …) carry neutral values.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from voidtrader.broker.accounts import AccountValue
from voidtrader.broker.margin import Leverage
from voidtrader.broker.models import Order, OrderStatus
from voidtrader.broker.risk import PositionValue
from voidtrader.connect.symbols import (
    alpaca_asset_class,
    alpaca_exchange,
    alpaca_symbol,
    is_crypto,
)
from voidtrader.core.money import decimal_to_str
from voidtrader.refdata.models import Instrument, InstrumentStatus


def s(v: Decimal | None) -> str | None:
    return None if v is None else decimal_to_str(v)


def t(v: datetime | None) -> str | None:
    return None if v is None else v.isoformat().replace("+00:00", "Z")


def order(o: Order, legs: list[Order] | None = None) -> dict[str, Any]:
    inst = o.instrument
    closed = t(o.closed_at or o.updated_at)
    st = o.status
    return {
        "id": o.id,
        "client_order_id": o.client_order_id,
        "created_at": t(o.created_at),
        "updated_at": t(o.updated_at),
        "submitted_at": t(o.created_at),
        "filled_at": closed if st is OrderStatus.FILLED else None,
        "expired_at": closed if st is OrderStatus.EXPIRED else None,
        "expires_at": t(o.expires_at),
        "canceled_at": closed if st is OrderStatus.CANCELED else None,
        "failed_at": closed if st is OrderStatus.REJECTED else None,
        "replaced_at": None,
        "replaced_by": None,
        "replaces": None,
        "asset_id": inst.id,
        "symbol": alpaca_symbol(inst),
        "asset_class": alpaca_asset_class(inst),
        "notional": None,
        "qty": s(o.qty),
        "filled_qty": s(o.filled_qty),
        "filled_avg_price": s(o.avg_fill_price),
        "order_class": o.order_class.value,
        "order_type": o.type.value,
        "type": o.type.value,
        "side": o.side.value,
        "position_intent": None,
        "time_in_force": o.tif.value,
        "limit_price": s(o.limit_price),
        "stop_price": s(o.stop_price),
        "status": st.value,
        "extended_hours": o.extended_hours,
        "legs": None if legs is None else [order(x) for x in legs],
        "trail_percent": s(o.trail_percent),
        "trail_price": s(o.trail_amount),
        "hwm": s(o.hwm),
        "subtag": None,
        "source": o.source,
        # Not in Alpaca's schema (clients ignore it): why the simulator rejected the order.
        "reject_reason": o.reject_reason,
    }


def position(pv: PositionValue) -> dict[str, Any]:
    p = pv.position
    inst = p.instrument
    avg = (p.cost_basis / p.qty).quantize(Decimal("1e-8")) if p.qty else Decimal(0)
    plpc = (
        (pv.unrealized_pnl / abs(p.cost_basis)).quantize(Decimal("1e-6"))
        if pv.unrealized_pnl is not None and p.cost_basis
        else None
    )
    return {
        "asset_id": inst.id,
        "symbol": alpaca_symbol(inst).replace("/", "") if is_crypto(inst) else inst.symbol,
        "exchange": alpaca_exchange(inst),
        "asset_class": alpaca_asset_class(inst),
        "asset_marginable": inst.marginable,
        "avg_entry_price": s(abs(avg)),
        "qty": s(p.qty),
        "qty_available": s(p.qty),
        "side": "short" if p.qty < 0 else "long",
        "market_value": s(pv.market_value),
        "cost_basis": s(p.cost_basis),
        "unrealized_pl": s(pv.unrealized_pnl),
        "unrealized_plpc": s(plpc),
        "unrealized_intraday_pl": None,
        "unrealized_intraday_plpc": None,
        "current_price": s(pv.price),
        "lastday_price": None,
        "change_today": None,
    }


def account(v: AccountValue, *, last_equity: Decimal | None, daytrade_count: int) -> dict[str, Any]:
    a = v.account
    r = v.risk
    margin = r.mode is not Leverage.CASH
    multiplier = {Leverage.CASH: "1", Leverage.REGT: "2", Leverage.INTRADAY: "4"}[r.mode]
    return {
        "id": a.id,
        "account_number": "VT" + a.id.replace("-", "")[:10].upper(),
        "status": "ACTIVE",
        "crypto_status": "ACTIVE",
        "currency": a.base_currency,
        "cash": s(v.cash),
        "buying_power": s(v.buying_power),
        "regt_buying_power": s(r.overnight_buying_power),
        "daytrading_buying_power": s(v.buying_power if r.mode is Leverage.INTRADAY else Decimal(0)),
        "effective_buying_power": s(v.buying_power),
        "non_marginable_buying_power": s(r.non_marginable_buying_power),
        "accrued_fees": "0",
        "pending_transfer_in": "0",
        "pending_transfer_out": "0",
        "portfolio_value": s(v.equity),
        "equity": s(v.equity),
        "last_equity": s(last_equity if last_equity is not None else v.equity),
        "long_market_value": s(r.exposure.long_value),
        "short_market_value": s(-r.exposure.short_value),
        "position_market_value": s(v.positions_value),
        "initial_margin": s(r.exposure.initial),
        "maintenance_margin": s(r.exposure.maintenance),
        "last_maintenance_margin": s(r.exposure.maintenance),
        "sma": "0",
        "multiplier": multiplier,
        "shorting_enabled": margin,
        "pattern_day_trader": False,
        "daytrade_count": daytrade_count,
        "trading_blocked": False,
        "transfers_blocked": True,
        "account_blocked": False,
        "trade_suspended_by_user": False,
        "created_at": t(a.created_at),
        "options_approved_level": 0,
        "options_trading_level": 0,
        "options_buying_power": "0",
        "balance_asof": None,
        "intraday_adjustments": "0",
        "pending_reg_taf_fees": "0",
    }


def asset(inst: Instrument) -> dict[str, Any]:
    return {
        "id": inst.id,
        "class": alpaca_asset_class(inst),
        "asset_class": alpaca_asset_class(inst),
        "exchange": alpaca_exchange(inst),
        "symbol": alpaca_symbol(inst),
        "name": inst.name,
        "status": "active" if inst.status is InstrumentStatus.ACTIVE else "inactive",
        "tradable": inst.status is InstrumentStatus.ACTIVE,
        "marginable": inst.marginable,
        "shortable": inst.shortable,
        "easy_to_borrow": inst.easy_to_borrow,
        "fractionable": inst.lot_size < 1,
        "min_order_size": float(inst.min_qty),
        "min_trade_increment": float(inst.lot_size),
        "price_increment": float(inst.tick_size),
        "maintenance_margin_requirement": (
            None if inst.maint_margin_pct is None else float(inst.maint_margin_pct)
        ),
        "attributes": [],
    }
