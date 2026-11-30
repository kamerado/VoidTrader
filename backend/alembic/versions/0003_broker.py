"""Simulated broker: accounts, ledger, positions, lots, orders, order events, fills.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ts = sa.DateTime(timezone=True)
_dec = sa.Numeric(38, 18)


def _fk(table: str, cascade: bool = True) -> sa.ForeignKey:
    return sa.ForeignKey(f"{table}.id", ondelete="CASCADE" if cascade else None)


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("base_currency", sa.String(10), nullable=False),
        sa.Column("starting_balance", _dec, nullable=False),
        sa.Column("settings", sa.JSON, nullable=False),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
    )
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("account_id", sa.String(36), _fk("accounts"), nullable=False),
        sa.Column("txn_id", sa.String(36), nullable=False, index=True),
        sa.Column("ts", _ts, nullable=False),
        sa.Column("ledger", sa.String(20), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("amount", _dec, nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("instrument_id", sa.String(36), sa.ForeignKey("instruments.id")),
        sa.Column("order_id", sa.String(36)),
        sa.Column("fill_id", sa.String(36)),
        sa.Column("memo", sa.String(200)),
    )
    op.create_index(
        "ix_ledger_account_ledger", "ledger_entries", ["account_id", "ledger", "currency"]
    )
    op.create_table(
        "positions",
        sa.Column("account_id", sa.String(36), _fk("accounts"), primary_key=True),
        sa.Column(
            "instrument_id", sa.String(36), sa.ForeignKey("instruments.id"), primary_key=True
        ),
        sa.Column("qty", _dec, nullable=False),
        sa.Column("cost_basis", _dec, nullable=False),
        sa.Column("realized_pnl", _dec, nullable=False),
        sa.Column("opened_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
    )
    op.create_table(
        "position_lots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("account_id", sa.String(36), _fk("accounts"), nullable=False),
        sa.Column("instrument_id", sa.String(36), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("fill_id", sa.String(36), nullable=False),
        sa.Column("opened_at", _ts, nullable=False),
        sa.Column("qty", _dec, nullable=False),
        sa.Column("cost", _dec, nullable=False),
    )
    op.create_index("ix_lots_account_instrument", "position_lots", ["account_id", "instrument_id"])
    op.create_table(
        "orders",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("client_order_id", sa.String(64), nullable=False),
        sa.Column("account_id", sa.String(36), _fk("accounts"), nullable=False),
        sa.Column("instrument_id", sa.String(36), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("side", sa.String(20), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("tif", sa.String(20), nullable=False),
        sa.Column("qty", _dec, nullable=False),
        sa.Column("limit_price", _dec),
        sa.Column("stop_price", _dec),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("filled_qty", _dec, nullable=False),
        sa.Column("avg_fill_price", _dec),
        sa.Column("triggered", sa.Boolean, nullable=False),
        sa.Column("reserve_price", _dec),
        sa.Column("reject_reason", sa.String(200)),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("expires_at", _ts),
        sa.Column("closed_at", _ts),
        sa.Column("created_at", _ts, nullable=False),
        sa.Column("updated_at", _ts, nullable=False),
        sa.UniqueConstraint("account_id", "client_order_id", name="uq_order_client_id"),
    )
    op.create_index("ix_orders_account_status", "orders", ["account_id", "status"])
    op.create_index("ix_orders_status_instrument", "orders", ["status", "instrument_id"])
    op.create_table(
        "order_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("order_id", sa.String(36), _fk("orders"), nullable=False, index=True),
        sa.Column("ts", _ts, nullable=False),
        sa.Column("exec_type", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("fill_id", sa.String(36)),
        sa.Column("details", sa.JSON, nullable=False),
    )
    op.create_table(
        "fills",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("order_id", sa.String(36), _fk("orders"), nullable=False, index=True),
        sa.Column("account_id", sa.String(36), _fk("accounts"), nullable=False),
        sa.Column("instrument_id", sa.String(36), sa.ForeignKey("instruments.id"), nullable=False),
        sa.Column("ts", _ts, nullable=False),
        sa.Column("side", sa.String(20), nullable=False),
        sa.Column("qty", _dec, nullable=False),
        sa.Column("price", _dec, nullable=False),
        sa.Column("notional", _dec, nullable=False),
        sa.Column("commission", _dec, nullable=False),
        sa.Column("liquidity", sa.String(20), nullable=False),
        sa.Column("realized_pnl", _dec),
    )
    op.create_index("ix_fills_account_ts", "fills", ["account_id", "ts"])


def downgrade() -> None:
    for table in (
        "fills",
        "order_events",
        "orders",
        "position_lots",
        "positions",
        "ledger_entries",
        "accounts",
    ):
        op.drop_table(table)
