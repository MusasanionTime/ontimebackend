from __future__ import annotations

import uuid

from sqlalchemy import event, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.models.transaction import Transaction
from app.models.user_notification import UserNotification
from app.models.wallet import Wallet


PURCHASE_TYPES = {
    "airtime_purchase", "data_purchase", "electricity_purchase", "result_checker_purchase",
}


def _notification_for(transaction: Transaction) -> tuple[str, str, str] | None:
    status = str(transaction.status or "").lower()
    kind = str(transaction.transaction_type or "").lower()
    if kind in PURCHASE_TYPES:
        if status in {"pending", "processing"}:
            return "purchase_pending", "Transaction processing", "Your purchase is being verified. We will update your transaction history when the provider confirms the result."
        if status == "completed":
            return "purchase_successful", "Purchase successful", "Your service provider confirmed the purchase as successful."
        if status == "failed":
            return "purchase_failed", "Purchase failed", "The service provider confirmed that this purchase failed. Check your wallet history for any refund."
        if status == "refund_pending":
            return "refund_pending", "Refund processing", "Your refund is recorded and is awaiting verified settlement funds. Your wallet has not yet been credited."
        if status == "refunded":
            return "refund_completed", "Refund completed", f"{transaction.currency} {transaction.amount} was returned to your ONTIME wallet."
    if kind == "deposit" and status == "completed":
        return "wallet_funding_successful", "Wallet funding successful", "Your wallet funding was confirmed and credited."
    return None


@event.listens_for(Session, "before_flush")
def queue_financial_notification(session: Session, _flush_context, _instances) -> None:
    """Add a durable notification in the same transaction as a wallet state change."""
    candidates = set(session.new).union(session.dirty)
    transactions = [obj for obj in candidates if isinstance(obj, Transaction)]
    if not transactions:
        return
    connection = session.connection()
    new_wallet_users = {
        wallet.id: wallet.user_id
        for wallet in session.new
        if isinstance(wallet, Wallet) and wallet.id is not None and wallet.user_id is not None
    }
    for transaction in transactions:
        state = sa_inspect(transaction)
        if transaction not in session.new and not state.attrs.status.history.has_changes():
            continue
        notification = _notification_for(transaction)
        if not notification:
            continue
        event_type, title, message = notification
        if transaction.id is None:
            transaction.id = uuid.uuid4()
        wallet_user_id = new_wallet_users.get(transaction.wallet_id)
        if wallet_user_id is None:
            wallet_user_id = connection.execute(
                select(Wallet.user_id).where(Wallet.id == transaction.wallet_id)
            ).scalar_one_or_none()
        if wallet_user_id is None:
            continue
        event_key = f"financial:{transaction.id}:{event_type}"
        if any(
            isinstance(item, UserNotification) and item.event_key == event_key
            for item in session.new
        ):
            continue
        # A prior flush in this same transaction may already have inserted the
        # outbox row. Query via the current connection to avoid ORM autoflush.
        already_persisted = connection.execute(
            select(UserNotification.id).where(UserNotification.event_key == event_key).limit(1)
        ).scalar_one_or_none()
        if already_persisted is not None:
            continue
        session.add(UserNotification(
            user_id=wallet_user_id,
            event_key=event_key,
            event_type=event_type,
            title=title,
            message=message,
            transaction_id=transaction.id,
            reference=transaction.reference,
            amount=transaction.amount,
            currency=transaction.currency,
        ))
