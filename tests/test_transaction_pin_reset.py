import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.auth.security import verify_transaction_pin
from app.auth.transaction_pin_reset import create_challenge, reset_transaction_pin, verify_challenge
from app.database.base import Base
from app.models.transaction_pin_reset import TransactionPinResetChallenge
from app.models.user import User
from app.models.user_notification import UserNotification


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    user = User(id=uuid.uuid4(), email=f"reset-{uuid.uuid4().hex}@example.test", password_hash="test", referral_code=f"R{uuid.uuid4().hex[:12]}", is_active=True, is_verified=True, transaction_pin_hash="old-hash")
    session.add(user)
    session.commit()
    try:
        yield session, user
    finally:
        session.close()
        engine.dispose()


def test_pin_reset_is_customer_bound_single_use_and_notifies(db):
    session, user = db
    challenge, otp = create_challenge(session, user, "192.0.2.10")
    challenge_id = challenge.id
    authorization = verify_challenge(session, user, challenge_id, otp)
    reset_transaction_pin(session, user, challenge_id, authorization, "4826")
    session.refresh(user)
    assert verify_transaction_pin("4826", user.transaction_pin_hash)
    assert not verify_transaction_pin("1357", user.transaction_pin_hash)
    row = session.get(TransactionPinResetChallenge, challenge_id)
    assert row.status == "completed" and row.consumed_at and row.completed_at
    assert row.otp_hash != otp and row.authorization_hash is None
    note = session.query(UserNotification).filter_by(event_key=f"transaction_pin_reset:{challenge_id}").one()
    assert note.title == "Transaction PIN Changed"
    assert "4826" not in note.message
    with pytest.raises(ValueError):
        reset_transaction_pin(session, user, challenge_id, authorization, "4826")


def test_wrong_codes_persist_and_lock_after_five_attempts(db):
    session, user = db
    challenge, _otp = create_challenge(session, user, None)
    for attempt in range(5):
        with pytest.raises(ValueError):
            verify_challenge(session, user, challenge.id, "999999")
        session.refresh(challenge)
        assert challenge.attempt_count == attempt + 1
    assert challenge.status == "locked"
    with pytest.raises(ValueError):
        verify_challenge(session, user, challenge.id, "000000")


def test_expired_challenge_is_consumed_and_cannot_be_verified(db):
    session, user = db
    challenge, otp = create_challenge(session, user, None)
    challenge.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    session.commit()
    with pytest.raises(ValueError):
        verify_challenge(session, user, challenge.id, otp)
    session.refresh(challenge)
    assert challenge.status == "expired"


def test_challenge_cannot_be_verified_by_another_customer(db):
    session, user = db
    challenge, otp = create_challenge(session, user, None)
    other = User(id=uuid.uuid4(), email=f"other-{uuid.uuid4().hex}@example.test", password_hash="test", referral_code=f"O{uuid.uuid4().hex[:12]}", is_active=True, is_verified=True)
    session.add(other)
    session.commit()
    with pytest.raises(ValueError):
        verify_challenge(session, other, challenge.id, otp)


def test_resend_cooldown_invalidates_previous_challenge(db):
    session, user = db
    first, _ = create_challenge(session, user, None)
    with pytest.raises(ValueError, match="wait"):
        create_challenge(session, user, None)
    assert first.status == "pending"
