"""Saved strategies and backtest runs (Phase 5b).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ts = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "strategies",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("code", sa.Text, nullable=False),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
    )
    op.create_table(
        "backtest_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "strategy_id", sa.String(36), sa.ForeignKey("strategies.id", ondelete="SET NULL")
        ),
        sa.Column("strategy_name", sa.String(80), nullable=False),
        sa.Column("class_name", sa.String(80)),
        sa.Column("code", sa.Text, nullable=False),
        sa.Column("params", sa.JSON, nullable=False),
        sa.Column("settings", sa.JSON, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("progress", sa.Float, nullable=False),
        sa.Column("message", sa.String(200)),
        sa.Column("error", sa.Text),
        sa.Column("error_line", sa.Integer),
        sa.Column("summary", sa.JSON),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("started_at", _ts),
        sa.Column("finished_at", _ts),
    )
    op.create_index("ix_backtest_runs_strategy", "backtest_runs", ["strategy_id", "created_at"])


def downgrade() -> None:
    op.drop_table("backtest_runs")
    op.drop_table("strategies")
