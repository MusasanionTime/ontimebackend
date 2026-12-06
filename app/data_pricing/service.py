from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_pricing import DataPlanPrice, DataPlanPriceHistory, DataSaleAccounting
from app.models.transaction import Transaction
from app.platform_wallet.service import credit_platform_wallet_system, debit_platform_wallet_system


CENT = Decimal("0.01")


def money(value: Any, *, allow_zero: bool = True) -> Decimal:
    try:
        result = Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Provider or administrator supplied an invalid monetary amount.") from exc
    if not result.is_finite() or (result < 0 if allow_zero else result <= 0):
        raise ValueError("Monetary amount must be finite and nonnegative.")
    return result


def extract_data_plans(catalogue: Any) -> list[dict[str, Any]]:
    """
    Normalize BigiSub data plans.

    BigiSub supplies the numeric bundle size in `size`
    and its unit in `plan_volume`.

    Example:
        size=2, plan_volume="GB" -> "2 GB"
        size=40, plan_volume="MB" -> "40 MB"
    """

    rows = (
        catalogue.get("data", [])
        if isinstance(catalogue, dict)
        else catalogue
    )

    if isinstance(rows, dict):
        rows = rows.get("plans", rows.get("results", []))

    if not isinstance(rows, list):
        raise ValueError(
            "BigiSub returned an unsupported data catalogue."
        )

    result: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue

        try:
            network_id = int(row.get("network"))
            plan_id = int(row.get("id", row.get("plan")))

            supplier_cost = money(
                row.get("plan_amount", row.get("amount")),
                allow_zero=False,
            )

        except (TypeError, ValueError, InvalidOperation):
            # A malformed plan must not be offered or priced
            # from an unsafe fallback.
            continue

        if network_id < 1 or plan_id < 1:
            continue

        # --------------------------------------------------
        # Extract and normalize bundle size
        # --------------------------------------------------

        size = row.get("size")
        unit = str(row.get("plan_volume") or "").strip()

        formatted_size = ""

        try:
            numeric_size = Decimal(str(size))

            if numeric_size.is_finite() and numeric_size > 0:
                formatted_size = format(
                    numeric_size.normalize(),
                    "f",
                )

        except (InvalidOperation, TypeError, ValueError):
            formatted_size = ""

        if formatted_size and unit:
            volume_label = f"{formatted_size} {unit}"
        elif formatted_size:
            volume_label = formatted_size
        else:
            volume_label = ""

        # --------------------------------------------------
        # Extract plan name
        # --------------------------------------------------

        plan_name = (
            row.get("name")
            or row.get("plan_name")
            or row.get("validity")
            or f"Plan {plan_id}"
        )

        # --------------------------------------------------
        # Normalize provider plan
        # --------------------------------------------------

        result.append({
            "network_id": network_id,
            "plan_id": plan_id,

            "network_name": str(
                row.get("network_name")
                or row.get("network")
                or f"Network {network_id}"
            )[:100],

            "plan_name": str(plan_name)[:200],

            "plan_volume": volume_label[:80] or None,

            "validity": str(
                row.get("validity") or ""
            )[:100] or None,

            "supplier_cost": supplier_cost,

            "provider_disabled": str(
                row.get("plan_disabled", "false")
            ).strip().lower() in {
                "true",
                "1",
                "yes",
            },

            "raw": row,
        })

    return result


def record_confirmed_data_sale(db: Session, transaction: Transaction) -> DataSaleAccounting:
    """Add one immutable sales/cost snapshot inside the purchase finalization transaction."""
    existing = db.scalar(select(DataSaleAccounting).where(DataSaleAccounting.source_transaction_id == transaction.id).with_for_update())
    if existing:
        return existing
    metadata = transaction.provider_metadata or {}
    snapshot = metadata.get("data_pricing")
    if not isinstance(snapshot, dict) or not metadata.get("data_revenue_accounting_required"):
        raise HTTPException(status_code=409, detail="Data purchase is missing its approved pricing snapshot.")
    try:
        supplier_cost = money(snapshot["supplier_cost"])
        selling_price = money(snapshot["selling_price"], allow_zero=False)
        applicable_fees = money(snapshot.get("applicable_fees", "0.00"))
        network_id = int(snapshot["network_id"])
        plan_id = int(snapshot["plan_id"])
        price_row_id = UUID(str(snapshot["data_plan_price_id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Data purchase has an invalid approved pricing snapshot.") from exc
    profit = selling_price - supplier_cost - applicable_fees
    if profit < 0:
        raise HTTPException(status_code=409, detail="Data purchase snapshot contains a negative gross margin.")
    if transaction.amount != selling_price or transaction.currency != "NGN":
        raise HTTPException(status_code=409, detail="Data purchase charge does not match its approved price snapshot.")
    ledger_reference = transaction.id.hex.upper()
    revenue_ledger = credit_platform_wallet_system(
        db, amount=selling_price, reference=f"DREV-{ledger_reference}",
        transaction_type="data_sales_revenue",
        description=f"Confirmed BigiSub data sale revenue for {transaction.reference}; accounting entry only.",
    )
    cost_ledger = None
    total_cost = supplier_cost + applicable_fees
    if total_cost > 0:
        cost_ledger = debit_platform_wallet_system(
            db, amount=total_cost, reference=f"DCST-{ledger_reference}",
            transaction_type="data_supplier_cost",
            description=f"BigiSub data supplier cost and applicable fees for {transaction.reference}; provider prefund is tracked separately.",
        )
    row = DataSaleAccounting(
        id=uuid4(), source_transaction_id=transaction.id,
        data_plan_price_id=price_row_id, reference=transaction.reference,
        revenue_ledger_transaction_id=revenue_ledger.id,
        supplier_cost_ledger_transaction_id=cost_ledger.id if cost_ledger else None,
        provider_reference=transaction.provider_reference,
        provider=transaction.provider or "bigisub", network_id=network_id, plan_id=plan_id,
        supplier_cost=supplier_cost, selling_price=selling_price,
        applicable_fees=applicable_fees, gross_profit=profit, currency=transaction.currency,
    )
    db.add(row)
    db.flush()
    return row


def append_price_history(db: Session, price: DataPlanPrice, *, admin_id, reason: str) -> DataPlanPriceHistory:
    revision = price.revision + 1
    history = DataPlanPriceHistory(
        id=uuid4(), data_plan_price_id=price.id, revision=revision,
        supplier_cost=price.approved_supplier_cost, selling_price=price.selling_price,
        is_active=price.is_active, changed_by_admin_id=admin_id, reason=reason,
    )
    price.revision = revision
    db.add(history)
    db.flush()
    return history
