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
from app.models.bigisub_refund_obligation import BigisubRefundObligation
from app.models.bigisub_sale_reversal import BigisubSaleReversal
from app.models.commission import CommissionReversal, PurchaseCommission
from app.models.data_pricing import DataSaleAccounting
from app.models.platform_wallet import PlatformWallet
from app.models.transaction import Transaction
from app.platform_wallet.service import (
    credit_platform_wallet_system,
    debit_platform_wallet_system,
)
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
    provider_reversal_reference: str | None = None,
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
    if transaction.status == "refund_pending" and target_status == "refunded":
        return _reverse_confirmed_success(
            db, transaction=transaction, provider_reference=provider_reference,
            reversal_reference=provider_reversal_reference or provider_reference,
            source=source,
        )
    if transaction.status == "completed" and target_status == "refunded":
        return _reverse_confirmed_success(
            db, transaction=transaction, provider_reference=provider_reference,
            reversal_reference=provider_reversal_reference or provider_reference,
            source=source,
        )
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


def _create_refund_obligation(
    db: Session,
    *,
    transaction: Transaction,
    provider_reference: str,
    reversal_reference: str,
    source: str,
    reason: str,
) -> str:
    """Persist an underfunded post-success refund without minting wallet credit."""
    transaction = db.scalar(
        select(Transaction).where(Transaction.id == transaction.id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if not transaction:
        raise HTTPException(status_code=404, detail="Purchase transaction was not found.")
    existing = db.scalar(select(BigisubRefundObligation).where(
        BigisubRefundObligation.source_transaction_id == transaction.id
    ).with_for_update())
    if not existing:
        existing = BigisubRefundObligation(
            source_transaction_id=transaction.id,
            reference=f"ONTIME-OBL-{transaction.id.hex.upper()}",
            provider_reversal_reference=reversal_reference,
            amount=transaction.amount,
            currency=transaction.currency,
            status="awaiting_funding",
            reason=reason[:1000],
        )
        db.add(existing)
    metadata = dict(transaction.provider_metadata or {})
    metadata.update(
        bigisub_failure_confirmed=True,
        bigisub_reconciliation_source=source,
        bigisub_provider_reversal_reference=reversal_reference,
        bigisub_provider_reference=provider_reference,
        bigisub_refund_obligation_reference=existing.reference,
        bigisub_refund_obligation_status=existing.status,
    )
    transaction.provider_metadata = metadata
    transaction.status = "refund_pending"
    db.commit()
    return "refund_pending"


def _reverse_confirmed_success(
    db: Session,
    *,
    transaction: Transaction,
    provider_reference: str,
    reversal_reference: str,
    source: str,
) -> str:
    """Reverse a completed data sale only when its recorded ledgers support it.

    Other purchase categories have no sales/clearing ledger for the original
    customer amount, so a durable refund obligation is recorded for settlement.
    """
    existing_reversal = db.scalar(select(BigisubSaleReversal).where(
        BigisubSaleReversal.source_transaction_id == transaction.id
    ).with_for_update())
    if existing_reversal:
        existing_refund = db.scalar(select(Transaction).where(Transaction.reference == f"{transaction.reference}-REFUND"))
        if existing_refund:
            transaction.status = "refunded"
            db.commit()
            return "already_final"

    # A signed correction is authenticated, but it does not itself show that
    # BigiSub returned supplier funds. Require the documented provider requery
    # before reversing a previously completed ONTIME sale.
    if source == "signed_webhook" or transaction.transaction_type == "result_checker_purchase":
        return _create_refund_obligation(
            db, transaction=transaction, provider_reference=provider_reference,
            reversal_reference=reversal_reference, source=source,
            reason="Provider correction was authenticated, but a supported provider requery is required to verify supplier-fund recovery before reversing a completed sale.",
        )

    if transaction.transaction_type != "data_purchase":
        return _create_refund_obligation(
            db, transaction=transaction, provider_reference=provider_reference,
            reversal_reference=reversal_reference, source=source,
            reason="A post-success provider reversal was confirmed, but this service has no recorded customer-sale settlement ledger. A verified funding source is required before wallet credit.",
        )

    sale = db.scalar(select(DataSaleAccounting).where(
        DataSaleAccounting.source_transaction_id == transaction.id
    ).with_for_update())
    if not sale:
        return _create_refund_obligation(
            db, transaction=transaction, provider_reference=provider_reference,
            reversal_reference=reversal_reference, source=source,
            reason="The confirmed data sale has no matching immutable revenue/cost ledger snapshot. Manual settlement review is required.",
        )
    commission = db.scalar(select(PurchaseCommission).where(
        PurchaseCommission.source_transaction_id == transaction.id
    ).with_for_update())
    commission_reversal = db.scalar(select(CommissionReversal).where(
        CommissionReversal.commission_id == commission.id
    ).with_for_update()) if commission else None
    commission_to_reverse = (
        Decimal("0.00") if not commission or (commission_reversal and commission_reversal.status == "completed")
        else commission.commission_amount
    )
    cost_amount = sale.supplier_cost + sale.applicable_fees
    wallet = db.scalar(select(PlatformWallet).with_for_update().execution_options(populate_existing=True))
    needed = sale.selling_price + commission_to_reverse
    if (
        not wallet or wallet.status.lower() != "active" or wallet.currency != sale.currency
        or (wallet.balance + cost_amount) < needed
    ):
        return _create_refund_obligation(
            db, transaction=transaction, provider_reference=provider_reference,
            reversal_reference=reversal_reference, source=source,
            reason="The platform ledger cannot support the complete revenue, cost and commission reversal. A verified funding source is required before the original customer debit can be credited.",
        )

    cost_reversal = None
    if cost_amount > 0:
        cost_reversal = credit_platform_wallet_system(
            db, amount=cost_amount,
            reference=f"BSCSTREV-{transaction.id.hex.upper()}",
            transaction_type="data_supplier_cost_reversal",
            description=f"Provider-confirmed reversal of supplier cost for {transaction.reference}",
        )
    revenue_reversal = debit_platform_wallet_system(
        db, amount=sale.selling_price,
        reference=f"BSDREV-{transaction.id.hex.upper()}",
        transaction_type="data_sales_revenue_reversal",
        description=f"Provider-confirmed reversal of data revenue for {transaction.reference}",
    )
    if commission:
        reversal = reverse_commission_for_purchase(
            db, purchase_transaction=transaction,
            refund_reference=f"{transaction.reference}-REFUND",
            reason="Provider-confirmed post-success transaction reversal",
        )
        if reversal and reversal.status != "completed":
            raise HTTPException(status_code=409, detail="Platform commission reversal could not be funded.")

    sale_reversal = BigisubSaleReversal(
        source_transaction_id=transaction.id,
        provider_reversal_reference=reversal_reference,
        revenue_reversal_platform_transaction_id=revenue_reversal.id,
        cost_reversal_platform_transaction_id=cost_reversal.id if cost_reversal else None,
        revenue_amount=sale.selling_price,
        cost_amount=cost_amount,
        currency=sale.currency,
    )
    db.add(sale_reversal)
    WalletService.credit(
        db, wallet_id=transaction.wallet_id, amount=transaction.amount,
        reference=f"{transaction.reference}-REFUND",
        transaction_type="data_purchase_refund", provider="bigisub",
        provider_reference=provider_reference,
        description=f"Refund for provider-confirmed reversal of {transaction.reference}",
    )
    metadata = dict(transaction.provider_metadata or {})
    metadata.update(
        bigisub_failure_confirmed=True,
        bigisub_reconciliation_source=source,
        bigisub_provider_reversal_reference=reversal_reference,
        bigisub_provider_reference=provider_reference,
    )
    transaction.provider_metadata = metadata
    transaction.status = "refunded"
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return "processed_reversal"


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
