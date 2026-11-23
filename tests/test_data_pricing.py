from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.api.v1.routes.admin_data_pricing import sync_data_catalogue, update_data_plan_price
from app.api.v1.routes.admin_platform_wallet import get_platform_wallet, platform_wallet_transactions
from app.api.v1.routes import bigisub as bigisub_routes
from app.api.v1.routes.bigisub import DataPurchaseRequest, get_data_plans, purchase_data
from app.commission.service import finalize_confirmed_purchase, record_provider_success
from app.data_pricing.service import extract_data_plans
from app.database.base import Base
from app.models.admin import Admin
from app.models.admin_audit_log import AdminAuditLog
from app.models.data_pricing import DataPlanPrice, DataPlanPriceHistory, DataSaleAccounting
from app.models.platform_wallet import PlatformTransaction, PlatformWallet
from app.models.transaction import Transaction
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.data_pricing import DataPlanPriceUpdate


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    db = factory()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def seed_admin(db):
    admin = Admin(id=uuid4(), email=f"admin-{uuid4().hex[:8]}@example.test", password_hash="test-hash", role="super_admin", is_active=True)
    db.add(admin)
    db.commit()
    return admin


def seed_price(db, *, active=False):
    row = DataPlanPrice(
        id=uuid4(), provider="bigisub", network_id=1, plan_id=23,
        network_name="MTN", plan_name="5GB", plan_volume="5GB", validity="30 days",
        approved_supplier_cost=Decimal("900.00"), observed_supplier_cost=Decimal("900.00"),
        selling_price=None, is_active=active, supplier_disabled=False, revision=0,
    )
    db.add(row)
    db.commit()
    return row


def test_extract_catalogue_uses_decimal_supplier_cost_and_actual_provider_ids():
    plans = extract_data_plans({"data": [{"id": 23, "network": 1, "network_name": "MTN", "name": "5GB", "plan_amount": "900.00"}]})
    assert plans[0]["network_id"] == 1
    assert plans[0]["plan_id"] == 23
    assert plans[0]["supplier_cost"] == Decimal("900.00")


def test_catalogue_sync_creates_unpriced_inactive_plan_and_does_not_enable_it(session):
    admin = seed_admin(session)
    request = SimpleNamespace(client=None, headers={})

    class FakeBigiSub:
        def get_data_plans(self):
            return {"data": [{"id": 23, "network": 1, "network_name": "MTN", "name": "5GB", "plan_amount": "900", "plan_disabled": "false"}]}

    result = sync_data_catalogue(request, admin, session, FakeBigiSub())
    row = session.scalar(select(DataPlanPrice))
    assert result["new_plans"] == 1
    assert row is not None and row.selling_price is None and row.is_active is False
    assert session.scalar(select(func.count(AdminAuditLog.id))) == 1


def test_price_update_requires_nonnegative_margin_and_records_history(session):
    admin = seed_admin(session)
    row = seed_price(session)
    request = SimpleNamespace(client=None, headers={})
    payload = DataPlanPriceUpdate(selling_price=Decimal("1000.00"), is_active=True, reason="Approved margin update")
    result = update_data_plan_price(1, 23, payload, request, admin, session)
    assert result["selling_price"] == Decimal("1000.00")
    assert result["margin"] == Decimal("100.00")
    history = session.scalars(select(DataPlanPriceHistory).where(DataPlanPriceHistory.data_plan_price_id == row.id)).all()
    assert len(history) == 1 and history[0].revision == 1 and history[0].reason == "Approved margin update"

    with pytest.raises(HTTPException) as exc:
        update_data_plan_price(1, 23, DataPlanPriceUpdate(selling_price=Decimal("899.99"), is_active=True, reason="Bad negative margin"), request, admin, session)
    assert exc.value.status_code == 422


def test_supplier_cost_changes_require_explicit_acceptance_before_activation(session):
    admin = seed_admin(session)
    row = seed_price(session)
    row.observed_supplier_cost = Decimal("950.00")
    session.commit()
    payload = DataPlanPriceUpdate(selling_price=Decimal("1000.00"), is_active=True, reason="Activate plan")
    with pytest.raises(HTTPException) as exc:
        update_data_plan_price(1, 23, payload, SimpleNamespace(client=None, headers={}), admin, session)
    assert exc.value.status_code == 409


