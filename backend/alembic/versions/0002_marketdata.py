"""Market data: bars (TimescaleDB hypertable), bar coverage, watchlists.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ts = sa.DateTime(timezone=True)
_dec = sa.Numeric(38, 18)


def upgrade() -> None:
    op.create_table(
        "bars",
        sa.Column(
            "instrument_id",
            sa.String(36),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("timeframe", sa.String(4), primary_key=True),
        sa.Column("ts", _ts, primary_key=True),
        sa.Column("open", _dec, nullable=False),
        sa.Column("high", _dec, nullable=False),
        sa.Column("low", _dec, nullable=False),
        sa.Column("close", _dec, nullable=False),
        sa.Column("volume", _dec, nullable=False),
        sa.Column("trade_count", sa.Integer),
        sa.Column("source", sa.String(16), nullable=False),
    )
    if op.get_bind().dialect.name == "postgresql":
        # Partition bars by time into 7-day chunks; queries by time range stay fast as
        # history grows. (Compression policies come later.)
        op.execute(
            "SELECT create_hypertable('bars', 'ts', chunk_time_interval => INTERVAL '7 days', "
            "if_not_exists => TRUE)"
        )

    op.create_table(
        "bar_coverage",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "instrument_id",
            sa.String(36),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("timeframe", sa.String(4), nullable=False),
        sa.Column("start", _ts, nullable=False),
        sa.Column("end", _ts, nullable=False),
    )
    op.create_index("ix_bar_coverage_key", "bar_coverage", ["instrument_id", "timeframe"])

    op.create_table(
        "watchlists",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
    )
    op.create_table(
        "watchlist_items",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "watchlist_id",
            sa.String(36),
            sa.ForeignKey("watchlists.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "instrument_id",
            sa.String(36),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer, nullable=False),
        sa.UniqueConstraint("watchlist_id", "instrument_id", name="uq_watchlist_item"),
    )


def downgrade() -> None:
    op.drop_table("watchlist_items")
    op.drop_table("watchlists")
    op.drop_index("ix_bar_coverage_key", table_name="bar_coverage")
    op.drop_table("bar_coverage")
    op.drop_table("bars")
