from __future__ import annotations

from decimal import Decimal
from enum import StrEnum

from sqlalchemy import Boolean, Enum, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from voidtrader.core.ids import new_id
from voidtrader.db import Base, DecimalType, TimestampMixin


class AssetClass(StrEnum):
    EQUITY = "equity"
    ETF = "etf"
    CRYPTO = "crypto"
    FOREX = "forex"
    FUTURE = "future"
    OPTION = "option"
    INDEX = "index"


class InstrumentStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"  # delisted / no longer tradable; kept for history


def _enum(e: type[StrEnum], name: str) -> Enum:
    return Enum(
        e, name=name, values_callable=lambda x: [m.value for m in x], native_enum=False, length=16
    )


class Exchange(TimestampMixin, Base):
    __tablename__ = "exchanges"

    # Our code: the ISO 10383 MIC where one exists (XNAS, XNYS), otherwise a name (COINBASE).
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    mic: Mapped[str | None] = mapped_column(String(4))
    name: Mapped[str] = mapped_column(String(128))
    timezone: Mapped[str] = mapped_column(String(64))  # IANA, e.g. America/New_York
    country: Mapped[str | None] = mapped_column(String(2))  # ISO 3166-1 alpha-2

    instruments: Mapped[list[Instrument]] = relationship(back_populates="exchange")


class Instrument(TimestampMixin, Base):
    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("symbol", "exchange_code", name="uq_instrument_symbol_exchange"),
        Index("ix_instruments_symbol", "symbol"),
        Index("ix_instruments_asset_class", "asset_class"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    symbol: Mapped[str] = mapped_column(String(32))
    exchange_code: Mapped[str] = mapped_column(ForeignKey("exchanges.code"))
    asset_class: Mapped[AssetClass] = mapped_column(_enum(AssetClass, "asset_class"))
    name: Mapped[str] = mapped_column(String(256))
    # Currency prices are quoted in (USD for AAPL, USD for BTC-USD, JPY for USD/JPY).
    currency: Mapped[str] = mapped_column(String(10))
    # Base asset for pairs (BTC for BTC-USD, EUR for EUR/USD); None for stocks.
    base_currency: Mapped[str | None] = mapped_column(String(10))
    tick_size: Mapped[Decimal] = mapped_column(DecimalType())  # min price increment
    lot_size: Mapped[Decimal] = mapped_column(DecimalType())  # min quantity increment
    min_qty: Mapped[Decimal] = mapped_column(DecimalType())
    multiplier: Mapped[Decimal] = mapped_column(DecimalType(), default=Decimal(1))
    shortable: Mapped[bool] = mapped_column(Boolean, default=False)
    marginable: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Shortable without special arrangements (cheap to borrow). Hard-to-borrow stocks
    #: cost much more to short.
    easy_to_borrow: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Broker's maintenance margin for this stock, in % (None: the standard rate).
    maint_margin_pct: Mapped[Decimal | None] = mapped_column(DecimalType())
    status: Mapped[InstrumentStatus] = mapped_column(
        _enum(InstrumentStatus, "instrument_status"), default=InstrumentStatus.ACTIVE
    )

    exchange: Mapped[Exchange] = relationship(back_populates="instruments", lazy="joined")
