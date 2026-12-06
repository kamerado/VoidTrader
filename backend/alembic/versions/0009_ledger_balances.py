"""Running ledger balances: one row per (account, ledger account, currency), updated with
every posting, so reading a balance no longer re-adds the account's whole history.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ledger_balances",
        sa.Column(
            "account_id",
            sa.String(36),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ledger", sa.String(20), primary_key=True),
        sa.Column("currency", sa.String(10), primary_key=True),
        sa.Column("amount", sa.Numeric(38, 18), nullable=False),
    )
    op.execute(
        "INSERT INTO ledger_balances (account_id, ledger, currency, amount) "
        "SELECT account_id, ledger, currency, SUM(amount) FROM ledger_entries "
        "GROUP BY account_id, ledger, currency"
    )


def downgrade() -> None:
    op.drop_table("ledger_balances")
