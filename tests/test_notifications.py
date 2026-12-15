import uuid
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.api.v1.routes.notifications import list_notifications, mark_notification_read
from app.database.base import Base
from app.models.transaction import Transaction
from app.models.user import User
from app.models.user_notification import UserNotification
from app.models.wallet import Wallet


def test_financial_notifications_are_transactional_deduplicated_and_owner_scoped():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    with factory() as db:
        user = User(id=uuid.uuid4(), email="notify@test.invalid", password_hash="test", referral_code="N0001", is_active=True)
        other = User(id=uuid.uuid4(), email="other-notify@test.invalid", password_hash="test", referral_code="N0002", is_active=True)
        wallet = Wallet(id=uuid.uuid4(), user_id=user.id, wallet_number="WN00001", currency="NGN", balance=Decimal("0.00"), status="active")
        tx = Transaction(
            id=uuid.uuid4(), wallet_id=wallet.id, reference="ONTIME-NOTIFY-1",
            transaction_type="data_purchase", direction="debit", amount=Decimal("550.00"),
            balance_before=Decimal("1000.00"), balance_after=Decimal("450.00"),
            currency="NGN", status="pending", provider="bigisub", provider_reference="provider-1",
        )
        db.add_all([user, other, wallet, tx])
        db.commit()
        pending = db.scalar(select(UserNotification).where(UserNotification.event_type == "purchase_pending"))
        assert pending is not None
        assert pending.user_id == user.id

        tx.status = "completed"
        db.commit()
        tx.status = "completed"
        db.commit()
        assert db.scalar(select(func.count(UserNotification.id)).where(UserNotification.transaction_id == tx.id)) == 2

        visible = list_notifications(limit=50, before=None, user=user, db=db)
        assert visible["unread_count"] == 2
        try:
            mark_notification_read(notification_id=pending.id, user=other, db=db)
        except HTTPException as exc:
            assert exc.status_code == 404
        else:
            raise AssertionError("A different customer must not read another customer's notification.")

        result = mark_notification_read(notification_id=pending.id, user=user, db=db)
        assert result["success"] is True
        assert db.get(UserNotification, pending.id).read_at is not None
    engine.dispose()
