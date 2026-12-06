"""Durable status requery worker for pending BigiSub purchases.

Run as a separate Railway service with ``python -m app.bigisub.reconciliation_worker``.
This worker only requeries existing provider transaction IDs. It never submits a purchase.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.bigisub.reconciliation import apply_confirmed_purchase_status, parse_provider_amount
from app.bigisub.service import BigisubService
from app.database.database import SessionLocal
from app.models.transaction import Transaction


logger = logging.getLogger("ontime.bigisub.reconciliation")
SUPPORTED = {"airtime_purchase", "data_purchase", "electricity_purchase"}
POLL_SECONDS = 15
CLAIM_SECONDS = 120
MAX_ATTEMPTS = 12


def _due(metadata: dict, now: datetime) -> bool:
    next_retry = metadata.get("bigisub_next_requery_at")
    if next_retry:
        try:
            if datetime.fromisoformat(next_retry) > now:
                return False
        except (TypeError, ValueError):
            pass
    claim = metadata.get("bigisub_requery_claim_until")
    if claim:
        try:
            if datetime.fromisoformat(claim) > now:
                return False
        except (TypeError, ValueError):
            pass
    return not metadata.get("bigisub_manual_review_required")


def _schedule_retry(row: Transaction, metadata: dict, now: datetime, reason: str) -> None:
    attempts = int(metadata.get("bigisub_requery_count", 0)) + 1
    metadata["bigisub_requery_count"] = attempts
    metadata["bigisub_last_requery_at"] = now.isoformat()
    metadata.pop("bigisub_requery_claim_until", None)
    metadata.pop("bigisub_requery_claim_id", None)
    if attempts >= MAX_ATTEMPTS:
        metadata["bigisub_manual_review_required"] = True
        metadata["bigisub_manual_review_reason"] = reason[:300]
        metadata.pop("bigisub_next_requery_at", None)
    else:
        seconds = min(30 * (2 ** min(attempts - 1, 7)), 3600)
        metadata["bigisub_next_requery_at"] = (now + timedelta(seconds=seconds)).isoformat()
    row.provider_metadata = metadata


def reconcile_once(*, service: BigisubService | None = None, limit: int = 50) -> int:
    """Requery eligible pending purchases and atomically apply final statuses."""
    service = service or BigisubService()
    now = datetime.now(timezone.utc)
    processed = 0
    with SessionLocal() as db:
        rows = db.scalars(
            select(Transaction)
            .where(
                Transaction.provider == "bigisub",
                Transaction.status == "pending",
                Transaction.transaction_type.in_(SUPPORTED),
            )
            .order_by(Transaction.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
        ).all()
        work: list[tuple[uuid.UUID, str, str]] = []
        for row in rows:
            metadata = dict(row.provider_metadata or {})
            if not _due(metadata, now):
                continue
            if not row.provider_reference:
                _schedule_retry(row, metadata, now, "No provider transaction ID was saved; manual reconciliation is required.")
                continue
            metadata["bigisub_requery_claim_id"] = str(uuid.uuid4())
            metadata["bigisub_requery_claim_until"] = (now + timedelta(seconds=CLAIM_SECONDS)).isoformat()
            row.provider_metadata = metadata
            work.append((row.id, row.provider_reference, row.transaction_type))
        db.commit()

        for transaction_id, provider_reference, transaction_type in work:
            try:
                result = service.requery_transaction_status(provider_reference)
                data = result.get("data") if isinstance(result, dict) else None
                data = data if isinstance(data, dict) else {}
                if not isinstance(result, dict) or result.get("success") is not True:
                    raise ValueError("Provider response did not confirm a status.")
                returned_reference = data.get("tranx_id") or data.get("transaction_id")
                if returned_reference != provider_reference:
                    raise ValueError("Provider reference mismatch.")
                expected_service = {
                    "airtime_purchase": "airtime",
                    "data_purchase": "data",
                    "electricity_purchase": "electricity",
                }[transaction_type]
                if data.get("service_type") and str(data["service_type"]).lower() != expected_service:
                    raise ValueError("Provider service mismatch.")
                row = db.scalar(select(Transaction).where(Transaction.id == transaction_id).with_for_update())
                if not row or row.status != "pending":
                    db.rollback()
                    continue
                returned_amount = data.get("amount")
                if returned_amount is not None:
                    metadata = row.provider_metadata or {}
                    expected_amount = metadata.get("bigisub_reconciliation_amount")
                    if expected_amount is None and transaction_type == "data_purchase":
                        expected_amount = metadata.get("data_pricing", {}).get("supplier_cost")
                    if parse_provider_amount(returned_amount) != parse_provider_amount(expected_amount):
                        raise ValueError("Provider amount mismatch.")
                final_status = str(data.get("new_status") or data.get("status") or "").strip().lower()
                if final_status in {"successful", "success", "completed", "failed", "failure", "rejected", "declined"}:
                    apply_confirmed_purchase_status(
                        db,
                        transaction_id=transaction_id,
                        provider_reference=provider_reference,
                        final_status=final_status,
                        source="scheduled_requery",
                    )
                else:
                    metadata = dict(row.provider_metadata or {})
                    _schedule_retry(row, metadata, datetime.now(timezone.utc), "Provider continues to report a pending or unrecognized status.")
                    db.commit()
                processed += 1
            except Exception as exc:
                db.rollback()
                row = db.scalar(select(Transaction).where(Transaction.id == transaction_id).with_for_update())
                if row and row.status == "pending":
                    metadata = dict(row.provider_metadata or {})
                    _schedule_retry(row, metadata, datetime.now(timezone.utc), f"Provider reconciliation failed ({type(exc).__name__}).")
                    db.commit()
                logger.warning("Bigisub reconciliation deferred for one pending transaction (%s).", type(exc).__name__)
    return processed


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            reconcile_once()
        except Exception:
            logger.exception("BigiSub reconciliation worker cycle failed.")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
