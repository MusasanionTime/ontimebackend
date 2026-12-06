
"""add password reset otp security fields

Revision ID: 2d847e7590c1
Revises: b6d40ce79d12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "2d847e7590c1"
down_revision: str | Sequence[str] | None = "b6d40ce79d12"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "password_reset_tokens",
        sa.Column(
            "attempt_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )

    op.add_column(
        "password_reset_tokens",
        sa.Column(
            "last_sent_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.add_column(
        "password_reset_tokens",
        sa.Column(
            "verified_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("password_reset_tokens", "verified_at")
    op.drop_column("password_reset_tokens", "last_sent_at")
    op.drop_column("password_reset_tokens", "attempt_count")
