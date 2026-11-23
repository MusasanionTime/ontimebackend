"""add idempotent BigiSub settlement event history

Revision ID: b6d40ce79d12
Revises: 7c1a3e9b52d4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "b6d40ce79d12"
down_revision: str | Sequence[str] | None = "7c1a3e9b52d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bigisub_webhook_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.String(length=150), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("provider_reference", sa.String(length=150), nullable=True),
        sa.Column("request_reference", sa.String(length=100), nullable=True),
        sa.Column("transaction_id", sa.Uuid(), nullable=True),
        sa.Column("final_status", sa.String(length=30), nullable=True),
        sa.Column("amount", sa.Numeric(20, 2), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=False),
        sa.Column("safe_metadata", sa.JSON(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["transaction_id"], ["transactions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id", name="uq_bigisub_webhook_events_event_id"),
    )
    op.create_index("ix_bigisub_webhook_events_provider_reference", "bigisub_webhook_events", ["provider_reference"])
    op.create_index("ix_bigisub_webhook_events_status", "bigisub_webhook_events", ["status"])


def downgrade() -> None:
    op.drop_index("ix_bigisub_webhook_events_status", table_name="bigisub_webhook_events")
    op.drop_index("ix_bigisub_webhook_events_provider_reference", table_name="bigisub_webhook_events")
    op.drop_table("bigisub_webhook_events")
