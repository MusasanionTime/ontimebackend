import hashlib
import hmac
import json
import time
import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

import app.models  # noqa: F401
from app.api.v1.routes.bigisub_webhooks import bigisub_settled_webhook


def _run_async(coroutine):
    # The webhook's only await is Request.body() over an in-memory receiver.
    # Drive that immediately completed coroutine without creating a Windows
    # event loop (which opens a local socket pair and is blocked in CI).
    iterator = coroutine.__await__()
    try:
        iterator.send(None)
    except StopIteration as completed:
        return completed.value
    raise AssertionError("Test webhook unexpectedly performed asynchronous I/O")
from app.core.config import settings
from app.database.base import Base
from app.models.data_pricing import DataPlanPrice, DataSaleAccounting
from app.models.platform_wallet import PlatformTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.models.wallet import Wallet
from app.bigisub.reconciliation import verify_bigisub_signature


@pytest.fixture
def session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def seed_pending_data_purchase(db):
    user_id = uuid.uuid4()
    user = User(
        id=user_id,
        email=f"buyer-{uuid.uuid4().hex[:10]}@test.invalid",
        password_hash="test-only",
        referral_code=f"B{uuid.uuid4().hex[:10]}",
        is_active=True,
    )
    wallet = Wallet(
        id=uuid.uuid4(), user_id=user_id, wallet_number=f"W{uuid.uuid4().hex[:12]}",
        currency="NGN", balance=Decimal("0.00"), status="active",
    )
    price = DataPlanPrice(
        id=uuid.uuid4(), provider="bigisub", network_id=1, plan_id=23,
        network_name="Test", plan_name="Test plan", approved_supplier_cost=Decimal("900.00"),
        observed_supplier_cost=Decimal("900.00"), selling_price=Decimal("1000.00"), is_active=True,
    )
    transaction = Transaction(
        id=uuid.uuid4(), wallet_id=wallet.id, reference=f"ONTIME-DATA-{uuid.uuid4().hex[:14]}",
        transaction_type="data_purchase", direction="debit", amount=Decimal("1000.00"),
        balance_before=Decimal("1000.00"), balance_after=Decimal("0.00"), currency="NGN",
        status="pending", provider="bigisub", provider_reference="DataTransactionTest01",
        provider_metadata={
            "data_revenue_accounting_required": True,
            "data_request": {"network": 1, "plan": 23, "phone_number": "08012345678"},
            "commission_purchase_amount": "1000.00",
            "data_pricing": {
                "data_plan_price_id": str(price.id), "network_id": 1, "plan_id": 23,
                "supplier_cost": "900.00", "selling_price": "1000.00", "applicable_fees": "0.00",
            },
        },
    )
    db.add_all([user, wallet, price, transaction])
    db.commit()
    return transaction, wallet


def signed_request(monkeypatch, payload):
    secret = "whsec_unit_test_only"
    monkeypatch.setattr(settings, "BIGISUB_WEBHOOK_SECRET", secret)
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    headers = [
        (b"x-timestamp", timestamp.encode()),
        (b"x-signature", signature.encode()),
        (b"x-rif-event", payload["event"].encode()),
        (b"idempotency-key", payload["event_id"].encode()),
    ]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "https", "path": "/api/v1/webhooks/bigisub/settled",
        "raw_path": b"/api/v1/webhooks/bigisub/settled", "query_string": b"",
        "headers": headers, "client": ("127.0.0.1", 1234), "server": ("test", 443),
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def settled_payload(transaction, status="successful", *, event_id=None, amount="900.00"):
    return {
        "event": "transaction.settled",
        "event_id": event_id or f"txn_{uuid.uuid4().hex}_{status}",
        "occurred_at": "2026-11-23T12:00:00Z",
        "source": "bigisub",
        "data": {
            "reference": transaction.provider_reference,
            "request_id": transaction.reference,
            "service": "data",
            "status": status,
            "amount": amount,
            "channel": "partner_api",
        },
    }


