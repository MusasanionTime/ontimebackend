"""Read-only historical BigiSub status review.

Run with ``python -m app.bigisub.historical_reconciliation``. The command
queries provider status for saved pending references and prints a JSON report.
It never writes database records or changes customer/platform balances.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from app.bigisub.reconciliation import parse_provider_amount
from app.bigisub.service import BigisubService
from app.database.database import SessionLocal
from app.models.transaction import Transaction
from app.models.wallet import Wallet


SUPPORTED = {
    "airtime_purchase": "airtime",
    "data_purchase": "data",
    "electricity_purchase": "electricity",
}


def _review_one(row: Transaction, service: BigisubService, *, customer_id: str | None, existing_refund_status: str | None) -> dict:
    report = {
        "transaction_id": str(row.id),
        "reference": row.reference,
        "customer_id": customer_id,
        "original_debit_amount": str(row.amount),
        "service": SUPPORTED.get(row.transaction_type, row.transaction_type),
        "customer_debit": str(row.amount),
        "currency": row.currency,
        "provider_reference": row.provider_reference,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "current_transaction_status": row.status,
        "provider_status": None,
        "existing_refund_status": existing_refund_status,
        "eligible_for_refund": False,
        "eligible_refund_amount": None,
        "eligibility_reason": None,
        "manual_review_required": True,
        "review": "manual_review_required",
    }
    if not row.provider_reference or row.transaction_type not in SUPPORTED:
        report["review"] = "missing_provider_reference_or_unsupported_service"
        return report

    try:
        response = service.requery_transaction_status(row.provider_reference)
        data = response.get("data") if isinstance(response, dict) else None
        data = data if isinstance(data, dict) else {}
        returned_reference = data.get("tranx_id") or data.get("transaction_id")
        if not isinstance(response, dict) or response.get("success") is not True or returned_reference != row.provider_reference:
            report["review"] = "provider_response_unconfirmed_or_reference_mismatch"
            return report
        provider_service = data.get("service_type")
        if provider_service and str(provider_service).lower() != SUPPORTED[row.transaction_type]:
            report["review"] = "provider_service_mismatch"
            return report

        metadata = row.provider_metadata or {}
        expected_amount = metadata.get("bigisub_reconciliation_amount")
        if expected_amount is None and row.transaction_type == "data_purchase":
            expected_amount = (metadata.get("data_pricing") or {}).get("supplier_cost")
        returned_amount = data.get("amount")
        if expected_amount is None or returned_amount is None:
            report["review"] = "amount_not_verifiable"
            return report
        if parse_provider_amount(returned_amount) != parse_provider_amount(expected_amount):
            report["review"] = "provider_amount_mismatch"
            return report

        state = str(data.get("new_status") or data.get("status") or "").strip().lower()
        report["provider_status"] = state or None
        if state in {"failed", "failure", "rejected", "declined"}:
            if existing_refund_status:
                report["review"] = "refund_already_exists_manual_review"
            else:
                report["eligible_for_refund"] = True
                report["eligible_refund_amount"] = str(row.amount)
                report["eligibility_reason"] = "Provider confirmed final failure with matching reference, service and provider cost."
                report["manual_review_required"] = False
                report["review"] = "provider_confirmed_failure_refund_candidate"
        elif state in {"successful", "success", "completed"}:
            report["review"] = "provider_confirmed_success_requires_reconciliation"
        else:
            report["review"] = "provider_status_pending_or_unrecognized"
        return report
    except Exception as exc:
        # Exception type only; provider messages may contain sensitive data.
        report["review"] = f"provider_requery_error:{type(exc).__name__}"
        return report


def build_read_only_report(*, service: BigisubService | None = None) -> dict:
    service = service or BigisubService()
    with SessionLocal() as db:
        rows = db.scalars(
            select(Transaction)
            .where(
                Transaction.provider == "bigisub",
                Transaction.status == "pending",
                Transaction.transaction_type.in_(SUPPORTED),
            )
            .order_by(Transaction.created_at.asc())
        ).all()
        items = []
        for row in rows:
            customer_id = db.scalar(select(Wallet.user_id).where(Wallet.id == row.wallet_id))
            refund_status = db.scalar(
                select(Transaction.status).where(
                    Transaction.reference == f"{row.reference}-REFUND",
                    Transaction.wallet_id == row.wallet_id,
                )
            )
            items.append(
                _review_one(
                    row,
                    service,
                    customer_id=str(customer_id) if customer_id else None,
                    existing_refund_status=refund_status,
                )
            )
    return {
        "mode": "read_only_dry_run",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "transactions_reviewed": len(items),
        "refund_candidates": sum(item["eligible_for_refund"] for item in items),
        "manual_review_required": sum(item["manual_review_required"] for item in items),
        "items": items,
        "financial_changes_applied": False,
    }


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    print(json.dumps(build_read_only_report(), indent=2))


if __name__ == "__main__":
    main()
