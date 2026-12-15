import uuid
import math
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin, require_super_admin
from app.bigisub.reconciliation import apply_confirmed_purchase_status, parse_provider_amount
from app.bigisub.service import BigisubService
from app.core.config import settings
from app.database.database import get_db
from app.models.admin import Admin
from app.models.bigisub_webhook_event import BigisubWebhookEvent
from app.models.bigisub_sale_reversal import BigisubSaleReversal
from app.models.commission import CommissionReversal, PurchaseCommission
from app.models.platform_wallet import PlatformTransaction
from app.models.transaction import Transaction
from app.models.bigisub_refund_obligation import BigisubRefundObligation
from app.models.worker_heartbeat import WorkerHeartbeat
from app.services.admin_audit import create_admin_audit_log
from app.schemas.admin_bigisub import (
    AdminBigisubStatusResponse,
    AdminBigisubWalletResponse,
)


router = APIRouter(
    prefix="/admin/bigisub",
    tags=["Admin Bigisub"],
)


def get_bigisub_service() -> BigisubService:
    return BigisubService()


def _build_wallet_response(data: dict) -> AdminBigisubWalletResponse:
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Bigisub wallet response does not contain valid data",
        )

    return AdminBigisubWalletResponse(
        id=data.get("id"),
        username=data.get("username"),
        email=data.get("email"),
        full_name=data.get("full_name"),
        balance=Decimal(str(data.get("balance", "0"))),
        pending_amount=Decimal(
            str(data.get("pending_amount", "0"))
        ),
        referal_balance=Decimal(
            str(data.get("referal_balance", "0"))
        ),
        user_type=data.get("user_type"),
        reserved_account_number=data.get(
            "reserved_account_number"
        ),
        bank_name=data.get("bank_name"),
        account_name=data.get("account_name"),
    )


def _provider_data_response(
    response: dict,
    default_message: str,
) -> dict:
    if not isinstance(response, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid response received from Bigisub",
        )

    if response.get("success") is False:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=response.get(
                "message",
                default_message,
            ),
        )

    return response


