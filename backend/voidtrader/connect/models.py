"""API keys for external bots, webhooks and what each webhook received."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from voidtrader.core.ids import new_id
from voidtrader.db import Base, DecimalType, TimestampMixin, UTCDateTime, utcnow


class ApiKey(TimestampMixin, Base):
    """A key pair for one paper account. The secret is shown once and stored hashed."""

    __tablename__ = "api_keys"
    __table_args__ = (Index("ix_api_keys_account", "account_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80))
    key_id: Mapped[str] = mapped_column(String(32), unique=True)
    secret_hash: Mapped[str] = mapped_column(String(64))
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    #: "trade" (read and trade) or "read" (account, orders, positions and market data only).
    permission: Mapped[str] = mapped_column(String(8), default="trade")
    guardrails: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class Webhook(TimestampMixin, Base):
    """A URL that turns alert messages into orders on one paper account. The secret token
    in the URL is shown once and stored hashed."""

    __tablename__ = "webhooks"
    __table_args__ = (Index("ix_webhooks_account", "account_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    #: Last characters of the token, to tell webhooks apart without revealing it.
    token_hint: Mapped[str] = mapped_column(String(8))
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Quantity when a signal doesn't say (None: signals must give one).
    default_qty: Mapped[Decimal | None] = mapped_column(DecimalType())
    #: Symbols signals may trade (None: any).
    symbols: Mapped[list[str] | None] = mapped_column(JSON)
    guardrails: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    last_signal_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    __table_args__ = (Index("ix_webhook_events_hook_ts", "webhook_id", "ts"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    webhook_id: Mapped[str] = mapped_column(ForeignKey("webhooks.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    #: ok | rejected | error | ignored
    status: Mapped[str] = mapped_column(String(12))
    message: Mapped[str] = mapped_column(String(500))
    payload: Mapped[str] = mapped_column(Text)
    order_id: Mapped[str | None] = mapped_column(String(36))
