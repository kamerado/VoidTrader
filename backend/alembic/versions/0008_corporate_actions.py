"""Corporate actions: announcements and what they did to each account. Stock history
switches to split-adjusted bars, so the cached (unadjusted) stock bars are dropped and
refetched on demand.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_dec = sa.Numeric(38, 18)
_ts = sa.DateTime(timezone=True)

_STOCKS = "SELECT id FROM instruments WHERE asset_class <> 'crypto'"


def upgrade() -> None:
    op.create_table(
        "corporate_actions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("type", sa.String(24), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("record_date", sa.Date()),
        sa.Column("payable_date", sa.Date()),
        sa.Column("rate", _dec),
        sa.Column("cash", _dec),
        sa.Column("new_symbol", sa.String(32)),
        sa.Column("special", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("note", sa.String(200)),
        sa.Column("applied_at", _ts),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
    )
    op.create_index(
        "ix_corp_actions_status_date", "corporate_actions", ["status", "effective_date"]
    )
    op.create_index("ix_corp_actions_symbol", "corporate_actions", ["symbol"])
    op.create_table(
        "corporate_action_entries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "action_id",
            sa.String(64),
            sa.ForeignKey("corporate_actions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "account_id",
            sa.String(36),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("instrument_id", sa.String(36), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("ts", _ts, nullable=False),
        sa.Column("qty", _dec, nullable=False),
        sa.Column("cash", _dec, nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("pay_date", sa.Date()),
        sa.Column("paid_at", _ts),
        sa.Column("memo", sa.String(300), nullable=False),
    )
    op.create_index(
        "ix_corporate_action_entries_action_id", "corporate_action_entries", ["action_id"]
    )
    op.create_index("ix_corp_entries_account_ts", "corporate_action_entries", ["account_id", "ts"])
    op.create_index(
        "ix_corp_entries_status_pay", "corporate_action_entries", ["status", "pay_date"]
    )
    # Cached stock history was unadjusted; it's refetched split-adjusted when viewed.
    op.execute(f"DELETE FROM bars WHERE instrument_id IN ({_STOCKS})")
    op.execute(f"DELETE FROM bar_coverage WHERE instrument_id IN ({_STOCKS})")


def downgrade() -> None:
    op.drop_index("ix_corp_entries_status_pay", table_name="corporate_action_entries")
    op.drop_index("ix_corp_entries_account_ts", table_name="corporate_action_entries")
    op.drop_index("ix_corporate_action_entries_action_id", table_name="corporate_action_entries")
    op.drop_table("corporate_action_entries")
    op.drop_index("ix_corp_actions_symbol", table_name="corporate_actions")
    op.drop_index("ix_corp_actions_status_date", table_name="corporate_actions")
    op.drop_table("corporate_actions")