def test_bigisub_signature_requires_exact_raw_body_and_fresh_timestamp():
    secret = "whsec_unit_test_only"
    timestamp = str(int(time.time()))
    body = b'{"event":"transaction.settled"}'
    signature = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()

    assert verify_bigisub_signature(secret=secret, raw_body=body, timestamp=timestamp, signature=signature)
    assert not verify_bigisub_signature(secret=secret, raw_body=body + b" ", timestamp=timestamp, signature=signature)
    assert not verify_bigisub_signature(secret=secret, raw_body=body, timestamp=str(int(timestamp) - 301), signature=signature)


def test_signed_success_callback_posts_sale_once_and_duplicate_is_ignored(session, monkeypatch):
    transaction, _wallet = seed_pending_data_purchase(session)
    payload = settled_payload(transaction, event_id=f"txn_{uuid.uuid4().hex}_successful")

    first = _run_async(bigisub_settled_webhook(signed_request(monkeypatch, payload), session))
    second = _run_async(bigisub_settled_webhook(signed_request(monkeypatch, payload), session))

    assert first["status"] == "processed_success"
    assert second["status"] == "duplicate_ignored"
    assert session.get(Transaction, transaction.id).status == "completed"
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 1
    assert session.scalar(select(func.count(PlatformTransaction.id))) == 2


def test_signed_failure_callback_refunds_once_without_recognizing_revenue(session, monkeypatch):
    transaction, wallet = seed_pending_data_purchase(session)
    payload = settled_payload(transaction, status="failed", event_id=f"txn_{uuid.uuid4().hex}_failed")

    result = _run_async(bigisub_settled_webhook(signed_request(monkeypatch, payload), session))
    duplicate = _run_async(bigisub_settled_webhook(signed_request(monkeypatch, payload), session))

    assert result["status"] == "processed_failure"
    assert duplicate["status"] == "duplicate_ignored"
    assert session.get(Transaction, transaction.id).status == "refunded"
    assert session.get(Wallet, wallet.id).balance == Decimal("1000.00")
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 0
    assert session.scalar(select(func.count(Transaction.id)).where(Transaction.transaction_type == "data_purchase_refund")) == 1


def test_signed_callback_amount_mismatch_does_not_change_wallet_or_revenue(session, monkeypatch):
    transaction, wallet = seed_pending_data_purchase(session)
    payload = settled_payload(transaction, amount="901.00")

    result = _run_async(bigisub_settled_webhook(signed_request(monkeypatch, payload), session))

    assert result.status_code == 202
    assert session.get(Transaction, transaction.id).status == "pending"
    assert session.get(Wallet, wallet.id).balance == Decimal("0.00")
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 0


def test_conflicting_late_status_is_flagged_without_double_credit(session, monkeypatch):
    transaction, wallet = seed_pending_data_purchase(session)
    success = settled_payload(transaction, event_id=f"txn_{uuid.uuid4().hex}_successful")
    _run_async(bigisub_settled_webhook(signed_request(monkeypatch, success), session))
    conflict = settled_payload(transaction, status="failed", event_id=f"txn_{uuid.uuid4().hex}_failed")

    result = _run_async(bigisub_settled_webhook(signed_request(monkeypatch, conflict), session))

    assert result["status"] == "conflict_review"
    assert session.get(Transaction, transaction.id).status == "completed"
    assert session.get(Wallet, wallet.id).balance == Decimal("0.00")
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 1


def test_invalid_signature_is_rejected_without_event_or_wallet_mutation(session, monkeypatch):
    transaction, wallet = seed_pending_data_purchase(session)
    request = signed_request(monkeypatch, settled_payload(transaction))
    scope = dict(request.scope)
    scope["headers"] = [
        (key, value) for key, value in request.headers.raw
        if key.lower() not in {b"x-timestamp", b"x-signature"}
    ] + [(b"x-timestamp", b"1"), (b"x-signature", b"0" * 64)]
    request = Request(scope, request._receive)

    with pytest.raises(HTTPException) as exc:
        _run_async(bigisub_settled_webhook(request, session))

    assert exc.value.status_code == 401
    assert session.get(Wallet, wallet.id).balance == Decimal("0.00")
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 0
