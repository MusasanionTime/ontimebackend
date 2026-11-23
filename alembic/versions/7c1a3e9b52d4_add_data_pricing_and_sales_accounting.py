"""add admin data pricing and confirmed-sale accounting

Revision ID: 7c1a3e9b52d4
Revises: e2f471c39a60
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "7c1a3e9b52d4"
down_revision: str | Sequence[str] | None = "e2f471c39a60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("transactions", sa.Column("client_idempotency_key", sa.String(length=100), nullable=True))
    op.create_unique_constraint("uq_transactions_wallet_client_idempotency", "transactions", ["wallet_id", "client_idempotency_key"])
    op.create_table(
        "data_plan_prices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(40), server_default="bigisub", nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("plan_id", sa.Integer(), nullable=False),
        sa.Column("network_name", sa.String(100), nullable=False),
        sa.Column("plan_name", sa.String(200), nullable=False),
        sa.Column("plan_volume", sa.String(80), nullable=True),
        sa.Column("validity", sa.String(100), nullable=True),
        sa.Column("supplier_disabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("approved_supplier_cost", sa.Numeric(20, 2), nullable=False),
        sa.Column("observed_supplier_cost", sa.Numeric(20, 2), nullable=False),
        sa.Column("selling_price", sa.Numeric(20, 2), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
        sa.Column("updated_by_admin_id", sa.Uuid(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("approved_supplier_cost >= 0", name="ck_data_plan_supplier_cost_nonnegative"),
        sa.CheckConstraint("observed_supplier_cost >= 0", name="ck_data_plan_observed_cost_nonnegative"),
        sa.CheckConstraint("selling_price IS NULL OR selling_price > 0", name="ck_data_plan_selling_price_positive"),
        sa.CheckConstraint("selling_price IS NULL OR selling_price >= approved_supplier_cost", name="ck_data_plan_nonnegative_margin"),
        sa.ForeignKeyConstraint(["updated_by_admin_id"], ["admins.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "network_id", "plan_id", name="uq_data_plan_provider_network_plan"),
    )
    op.create_index("ix_data_plan_prices_network_id", "data_plan_prices", ["network_id"])
    op.create_index("ix_data_plan_prices_plan_id", "data_plan_prices", ["plan_id"])
    op.create_index("ix_data_plan_prices_is_active", "data_plan_prices", ["is_active"])

    op.create_table(
        "data_plan_price_history",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("data_plan_price_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("supplier_cost", sa.Numeric(20, 2), nullable=False),
        sa.Column("selling_price", sa.Numeric(20, 2), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("changed_by_admin_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.ForeignKeyConstraint(["data_plan_price_id"], ["data_plan_prices.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["changed_by_admin_id"], ["admins.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("data_plan_price_id", "revision", name="uq_data_plan_price_history_revision"),
    )
    op.create_index("ix_data_plan_price_history_data_plan_price_id", "data_plan_price_history", ["data_plan_price_id"])
    op.create_index("ix_data_plan_price_history_changed_by_admin_id", "data_plan_price_history", ["changed_by_admin_id"])

    op.create_table(
        "data_sale_accounting",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_transaction_id", sa.Uuid(), nullable=False),
        sa.Column("data_plan_price_id", sa.Uuid(), nullable=True),
        sa.Column("revenue_ledger_transaction_id", sa.Uuid(), nullable=False),
        sa.Column("supplier_cost_ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("reference", sa.String(100), nullable=False),
        sa.Column("provider_reference", sa.String(150), nullable=True),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("network_id", sa.Integer(), nullable=False),
        sa.Column("plan_id", sa.Integer(), nullable=False),
        sa.Column("supplier_cost", sa.Numeric(20, 2), nullable=False),
        sa.Column("selling_price", sa.Numeric(20, 2), nullable=False),
        sa.Column("applicable_fees", sa.Numeric(20, 2), server_default="0.00", nullable=False),
        sa.Column("gross_profit", sa.Numeric(20, 2), nullable=False),
        sa.Column("currency", sa.String(10), server_default="NGN", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("selling_price > 0", name="ck_data_sale_selling_price_positive"),
        sa.CheckConstraint("supplier_cost >= 0", name="ck_data_sale_supplier_cost_nonnegative"),
        sa.CheckConstraint("applicable_fees >= 0", name="ck_data_sale_fees_nonnegative"),
        sa.CheckConstraint("gross_profit >= 0", name="ck_data_sale_gross_profit_nonnegative"),
        sa.ForeignKeyConstraint(["source_transaction_id"], ["transactions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["data_plan_price_id"], ["data_plan_prices.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["revenue_ledger_transaction_id"], ["platform_transactions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["supplier_cost_ledger_transaction_id"], ["platform_transactions.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("revenue_ledger_transaction_id"),
        sa.UniqueConstraint("supplier_cost_ledger_transaction_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_transaction_id", name="uq_data_sale_source_transaction"),
        sa.UniqueConstraint("reference", name="uq_data_sale_reference"),
    )
    op.create_index("ix_data_sale_accounting_source_transaction_id", "data_sale_accounting", ["source_transaction_id"])
    op.create_index("ix_data_sale_accounting_data_plan_price_id", "data_sale_accounting", ["data_plan_price_id"])
    op.create_index("ix_data_sale_accounting_reference", "data_sale_accounting", ["reference"])
    op.create_index("ix_data_sale_accounting_provider_reference", "data_sale_accounting", ["provider_reference"])
    op.create_index("ix_data_sale_accounting_created_at", "data_sale_accounting", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_data_sale_accounting_created_at", table_name="data_sale_accounting")
    op.drop_index("ix_data_sale_accounting_provider_reference", table_name="data_sale_accounting")
    op.drop_index("ix_data_sale_accounting_reference", table_name="data_sale_accounting")
    op.drop_index("ix_data_sale_accounting_data_plan_price_id", table_name="data_sale_accounting")
    op.drop_index("ix_data_sale_accounting_source_transaction_id", table_name="data_sale_accounting")
    op.drop_table("data_sale_accounting")
    op.drop_index("ix_data_plan_price_history_changed_by_admin_id", table_name="data_plan_price_history")
    op.drop_index("ix_data_plan_price_history_data_plan_price_id", table_name="data_plan_price_history")
    op.drop_table("data_plan_price_history")
    op.drop_index("ix_data_plan_prices_is_active", table_name="data_plan_prices")
    op.drop_index("ix_data_plan_prices_plan_id", table_name="data_plan_prices")
    op.drop_index("ix_data_plan_prices_network_id", table_name="data_plan_prices")
    op.drop_table("data_plan_prices")
    op.drop_constraint("uq_transactions_wallet_client_idempotency", "transactions", type_="unique")
    op.drop_column("transactions", "client_idempotency_key")
