import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Numeric, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class BigisubSaleReversal(Base):
    """Immutable links for the platform-ledger reversals of a confirmed data sale."""

    __tablename__ = "bigisub_sale_reversals"
    __table_args__ = (
        UniqueConstraint("source_transaction_id", name="uq_bigisub_sale_reversal_source"),
        UniqueConstraint("provider_reversal_reference", name="uq_bigisub_sale_reversal_provider_ref"),
        UniqueConstraint("revenue_reversal_platform_transaction_id", name="uq_bigisub_sale_reversal_revenue_ledger"),
        UniqueConstraint("cost_reversal_platform_transaction_id", name="uq_bigisub_sale_reversal_cost_ledger"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_transaction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False)
    provider_reversal_reference: Mapped[str] = mapped_column(String(150), nullable=False)
    revenue_reversal_platform_transaction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("platform_transactions.id", ondelete="RESTRICT"), nullable=False)
    cost_reversal_platform_transaction_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("platform_transactions.id", ondelete="RESTRICT"), nullable=True)
    revenue_amount: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    cost_amount: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
