import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class TransactionPinResetChallenge(Base):
    """Short lived, purpose-specific transaction PIN recovery audit record."""

    __tablename__ = "transaction_pin_reset_challenges"
    __table_args__ = (
        Index("ix_pin_reset_user_created", "user_id", "created_at"),
        Index("ix_pin_reset_ip_created", "request_ip", "created_at"),
        Index("ix_pin_reset_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    purpose: Mapped[str] = mapped_column(String(40), nullable=False, default="transaction_pin_reset", server_default="transaction_pin_reset")
    otp_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    authorization_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    verification_method: Mapped[str] = mapped_column(String(20), nullable=False, default="email", server_default="email")
    destination_masked: Mapped[str] = mapped_column(String(255), nullable=False)
    request_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    authorization_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
