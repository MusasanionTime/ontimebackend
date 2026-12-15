"""Durable status requery worker for pending BigiSub purchases.

Run as a separate Railway service with ``python -m app.bigisub.reconciliation_worker``.
This worker only requeries existing provider transaction IDs. It never submits a purchase.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import select

from app.bigisub.reconciliation import apply_confirmed_purchase_status, parse_provider_amount
from app.core.config import settings
from app.bigisub.service import BigisubService
from app.database.database import SessionLocal
from app.models.transaction import Transaction
from app.models.worker_heartbeat import WorkerHeartbeat


logger = logging.getLogger("ontime.bigisub.reconciliation")
SUPPORTED = {
    "airtime_purchase",
    "data_purchase",
    "electricity_purchase",
    "result_checker_purchase",
}
POLL_SECONDS = settings.BIGISUB_RECONCILIATION_POLL_SECONDS
CLAIM_SECONDS = 120
MAX_ATTEMPTS = settings.BIGISUB_RECONCILIATION_MAX_RETRIES
MAX_BACKOFF_SECONDS = settings.BIGISUB_RECONCILIATION_MAX_BACKOFF_SECONDS
ESCALATION_SECONDS = settings.BIGISUB_RECONCILIATION_ESCALATION_SECONDS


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
    # Manual review is an escalation flag, not permission to abandon automatic
    # reconciliation. Pending funds remain monitored until a terminal result.
    return True


def _schedule_retry(row: Transaction, metadata: dict, now: datetime, reason: str) -> None:
    attempts = int(metadata.get("bigisub_requery_count", 0)) + 1
    metadata["bigisub_requery_count"] = attempts
    metadata["bigisub_last_requery_at"] = now.isoformat()
    metadata.pop("bigisub_requery_claim_until", None)
    metadata.pop("bigisub_requery_claim_id", None)
    if attempts >= MAX_ATTEMPTS:
        metadata["bigisub_manual_review_required"] = True
        metadata["bigisub_manual_review_reason"] = reason[:300]
        # Keep checking at a low frequency after escalation. A retry cap must
        # never turn an unresolved customer debit into permanent manual-only work.
        metadata["bigisub_next_requery_at"] = (now + timedelta(seconds=ESCALATION_SECONDS)).isoformat()
    else:
        seconds = min(30 * (2 ** min(attempts - 1, 20)), MAX_BACKOFF_SECONDS)
        metadata["bigisub_next_requery_at"] = (now + timedelta(seconds=seconds)).isoformat()
    row.provider_metadata = metadata


def reconcile_once(
    *,
    service: BigisubService | None = None,
    limit: int = 50,
    session_factory: Callable | None = None,
) -> int:
    """Requery eligible pending purchases and atomically apply final statuses."""
    service = service or BigisubService()
    session_factory = session_factory or SessionLocal
    now = datetime.now(timezone.utc)
    processed = 0
    with session_factory() as db:
        work: list[tuple[uuid.UUID, str, str, str]] = []
        # Scan past older rows whose retry time has not arrived; applying LIMIT
        # before checking JSON retry metadata would otherwise starve newer work.
        offset = 0
        batch_size = max(limit, 100)
        while len(work) < limit:
            rows = db.scalars(
                select(Transaction)
                .where(
                    Transaction.provider == "bigisub",
                    Transaction.status.in_(["pending", "refund_pending"]),
                    Transaction.transaction_type.in_(SUPPORTED),
                )
                .order_by(Transaction.created_at.asc(), Transaction.id.asc())
                .with_for_update(skip_locked=True)
                .offset(offset)
                .limit(batch_size)
            ).all()
            if not rows:
                break
            offset += len(rows)
            for row in rows:
                metadata = dict(row.provider_metadata or {})
                if not _due(metadata, now):
                    continue
                if not row.provider_reference:
                    _schedule_retry(row, metadata, now, "No provider transaction ID was saved; manual reconciliation is required.")
                    continue
                claim_id = str(uuid.uuid4())
                metadata["bigisub_requery_claim_id"] = claim_id
                metadata["bigisub_requery_claim_until"] = (now + timedelta(seconds=CLAIM_SECONDS)).isoformat()
                row.provider_metadata = metadata
                work.append((row.id, row.provider_reference, row.transaction_type, claim_id))
                if len(work) >= limit:
                    break
        db.commit()

        cycle_errors = 0
        for transaction_id, provider_reference, transaction_type, claim_id in work:
            try:
                # BigiSub documents status GET for transaction lookup. Its
                # requery POST is supported for the VTU services below; the
                # result-checker flow uses the read-only lookup only.
                if transaction_type == "result_checker_purchase":
                    result = service.get_transaction_status(provider_reference)
                else:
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
                    "result_checker_purchase": "result_checker",
                }[transaction_type]
                returned_service = data.get("service_type") or data.get("service")
                if returned_service and str(returned_service).lower() != expected_service:
                    raise ValueError("Provider service mismatch.")
                row = db.scalar(select(Transaction).where(Transaction.id == transaction_id).with_for_update())
                if (
                    not row
                    or row.status not in {"pending", "refund_pending"}
                    or (row.provider_metadata or {}).get("bigisub_requery_claim_id") != claim_id
                ):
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
                    apply_result = apply_confirmed_purchase_status(
                        db,
                        transaction_id=transaction_id,
                        provider_reference=provider_reference,
                        final_status=final_status,
                        source=(
                            "scheduled_status_lookup"
                            if transaction_type == "result_checker_purchase"
                            else "scheduled_requery"
                        ),
                    )
                    if apply_result == "refund_pending":
                        row = db.scalar(select(Transaction).where(Transaction.id == transaction_id).with_for_update())
                        if row and row.status == "refund_pending":
                            metadata = dict(row.provider_metadata or {})
                            metadata["bigisub_last_provider_status"] = final_status
                            _schedule_retry(row, metadata, datetime.now(timezone.utc), "Confirmed provider reversal is waiting for an evidenced funding source.")
                            db.commit()
                else:
                    metadata = dict(row.provider_metadata or {})
                    metadata["bigisub_last_provider_status"] = final_status or "unknown"
                    metadata["bigisub_last_verification_at"] = datetime.now(timezone.utc).isoformat()
                    _schedule_retry(row, metadata, datetime.now(timezone.utc), "Provider continues to report a pending or unrecognized status.")
                    db.commit()
                processed += 1
            except Exception as exc:
                cycle_errors += 1
                db.rollback()
                row = db.scalar(select(Transaction).where(Transaction.id == transaction_id).with_for_update())
                if row and row.status in {"pending", "refund_pending"} and (row.provider_metadata or {}).get("bigisub_requery_claim_id") == claim_id:
                    metadata = dict(row.provider_metadata or {})
                    _schedule_retry(row, metadata, datetime.now(timezone.utc), f"Provider reconciliation failed ({type(exc).__name__}).")
                    db.commit()
                logger.warning("Bigisub reconciliation deferred for one pending transaction (%s).", type(exc).__name__)
        with session_factory() as heartbeat_db:
            heartbeat = heartbeat_db.get(WorkerHeartbeat, "bigisub_reconciliation")
            if heartbeat is None:
                heartbeat = WorkerHeartbeat(worker_name="bigisub_reconciliation")
                heartbeat_db.add(heartbeat)
            heartbeat.last_started_at = now
            if cycle_errors:
                heartbeat.last_error_at = datetime.now(timezone.utc)
                heartbeat.last_error_type = "provider_or_reconciliation_error"
            else:
                heartbeat.last_succeeded_at = datetime.now(timezone.utc)
                heartbeat.last_error_type = None
            heartbeat.processed_count = int(heartbeat.processed_count or 0) + processed
            heartbeat_db.commit()
    return processed


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not settings.BIGISUB_RECONCILIATION_ENABLED:
        logger.warning("BigiSub automatic reconciliation worker is disabled by configuration.")
        while True:
            time.sleep(POLL_SECONDS)
    while True:
        try:
            reconcile_once()
        except Exception:
            logger.exception("BigiSub reconciliation worker cycle failed.")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
