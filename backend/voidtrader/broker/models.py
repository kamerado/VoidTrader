"""Broker tables. Names and states follow the FIX protocol where one exists, so the model
matches what real brokers expose (OrdStatus, ExecType, TimeInForce)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Enum,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

import voidtrader.auth.models  # noqa: F401  (the users table, for owner_id)
from voidtrader.core.ids import new_id
from voidtrader.db import Base, DecimalType, TimestampMixin, UTCDateTime, utcnow
from voidtrader.refdata.models import Instrument


def _enum(e: type[StrEnum], name: str) -> Enum:
    return Enum(
        e, name=name, values_callable=lambda x: [m.value for m in x], native_enum=False, length=20
    )


class AccountType(StrEnum):
    CASH = "cash"  # no borrowing, no shorting: you can only spend the cash you have
    MARGIN = "margin"  # can borrow against positions and sell short (Reg-T)


class PositionEffect(StrEnum):
    """Whether a trade opens/increases a position or reduces/closes it."""

    OPEN = "open"
    CLOSE = "close"
    BOTH = "both"  # fills only: closed a position and opened the other way


class MarginCallKind(StrEnum):
    #: Equity fell below the maintenance requirement (prices moved against you).
    MAINTENANCE = "maintenance"
    #: Positions held overnight need more than Reg-T's 50% initial margin (bought with
    #: intraday leverage and didn't reduce by the close).
    REGT = "regt"


class MarginCallStatus(StrEnum):
    OPEN = "open"
    MET = "met"
    LIQUIDATED = "liquidated"  # positions were sold to cover it
    CANCELED = "canceled"  # account reset


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"  # stop-market
    STOP_LIMIT = "stop_limit"
    #: Stop that follows the price at a fixed distance (amount or %) and never moves back.
    TRAILING_STOP = "trailing_stop"


class OrderClass(StrEnum):
    SIMPLE = "simple"
    #: Entry + take-profit + stop-loss; the exits activate when the entry fills and
    #: cancel each other (OCO).
    BRACKET = "bracket"
    #: Two exits for an existing position; when one fills the other is canceled.
    OCO = "oco"
    #: One-triggers-other: an entry plus a single exit that activates when it fills.
    OTO = "oto"


class TimeInForce(StrEnum):
    DAY = "day"  # expires at the end of the trading day
    GTC = "gtc"  # good 'til canceled
    IOC = "ioc"  # immediate or cancel: fill now what you can, cancel the rest
    FOK = "fok"  # fill or kill: fill everything now or nothing


class OrderStatus(StrEnum):
    NEW = "new"  # accepted, working
    HELD = "held"  # waiting for its parent (bracket/OTO legs); not working yet
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REJECTED = "rejected"

    @property
    def is_open(self) -> bool:
        return self in (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)


OPEN_STATUSES = (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)
#: Not finished yet (working, or held until a parent fills) — what users see as "open".
PENDING_STATUSES = (*OPEN_STATUSES, OrderStatus.HELD)


class ExecType(StrEnum):
    """What happened, as in a FIX execution report."""

    NEW = "new"
    HELD = "held"  # accepted, waiting for its parent to fill
    TRAIL = "trail"  # trailing stop moved
    REJECTED = "rejected"
    TRIGGERED = "triggered"  # stop price reached
    TRADE = "trade"  # (partial) fill
    REPLACED = "replaced"
    CANCELED = "canceled"
    EXPIRED = "expired"


class Liquidity(StrEnum):
    MAKER = "maker"  # rested in the book, then filled (often cheaper fees)
    TAKER = "taker"  # executed immediately against the book


class LedgerAccount(StrEnum):
    """Chart of accounts for double-entry bookkeeping (per paper account).
    Signs: positive = debit, negative = credit. Every transaction sums to zero."""

    CASH = "cash"  # asset
    SECURITIES = "securities"  # asset, at cost (cost basis of open lots)
    REALIZED_PNL = "realized_pnl"  # income (credit = profit)
    FEES = "fees"  # expense
    FINANCING = "financing"  # expense: margin interest and stock borrow fees
    #: Asset: dividends earned on the ex-date, not paid yet (negative for shorts: owed).
    RECEIVABLE = "receivable"
    DIVIDENDS = "dividends"  # income (credit) / expense for dividends owed on shorts
    CAPITAL = "capital"  # deposits / resets (owner's equity)


class Account(TimestampMixin, Base):
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(64))
    type: Mapped[AccountType] = mapped_column(
        _enum(AccountType, "account_type"), default=AccountType.CASH
    )
    base_currency: Mapped[str] = mapped_column(String(10), default="USD")
    starting_balance: Mapped[Decimal] = mapped_column(DecimalType())
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: The user it belongs to (None: the primary admin's; see voidtrader.auth.models).
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (Index("ix_ledger_account_ledger", "account_id", "ledger", "currency"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    txn_id: Mapped[str] = mapped_column(String(36), index=True)  # groups balanced entries
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    ledger: Mapped[LedgerAccount] = mapped_column(_enum(LedgerAccount, "ledger_account"))
    currency: Mapped[str] = mapped_column(String(10))
    amount: Mapped[Decimal] = mapped_column(DecimalType())
    kind: Mapped[str] = mapped_column(String(20))  # deposit | trade | fee | reset
    instrument_id: Mapped[str | None] = mapped_column(ForeignKey("instruments.id"))
    order_id: Mapped[str | None] = mapped_column(String(36))
    fill_id: Mapped[str | None] = mapped_column(String(36))
    memo: Mapped[str | None] = mapped_column(String(200))


class LedgerBalance(Base):
    """Running total of the entries per (account, ledger account, currency), kept in step
    with ``ledger_entries`` at every flush (see ``_track_balances``) so reading a balance
    doesn't mean re-adding an account's whole history. The entries stay the source of
    truth: ``ledger.verify_balances`` recomputes and compares."""

    __tablename__ = "ledger_balances"

    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    ledger: Mapped[LedgerAccount] = mapped_column(
        _enum(LedgerAccount, "ledger_account"), primary_key=True
    )
    currency: Mapped[str] = mapped_column(String(10), primary_key=True)
    amount: Mapped[Decimal] = mapped_column(DecimalType())


@event.listens_for(Session, "before_flush")
def _track_balances(session: Session, _ctx: Any, _instances: Any) -> None:
    """Fold new ledger entries into the running balances, in the same transaction."""
    deltas: dict[tuple[str, LedgerAccount, str], Decimal] = {}
    for obj in session.new:
        if isinstance(obj, LedgerEntry):
            key = (obj.account_id, obj.ledger, obj.currency)
            deltas[key] = deltas.get(key, Decimal(0)) + obj.amount
    if not deltas:
        return
    lock = session.get_bind().dialect.name != "sqlite"
    with session.no_autoflush:
        for key, delta in deltas.items():
            # populate_existing: never trust a copy cached by an earlier transaction.
            bal = session.get(LedgerBalance, key, with_for_update=lock, populate_existing=True)
            if bal is None:
                account_id, ledger, currency = key
                session.add(
                    LedgerBalance(
                        account_id=account_id, ledger=ledger, currency=currency, amount=delta
                    )
                )
            else:
                bal.amount += delta


class Position(Base):
    """Current holding. ``qty`` is negative for a short. ``cost_basis`` = cost of the open
    lots: what was paid for a long, minus the net proceeds received for a short."""

    __tablename__ = "positions"

    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"), primary_key=True)
    qty: Mapped[Decimal] = mapped_column(DecimalType())
    cost_basis: Mapped[Decimal] = mapped_column(DecimalType())
    realized_pnl: Mapped[Decimal] = mapped_column(DecimalType(), default=Decimal(0))
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)

    instrument: Mapped[Instrument] = relationship(lazy="joined")


class PositionLot(Base):
    """A tax lot: one opening fill's remaining quantity (negative for shorts) and cost
    (negative for shorts: the net proceeds). Closing trades consume lots oldest-first."""

    __tablename__ = "position_lots"
    __table_args__ = (Index("ix_lots_account_instrument", "account_id", "instrument_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"))
    fill_id: Mapped[str] = mapped_column(String(36))
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime())
    qty: Mapped[Decimal] = mapped_column(DecimalType())  # remaining
    cost: Mapped[Decimal] = mapped_column(DecimalType())  # remaining cost (cents)


class Order(TimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("account_id", "client_order_id", name="uq_order_client_id"),
        Index("ix_orders_account_status", "account_id", "status"),
        Index("ix_orders_status_instrument", "status", "instrument_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    client_order_id: Mapped[str] = mapped_column(String(64))
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"))
    side: Mapped[Side] = mapped_column(_enum(Side, "order_side"))
    type: Mapped[OrderType] = mapped_column(_enum(OrderType, "order_type"))
    tif: Mapped[TimeInForce] = mapped_column(_enum(TimeInForce, "time_in_force"))
    qty: Mapped[Decimal] = mapped_column(DecimalType())
    limit_price: Mapped[Decimal | None] = mapped_column(DecimalType())
    stop_price: Mapped[Decimal | None] = mapped_column(DecimalType())
    status: Mapped[OrderStatus] = mapped_column(_enum(OrderStatus, "order_status"))
    filled_qty: Mapped[Decimal] = mapped_column(DecimalType(), default=Decimal(0))
    avg_fill_price: Mapped[Decimal | None] = mapped_column(DecimalType())
    triggered: Mapped[bool] = mapped_column(Boolean, default=False)  # stop reached
    #: Stocks only: may also trade in pre-market / after-hours (limit orders only).
    extended_hours: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Worst-case price used to hold buying power while a buy order works.
    reserve_price: Mapped[Decimal | None] = mapped_column(DecimalType())
    order_class: Mapped[OrderClass] = mapped_column(
        _enum(OrderClass, "order_class"), default=OrderClass.SIMPLE
    )
    #: Bracket/OTO legs point at the entry order that activates them.
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    #: Orders sharing a group cancel each other when one fills (OCO).
    oco_group: Mapped[str | None] = mapped_column(String(36), index=True)
    #: Trailing stops: distance as a price amount or a percent, and the best price seen.
    trail_amount: Mapped[Decimal | None] = mapped_column(DecimalType())
    trail_percent: Mapped[Decimal | None] = mapped_column(DecimalType())
    hwm: Mapped[Decimal | None] = mapped_column(DecimalType())
    #: Opens/increases or reduces/closes a position (decided when placed).
    position_effect: Mapped[PositionEffect | None] = mapped_column(
        _enum(PositionEffect, "position_effect")
    )
    reject_reason: Mapped[str | None] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(16), default="api")  # ui | api | bot | system
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    instrument: Mapped[Instrument] = relationship(lazy="joined")

    @property
    def remaining_qty(self) -> Decimal:
        return self.qty - self.filled_qty


class OrderEvent(Base):
    """Audit trail: one row per execution report."""

    __tablename__ = "order_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime())
    exec_type: Mapped[ExecType] = mapped_column(_enum(ExecType, "exec_type"))
    status: Mapped[OrderStatus] = mapped_column(_enum(OrderStatus, "order_status"))
    fill_id: Mapped[str | None] = mapped_column(String(36))
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    # Declared so the unit of work always inserts the order before its events.
    order: Mapped[Order] = relationship(lazy="raise")


class Fill(Base):
    __tablename__ = "fills"
    __table_args__ = (Index("ix_fills_account_ts", "account_id", "ts"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime())
    side: Mapped[Side] = mapped_column(_enum(Side, "order_side"))
    qty: Mapped[Decimal] = mapped_column(DecimalType())
    price: Mapped[Decimal] = mapped_column(DecimalType())
    notional: Mapped[Decimal] = mapped_column(DecimalType())  # price * qty, rounded to cents
    commission: Mapped[Decimal] = mapped_column(DecimalType())
    liquidity: Mapped[Liquidity] = mapped_column(_enum(Liquidity, "liquidity"))
    realized_pnl: Mapped[Decimal | None] = mapped_column(DecimalType())  # closing fills
    position_effect: Mapped[PositionEffect] = mapped_column(
        _enum(PositionEffect, "position_effect"), default=PositionEffect.OPEN
    )
    #: Closed (part of) a position opened the same trading day.
    day_trade: Mapped[bool] = mapped_column(Boolean, default=False)

    order: Mapped[Order] = relationship(lazy="raise")


class EquitySnapshot(Base):
    """Account value over time (recorded every minute by the worker) for equity curves."""

    __tablename__ = "equity_snapshots"
    __table_args__ = (Index("ix_equity_account_ts", "account_id", "ts"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime())
    equity: Mapped[Decimal] = mapped_column(DecimalType())
    cash: Mapped[Decimal] = mapped_column(DecimalType())
    capital: Mapped[Decimal] = mapped_column(DecimalType())  # net deposits at that time


class MarginCall(Base):
    """A demand to bring a margin account back above its requirement by ``due_at``,
    by depositing cash or reducing positions; otherwise positions are sold for you."""

    __tablename__ = "margin_calls"
    __table_args__ = (Index("ix_margin_calls_account_status", "account_id", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    kind: Mapped[MarginCallKind] = mapped_column(_enum(MarginCallKind, "margin_call_kind"))
    amount: Mapped[Decimal] = mapped_column(DecimalType())
    issued_at: Mapped[datetime] = mapped_column(UTCDateTime())
    due_at: Mapped[datetime] = mapped_column(UTCDateTime())
    status: Mapped[MarginCallStatus] = mapped_column(
        _enum(MarginCallStatus, "margin_call_status"), default=MarginCallStatus.OPEN
    )
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