def test_confirmed_data_purchase_posts_unique_sales_and_cost_ledger_entries(session):
    user = User(id=uuid4(), email="buyer@example.test", password_hash="test-hash", referral_code=f"B{uuid4().hex[:10]}", first_name="Test", last_name="Buyer", is_active=True)
    wallet = Wallet(id=uuid4(), user_id=user.id, wallet_number=f"W{uuid4().hex[:12]}", currency="NGN", balance=Decimal("0.00"), status="active")
    price = seed_price(session, active=True)
    transaction = Transaction(
        id=uuid4(), wallet_id=wallet.id, reference=f"ONTIME-DATA-{uuid4().hex.upper()}",
        transaction_type="data_purchase", direction="debit", amount=Decimal("1000.00"),
        balance_before=Decimal("1000.00"), balance_after=Decimal("0.00"), currency="NGN",
        status="pending", provider="bigisub", provider_reference="BIGISUB-TEST-1",
        provider_metadata={
            "commission_purchase_amount": "1000.00",
            "data_revenue_accounting_required": True,
            "data_pricing": {"data_plan_price_id": str(price.id), "network_id": 1, "plan_id": 23,
                "supplier_cost": "900.00", "selling_price": "1000.00", "applicable_fees": "0.00"},
        },
    )
    session.add_all([user, wallet, transaction]); session.commit()
    record_provider_success(session, purchase_transaction_id=transaction.id, provider="bigisub", provider_reference="BIGISUB-TEST-1", service_category="data")
    finalize_confirmed_purchase(session, purchase_transaction_id=transaction.id, service_category="data", provider="bigisub")
    finalize_confirmed_purchase(session, purchase_transaction_id=transaction.id, service_category="data", provider="bigisub")

    sale = session.scalar(select(DataSaleAccounting).where(DataSaleAccounting.source_transaction_id == transaction.id))
    ledger = session.scalars(select(PlatformTransaction).order_by(PlatformTransaction.created_at)).all()
    platform_wallet = session.scalar(select(PlatformWallet))
    assert sale is not None and sale.gross_profit == Decimal("100.00")
    assert len(ledger) == 2
    assert {(item.transaction_type, item.direction, item.amount) for item in ledger} == {
        ("data_sales_revenue", "credit", Decimal("1000.00")),
        ("data_supplier_cost", "debit", Decimal("900.00")),
    }
    assert platform_wallet is not None and platform_wallet.balance == Decimal("100.00")
    assert transaction.status == "completed"


def test_data_purchase_uses_backend_selling_price_and_creates_sale_only_after_success(session, monkeypatch):
    user = User(id=uuid4(), email="buy-data@example.test", password_hash="test-hash", referral_code=f"D{uuid4().hex[:10]}", first_name="Test", last_name="Buyer", is_active=True, transaction_pin_hash="test")
    wallet = Wallet(id=uuid4(), user_id=user.id, wallet_number=f"W{uuid4().hex[:12]}", currency="NGN", balance=Decimal("1200.00"), status="active")
    price = DataPlanPrice(
        id=uuid4(), provider="bigisub", network_id=1, plan_id=23, network_name="MTN", plan_name="5GB",
        approved_supplier_cost=Decimal("900.00"), observed_supplier_cost=Decimal("900.00"),
        selling_price=Decimal("1000.00"), is_active=True, supplier_disabled=False, revision=1,
    )
    session.add_all([user, wallet, price]); session.commit()
    monkeypatch.setattr(bigisub_routes, "_verify_transaction_pin", lambda *_args: None)
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_PROVIDER_PIN", "test-provider-pin")
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_DATA_PURCHASE_PATH", "/test-only/provider-path")

    class FakeBigiSub:
        def get_data_plans(self):
            return {"data": [{"id": 23, "network": 1, "network_name": "MTN", "name": "5GB", "plan_amount": "900.00"}]}

        def purchase_data(self, **_kwargs):
            return {"success": True, "data": {"status": "successful", "transaction_id": "SAFE-TEST-REF"}}

    request = DataPurchaseRequest(network=1, plan=23, phone_number="08012345678", transaction_pin="1234", idempotency_key="mobile-request-key-0001")
    result = purchase_data(request, user, session, FakeBigiSub())
    txn = session.scalar(select(Transaction).where(Transaction.reference == result["reference"]))
    sale = session.scalar(select(DataSaleAccounting).where(DataSaleAccounting.source_transaction_id == txn.id))
    wallet_after = session.get(Wallet, wallet.id)
    assert result["status"] == "successful"
    assert txn.amount == Decimal("1000.00")
    assert wallet_after.balance == Decimal("200.00")
    assert sale is not None and sale.supplier_cost == Decimal("900.00") and sale.gross_profit == Decimal("100.00")

    class MustNotCallProvider:
        def get_data_plans(self):
            raise AssertionError("duplicate idempotent request must not call BigiSub")
        def purchase_data(self, **_kwargs):
            raise AssertionError("duplicate idempotent request must not repeat purchase")

    duplicate = purchase_data(request, user, session, MustNotCallProvider())
    assert duplicate["reference"] == result["reference"]
    assert session.get(Wallet, wallet.id).balance == Decimal("200.00")
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 1


