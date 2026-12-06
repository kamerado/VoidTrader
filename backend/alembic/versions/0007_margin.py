"""Margin accounts and short selling: position effects, day trades, margin calls,
borrow flags.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_dec = sa.Numeric(38, 18)
_ts = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("orders", sa.Column("position_effect", sa.String(20)))
    op.add_column(
        "fills",
        sa.Column("position_effect", sa.String(20), nullable=False, server_default="open"),
    )
    op.add_column(
        "fills", sa.Column("day_trade", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    # Existing sells closed long positions.
    op.execute("UPDATE fills SET position_effect = 'close' WHERE side = 'sell'")
    op.add_column(
        "instruments",
        sa.Column("easy_to_borrow", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column("instruments", sa.Column("maint_margin_pct", _dec))
    op.create_table(
        "margin_calls",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "account_id",
            sa.String(36),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("amount", _dec, nullable=False),
        sa.Column("issued_at", _ts, nullable=False),
        sa.Column("due_at", _ts, nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("resolved_at", _ts),
    )
    op.create_index("ix_margin_calls_account_status", "margin_calls", ["account_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_margin_calls_account_status", table_name="margin_calls")
    op.drop_table("margin_calls")
    op.drop_column("instruments", "maint_margin_pct")
    op.drop_column("instruments", "easy_to_borrow")
    op.drop_column("fills", "day_trade")
    op.drop_column("fills", "position_effect")
    op.drop_column("orders", "position_effect")
