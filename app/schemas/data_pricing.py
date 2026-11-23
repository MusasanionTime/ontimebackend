from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


class DataPlanPriceUpdate(BaseModel):
    selling_price: Decimal = Field(gt=0, max_digits=20, decimal_places=2)
    is_active: bool
    accept_observed_supplier_cost: bool = False
    reason: str = Field(min_length=5, max_length=500)


class DataPlanPriceItem(BaseModel):
    id: UUID
    provider: str
    network_id: int
    plan_id: int
    network_name: str
    plan_name: str
    plan_volume: str | None
    validity: str | None
    approved_supplier_cost: Decimal
    observed_supplier_cost: Decimal
    selling_price: Decimal | None
    is_active: bool
    supplier_disabled: bool
    revision: int
    last_synced_at: datetime | None
    updated_at: datetime
    margin: Decimal | None = None


class DataPlanPricePage(BaseModel):
    items: list[DataPlanPriceItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class DataPlanPriceHistoryItem(BaseModel):
    id: UUID
    revision: int
    supplier_cost: Decimal
    selling_price: Decimal | None
    is_active: bool
    changed_by_admin_id: UUID
    reason: str
    created_at: datetime

    model_config = {"from_attributes": True}


class DataSaleAccountingItem(BaseModel):
    id: UUID
    source_transaction_id: UUID
    reference: str
    provider_reference: str | None
    provider: str
    network_id: int
    plan_id: int
    supplier_cost: Decimal
    selling_price: Decimal
    applicable_fees: Decimal
    gross_profit: Decimal
    currency: str
    created_at: datetime

    model_config = {"from_attributes": True}


class DataSalesReport(BaseModel):
    total: int
    revenue: Decimal
    supplier_cost: Decimal
    applicable_fees: Decimal
    gross_profit: Decimal
    items: list[DataSaleAccountingItem]
    page: int
    page_size: int
    total_pages: int
