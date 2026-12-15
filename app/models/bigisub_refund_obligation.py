import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Index, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class BigisubRefundObligation(Base):
    """Durable customer refund liability awaiting a verified funding source."""

    __tablename__ = "bigisub_refund_obligations"
    __table_args__ = (
        UniqueConstraint("source_transaction_id", name="uq_bigisub_refund_obligation_source"),
        UniqueConstraint("reference", name="uq_bigisub_refund_obligation_reference"),
        Index("ix_bigisub_refund_obligations_status_created", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_transaction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False)
    reference: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_reversal_reference: Mapped[str] = mapped_column(String(150), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="NGN")
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="awaiting_funding", server_default="awaiting_funding")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    resolution_evidence_reference: Mapped[str | None] = mapped_column(String(150), nullable=True)
    attempts: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
