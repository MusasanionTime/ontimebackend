from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.bigisub.reconciliation import (
    apply_confirmed_purchase_status,
    parse_provider_amount,
    verify_bigisub_signature,
)
from app.core.config import settings
from app.database.database import get_db
from app.models.bigisub_webhook_event import BigisubWebhookEvent
from app.models.transaction import Transaction


router = APIRouter(prefix="/webhooks/bigisub", tags=["BigiSub Webhooks"])

SERVICE_TRANSACTION_TYPES = {
    "data": "data_purchase",
    "airtime": "airtime_purchase",
    "electricity": "electricity_purchase",
    "result_checker": "result_checker_purchase",
}


def _event_payload(raw_body: bytes) -> dict:
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook JSON.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid webhook payload.")
    return payload


@router.post("/settled")
async def bigisub_settled_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """Verify and idempotently apply BigiSub's signed transaction.settled event."""
    secret = settings.BIGISUB_WEBHOOK_SECRET.strip()
    if not secret:
        raise HTTPException(status_code=503, detail="BigiSub webhook verification is not configured.")

    raw_body = await request.body()
    timestamp = request.headers.get("X-Timestamp", "")
    signature = request.headers.get("X-Signature", "")
    if not verify_bigisub_signature(
        secret=secret,
        raw_body=raw_body,
        timestamp=timestamp,
        signature=signature,
    ):
        raise HTTPException(status_code=401, detail="Invalid BigiSub webhook signature.")

    payload = _event_payload(raw_body)
    event_id = payload.get("event_id")
    event_type = payload.get("event")
    header_event_type = request.headers.get("X-RIF-Event", "")
    idempotency_key = request.headers.get("Idempotency-Key", "")
    if (
        not isinstance(event_id, str)
        or not event_id
        or len(event_id) > 150
        or event_type != header_event_type
        or idempotency_key != event_id
        or str(payload.get("source", "")).lower() != "bigisub"
    ):
        raise HTTPException(status_code=400, detail="BigiSub webhook headers or event identity did not match.")

    # Dashboard test deliveries are signed but are expressly non-financial.
    if payload.get("test") is True:
        return {"success": True, "status": "test_event_ignored"}

    existing = db.scalar(
        select(BigisubWebhookEvent)
        .where(BigisubWebhookEvent.event_id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if existing and existing.status not in {"received", "unmatched"}:
        return {"success": True, "status": "duplicate_ignored"}

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    provider_reference = data.get("reference")
    request_reference = data.get("request_id")
    final_status = str(data.get("status", "")).strip().lower()
    service_name = str(data.get("service", "")).strip().lower()
    amount_value = data.get("amount")
    occurred_raw = payload.get("occurred_at")
    try:
        occurred_at = datetime.fromisoformat(str(occurred_raw).replace("Z", "+00:00"))
        if occurred_at.tzinfo is None:
            raise ValueError("timezone required")
        occurred_at = occurred_at.astimezone(timezone.utc)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="BigiSub event time is invalid.") from None
    safe_metadata = {
        "service": service_name[:40],
        "channel": str(data.get("channel", ""))[:40],
        "source": "bigisub",
        "occurred_at": occurred_at.isoformat(),
    }

    if event_type != "transaction.settled":
        event = existing or BigisubWebhookEvent(
            id=uuid.uuid4(), event_id=event_id, event_type=str(event_type)[:80], status="ignored"
        )
        event.status = "ignored"
        event.safe_metadata = safe_metadata
        event.processed_at = datetime.now(timezone.utc)
        db.add(event)
        db.commit()
        return {"success": True, "status": "unsupported_event_ignored"}

    if not isinstance(provider_reference, str) or not provider_reference or len(provider_reference) > 150:
        raise HTTPException(status_code=400, detail="BigiSub event is missing its transaction reference.")
    if request_reference is not None and not isinstance(request_reference, str):
        raise HTTPException(status_code=400, detail="BigiSub request reference is invalid.")
    try:
        amount = parse_provider_amount(amount_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="BigiSub event amount is invalid.") from exc

    transaction_type = SERVICE_TRANSACTION_TYPES.get(service_name)
    transaction = db.scalar(
        select(Transaction)
        .where(
            Transaction.provider == "bigisub",
            Transaction.provider_reference == provider_reference,
            Transaction.transaction_type == transaction_type,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ) if transaction_type else None
    if transaction is None:
        if existing is None:
            existing = BigisubWebhookEvent(
                id=uuid.uuid4(), event_id=event_id, event_type=event_type, status="unmatched"
            )
        existing.provider_reference = provider_reference
        existing.request_reference = request_reference
        existing.final_status = final_status[:30]
        existing.amount = amount
        existing.safe_metadata = safe_metadata
        existing.status = "unmatched"
        db.add(existing)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return {"success": True, "status": "duplicate_ignored"}
        return Response(
            content=json.dumps({"success": True, "status": "unmatched_for_reconciliation"}),
            status_code=status.HTTP_202_ACCEPTED,
            media_type="application/json",
        )

    if request_reference and request_reference != transaction.reference:
        status_value = "reference_mismatch"
    elif transaction.provider_reference != provider_reference:
        status_value = "reference_mismatch"
    else:
        metadata = transaction.provider_metadata or {}
        expected_cost = metadata.get("bigisub_reconciliation_amount")
        if expected_cost is None and service_name == "data":
            expected_cost = metadata.get("data_pricing", {}).get("supplier_cost")
        if expected_cost is None and service_name == "airtime":
            expected_cost = transaction.amount
        try:
            expected_amount = parse_provider_amount(expected_cost)
        except ValueError:
            expected_amount = Decimal("-1.00")
        status_value = "amount_mismatch" if amount != expected_amount else "received"
        if service_name not in SERVICE_TRANSACTION_TYPES:
            status_value = "service_not_automated"

    event = existing or BigisubWebhookEvent(
        id=uuid.uuid4(), event_id=event_id, event_type=event_type, status=status_value
    )
    event.provider_reference = provider_reference
    event.request_reference = request_reference
    event.transaction_id = transaction.id
    event.final_status = final_status[:30]
    event.amount = amount
    event.safe_metadata = safe_metadata
    event.status = status_value
    db.add(event)

    if status_value != "received":
        event.processed_at = datetime.now(timezone.utc)
        db.commit()
        return Response(
            content=json.dumps({"success": True, "status": "review_required"}),
            status_code=status.HTTP_202_ACCEPTED,
            media_type="application/json",
        )

    transaction_metadata = dict(transaction.provider_metadata or {})
    previous_event_time_raw = transaction_metadata.get("bigisub_last_event_occurred_at")
    if previous_event_time_raw:
        try:
            previous_event_time = datetime.fromisoformat(str(previous_event_time_raw).replace("Z", "+00:00"))
            if previous_event_time.tzinfo is None:
                raise ValueError("timezone required")
            previous_event_time = previous_event_time.astimezone(timezone.utc)
        except (TypeError, ValueError):
            previous_event_time = None
        if previous_event_time and occurred_at < previous_event_time:
            event.status = "stale_ignored"
            event.processed_at = datetime.now(timezone.utc)
            db.commit()
            return {"success": True, "status": "stale_ignored"}
        if (
            previous_event_time
            and occurred_at == previous_event_time
            and final_status != transaction_metadata.get("bigisub_last_event_status")
        ):
            transaction_metadata["bigisub_reconciliation_review"] = {
                "local_status": transaction.status,
                "provider_status": final_status[:30],
                "provider_reference": provider_reference,
                "source": "signed_webhook_equal_timestamp_conflict",
            }
            transaction.provider_metadata = transaction_metadata
            event.status = "conflict_review"
            event.processed_at = datetime.now(timezone.utc)
            db.commit()
            return {"success": True, "status": "conflict_review"}

    transaction_metadata["bigisub_last_event_occurred_at"] = occurred_at.isoformat()
    transaction_metadata["bigisub_last_event_status"] = final_status[:30]
    transaction_metadata["bigisub_last_event_id"] = event_id
    transaction.provider_metadata = transaction_metadata
    db.flush()

    try:
        result = apply_confirmed_purchase_status(
            db,
            transaction_id=transaction.id,
            provider_reference=provider_reference,
            final_status=final_status,
            source="signed_webhook",
        )
        event.status = result
        event.processed_at = datetime.now(timezone.utc)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
    return {"success": True, "status": result}
