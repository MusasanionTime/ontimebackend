from datetime import datetime, timezone
from decimal import Decimal
import uuid

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.database.base import Base
from app.api.v1.routes.admin_bigisub import list_bigisub_reconciliation_history
from app.models.transaction import Transaction
from app.models.user import User
from app.models.wallet import Wallet
from app.bigisub import reconciliation_worker


class ResultCheckerProvider:
    def __init__(self, result):
        self.result = result
        self.get_calls = []
        self.requery_calls = []

    def get_transaction_status(self, reference):
        self.get_calls.append(reference)
        return self.result

    def requery_transaction_status(self, reference):
        self.requery_calls.append(reference)
        raise AssertionError("Result checker reconciliation must use status GET only.")


def _seed_result_checker(factory):
    user_id = uuid.uuid4()
    wallet_id = uuid.uuid4()
    reference = f"ONTIME-RC-{uuid.uuid4().hex[:18]}"
    provider_reference = f"BigiSub-{uuid.uuid4().hex[:16]}"
    with factory() as db:
        db.add(User(
            id=user_id,
            email=f"worker-{uuid.uuid4().hex[:12]}@test.invalid",
            password_hash="test-only",
            referral_code=f"W{uuid.uuid4().hex[:10]}",
            is_active=True,
        ))
        db.add(Wallet(
            id=wallet_id,
            user_id=user_id,
            wallet_number=f"W{uuid.uuid4().hex[:12]}",
            currency="NGN",
            balance=Decimal("900.00"),
            status="active",
        ))
        transaction = Transaction(
            id=uuid.uuid4(),
            wallet_id=wallet_id,
            reference=reference,
            transaction_type="result_checker_purchase",
            direction="debit",
            amount=Decimal("100.00"),
            balance_before=Decimal("1000.00"),
            balance_after=Decimal("900.00"),
            currency="NGN",
            status="pending",
            provider="bigisub",
            provider_reference=provider_reference,
            provider_metadata={"bigisub_reconciliation_amount": "100.00"},
        )
        db.add(transaction)
        db.commit()
        return transaction.id, wallet_id, reference, provider_reference


def test_result_checker_status_lookup_confirms_failure_and_refunds_original_debit(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    tx_id, wallet_id, reference, provider_reference = _seed_result_checker(factory)
    provider = ResultCheckerProvider({
        "success": True,
        "data": {
            "transaction_id": provider_reference,
            "service_type": "result_checker",
            "amount": "100.00",
            "status": "failed",
        },
    })
    monkeypatch.setattr(reconciliation_worker, "MAX_ATTEMPTS", 12)
    with factory() as db:
        assert db.get(Wallet, wallet_id).balance == Decimal("900.00")

    assert reconciliation_worker.reconcile_once(
        service=provider,
        session_factory=factory,
    ) == 1

    with factory() as db:
        transaction = db.get(Transaction, tx_id)
        wallet = db.get(Wallet, wallet_id)
        refund = db.scalar(select(Transaction).where(Transaction.reference == f"{reference}-REFUND"))
        assert transaction.status == "refunded"
        assert wallet.balance == Decimal("1000.00")
        assert refund is not None
        assert refund.amount == Decimal("100.00")
    assert provider.get_calls == [provider_reference]
    assert provider.requery_calls == []
    engine.dispose()


def test_retry_cap_escalates_but_keeps_reconciliation_scheduled():
    row = type("PendingRow", (), {})()
    row.provider_metadata = {}
    metadata = {"bigisub_requery_count": reconciliation_worker.MAX_ATTEMPTS - 1}
    now = datetime.now(timezone.utc)

    reconciliation_worker._schedule_retry(row, metadata, now, "Provider unavailable")

    assert metadata["bigisub_manual_review_required"] is True
    assert datetime.fromisoformat(metadata["bigisub_next_requery_at"]) > now
    assert reconciliation_worker._due(metadata, now + reconciliation_worker.timedelta(hours=7)) is True


def test_admin_history_exposes_original_debit_and_linked_refund():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    tx_id, _wallet_id, reference, _provider_reference = _seed_result_checker(factory)
    with factory() as db:
        transaction = db.get(Transaction, tx_id)
        transaction.status = "refunded"
        db.add(Transaction(
            wallet_id=transaction.wallet_id,
            reference=f"{reference}-REFUND",
            transaction_type="result_checker_refund",
            direction="credit",
            amount=Decimal("100.00"),
            balance_before=Decimal("900.00"),
            balance_after=Decimal("1000.00"),
            currency="NGN",
            status="completed",
            provider="bigisub",
        ))
        db.commit()
        report = list_bigisub_reconciliation_history(
            search=None, transaction_status="all", page=1, page_size=25,
            _admin=None, db=db,
        )
        item = next(entry for entry in report["items"] if entry["reference"] == reference)
        assert item["amount"] == Decimal("100.00")
        assert item["status"] == "refunded"
        assert item["refund"]["reference"] == f"{reference}-REFUND"
        assert item["refund"]["amount"] == Decimal("100.00")
    engine.dispose()
