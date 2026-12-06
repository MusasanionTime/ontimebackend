from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from app.bigisub.historical_reconciliation import _review_one


class RequeryService:
    def __init__(self, response):
        self.response = response

    def requery_transaction_status(self, _reference):
        return self.response


def _pending_transaction():
    return SimpleNamespace(
        id="test-transaction-id",
        reference="ONTIME-AIRTIME-TEST-001",
        transaction_type="airtime_purchase",
        status="pending",
        amount=Decimal("100.00"),
        currency="NGN",
        provider_reference="BIGISUB-TEST-001",
        created_at=datetime.now(timezone.utc),
        provider_metadata={"bigisub_reconciliation_amount": "100.00"},
    )


def test_historical_read_only_review_marks_confirmed_failure_candidate():
    report = _review_one(
        _pending_transaction(),
        RequeryService({
            "success": True,
            "data": {
                "tranx_id": "BIGISUB-TEST-001",
                "service_type": "airtime",
                "amount": "100.00",
                "new_status": "failed",
            },
        }),
        customer_id="customer-test-id",
        existing_refund_status=None,
    )
    assert report["eligible_for_refund"] is True
    assert report["eligible_refund_amount"] == "100.00"
    assert report["customer_id"] == "customer-test-id"
    assert report["existing_refund_status"] is None
    assert report["manual_review_required"] is False
    assert report["review"] == "provider_confirmed_failure_refund_candidate"


def test_historical_review_does_not_mark_amount_mismatch_refundable():
    report = _review_one(
        _pending_transaction(),
        RequeryService({
            "success": True,
            "data": {
                "tranx_id": "BIGISUB-TEST-001",
                "service_type": "airtime",
                "amount": "90.00",
                "new_status": "failed",
            },
        }),
        customer_id="customer-test-id",
        existing_refund_status=None,
    )
    assert report["eligible_for_refund"] is False
    assert report["review"] == "provider_amount_mismatch"


def test_historical_review_does_not_mark_unknown_provider_state_refundable():
    report = _review_one(
        _pending_transaction(),
        RequeryService({
            "success": True,
            "data": {
                "tranx_id": "BIGISUB-TEST-001",
                "service_type": "airtime",
                "amount": "100.00",
                "new_status": "processing",
            },
        }),
        customer_id="customer-test-id",
        existing_refund_status=None,
    )
    assert report["eligible_for_refund"] is False
    assert report["review"] == "provider_status_pending_or_unrecognized"


def test_historical_review_does_not_recommend_duplicate_refund():
    report = _review_one(
        _pending_transaction(),
        RequeryService({
            "success": True,
            "data": {
                "tranx_id": "BIGISUB-TEST-001",
                "service_type": "airtime",
                "amount": "100.00",
                "new_status": "failed",
            },
        }),
        customer_id="customer-test-id",
        existing_refund_status="completed",
    )
    assert report["eligible_for_refund"] is False
    assert report["manual_review_required"] is True
    assert report["existing_refund_status"] == "completed"
    assert report["review"] == "refund_already_exists_manual_review"
