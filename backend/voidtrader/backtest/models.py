"""Saved strategies (the code you edit in the browser) and backtest runs."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Enum, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

import voidtrader.auth.models  # noqa: F401  (the users table, for owner_id)
from voidtrader.core.ids import new_id
from voidtrader.db import Base, TimestampMixin, UTCDateTime, utcnow


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELED = "canceled"

    @property
    def finished(self) -> bool:
        return self in (RunStatus.DONE, RunStatus.FAILED, RunStatus.CANCELED)


class StrategyCode(TimestampMixin, Base):
    __tablename__ = "strategies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80))
    code: Mapped[str] = mapped_column(Text)
    #: The user it belongs to (None: the primary admin's; see voidtrader.auth.models).
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )


class BacktestRun(Base):
    """One backtest. The code is a snapshot, so later edits don't change old results."""

    __tablename__ = "backtest_runs"
    __table_args__ = (
        Index("ix_backtest_runs_strategy", "strategy_id", "created_at"),
        Index("ix_backtest_runs_bot", "bot_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    strategy_id: Mapped[str | None] = mapped_column(
        ForeignKey("strategies.id", ondelete="SET NULL")
    )
    strategy_name: Mapped[str] = mapped_column(String(80))
    class_name: Mapped[str | None] = mapped_column(String(80))
    #: "backtest" (one run), "optimize" (many runs over a parameter space) or "replay"
    #: (a live bot's period, to check its fills against the backtester's).
    kind: Mapped[str] = mapped_column(String(16), default="backtest")
    #: Replays: the live bot checked (deleted with it).
    bot_id: Mapped[str | None] = mapped_column(String(36))
    code: Mapped[str] = mapped_column(Text)
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: start, end, cash, margin, spread_bps, fill_model, extended_hours, benchmark
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: Optimisations: the parameter space, method, objective and walk-forward setup.
    spec: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[RunStatus] = mapped_column(
        Enum(
            RunStatus,
            name="backtest_status",
            values_callable=lambda x: [m.value for m in x],
            native_enum=False,
            length=16,
        ),
        default=RunStatus.QUEUED,
    )
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    message: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(Text)
    #: Line of the strategy code where it failed (to mark it in the editor).
    error_line: Mapped[int | None] = mapped_column(Integer)
    #: Headline metrics for lists (the full report is a JSON file).
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    #: The user it belongs to (None: the primary admin's; see voidtrader.auth.models).
    owner_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
