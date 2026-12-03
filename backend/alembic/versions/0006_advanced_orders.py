"""Advanced orders: trailing stops and order groups (bracket / OCO / OTO).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_dec = sa.Numeric(38, 18)


def upgrade() -> None:
    op.add_column(
        "orders", sa.Column("order_class", sa.String(20), nullable=False, server_default="simple")
    )
    op.add_column(
        "orders",
        sa.Column("parent_id", sa.String(36), sa.ForeignKey("orders.id", ondelete="CASCADE")),
    )
    op.add_column("orders", sa.Column("oco_group", sa.String(36)))
    op.add_column("orders", sa.Column("trail_amount", _dec))
    op.add_column("orders", sa.Column("trail_percent", _dec))
    op.add_column("orders", sa.Column("hwm", _dec))
    op.create_index("ix_orders_oco_group", "orders", ["oco_group"])


def downgrade() -> None:
    op.drop_index("ix_orders_oco_group", table_name="orders")
    for col in ("hwm", "trail_percent", "trail_amount", "oco_group", "parent_id", "order_class"):
        op.drop_column("orders", col)
