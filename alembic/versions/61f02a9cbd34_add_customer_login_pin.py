"""add optional customer authentication PIN and lockout counters

Revision ID: 61f02a9cbd34
Revises: 5fb29c8a1d70
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "61f02a9cbd34"
down_revision: str | Sequence[str] | None = "5fb29c8a1d70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("login_pin_hash", sa.String(255), nullable=True))
    op.add_column("users", sa.Column("login_pin_failed_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("users", sa.Column("login_pin_locked_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("login_pin_set_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "login_pin_set_at")
    op.drop_column("users", "login_pin_locked_until")
    op.drop_column("users", "login_pin_failed_attempts")
    op.drop_column("users", "login_pin_hash")
