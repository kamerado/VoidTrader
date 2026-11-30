"""Reference data: exchanges and instruments. Enables TimescaleDB for later phases.

Revision ID: 0001
Revises:
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ts = sa.DateTime(timezone=True)
_dec = sa.Numeric(38, 18)


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")

    op.create_table(
        "exchanges",
        sa.Column("code", sa.String(16), primary_key=True),
        sa.Column("mic", sa.String(4)),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("country", sa.String(2)),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
    )
    op.create_table(
        "instruments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("exchange_code", sa.String(16), sa.ForeignKey("exchanges.code"), nullable=False),
        sa.Column("asset_class", sa.String(16), nullable=False),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("base_currency", sa.String(10)),
        sa.Column("tick_size", _dec, nullable=False),
        sa.Column("lot_size", _dec, nullable=False),
        sa.Column("min_qty", _dec, nullable=False),
        sa.Column("multiplier", _dec, nullable=False),
        sa.Column("shortable", sa.Boolean, nullable=False),
        sa.Column("marginable", sa.Boolean, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
        sa.UniqueConstraint("symbol", "exchange_code", name="uq_instrument_symbol_exchange"),
    )
    op.create_index("ix_instruments_symbol", "instruments", ["symbol"])
    op.create_index("ix_instruments_asset_class", "instruments", ["asset_class"])


def downgrade() -> None:
    op.drop_index("ix_instruments_asset_class", table_name="instruments")
    op.drop_index("ix_instruments_symbol", table_name="instruments")
    op.drop_table("instruments")
    op.drop_table("exchanges")
