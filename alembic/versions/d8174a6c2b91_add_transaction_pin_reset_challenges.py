"""Add purpose-bound transaction PIN reset challenges."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d8174a6c2b91"
down_revision: str | Sequence[str] | None = "c1b6d234f890"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "transaction_pin_reset_challenges",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.String(length=40), server_default="transaction_pin_reset", nullable=False),
        sa.Column("otp_hash", sa.String(length=64), nullable=False),
        sa.Column("authorization_hash", sa.String(length=64), nullable=True),
        sa.Column("verification_method", sa.String(length=20), server_default="email", nullable=False),
        sa.Column("destination_masked", sa.String(length=255), nullable=False),
        sa.Column("request_ip", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("authorization_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("authorization_hash", name="uq_pin_reset_authorization_hash"),
    )
    op.create_index("ix_pin_reset_user_created", "transaction_pin_reset_challenges", ["user_id", "created_at"])
    op.create_index("ix_pin_reset_ip_created", "transaction_pin_reset_challenges", ["request_ip", "created_at"])
    op.create_index("ix_pin_reset_status", "transaction_pin_reset_challenges", ["status"])


def downgrade() -> None:
    op.drop_index("ix_pin_reset_status", table_name="transaction_pin_reset_challenges")
    op.drop_index("ix_pin_reset_ip_created", table_name="transaction_pin_reset_challenges")
    op.drop_index("ix_pin_reset_user_created", table_name="transaction_pin_reset_challenges")
    op.drop_table("transaction_pin_reset_challenges")
