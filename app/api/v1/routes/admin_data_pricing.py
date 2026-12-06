import math
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin, require_super_admin
from app.bigisub.reconciliation import apply_confirmed_data_status, parse_provider_amount
from app.bigisub.service import BigisubService
from app.data_pricing.service import append_price_history, extract_data_plans, money
from app.database.database import get_db
from app.models.admin import Admin
from app.models.data_pricing import DataPlanPrice, DataPlanPriceHistory, DataSaleAccounting
from app.models.transaction import Transaction
from app.models.wallet import Wallet
from app.schemas.data_pricing import (
    DataPlanPriceHistoryItem,
    DataPlanPriceItem,
    DataPlanPricePage,
    DataPlanPriceUpdate,
    DataSalesReport,
)
from app.services.admin_audit import create_admin_audit_log


router = APIRouter(prefix="/admin/data-pricing", tags=["Admin Data Pricing and Revenue"])


def _plan_view(row: DataPlanPrice) -> dict:
    return {
        "id": row.id,
        "provider": row.provider,
        "network_id": row.network_id,
        "plan_id": row.plan_id,
        "network_name": row.network_name,
        "plan_name": row.plan_name,
        "plan_volume": row.plan_volume,
        "validity": row.validity,
        "approved_supplier_cost": row.approved_supplier_cost,
        "observed_supplier_cost": row.observed_supplier_cost,
        "selling_price": row.selling_price,
        "is_active": row.is_active,
        "supplier_disabled": row.supplier_disabled,
        "revision": row.revision,
        "last_synced_at": row.last_synced_at,
        "updated_at": row.updated_at,
        "margin": (row.selling_price - row.approved_supplier_cost) if row.selling_price is not None else None,
    }


