"""Corporate action tables.

``CorporateAction`` is the announcement (one per event, from the data provider), normalized
to a few numbers: ``rate`` = shares of the resulting security per share held, ``cash`` =
cash per share held. ``CorporateActionEntry`` is what an event did to one account — the
line a broker statement shows ("AAPL cash dividend $0.25 x 100 = $25.00, pays Feb 15").
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import Boolean, Date, Enum, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from voidtrader.core.ids import new_id
from voidtrader.db import Base, DecimalType, TimestampMixin, UTCDateTime
from voidtrader.refdata.models import Instrument


def _enum(e: type[StrEnum], name: str) -> Enum:
    return Enum(
        e, name=name, values_callable=lambda x: [m.value for m in x], native_enum=False, length=24
    )


class ActionType(StrEnum):
    FORWARD_SPLIT = "forward_split"  # e.g. 10-for-1: 10 shares for every 1
    REVERSE_SPLIT = "reverse_split"  # e.g. 1-for-10: 1 share for every 10
    STOCK_DIVIDEND = "stock_dividend"  # extra shares instead of cash
    CASH_DIVIDEND = "cash_dividend"
    NAME_CHANGE = "name_change"  # new ticker symbol (FB -> META)
    CASH_MERGER = "cash_merger"  # bought out for cash
    STOCK_MERGER = "stock_merger"  # shares exchanged for the acquirer's shares
    STOCK_AND_CASH_MERGER = "stock_and_cash_merger"
    SPIN_OFF = "spin_off"  # shares of a new company distributed to holders
    WORTHLESS = "worthless_removal"  # delisted with no value


class ActionStatus(StrEnum):
    PENDING = "pending"  # announced, not effective yet (or not processed yet)
    APPLIED = "applied"
    SKIPPED = "skipped"  # couldn't be simulated (see ``note``)


class EntryStatus(StrEnum):
    DONE = "done"  # took effect, nothing more to come
    PENDING = "pending"  # dividend earned on the ex-date, paid on the payable date
    PAID = "paid"
    CANCELED = "canceled"  # account reset before it was paid


class CorporateAction(TimestampMixin, Base):
    __tablename__ = "corporate_actions"
    __table_args__ = (
        Index("ix_corp_actions_status_date", "status", "effective_date"),
        Index("ix_corp_actions_symbol", "symbol"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # provider's id
    type: Mapped[ActionType] = mapped_column(_enum(ActionType, "corporate_action_type"))
    #: The security it applies to: the old symbol, the acquired company, the parent.
    symbol: Mapped[str] = mapped_column(String(32))
    #: Ex-date (dividends, splits, spin-offs) or effective date: positions held before this
    #: day's open are affected.
    effective_date: Mapped[date] = mapped_column(Date())
    record_date: Mapped[date | None] = mapped_column(Date())
    payable_date: Mapped[date | None] = mapped_column(Date())
    #: Shares of the resulting security per share held (splits, stock dividends, mergers,
    #: spin-offs). 10 for a 10-for-1 split, 0.1 for 1-for-10.
    rate: Mapped[Decimal | None] = mapped_column(DecimalType())
    #: Cash per share held (dividends, cash mergers).
    cash: Mapped[Decimal | None] = mapped_column(DecimalType())
    #: New ticker, acquirer or spun-off company.
    new_symbol: Mapped[str | None] = mapped_column(String(32))
    special: Mapped[bool] = mapped_column(Boolean, default=False)  # one-off dividend
    status: Mapped[ActionStatus] = mapped_column(
        _enum(ActionStatus, "corporate_action_status"), default=ActionStatus.PENDING
    )
    note: Mapped[str | None] = mapped_column(String(200))
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class CorporateActionEntry(Base):
    __tablename__ = "corporate_action_entries"
    __table_args__ = (
        Index("ix_corp_entries_account_ts", "account_id", "ts"),
        Index("ix_corp_entries_status_pay", "status", "pay_date"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    action_id: Mapped[str] = mapped_column(
        ForeignKey("corporate_actions.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime())
    #: Position affected (signed: negative = short), before the action.
    qty: Mapped[Decimal] = mapped_column(DecimalType())
    #: Cash in (+) or out (-): dividend, cash in lieu of fractional shares, merger cash.
    cash: Mapped[Decimal] = mapped_column(DecimalType(), default=Decimal(0))
    status: Mapped[EntryStatus] = mapped_column(
        _enum(EntryStatus, "corporate_entry_status"), default=EntryStatus.DONE
    )
    pay_date: Mapped[date | None] = mapped_column(Date())
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    memo: Mapped[str] = mapped_column(String(300))

    action: Mapped[CorporateAction] = relationship(lazy="joined")
    instrument: Mapped[Instrument] = relationship(lazy="joined")
