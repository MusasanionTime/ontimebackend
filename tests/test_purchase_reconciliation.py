import uuid
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi import HTTPException

import app.models  # noqa: F401
from app.bigisub.reconciliation import apply_confirmed_purchase_status
from app.database.base import Base
from app.models.transaction import Transaction
from app.models.user import User
from app.models.wallet import Wallet


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)()
    user_id = uuid.uuid4()
    wallet = Wallet(id=uuid.uuid4(), user_id=user_id, wallet_number=f"W{uuid.uuid4().hex[:12]}", currency="NGN", balance=Decimal("0.00"), status="active")
    transaction = Transaction(
        id=uuid.uuid4(), wallet_id=wallet.id, reference=f"ONTIME-AIRTIME-{uuid.uuid4().hex[:16]}",
        transaction_type="airtime_purchase", direction="debit", amount=Decimal("500.00"),
        balance_before=Decimal("500.00"), balance_after=Decimal("0.00"), currency="NGN",
        status="pending", provider="bigisub", provider_reference=f"Air{uuid.uuid4().hex[:12]}",
        provider_metadata={"commission_purchase_amount": "500.00", "bigisub_reconciliation_amount": "500.00"},
    )
    session.add_all([
        User(id=user_id, email=f"reconcile-{uuid.uuid4().hex}@test.invalid", password_hash="test-only", referral_code=f"R{uuid.uuid4().hex[:12]}", is_active=True),
        wallet,
        transaction,
    ])
    session.commit()
    try:
        yield session, transaction, wallet
    finally:
        session.close()
        engine.dispose()


def test_provider_confirmed_airtime_success_completes_without_refund(db):
    session, transaction, wallet = db
    result = apply_confirmed_purchase_status(session, transaction_id=transaction.id, provider_reference=transaction.provider_reference, final_status="successful", source="signed_webhook")

    assert result == "processed_success"
    assert session.get(Transaction, transaction.id).status == "completed"
    assert session.get(Wallet, wallet.id).balance == Decimal("0.00")
    assert session.scalar(select(func.count(Transaction.id)).where(Transaction.transaction_type == "airtime_purchase_refund")) == 0


def test_provider_confirmed_airtime_failure_refunds_once(db):
    session, transaction, wallet = db
    result = apply_confirmed_purchase_status(session, transaction_id=transaction.id, provider_reference=transaction.provider_reference, final_status="failed", source="signed_webhook")
    duplicate = apply_confirmed_purchase_status(session, transaction_id=transaction.id, provider_reference=transaction.provider_reference, final_status="failed", source="signed_webhook")

    assert result == "processed_failure"
    assert duplicate == "already_final"
    assert session.get(Transaction, transaction.id).status == "refunded"
    assert session.get(Wallet, wallet.id).balance == Decimal("500.00")
    refunds = session.scalars(
        select(Transaction).where(Transaction.transaction_type == "airtime_purchase_refund")
    ).all()
    assert len(refunds) == 1
    assert refunds[0].reference == f"{transaction.reference}-REFUND"
    assert refunds[0].direction == "credit"
    assert refunds[0].amount == Decimal("500.00")
    assert refunds[0].balance_before == Decimal("0.00")
    assert refunds[0].balance_after == Decimal("500.00")


def test_pending_or_unconfirmed_purchase_cannot_be_refunded(db):
    session, transaction, wallet = db
    with pytest.raises(HTTPException) as exc:
        apply_confirmed_purchase_status(
            session,
            transaction_id=transaction.id,
            provider_reference=transaction.provider_reference,
            final_status="processing",
            source="scheduled_requery",
        )
    assert exc.value.status_code == 409
    assert session.get(Transaction, transaction.id).status == "pending"
    assert session.get(Wallet, wallet.id).balance == Decimal("0.00")
    assert session.scalar(
        select(func.count(Transaction.id)).where(
            Transaction.transaction_type == "airtime_purchase_refund"
        )
    ) == 0


def test_result_checker_refund_uses_the_shared_commission_reversal_type(db):
    session, transaction, wallet = db
    transaction.transaction_type = "result_checker_purchase"
    session.commit()

    result = apply_confirmed_purchase_status(
        session,
        transaction_id=transaction.id,
        provider_reference=transaction.provider_reference,
        final_status="failed",
        source="scheduled_requery",
    )

    refund = session.scalar(
        select(Transaction).where(Transaction.reference == f"{transaction.reference}-REFUND")
    )
    assert result == "processed_failure"
    assert refund.transaction_type == "result_checker_refund"
    assert refund.amount == Decimal("500.00")
    assert session.get(Wallet, wallet.id).balance == Decimal("500.00")