@router.get(
    "/wallet",
    response_model=AdminBigisubWalletResponse,
)
def admin_get_bigisub_wallet(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        response = service.get_wallet_balance()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    response = _provider_data_response(
        response,
        "Bigisub wallet request failed",
    )
    return _build_wallet_response(response.get("data"))


@router.post("/transactions/{transaction_id}/requery")
def requery_bigisub_purchase(
    transaction_id: str,
    request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
    service: BigisubService = Depends(get_bigisub_service),
):
    """Manually requery a saved pending transaction; never resubmit a purchase."""
    try:
        transaction_uuid = uuid.UUID(transaction_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="BigiSub transaction not found.") from exc
    row = db.scalar(select(Transaction).where(Transaction.id == transaction_uuid).with_for_update())
    if not row or row.provider != "bigisub" or row.status not in {"pending", "refund_pending"}:
        raise HTTPException(status_code=409, detail="Only a pending or refund-pending BigiSub purchase can be requeried.")
    if not settings.BIGISUB_RECONCILIATION_ENABLED:
        raise HTTPException(status_code=503, detail="BigiSub reconciliation is disabled by configuration.")
    if row.transaction_type not in {"airtime_purchase", "data_purchase", "electricity_purchase", "result_checker_purchase"}:
        raise HTTPException(status_code=409, detail="This purchase type is not supported by BigiSub status lookup.")
    if not row.provider_reference:
        metadata = dict(row.provider_metadata or {})
        metadata["bigisub_manual_review_required"] = True
        metadata["bigisub_manual_review_reason"] = "The purchase response contained no provider transaction identifier."
        row.provider_metadata = metadata
        db.commit()
        raise HTTPException(status_code=409, detail="No provider transaction ID was saved; this purchase requires manual review.")
    try:
        if row.transaction_type == "result_checker_purchase":
            provider_result = service.get_transaction_status(row.provider_reference)
        else:
            provider_result = service.requery_transaction_status(row.provider_reference)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=502, detail="BigiSub could not confirm the transaction status.") from exc
    data = provider_result.get("data") if isinstance(provider_result, dict) else None
    data = data if isinstance(data, dict) else {}
    if not isinstance(provider_result, dict) or provider_result.get("success") is not True:
        raise HTTPException(status_code=502, detail="BigiSub did not confirm a transaction status.")
    returned_reference = data.get("tranx_id") or data.get("transaction_id")
    if not returned_reference or returned_reference != row.provider_reference:
        raise HTTPException(status_code=409, detail="BigiSub returned a different or missing transaction reference.")
    service_expected = {
        "airtime_purchase": "airtime",
        "data_purchase": "data",
        "electricity_purchase": "electricity",
        "result_checker_purchase": "result_checker",
    }[row.transaction_type]
    returned_service = data.get("service_type") or data.get("service")
    if returned_service and str(returned_service).lower() != service_expected:
        raise HTTPException(status_code=409, detail="BigiSub returned a different service type.")
    returned_amount = data.get("amount")
    if returned_amount is not None:
        metadata = row.provider_metadata or {}
        expected_raw = metadata.get("bigisub_reconciliation_amount")
        if expected_raw is None and row.transaction_type == "data_purchase":
            expected_raw = metadata.get("data_pricing", {}).get("supplier_cost")
        try:
            if parse_provider_amount(returned_amount) != parse_provider_amount(expected_raw):
                raise HTTPException(status_code=409, detail="BigiSub transaction amount does not match the saved purchase.")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="BigiSub transaction amount could not be verified.") from exc
    final_status = str(data.get("new_status") or data.get("status") or "").strip().lower()
    if final_status in {"processing", "pending", "submitted", ""}:
        metadata = dict(row.provider_metadata or {})
        metadata["bigisub_last_requery_at"] = datetime.now(timezone.utc).isoformat()
        metadata["bigisub_requery_count"] = int(metadata.get("bigisub_requery_count", 0)) + 1
        row.provider_metadata = metadata
        create_admin_audit_log(db, admin, "BIGISUB_PURCHASE_REQUERY_PENDING", "transaction", str(row.id), "Provider confirms the purchase is still processing; no wallet or revenue change was made.", request, {"reference": row.reference, "provider_reference": row.provider_reference})
        db.commit()
        return {"success": True, "status": "pending", "reference": row.reference, "provider_reference": row.provider_reference}
    result = apply_confirmed_purchase_status(db, transaction_id=row.id, provider_reference=row.provider_reference, final_status=final_status, source="admin_requery")
    create_admin_audit_log(db, admin, "BIGISUB_PURCHASE_REQUERY_APPLIED", "transaction", str(row.id), "Applied provider-confirmed purchase status.", request, {"reference": row.reference, "provider_reference": row.provider_reference, "provider_status": final_status, "result": result})
    db.commit()
    return {"success": True, "status": result, "reference": row.reference, "provider_reference": row.provider_reference}


