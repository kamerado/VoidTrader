"""Live bots: what to run (a code snapshot, parameters, guardrails) and what it did (logs,
custom plots, which orders were its own)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from voidtrader.core.ids import new_id
from voidtrader.db import Base, DecimalType, TimestampMixin, UTCDateTime, utcnow


class BotStatus(StrEnum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


class Bot(TimestampMixin, Base):
    """One live bot, bound to its own paper account (one running bot per account).

    ``desired`` is what the user asked for (running/stopped); ``status`` is what the bot
    supervisor reports. The supervisor brings the two together, and on a platform restart
    starts again every bot that should be running.
    """

    __tablename__ = "bots"
    __table_args__ = (Index("ix_bots_account", "account_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80))
    strategy_id: Mapped[str | None] = mapped_column(
        ForeignKey("strategies.id", ondelete="SET NULL")
    )
    #: Snapshot of the strategy code: later edits in the editor don't change a live bot.
    code: Mapped[str] = mapped_column(Text)
    class_name: Mapped[str | None] = mapped_column(String(80))
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    #: Limits the platform enforces whatever the code does (see ``bots.guardrails``).
    guardrails: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: Bars of history replayed through ``on_bar`` before going live (orders ignored).
    warmup_bars: Mapped[int] = mapped_column(Integer, default=200)
    #: Stocks: also deliver pre-/post-market bars (as the backtest setting does).
    extended_hours: Mapped[bool] = mapped_column(Boolean, default=False)

    desired: Mapped[str] = mapped_column(String(16), default="stopped")
    status: Mapped[str] = mapped_column(String(16), default=BotStatus.STOPPED.value)
    #: What stopped it (an error, a guardrail, the user) — shown on the dashboard.
    stop_reason: Mapped[str | None] = mapped_column(Text)
    error_line: Mapped[int | None] = mapped_column(Integer)
    #: Instruments and bar subscriptions the code asked for (filled in when it starts).
    symbols: Mapped[list[str]] = mapped_column(JSON, default=list)
    subscriptions: Mapped[list[list[str]]] = mapped_column(JSON, default=list)
    #: Highest total P&L seen while running (for the drawdown guardrail).
    peak_pnl: Mapped[Decimal | None] = mapped_column(DecimalType())
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    stopped_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    heartbeat_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class BotLog(Base):
    __tablename__ = "bot_logs"
    __table_args__ = (Index("ix_bot_logs_bot", "bot_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    level: Mapped[str] = mapped_column(String(8))
    #: "bot" (the strategy's own self.log / print) or "system" (the platform).
    source: Mapped[str] = mapped_column(String(8), default="bot")
    message: Mapped[str] = mapped_column(Text)


class BotPlot(Base):
    __tablename__ = "bot_plots"
    __table_args__ = (Index("ix_bot_plots_bot", "bot_id", "name", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(40))
    ts: Mapped[datetime] = mapped_column(UTCDateTime())
    value: Mapped[float] = mapped_column(Float)


class BotOrder(Base):
    """Which orders a bot sent, with the tag its code gave them."""

    __tablename__ = "bot_orders"
    __table_args__ = (Index("ix_bot_orders_bot", "bot_id"),)

    order_id: Mapped[str] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True
    )
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    tag: Mapped[str | None] = mapped_column(String(64))


class BotRun(Base):
    """One stretch of a bot running live, with exactly the code and settings it ran.
    The consistency check replays these in the backtester."""

    __tablename__ = "bot_runs"
    __table_args__ = (Index("ix_bot_runs_bot", "bot_id", "started_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    #: None while it runs (or if the bot service died: the next start closes it).
    stopped_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    stop_reason: Mapped[str | None] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(Text)
    class_name: Mapped[str | None] = mapped_column(String(80))
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    warmup_bars: Mapped[int] = mapped_column(Integer, default=200)
    extended_hours: Mapped[bool] = mapped_column(Boolean, default=False)
