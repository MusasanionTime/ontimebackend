"""Add bounded transaction PIN verification lockout."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b814c6e72f31"
down_revision: str | Sequence[str] | None = "d8174a6c2b91"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("transaction_pin_failed_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("users", sa.Column("transaction_pin_locked_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "transaction_pin_locked_until")
    op.drop_column("users", "transaction_pin_failed_attempts")