def test_pending_and_failed_data_purchases_do_not_recognize_sales(session, monkeypatch):
    user = User(id=uuid4(), email="buy-pending@example.test", password_hash="test-hash", referral_code=f"P{uuid4().hex[:10]}", first_name="Test", last_name="Buyer", is_active=True, transaction_pin_hash="test")
    wallet = Wallet(id=uuid4(), user_id=user.id, wallet_number=f"W{uuid4().hex[:12]}", currency="NGN", balance=Decimal("2200.00"), status="active")
    price = DataPlanPrice(
        id=uuid4(), provider="bigisub", network_id=1, plan_id=23, network_name="MTN", plan_name="5GB",
        approved_supplier_cost=Decimal("900.00"), observed_supplier_cost=Decimal("900.00"),
        selling_price=Decimal("1000.00"), is_active=True, supplier_disabled=False, revision=1,
    )
    session.add_all([user, wallet, price]); session.commit()
    monkeypatch.setattr(bigisub_routes, "_verify_transaction_pin", lambda *_args: None)
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_PROVIDER_PIN", "test-provider-pin")
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_DATA_PURCHASE_PATH", "/test-only/provider-path")

    class FakePending:
        def get_data_plans(self):
            return {"data": [{"id": 23, "network": 1, "plan_amount": "900.00"}]}
        def purchase_data(self, **_kwargs):
            return {"success": True, "data": {"status": "processing", "transaction_id": "PENDING-TEST-REF"}}

    request = DataPurchaseRequest(network=1, plan=23, phone_number="08012345678", transaction_pin="1234")
    result = purchase_data(request, user, session, FakePending())
    pending_txn = session.scalar(select(Transaction).where(Transaction.reference == result["reference"]))
    assert result["status"] == "pending" and pending_txn.status == "pending"
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 0

    class FakeFailed:
        def get_data_plans(self):
            return {"data": [{"id": 23, "network": 1, "plan_amount": "900.00"}]}
        def purchase_data(self, **_kwargs):
            return {"success": False, "data": {"status": "failed", "transaction_id": "FAILED-TEST-REF"}, "message": "Test provider rejection"}

    with pytest.raises(HTTPException) as exc:
        purchase_data(request, user, session, FakeFailed())
    assert exc.value.status_code == 400
    assert session.scalar(select(func.count(DataSaleAccounting.id))) == 0
    assert session.get(Wallet, wallet.id).balance == Decimal("1200.00")