@router.get("/pending-transactions")
def list_pending_bigisub_transactions(
    search: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    filters = [Transaction.provider == "bigisub", Transaction.status.in_(["pending", "refund_pending"])]
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(or_(Transaction.reference.ilike(term), Transaction.provider_reference.ilike(term)))
    total = db.scalar(select(func.count(Transaction.id)).where(*filters)) or 0
    rows = db.scalars(
        select(Transaction).where(*filters)
        .order_by(Transaction.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    items = []
    for row in rows:
        metadata = row.provider_metadata or {}
        request_data = metadata.get("data_request") or {}
        phone = request_data.get("phone_number")
        meter = metadata.get("meter_no") or metadata.get("electricity_meter_no")
        recipient = phone or meter
        items.append({
            "id": str(row.id),
            "reference": row.reference,
            "provider_reference": row.provider_reference,
            "transaction_type": row.transaction_type,
            "amount": row.amount,
            "currency": row.currency,
            "status": row.status,
            "created_at": row.created_at,
            "recipient_hint": f"••••{str(recipient)[-4:]}" if recipient else None,
            "requery_count": int(metadata.get("bigisub_requery_count", 0) or 0),
            "manual_review_required": bool(metadata.get("bigisub_manual_review_required")),
            "manual_review_reason": metadata.get("bigisub_manual_review_reason"),
        })
    return {"items": items, "total": total, "page": page, "page_size": page_size, "total_pages": math.ceil(total / page_size) if total else 0}


@router.get("/reconciliation-history")
def list_bigisub_reconciliation_history(
    search: str | None = Query(None, max_length=100),
    transaction_status: str | None = Query(None, max_length=20),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    _admin: Admin = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Read-only BigiSub purchase/refund ledger view for authorized admins."""
    purchase_types = (
        "airtime_purchase", "data_purchase", "electricity_purchase", "result_checker_purchase"
    )
    filters = [Transaction.provider == "bigisub", Transaction.transaction_type.in_(purchase_types)]
    if transaction_status and transaction_status.lower() != "all":
        filters.append(Transaction.status == transaction_status.lower())
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(or_(Transaction.reference.ilike(term), Transaction.provider_reference.ilike(term)))
    total = db.scalar(select(func.count(Transaction.id)).where(*filters)) or 0
    purchases = db.scalars(
        select(Transaction).where(*filters)
        .order_by(Transaction.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    refund_refs = [f"{row.reference}-REFUND" for row in purchases]
    refunds = db.scalars(select(Transaction).where(Transaction.reference.in_(refund_refs))).all() if refund_refs else []
    refund_by_reference = {row.reference: row for row in refunds}
    commissions = db.scalars(select(PurchaseCommission).where(
        PurchaseCommission.source_transaction_id.in_([row.id for row in purchases])
    )).all() if purchases else []
    commission_by_transaction = {row.source_transaction_id: row for row in commissions}
    commission_reversals = db.scalars(select(CommissionReversal).where(
        CommissionReversal.refund_reference.in_(refund_refs)
    )).all() if refund_refs else []
    reversal_by_refund = {row.refund_reference: row for row in commission_reversals}
    sale_reversals = db.scalars(select(BigisubSaleReversal).where(
        BigisubSaleReversal.source_transaction_id.in_([row.id for row in purchases])
    )).all() if purchases else []
    sale_reversal_by_source = {row.source_transaction_id: row for row in sale_reversals}
    reversal_ledger_ids = [ledger_id for reversal in sale_reversals for ledger_id in (
        reversal.revenue_reversal_platform_transaction_id,
        reversal.cost_reversal_platform_transaction_id,
    ) if ledger_id]
    reversal_ledgers = db.scalars(select(PlatformTransaction).where(
        PlatformTransaction.id.in_(reversal_ledger_ids)
    )).all() if reversal_ledger_ids else []
    reversal_ledger_by_id = {row.id: row for row in reversal_ledgers}

    items = []
    for row in purchases:
        metadata = row.provider_metadata or {}
        snapshot = metadata.get("data_pricing") if isinstance(metadata.get("data_pricing"), dict) else {}
        refund = refund_by_reference.get(f"{row.reference}-REFUND")
        commission = commission_by_transaction.get(row.id)
        commission_reversal = reversal_by_refund.get(f"{row.reference}-REFUND")
        sale_reversal = sale_reversal_by_source.get(row.id)
        revenue_ledger = reversal_ledger_by_id.get(sale_reversal.revenue_reversal_platform_transaction_id) if sale_reversal else None
        cost_ledger = reversal_ledger_by_id.get(sale_reversal.cost_reversal_platform_transaction_id) if sale_reversal and sale_reversal.cost_reversal_platform_transaction_id else None
        items.append({
            "id": str(row.id), "reference": row.reference,
            "provider_reference": row.provider_reference,
            "transaction_type": row.transaction_type, "amount": row.amount,
            "currency": row.currency, "status": row.status,
            "created_at": row.created_at,
            "provider_cost": snapshot.get("supplier_cost", metadata.get("bigisub_reconciliation_amount")),
            "commission_amount": commission.commission_amount if commission else None,
            "commission_status": commission.status if commission else None,
            "reconciliation_attempts": int(metadata.get("bigisub_requery_count", 0) or 0),
            "last_verification_at": metadata.get("bigisub_last_requery_at"),
            "next_verification_at": metadata.get("bigisub_next_requery_at"),
            "manual_review_required": bool(metadata.get("bigisub_manual_review_required")),
            "manual_review_reason": metadata.get("bigisub_manual_review_reason"),
            "reconciliation_exception": metadata.get("bigisub_reconciliation_review"),
            "refund": ({
                "reference": refund.reference, "amount": refund.amount,
                "status": refund.status, "created_at": refund.created_at,
            } if refund else None),
            "commission_reversal_status": commission_reversal.status if commission_reversal else None,
            "platform_reversal": ({
                "provider_reversal_reference": sale_reversal.provider_reversal_reference,
                "created_at": sale_reversal.created_at,
                "revenue_amount": sale_reversal.revenue_amount,
                "cost_amount": sale_reversal.cost_amount,
                "revenue_ledger_reference": revenue_ledger.reference if revenue_ledger else None,
                "revenue_ledger_status": revenue_ledger.status if revenue_ledger else None,
                "cost_ledger_reference": cost_ledger.reference if cost_ledger else None,
                "cost_ledger_status": cost_ledger.status if cost_ledger else None,
            } if sale_reversal else None),
        })
    webhook_events = db.scalars(
        select(BigisubWebhookEvent)
        .where(BigisubWebhookEvent.status.in_(["review_required", "unmatched", "failed"]))
        .order_by(BigisubWebhookEvent.received_at.desc()).limit(100)
    ).all()
    return {
        "items": items, "total": total, "page": page, "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0,
        "webhook_exceptions": [{
            "event_id": event.event_id, "provider_reference": event.provider_reference,
            "request_reference": event.request_reference, "status": event.status,
            "received_at": event.received_at,
        } for event in webhook_events],
    }


@router.get("/refund-obligations")
def list_refund_obligations(
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    _admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db),
):
    total = db.scalar(select(func.count(BigisubRefundObligation.id))) or 0
    rows = db.scalars(select(BigisubRefundObligation)
        .order_by(BigisubRefundObligation.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)).all()
    sources = db.scalars(select(Transaction).where(Transaction.id.in_([row.source_transaction_id for row in rows]))).all() if rows else []
    source_by_id = {row.id: row for row in sources}
    return {
        "items": [{
            "id": str(row.id), "reference": row.reference,
            "source_reference": source_by_id[row.source_transaction_id].reference if row.source_transaction_id in source_by_id else None,
            "provider_reversal_reference": row.provider_reversal_reference,
            "amount": row.amount, "currency": row.currency, "status": row.status,
            "reason": row.reason, "resolution_evidence_reference": row.resolution_evidence_reference,
            "attempts": row.attempts, "last_attempt_at": row.last_attempt_at,
            "created_at": row.created_at,
        } for row in rows],
        "total": total, "page": page, "page_size": page_size,
        "total_pages": math.ceil(total / page_size) if total else 0,
        "available_platform_ledger_balance_is_not_verified_bank_cash": True,
    }


@router.get("/worker-health")
def get_bigisub_worker_health(
    _admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db),
):
    heartbeat = db.get(WorkerHeartbeat, "bigisub_reconciliation")
    return {
        "worker": "bigisub_reconciliation",
        "enabled": settings.BIGISUB_RECONCILIATION_ENABLED,
        "status": "disabled" if not settings.BIGISUB_RECONCILIATION_ENABLED else ("never_started" if not heartbeat else "running_or_recent"),
        "last_started_at": heartbeat.last_started_at if heartbeat else None,
        "last_succeeded_at": heartbeat.last_succeeded_at if heartbeat else None,
        "last_error_at": heartbeat.last_error_at if heartbeat else None,
        "last_error_type": heartbeat.last_error_type if heartbeat else None,
        "processed_count": heartbeat.processed_count if heartbeat else 0,
    }

@router.get(
    "/status",
    response_model=AdminBigisubStatusResponse,
)
def admin_get_bigisub_status(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        response = service.get_wallet_balance()
    except RuntimeError as exc:
        return AdminBigisubStatusResponse(
            provider="bigisub",
            status="unavailable",
            message=str(exc),
            wallet=AdminBigisubWalletResponse(
                id=0,
                username="",
                email="",
                full_name="",
                balance=Decimal("0"),
                pending_amount=Decimal("0"),
                referal_balance=Decimal("0"),
                user_type="",
            ),
        )

    if not isinstance(response, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid response received from Bigisub",
        )

    if response.get("success") is False:
        return AdminBigisubStatusResponse(
            provider="bigisub",
            status="unavailable",
            message=response.get(
                "message",
                "Bigisub provider request failed",
            ),
            wallet=AdminBigisubWalletResponse(
                id=0,
                username="",
                email="",
                full_name="",
                balance=Decimal("0"),
                pending_amount=Decimal("0"),
                referal_balance=Decimal("0"),
                user_type="",
            ),
        )

    wallet = _build_wallet_response(response.get("data"))

    return AdminBigisubStatusResponse(
        provider="bigisub",
        status="connected",
        message=response.get(
            "message",
            "Bigisub provider is connected",
        ),
        wallet=wallet,
    )


@router.get("/data/plans")
def admin_get_data_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_data_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/cable/plans")
def admin_get_cable_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_cable_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/recharge-pin/plans")
def admin_get_recharge_pin_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_recharge_pin_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/result-checker/prices")
def admin_get_result_checker_prices(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_result_checker_prices()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/smile/plans")
def admin_get_smile_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_smile_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/betting/billers")
def admin_get_betting_billers(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_betting_billers()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
