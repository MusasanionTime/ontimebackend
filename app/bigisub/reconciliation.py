from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.commission.service import finalize_confirmed_purchase
from app.models.transaction import Transaction
from app.wallet.service import WalletService


FINAL_SUCCESS = {"successful", "success", "completed"}
FINAL_FAILURE = {"failed", "failure", "rejected", "declined"}


def verify_bigisub_signature(
    *, secret: str, raw_body: bytes, timestamp: str, signature: str, now: int | None = None
) -> bool:
    if not secret or not timestamp.isdigit() or len(signature.strip()) != 64:
        return False
    try:
        event_time = int(timestamp)
        bytes.fromhex(signature.strip())
    except (ValueError, OverflowError):
        return False
    current_time = int(time.time()) if now is None else now
    if abs(current_time - event_time) > 300:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        timestamp.encode("ascii") + b"." + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(signature.strip().lower(), expected)


def parse_provider_amount(value: object) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid provider amount.") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("Invalid provider amount.")
    return amount.quantize(Decimal("0.01"))


PURCHASE_CATEGORIES = {
    "data_purchase": "data",
    "airtime_purchase": "airtime",
    "electricity_purchase": "electricity",
    "result_checker_purchase": "result_checker",
}


def apply_confirmed_purchase_status(
    db: Session,
    *,
    transaction_id: uuid.UUID,
    provider_reference: str,
    final_status: str,
    source: str,
) -> str:
    """Apply a provider-confirmed final status to an existing BigiSub debit."""
    state = final_status.strip().lower()
    if state not in FINAL_SUCCESS | FINAL_FAILURE:
        raise HTTPException(status_code=409, detail="BigiSub has not returned a final status.")

    transaction = db.scalar(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .with_for_update()
        # The caller may already have loaded this row (the data-only wrapper
        # and the worker both do). Refresh it after any lock wait so the state
        # check observes the committed status from the database.
        .execution_options(populate_existing=True)
    )
    if not transaction:
        raise HTTPException(status_code=404, detail="Data purchase was not found.")
    category = PURCHASE_CATEGORIES.get(transaction.transaction_type)
    if transaction.provider != "bigisub" or not category:
        raise HTTPException(status_code=409, detail="This BigiSub transaction type is not eligible for automatic reconciliation.")
    if not provider_reference or transaction.provider_reference != provider_reference:
        raise HTTPException(status_code=409, detail="Provider reference does not match the purchase.")
    if transaction.direction != "debit" or transaction.amount <= 0:
        raise HTTPException(status_code=409, detail="The saved customer debit cannot be safely reconciled.")

    target_status = "completed" if state in FINAL_SUCCESS else "refunded"
    if transaction.status == target_status:
        return "already_final"
    if transaction.status != "pending":
        metadata = dict(transaction.provider_metadata or {})
        metadata["bigisub_reconciliation_review"] = {
            "local_status": transaction.status,
            "provider_status": state,
            "provider_reference": provider_reference,
            "source": source,
        }
        transaction.provider_metadata = metadata
        db.commit()
        return "conflict_review"

    metadata = dict(transaction.provider_metadata or {})
    metadata["bigisub_provider_status"] = state
    metadata["bigisub_reconciliation_source"] = source
    transaction.provider_metadata = metadata
    transaction.provider_reference = provider_reference

    if target_status == "completed":
        try:
            # Keep the provider-confirmed marker in the same transaction as
            # finalization. record_provider_success() commits independently,
            # which would release the row lock and let a concurrent callback
            # race between confirmation and finalization.
            metadata.update(
                provider_success_confirmed=True,
                commission_service_category=category,
                commission_provider="bigisub",
                commission_finalization_status="pending",
            )
            transaction.provider_metadata = metadata
            transaction.provider_reference = provider_reference
            db.flush()
            finalize_confirmed_purchase(
                db,
                purchase_transaction_id=transaction.id,
                service_category=category,
                provider="bigisub",
            )
        except Exception:
            db.rollback()
            raise
        return "processed_success"

    try:
        refund_type = (
            "result_checker_refund"
            if category == "result_checker"
            else f"{category}_purchase_refund"
        )
        WalletService.credit(
            db,
            wallet_id=transaction.wallet_id,
            amount=transaction.amount,
            reference=f"{transaction.reference}-REFUND",
            transaction_type=refund_type,
            provider="bigisub",
            provider_reference=provider_reference,
            description=f"Refund for provider-confirmed failed data purchase {transaction.reference}",
        )
        metadata = dict(transaction.provider_metadata or {})
        metadata["bigisub_failure_confirmed"] = True
        metadata["bigisub_reconciliation_source"] = source
        transaction.provider_metadata = metadata
        transaction.status = "refunded"
        db.commit()
        return "processed_failure"
    except Exception:
        db.rollback()
        raise


def apply_confirmed_data_status(
    db: Session,
    *,
    transaction_id: uuid.UUID,
    provider_reference: str,
    final_status: str,
    source: str,
) -> str:
    """Backward-compatible wrapper for the original data-only callers."""
    transaction = db.get(Transaction, transaction_id)
    if not transaction or transaction.transaction_type != "data_purchase":
        raise HTTPException(status_code=409, detail="Only BigiSub data purchases can be reconciled here.")
    return apply_confirmed_purchase_status(
        db,
        transaction_id=transaction_id,
        provider_reference=provider_reference,
        final_status=final_status,
        source=source,
    )
