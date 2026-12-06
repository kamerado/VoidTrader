"""Optimisation runs (Phase 5c): a run kind and its search spec.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "backtest_runs",
        sa.Column("kind", sa.String(16), nullable=False, server_default="backtest"),
    )
    op.add_column("backtest_runs", sa.Column("spec", sa.JSON))


def downgrade() -> None:
    op.drop_column("backtest_runs", "spec")
    op.drop_column("backtest_runs", "kind")