@router.get("/plans", response_model=DataPlanPricePage)
def list_data_plan_prices(
    search: str | None = None,
    network_id: int | None = Query(None, ge=1),
    active: bool | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    filters = []
    if network_id is not None:
        filters.append(DataPlanPrice.network_id == network_id)
    if active is not None:
        filters.append(DataPlanPrice.is_active == active)
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(or_(DataPlanPrice.network_name.ilike(term), DataPlanPrice.plan_name.ilike(term), DataPlanPrice.plan_volume.ilike(term)))
    total = db.scalar(select(func.count(DataPlanPrice.id)).where(*filters)) or 0
    rows = db.scalars(
        select(DataPlanPrice).where(*filters)
        .order_by(DataPlanPrice.network_name, DataPlanPrice.plan_name, DataPlanPrice.plan_id)
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    return {"items": [_plan_view(row) for row in rows], "total": total, "page": page, "page_size": page_size, "total_pages": math.ceil(total / page_size) if total else 0}


@router.post("/catalog/sync", status_code=status.HTTP_200_OK)
def sync_data_catalogue(
    request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
    service: BigisubService = Depends(BigisubService),
):
    """Import observed BigiSub costs. Existing approved prices are never overwritten."""
    try:
        plans = extract_data_plans(service.get_data_plans())
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Unable to read the current BigiSub data catalogue.") from exc
    now = datetime.now(timezone.utc)
    created = observed = 0
    try:
        for item in plans:
            row = db.scalar(
                select(DataPlanPrice).where(
                    DataPlanPrice.provider == "bigisub",
                    DataPlanPrice.network_id == item["network_id"],
                    DataPlanPrice.plan_id == item["plan_id"],
                ).with_for_update()
            )
            if row is None:
                row = DataPlanPrice(
                    id=uuid.uuid4(), provider="bigisub", network_id=item["network_id"], plan_id=item["plan_id"],
                    network_name=item["network_name"], plan_name=item["plan_name"], plan_volume=item["plan_volume"],
                    validity=item["validity"], supplier_disabled=item["provider_disabled"],
                    approved_supplier_cost=item["supplier_cost"], observed_supplier_cost=item["supplier_cost"],
                    selling_price=None, is_active=False, revision=0, last_synced_at=now,
                )
                db.add(row)
                created += 1
                continue
            changed = row.observed_supplier_cost != item["supplier_cost"] or row.supplier_disabled != item["provider_disabled"]
            if changed:
                observed += 1
            row.network_name = item["network_name"]
            row.plan_name = item["plan_name"]
            row.plan_volume = item["plan_volume"]
            row.validity = item["validity"]
            row.observed_supplier_cost = item["supplier_cost"]
            row.supplier_disabled = item["provider_disabled"]
            row.last_synced_at = now
        create_admin_audit_log(
            db, admin, "BIGISUB_DATA_CATALOG_SYNCED", "data_plan_catalogue", None,
            "Imported observed BigiSub data catalogue costs without changing approved selling prices.", request,
            {"provider_plan_count": len(plans), "new_plans": created, "observed_cost_changes": observed},
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="Unable to save the BigiSub data catalogue.") from exc
    return {"count": len(plans), "new_plans": created, "observed_cost_changes": observed, "message": "Observed costs refreshed; selling prices were not changed."}


@router.put("/plans/{network_id}/{plan_id}", response_model=DataPlanPriceItem)
def update_data_plan_price(
    network_id: int,
    plan_id: int,
    payload: DataPlanPriceUpdate,
    request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    row = db.scalar(
        select(DataPlanPrice).where(
            DataPlanPrice.provider == "bigisub",
            DataPlanPrice.network_id == network_id,
            DataPlanPrice.plan_id == plan_id,
        ).with_for_update()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Sync the BigiSub catalogue before configuring this plan.")
    try:
        selling_price = money(payload.selling_price, allow_zero=False)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Selling price must be a positive NGN amount with at most two decimal places.") from exc
    approved_cost = row.approved_supplier_cost
    if payload.accept_observed_supplier_cost:
        approved_cost = row.observed_supplier_cost
    if payload.is_active and row.supplier_disabled:
        raise HTTPException(status_code=409, detail="BigiSub currently marks this plan as disabled.")
    if payload.is_active and row.observed_supplier_cost != row.approved_supplier_cost and not payload.accept_observed_supplier_cost:
        raise HTTPException(status_code=409, detail="BigiSub supplier cost changed. Review and explicitly accept the observed cost before activating this plan.")
    if selling_price < approved_cost:
        raise HTTPException(status_code=422, detail="Selling price cannot be below the approved supplier cost; negative margin is not allowed.")
    old = {"selling_price": str(row.selling_price) if row.selling_price is not None else None, "supplier_cost": str(row.approved_supplier_cost), "is_active": row.is_active}
    row.approved_supplier_cost = approved_cost
    row.selling_price = selling_price
    row.is_active = payload.is_active
    row.updated_by_admin_id = admin.id
    try:
        append_price_history(db, row, admin_id=admin.id, reason=payload.reason.strip())
        create_admin_audit_log(
            db, admin, "DATA_PLAN_PRICE_UPDATED", "data_plan_price", str(row.id),
            "Data plan selling price and availability changed.", request,
            {"reason": payload.reason.strip(), "old_values": old, "new_values": {"selling_price": str(selling_price), "supplier_cost": str(approved_cost), "is_active": payload.is_active}, "revision": row.revision},
        )
        db.commit()
        db.refresh(row)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Price revision conflicted with another update.") from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Unable to save data plan price.") from exc
    return _plan_view(row)


@router.get("/plans/{network_id}/{plan_id}/history", response_model=list[DataPlanPriceHistoryItem])
def list_data_plan_price_history(
    network_id: int,
    plan_id: int,
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    row = db.scalar(select(DataPlanPrice.id).where(DataPlanPrice.provider == "bigisub", DataPlanPrice.network_id == network_id, DataPlanPrice.plan_id == plan_id))
    if not row:
        raise HTTPException(status_code=404, detail="Data plan not found.")
    return list(db.scalars(select(DataPlanPriceHistory).where(DataPlanPriceHistory.data_plan_price_id == row).order_by(DataPlanPriceHistory.revision.desc())).all())


@router.get("/revenue", response_model=DataSalesReport)
def data_sales_report(
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    filters = []
    if date_from:
        filters.append(DataSaleAccounting.created_at >= date_from)
    if date_to:
        filters.append(DataSaleAccounting.created_at <= date_to)
    aggregates = db.execute(select(
        func.count(DataSaleAccounting.id),
        func.coalesce(func.sum(DataSaleAccounting.selling_price), 0),
        func.coalesce(func.sum(DataSaleAccounting.supplier_cost), 0),
        func.coalesce(func.sum(DataSaleAccounting.applicable_fees), 0),
        func.coalesce(func.sum(DataSaleAccounting.gross_profit), 0),
    ).where(*filters)).one()
    rows = db.scalars(select(DataSaleAccounting).where(*filters).order_by(DataSaleAccounting.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    total = int(aggregates[0] or 0)
    return {"total": total, "revenue": aggregates[1], "supplier_cost": aggregates[2], "applicable_fees": aggregates[3], "gross_profit": aggregates[4], "items": rows, "page": page, "page_size": page_size, "total_pages": math.ceil(total / page_size) if total else 0}


@router.get("/pending-transactions")
def pending_data_transactions(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    filters = [
        Transaction.provider == "bigisub",
        Transaction.transaction_type == "data_purchase",
        Transaction.status == "pending",
    ]
    total = int(db.scalar(select(func.count(Transaction.id)).where(*filters)) or 0)
    rows = db.scalars(
        select(Transaction).where(*filters)
        .order_by(Transaction.created_at.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return {
        "items": [
            {
                "id": row.id,
                "reference": row.reference,
                "provider_reference": row.provider_reference,
                "amount": row.amount,
                "currency": row.currency,
                "status": row.status,
                "created_at": row.created_at,
                "reconciliation_review": (row.provider_metadata or {}).get("bigisub_reconciliation_review"),
            }
            for row in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0,
    }


@router.post("/transactions/{transaction_id}/requery")
def requery_pending_data_transaction(
    transaction_id: uuid.UUID,
    request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
    service: BigisubService = Depends(BigisubService),
):
    """Requery a pending BigiSub transaction; never retries the purchase."""
    row = db.scalar(
        select(Transaction).where(Transaction.id == transaction_id).with_for_update()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Data purchase was not found.")
    if row.provider != "bigisub" or row.transaction_type != "data_purchase":
        raise HTTPException(status_code=409, detail="Only BigiSub data purchases can be reconciled here.")
    if row.status != "pending":
        raise HTTPException(status_code=409, detail="Only pending data purchases can be requeried.")
    if not row.provider_reference:
        raise HTTPException(status_code=409, detail="This purchase has no provider transaction ID to requery.")

    now = datetime.now(timezone.utc)
    metadata = dict(row.provider_metadata or {})
    previous_attempt = metadata.get("bigisub_last_requery_at")
    if isinstance(previous_attempt, str):
        try:
            last_attempt = datetime.fromisoformat(previous_attempt)
        except ValueError:
            last_attempt = None
        if last_attempt is not None and (now - last_attempt).total_seconds() < 30:
            raise HTTPException(status_code=429, detail="Wait at least 30 seconds before requerying this transaction.")
    metadata["bigisub_last_requery_at"] = now.isoformat()
    metadata["bigisub_requery_count"] = int(metadata.get("bigisub_requery_count", 0)) + 1
    row.provider_metadata = metadata
    create_admin_audit_log(
        db, admin, "BIGISUB_DATA_REQUERY_STARTED", "data_purchase", str(row.id),
        "Super admin requested a provider status requery.", request,
        {"reference": row.reference, "provider_reference": row.provider_reference, "attempt": metadata["bigisub_requery_count"]},
    )
    db.commit()

    try:
        provider_result = service.requery_transaction_status(row.provider_reference)
    except Exception as exc:
        create_admin_audit_log(
            db, admin, "BIGISUB_DATA_REQUERY_UNCERTAIN", "data_purchase", str(row.id),
            "Provider requery failed or returned an uncertain result; purchase remains pending.", request,
            {"reference": row.reference, "provider_reference": row.provider_reference},
        )
        db.commit()
        raise HTTPException(status_code=502, detail="BigiSub status requery could not be confirmed.") from exc

    data = provider_result.get("data") if isinstance(provider_result, dict) else None
    data = data if isinstance(data, dict) else {}
    if not isinstance(provider_result, dict) or provider_result.get("success") is not True:
        raise HTTPException(status_code=502, detail="BigiSub did not confirm a transaction status.")
    returned_reference = data.get("tranx_id")
    if returned_reference is not None and returned_reference != row.provider_reference:
        raise HTTPException(status_code=409, detail="BigiSub returned a different transaction reference.")
    returned_service = data.get("service_type")
    if returned_service is not None and str(returned_service).lower() != "data":
        raise HTTPException(status_code=409, detail="BigiSub returned a different service type.")
    returned_amount = data.get("amount")
    if returned_amount is not None:
        try:
            expected_amount = parse_provider_amount((row.provider_metadata or {}).get("data_pricing", {}).get("supplier_cost"))
            provider_amount = parse_provider_amount(returned_amount)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="BigiSub returned an invalid transaction amount.") from exc
        if provider_amount != expected_amount:
            raise HTTPException(status_code=409, detail="BigiSub transaction amount does not match the saved supplier cost.")

    final_status = str(data.get("new_status") or data.get("status") or "").strip().lower()
    if final_status in {"processing", "pending", "submitted", ""}:
        create_admin_audit_log(
            db, admin, "BIGISUB_DATA_REQUERY_PENDING", "data_purchase", str(row.id),
            "BigiSub confirms the purchase is still processing; no wallet or revenue change was made.", request,
            {"reference": row.reference, "provider_reference": row.provider_reference, "provider_status": final_status or "unknown"},
        )
        db.commit()
        return {"success": True, "status": "pending", "reference": row.reference, "provider_reference": row.provider_reference}
    if final_status not in {"successful", "success", "completed", "failed", "failure", "rejected", "declined"}:
        raise HTTPException(status_code=502, detail="BigiSub returned an unrecognized transaction status.")

    result = apply_confirmed_data_status(
        db,
        transaction_id=row.id,
        provider_reference=row.provider_reference,
        final_status=final_status,
        source="admin_requery",
    )
    create_admin_audit_log(
        db, admin, "BIGISUB_DATA_REQUERY_APPLIED", "data_purchase", str(row.id),
        "Applied provider-confirmed BigiSub transaction status.", request,
        {"reference": row.reference, "provider_reference": row.provider_reference, "provider_status": final_status, "result": result},
    )
    db.commit()
    return {"success": True, "status": "successful" if result in {"processed_success", "already_final"} and final_status in {"successful", "success", "completed"} else "failed" if result == "processed_failure" else result, "reference": row.reference, "provider_reference": row.provider_reference}


@router.get("/wallet-flows/summary")
def customer_wallet_flows_summary(
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Read-only internal totals; accounting ledgers are not verified bank cash."""
    def total(transaction_type: str, status_value: str, direction: str) -> Decimal:
        value = db.scalar(select(func.coalesce(func.sum(Transaction.amount), 0)).where(
            Transaction.transaction_type == transaction_type,
            Transaction.status == status_value,
            Transaction.direction == direction,
            Transaction.currency == "NGN",
        ))
        return Decimal(str(value or 0)).quantize(Decimal("0.01"))

    wallet_balances = Decimal(str(db.scalar(select(func.coalesce(func.sum(Wallet.balance), 0)).where(Wallet.currency == "NGN")) or 0)).quantize(Decimal("0.01"))
    pending_withdrawals = total("withdrawal", "pending", "debit")
    purchase_types = ("airtime_purchase", "data_purchase", "electricity_purchase", "result_checker_purchase")
    refund_types = ("airtime_purchase_refund", "data_purchase_refund", "electricity_purchase_refund", "result_checker_refund", "result_checker_purchase_refund")
    pending_purchase_query = select(func.count(Transaction.id), func.coalesce(func.sum(Transaction.amount), 0)).where(
        Transaction.transaction_type.in_(purchase_types), Transaction.status == "pending",
        Transaction.direction == "debit", Transaction.currency == "NGN",
    )
    pending_purchase_count, pending_purchase_amount = db.execute(pending_purchase_query).one()
    completed_purchase_total = db.scalar(select(func.coalesce(func.sum(Transaction.amount), 0)).where(
        Transaction.transaction_type.in_(purchase_types), Transaction.status == "completed",
        Transaction.direction == "debit", Transaction.currency == "NGN",
    ))
    completed_refunds = db.scalar(select(func.coalesce(func.sum(Transaction.amount), 0)).where(
        Transaction.transaction_type.in_(refund_types), Transaction.status == "completed",
        Transaction.direction == "credit", Transaction.currency == "NGN",
    ))
    referral_rewards = db.scalar(select(func.coalesce(func.sum(Transaction.amount), 0)).where(
        Transaction.transaction_type == "referral_bonus", Transaction.status == "completed",
        Transaction.direction == "credit", Transaction.currency == "NGN",
    ))
    confirmed_data_gross_profit = db.scalar(select(func.coalesce(func.sum(DataSaleAccounting.gross_profit), 0)).where(
        DataSaleAccounting.currency == "NGN",
    ))
    return {
        "customer_deposits_credited": total("deposit", "completed", "credit"),
        "customer_deposits_pending": total("deposit", "pending", "credit"),
        "customer_withdrawals_completed": total("withdrawal", "completed", "debit"),
        "customer_withdrawals_pending": pending_withdrawals,
        "customer_wallet_liabilities": wallet_balances + pending_withdrawals,
        "wallet_balances": wallet_balances,
        "pending_purchase_count": int(pending_purchase_count or 0),
        "pending_purchase_amount": Decimal(str(pending_purchase_amount or 0)).quantize(Decimal("0.01")),
        "successful_purchase_total": Decimal(str(completed_purchase_total or 0)).quantize(Decimal("0.01")),
        "customer_refunds_total": Decimal(str(completed_refunds or 0)).quantize(Decimal("0.01")),
        "confirmed_data_gross_profit": Decimal(str(confirmed_data_gross_profit or 0)).quantize(Decimal("0.01")),
        "referral_rewards_total": Decimal(str(referral_rewards or 0)).quantize(Decimal("0.01")),
        "provider_float": None,
        "provider_float_status": "not_tracked",
        "pending_settlements": None,
        "pending_settlements_status": "not_tracked",
        "provider_funding_history_status": "not_tracked",
        "withdrawable_bank_cash": None,
        "withdrawable_bank_cash_status": "unverified",
        "currency": "NGN",
        "note": "Liabilities include NGN customer wallet balances plus reserved pending withdrawals. Data gross profit is only the recorded data accounting scope. Provider float, settlement, funding history, and withdrawable bank cash are not tracked or verified.",
    }


@router.get("/wallet-flows")
def list_customer_wallet_flows(
    transaction_type: str | None = Query(None, pattern="^(deposit|withdrawal)$"),
    status_filter: str | None = Query(None, alias="status", max_length=30),
    search: str | None = Query(None, max_length=100),
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    filters = [Transaction.transaction_type.in_(("deposit", "withdrawal"))]
    if transaction_type:
        filters.append(Transaction.transaction_type == transaction_type)
    if status_filter:
        filters.append(Transaction.status == status_filter)
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(or_(Transaction.reference.ilike(term), Transaction.provider_reference.ilike(term)))
    if date_from:
        filters.append(Transaction.created_at >= date_from)
    if date_to:
        filters.append(Transaction.created_at <= date_to)
    total = int(db.scalar(select(func.count(Transaction.id)).where(*filters)) or 0)
    rows = db.scalars(select(Transaction).where(*filters).order_by(Transaction.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": [{
            "id": row.id, "reference": row.reference, "transaction_type": row.transaction_type,
            "direction": row.direction, "amount": row.amount, "currency": row.currency,
            "status": row.status, "provider": row.provider, "provider_reference": row.provider_reference,
            "description": row.description, "created_at": row.created_at,
        } for row in rows],
        "total": total, "page": page, "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0,
    }
