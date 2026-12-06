"""Live bot runs and backtest-vs-live replays (Phase 6c).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ts = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "bot_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "bot_id",
            sa.String(36),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("started_at", _ts, nullable=False),
        sa.Column("stopped_at", _ts),
        sa.Column("stop_reason", sa.String(200)),
        sa.Column("code", sa.Text, nullable=False),
        sa.Column("class_name", sa.String(80)),
        sa.Column("params", sa.JSON, nullable=False),
        sa.Column("warmup_bars", sa.Integer, nullable=False),
        sa.Column("extended_hours", sa.Boolean, nullable=False),
    )
    op.create_index("ix_bot_runs_bot", "bot_runs", ["bot_id", "started_at"])
    op.add_column("backtest_runs", sa.Column("bot_id", sa.String(36)))
    op.create_index("ix_backtest_runs_bot", "backtest_runs", ["bot_id"])


def downgrade() -> None:
    op.drop_index("ix_backtest_runs_bot", table_name="backtest_runs")
    op.drop_column("backtest_runs", "bot_id")
    op.drop_index("ix_bot_runs_bot", table_name="bot_runs")
    op.drop_table("bot_runs")
