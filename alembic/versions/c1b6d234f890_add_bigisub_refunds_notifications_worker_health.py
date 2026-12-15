"""Add durable BigiSub refund obligations, notifications and worker health."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "c1b6d234f890"
down_revision: str | Sequence[str] | None = "61f02a9cbd34"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_notifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_key", sa.String(length=180), nullable=False),
        sa.Column("event_type", sa.String(length=50), nullable=False),
        sa.Column("title", sa.String(length=150), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reference", sa.String(length=100), nullable=True),
        sa.Column("amount", sa.Numeric(20, 2), nullable=True),
        sa.Column("currency", sa.String(length=10), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("event_key", name="uq_user_notifications_event_key"),
    )
    op.create_index("ix_user_notifications_user_created", "user_notifications", ["user_id", "created_at"])
    op.create_index("ix_user_notifications_user_read", "user_notifications", ["user_id", "read_at"])

    op.create_table(
        "bigisub_refund_obligations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("source_transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("reference", sa.String(length=100), nullable=False),
        sa.Column("provider_reversal_reference", sa.String(length=150), nullable=False),
        sa.Column("amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("currency", sa.String(length=10), nullable=False, server_default="NGN"),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="awaiting_funding"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("resolution_evidence_reference", sa.String(length=150), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("source_transaction_id", name="uq_bigisub_refund_obligation_source"),
        sa.UniqueConstraint("reference", name="uq_bigisub_refund_obligation_reference"),
    )
    op.create_index("ix_bigisub_refund_obligations_status_created", "bigisub_refund_obligations", ["status", "created_at"])

    op.create_table(
        "bigisub_sale_reversals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("source_transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("provider_reversal_reference", sa.String(length=150), nullable=False),
        sa.Column("revenue_reversal_platform_transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("platform_transactions.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("cost_reversal_platform_transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("platform_transactions.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("revenue_amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("cost_amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("currency", sa.String(length=10), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("source_transaction_id", name="uq_bigisub_sale_reversal_source"),
        sa.UniqueConstraint("provider_reversal_reference", name="uq_bigisub_sale_reversal_provider_ref"),
        sa.UniqueConstraint("revenue_reversal_platform_transaction_id", name="uq_bigisub_sale_reversal_revenue_ledger"),
        sa.UniqueConstraint("cost_reversal_platform_transaction_id", name="uq_bigisub_sale_reversal_cost_ledger"),
    )

    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_name", sa.String(length=80), primary_key=True, nullable=False),
        sa.Column("last_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_succeeded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_type", sa.String(length=100), nullable=True),
        sa.Column("processed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("worker_heartbeats")
    op.drop_table("bigisub_sale_reversals")
    op.drop_index("ix_bigisub_refund_obligations_status_created", table_name="bigisub_refund_obligations")
    op.drop_table("bigisub_refund_obligations")
    op.drop_index("ix_user_notifications_user_read", table_name="user_notifications")
    op.drop_index("ix_user_notifications_user_created", table_name="user_notifications")
    op.drop_table("user_notifications")
