"""Live bots (Phase 6a): bots, their logs, custom plots and orders.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ts = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "bots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column(
            "strategy_id", sa.String(36), sa.ForeignKey("strategies.id", ondelete="SET NULL")
        ),
        sa.Column("code", sa.Text, nullable=False),
        sa.Column("class_name", sa.String(80)),
        sa.Column("params", sa.JSON, nullable=False),
        sa.Column(
            "account_id",
            sa.String(36),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("guardrails", sa.JSON, nullable=False),
        sa.Column("warmup_bars", sa.Integer, nullable=False),
        sa.Column("extended_hours", sa.Boolean, nullable=False),
        sa.Column("desired", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("stop_reason", sa.Text),
        sa.Column("error_line", sa.Integer),
        sa.Column("symbols", sa.JSON, nullable=False),
        sa.Column("subscriptions", sa.JSON, nullable=False),
        sa.Column("peak_pnl", sa.Numeric(38, 18)),
        sa.Column("started_at", _ts),
        sa.Column("stopped_at", _ts),
        sa.Column("heartbeat_at", _ts),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
    )
    op.create_index("ix_bots_account", "bots", ["account_id"])
    op.create_table(
        "bot_logs",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "bot_id", sa.String(36), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("ts", _ts, nullable=False),
        sa.Column("level", sa.String(8), nullable=False),
        sa.Column("source", sa.String(8), nullable=False),
        sa.Column("message", sa.Text, nullable=False),
    )
    op.create_index("ix_bot_logs_bot", "bot_logs", ["bot_id", "id"])
    op.create_table(
        "bot_plots",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "bot_id", sa.String(36), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("ts", _ts, nullable=False),
        sa.Column("value", sa.Float, nullable=False),
    )
    op.create_index("ix_bot_plots_bot", "bot_plots", ["bot_id", "name", "ts"])
    op.create_table(
        "bot_orders",
        sa.Column(
            "order_id",
            sa.String(36),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "bot_id", sa.String(36), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("tag", sa.String(64)),
    )
    op.create_index("ix_bot_orders_bot", "bot_orders", ["bot_id"])


def downgrade() -> None:
    op.drop_table("bot_orders")
    op.drop_table("bot_plots")
    op.drop_table("bot_logs")
    op.drop_table("bots")
