"""Response models. Decimals serialise as JSON strings (as real broker APIs do) to keep
exact precision — JSON numbers are floats in most clients."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, PlainSerializer

from voidtrader.core.money import decimal_to_str
from voidtrader.refdata.models import AssetClass, InstrumentStatus

# Always a plain decimal string in JSON ("0.00000001", never "1E-8").
DecimalStr = Annotated[Decimal, PlainSerializer(decimal_to_str, return_type=str, when_used="json")]


class ExchangeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    mic: str | None
    name: str
    timezone: str
    country: str | None


class InstrumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    symbol: str
    exchange_code: str
    asset_class: AssetClass
    name: str
    currency: str
    base_currency: str | None
    tick_size: DecimalStr
    lot_size: DecimalStr
    min_qty: DecimalStr
    multiplier: DecimalStr
    shortable: bool
    marginable: bool
    easy_to_borrow: bool
    maint_margin_pct: DecimalStr | None
    status: InstrumentStatus


type CheckStatus = Literal["ok", "error", "disabled"]


class HealthOut(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    env: str
    checks: dict[str, CheckStatus]