def test_customer_plan_feed_tracks_admin_price_updates_without_exposing_supplier_cost(session, monkeypatch):
    admin = seed_admin(session)
    catalog_rows = [
        {"id": 23, "network": 1, "network_name": "MTN", "name": "1GB", "plan_volume": "1GB", "validity": "30 days", "plan_amount": "450.00"},
        {"id": 31, "network": 2, "network_name": "Glo", "name": "2GB", "plan_volume": "2GB", "validity": "30 days", "plan_amount": "300.00"},
        {"id": 41, "network": 3, "network_name": "Airtel", "name": "3GB", "plan_volume": "3GB", "validity": "30 days", "plan_amount": "400.00"},
        {"id": 51, "network": 4, "network_name": "9mobile", "name": "4GB", "plan_volume": "4GB", "validity": "30 days", "plan_amount": "500.00"},
        {"id": 24, "network": 1, "network_name": "MTN", "name": "2GB", "plan_volume": "2GB", "validity": "7 days", "plan_amount": "250.00"},
    ]

    class FakeBigiSub:
        def get_data_plans(self):
            return {"data": catalog_rows}

    for row in catalog_rows:
        cost = Decimal(row["plan_amount"])
        session.add(DataPlanPrice(
            id=uuid4(), provider="bigisub", network_id=row["network"], plan_id=row["id"],
            network_name=row["network_name"], plan_name=row["name"], plan_volume=row["plan_volume"],
            validity=row["validity"], approved_supplier_cost=cost, observed_supplier_cost=cost,
            selling_price=None if row["id"] == 24 else cost + Decimal("50.00"),
            is_active=True, supplier_disabled=False, revision=0,
        ))
    session.commit()

    request = SimpleNamespace(client=None, headers={})
    mtn_price = session.scalar(select(DataPlanPrice).where(DataPlanPrice.network_id == 1, DataPlanPrice.plan_id == 23))
    update_data_plan_price(1, 23, DataPlanPriceUpdate(selling_price=Decimal("500.00"), is_active=True, reason="Set staging price"), request, admin, session)

    def plan_feed():
        return get_data_plans(SimpleNamespace(id=uuid4()), session, FakeBigiSub())["data"]

    first = {(row["network_id"], row["plan_id"]): row for row in plan_feed()}
    assert first[(1, 23)]["selling_price"] == "500.00"
    update_data_plan_price(1, 23, DataPlanPriceUpdate(selling_price=Decimal("550.00"), is_active=True, reason="Update staging price"), request, admin, session)
    refreshed = {(row["network_id"], row["plan_id"]): row for row in plan_feed()}
    assert refreshed[(1, 23)]["selling_price"] == "550.00"
    assert [refreshed[(network, plan)]["selling_price"] for network, plan in [(2, 31), (3, 41), (4, 51)]] == ["350.00", "450.00", "550.00"]
    assert refreshed[(1, 24)]["is_active"] is True
    assert refreshed[(1, 24)]["selling_price"] is None
    assert all("plan_amount" not in row and "supplier_cost" not in row for row in refreshed.values())
    assert mtn_price is not None

    user = User(id=uuid4(), email="current-price-buyer@example.test", password_hash="test-hash", referral_code=f"C{uuid4().hex[:10]}", first_name="Price", last_name="Buyer", is_active=True, transaction_pin_hash="test")
    wallet = Wallet(id=uuid4(), user_id=user.id, wallet_number=f"W{uuid4().hex[:12]}", currency="NGN", balance=Decimal("1000.00"), status="active")
    session.add_all([user, wallet])
    session.commit()
    monkeypatch.setattr(bigisub_routes, "_verify_transaction_pin", lambda *_args: None)
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_PROVIDER_PIN", "test-provider-pin")
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_DATA_PURCHASE_PATH", "/test-only/provider-path")

    class PurchasingBigiSub(FakeBigiSub):
        def purchase_data(self, **_kwargs):
            return {"success": True, "data": {"status": "successful", "transaction_id": "CURRENT-PRICE-TEST"}}

    # Any client-supplied amount is ignored; only network/plan select the
    # admin price that was read from the database for this purchase.
    payload = DataPurchaseRequest.model_validate({
        "network": 1, "plan": 23, "phone_number": "08012345678",
        "transaction_pin": "1234", "idempotency_key": "current-price-test-0001",
        "amount": "450.00",
    })
    result = purchase_data(payload, user, session, PurchasingBigiSub())
    charged = session.scalar(select(Transaction).where(Transaction.reference == result["reference"]))
    assert result["status"] == "successful"
    assert charged.amount == Decimal("550.00")
    assert charged.provider_metadata["data_pricing"]["selling_price"] == "550.00"
    assert charged.provider_metadata["data_pricing"]["supplier_cost"] == "450.00"
    assert session.get(Wallet, wallet.id).balance == Decimal("450.00")


@pytest.mark.parametrize(
    ("active", "selling_price"),
    [(False, Decimal("500.00")), (True, None)],
)
def test_inactive_or_unpriced_plan_cannot_be_purchased(session, monkeypatch, active, selling_price):
    user = User(id=uuid4(), email=f"unavailable-{uuid4().hex[:8]}@example.test", password_hash="test-hash", referral_code=f"U{uuid4().hex[:10]}", first_name="Test", last_name="Buyer", is_active=True, transaction_pin_hash="test")
    wallet = Wallet(id=uuid4(), user_id=user.id, wallet_number=f"W{uuid4().hex[:12]}", currency="NGN", balance=Decimal("1000.00"), status="active")
    session.add_all([user, wallet, DataPlanPrice(
        id=uuid4(), provider="bigisub", network_id=1, plan_id=23, network_name="MTN", plan_name="1GB",
        approved_supplier_cost=Decimal("450.00"), observed_supplier_cost=Decimal("450.00"),
        selling_price=selling_price, is_active=active, supplier_disabled=False, revision=1,
    )])
    session.commit()
    monkeypatch.setattr(bigisub_routes, "_verify_transaction_pin", lambda *_args: None)
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_PROVIDER_PIN", "test-provider-pin")
    monkeypatch.setattr(bigisub_routes.settings, "BIGISUB_DATA_PURCHASE_PATH", "/test-only/provider-path")

    class FakeBigiSub:
        def get_data_plans(self):
            return {"data": [{"id": 23, "network": 1, "network_name": "MTN", "name": "1GB", "plan_amount": "450.00"}]}
        def purchase_data(self, **_kwargs):
            raise AssertionError("Inactive or unpriced plan must not be submitted to provider")

    with pytest.raises(HTTPException) as exc:
        purchase_data(DataPurchaseRequest(network=1, plan=23, phone_number="08012345678", transaction_pin="1234"), user, session, FakeBigiSub())
    assert exc.value.status_code == 409
    assert session.get(Wallet, wallet.id).balance == Decimal("1000.00")


def test_platform_wallet_get_endpoints_do_not_create_wallets(session):
    admin = seed_admin(session)

    assert get_platform_wallet(admin, session) is None
    assert platform_wallet_transactions(admin, session) == []
    assert session.scalar(select(func.count(PlatformWallet.id))) == 0
