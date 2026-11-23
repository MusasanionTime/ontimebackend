import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class DataPlanPrice(Base):
    """Admin-approved BigiSub plan price and last observed supplier catalogue cost."""

    __tablename__ = "data_plan_prices"
    __table_args__ = (
        UniqueConstraint("provider", "network_id", "plan_id", name="uq_data_plan_provider_network_plan"),
        CheckConstraint("approved_supplier_cost >= 0", name="ck_data_plan_supplier_cost_nonnegative"),
        CheckConstraint("observed_supplier_cost >= 0", name="ck_data_plan_observed_cost_nonnegative"),
        CheckConstraint("selling_price IS NULL OR selling_price > 0", name="ck_data_plan_selling_price_positive"),
        CheckConstraint("selling_price IS NULL OR selling_price >= approved_supplier_cost", name="ck_data_plan_nonnegative_margin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(40), nullable=False, default="bigisub", server_default="bigisub")
    network_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    plan_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    network_name: Mapped[str] = mapped_column(String(100), nullable=False)
    plan_name: Mapped[str] = mapped_column(String(200), nullable=False)
    plan_volume: Mapped[str | None] = mapped_column(String(80), nullable=True)
    validity: Mapped[str | None] = mapped_column(String(100), nullable=True)
    supplier_disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    approved_supplier_cost: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    observed_supplier_cost: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    selling_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 2), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false", index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admins.id", ondelete="SET NULL"), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class DataPlanPriceHistory(Base):
    __tablename__ = "data_plan_price_history"
    __table_args__ = (
        UniqueConstraint("data_plan_price_id", "revision", name="uq_data_plan_price_history_revision"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    data_plan_price_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("data_plan_prices.id", ondelete="RESTRICT"), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    supplier_cost: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    selling_price: Mapped[Decimal | None] = mapped_column(Numeric(20, 2), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    changed_by_admin_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("admins.id", ondelete="RESTRICT"), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class DataSaleAccounting(Base):
    """Immutable revenue/cost snapshot for one provider-confirmed data purchase."""

    __tablename__ = "data_sale_accounting"
    __table_args__ = (
        UniqueConstraint("source_transaction_id", name="uq_data_sale_source_transaction"),
        UniqueConstraint("reference", name="uq_data_sale_reference"),
        CheckConstraint("selling_price > 0", name="ck_data_sale_selling_price_positive"),
        CheckConstraint("supplier_cost >= 0", name="ck_data_sale_supplier_cost_nonnegative"),
        CheckConstraint("applicable_fees >= 0", name="ck_data_sale_fees_nonnegative"),
        CheckConstraint("gross_profit >= 0", name="ck_data_sale_gross_profit_nonnegative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_transaction_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False, index=True)
    data_plan_price_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("data_plan_prices.id", ondelete="SET NULL"), nullable=True, index=True)
    revenue_ledger_transaction_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platform_transactions.id", ondelete="RESTRICT"), nullable=False, unique=True)
    supplier_cost_ledger_transaction_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("platform_transactions.id", ondelete="RESTRICT"), nullable=True, unique=True)
    reference: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    provider_reference: Mapped[str | None] = mapped_column(String(150), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    network_id: Mapped[int] = mapped_column(Integer, nullable=False)
    plan_id: Mapped[int] = mapped_column(Integer, nullable=False)
    supplier_cost: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    selling_price: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    applicable_fees: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    gross_profit: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="NGN", server_default="NGN")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
