import uuid
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.api.v1.routes.admin_data_pricing import customer_wallet_flows_summary
from app.api.v1.routes.admin_platform_wallet import get_platform_wallet
from app.database.base import Base
from app.models.transaction import Transaction
from app.models.user import User
from app.models.wallet import Wallet


def test_accounting_summary_separates_liabilities_from_untracked_cash_sources():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    try:
        with Session(engine, expire_on_commit=False) as db:
            user_id = uuid.uuid4()
            wallet = Wallet(
                id=uuid.uuid4(), user_id=user_id, wallet_number=f"W-{uuid.uuid4().hex}",
                currency="NGN", balance=Decimal("500.00"), status="active",
            )
            db.add(User(
                id=user_id, email=f"accounting-{user_id.hex}@test.invalid",
                password_hash="test-only", referral_code=f"R-{user_id.hex[:12]}",
                is_active=True,
            ))
            db.add(wallet)
            db.flush()

            def transaction(reference, kind, direction, amount, status="completed"):
                amount = Decimal(amount)
                db.add(Transaction(
                    id=uuid.uuid4(), wallet_id=wallet.id, reference=reference,
                    transaction_type=kind, direction=direction, amount=amount,
                    balance_before=Decimal("0.00"), balance_after=Decimal("0.00"),
                    currency="NGN", status=status,
                ))

            transaction("pending-withdrawal", "withdrawal", "debit", "100.00", "pending")
            transaction("pending-data", "data_purchase", "debit", "550.00", "pending")
            transaction("completed-airtime", "airtime_purchase", "debit", "100.00")
            transaction("airtime-refund", "airtime_purchase_refund", "credit", "100.00")
            transaction("referral-reward", "referral_bonus", "credit", "5.00")
            db.commit()

            summary = customer_wallet_flows_summary(_admin=None, db=db)

            assert summary["wallet_balances"] == Decimal("500.00")
            assert summary["customer_wallet_liabilities"] == Decimal("600.00")
            assert summary["pending_purchase_count"] == 1
            assert summary["pending_purchase_amount"] == Decimal("550.00")
            assert summary["successful_purchase_total"] == Decimal("100.00")
            assert summary["customer_refunds_total"] == Decimal("100.00")
            assert summary["referral_rewards_total"] == Decimal("5.00")
            assert summary["provider_float"] is None
            assert summary["pending_settlements"] is None
            assert summary["withdrawable_bank_cash"] is None
            assert get_platform_wallet(admin=None, db=db) is None
            assert db.query(app.models.PlatformWallet).count() == 0
    finally:
        engine.dispose()
