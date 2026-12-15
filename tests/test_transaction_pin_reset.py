import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.auth.security import hash_transaction_pin, verify_transaction_pin
from app.auth.transaction_pin import verify_transaction_pin_with_lockout
from app.auth.transaction_pin_reset import change_transaction_pin, create_challenge, reset_transaction_pin, verify_challenge
from app.database.base import Base
from app.api.v1.routes.transaction_pin import ConfirmReset, confirm_reset, request_reset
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


def test_challenge_purpose_must_be_transaction_pin_reset(db):
    session, user = db
    challenge, otp = create_challenge(session, user, None)
    challenge.purpose = "password_reset"
    session.commit()
    with pytest.raises(ValueError):
        verify_challenge(session, user, challenge.id, otp)


def test_resend_cooldown_invalidates_previous_challenge(db):
    session, user = db
    first, _ = create_challenge(session, user, None)
    with pytest.raises(ValueError, match="wait"):
        create_challenge(session, user, None)
    assert first.status == "pending"


def test_reset_authorization_expires(db):
    session, user = db
    challenge, otp = create_challenge(session, user, None)
    token = verify_challenge(session, user, challenge.id, otp)
    challenge.authorization_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    session.commit()
    with pytest.raises(ValueError):
        reset_transaction_pin(session, user, challenge.id, token, "4826")
    session.rollback()
    session.refresh(user)
    assert user.transaction_pin_hash == "old-hash"


def test_pin_hash_challenge_consumption_and_notice_roll_back_atomically(db):
    session, user = db
    challenge, otp = create_challenge(session, user, None)
    token = verify_challenge(session, user, challenge.id, otp)

    def fail_commit(_session):
        raise RuntimeError("simulated persistence failure")

    event.listen(session, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError):
            reset_transaction_pin(session, user, challenge.id, token, "4826")
    finally:
        event.remove(session, "before_commit", fail_commit)
        session.rollback()

    session.refresh(user)
    session.refresh(challenge)
    assert user.transaction_pin_hash == "old-hash"
    assert challenge.status == "authorized"
    assert session.query(UserNotification).filter_by(event_key=f"transaction_pin_reset:{challenge.id}").count() == 0


def test_new_pin_format_and_confirmation_mismatch_rejected(db):
    from pydantic import ValidationError

    session, user = db
    with pytest.raises(ValidationError):
        ConfirmReset(challenge_id=uuid.uuid4(), reset_token="x" * 40, new_pin="12a4", confirm_pin="12a4")
    mismatched = ConfirmReset(challenge_id=uuid.uuid4(), reset_token="x" * 40, new_pin="1234", confirm_pin="5678")
    with pytest.raises(HTTPException) as error:
        confirm_reset(mismatched, user, session)
    assert error.value.status_code == 422


def test_change_pin_requires_current_pin_and_hashes_new_pin(db):
    session, user = db
    user.transaction_pin_hash = hash_transaction_pin("1357")
    session.commit()
    with pytest.raises(HTTPException) as invalid:
        change_transaction_pin(session, user, "9999", "2468")
    assert invalid.value.status_code == 401
    change_transaction_pin(session, user, "1357", "2468")
    session.refresh(user)
    assert verify_transaction_pin("2468", user.transaction_pin_hash)
    assert not verify_transaction_pin("1357", user.transaction_pin_hash)


def test_five_wrong_transaction_pins_lock_account_and_valid_pin_waits(db):
    session, user = db
    user.transaction_pin_hash = hash_transaction_pin("4826")
    session.commit()
    for _ in range(4):
        with pytest.raises(HTTPException) as invalid:
            verify_transaction_pin_with_lockout(session, user, "1111")
        assert invalid.value.status_code == 401
    with pytest.raises(HTTPException) as locked:
        verify_transaction_pin_with_lockout(session, user, "1111")
    assert locked.value.status_code == 429
    with pytest.raises(HTTPException) as correct_while_locked:
        verify_transaction_pin_with_lockout(session, user, "4826")
    assert correct_while_locked.value.status_code == 429
    session.refresh(user)
    assert user.transaction_pin_failed_attempts == 5
    assert user.transaction_pin_locked_until is not None


def test_transaction_pin_lockout_expires_and_valid_pin_resets_counter(db):
    session, user = db
    user.transaction_pin_hash = hash_transaction_pin("4826")
    user.transaction_pin_failed_attempts = 5
    user.transaction_pin_locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    session.commit()
    verify_transaction_pin_with_lockout(session, user, "4826")
    assert user.transaction_pin_failed_attempts == 0
    assert user.transaction_pin_locked_until is None


def test_account_request_hourly_limit(db):
    session, user = db
    for _ in range(5):
        challenge, _ = create_challenge(session, user, "192.0.2.22")
        challenge.last_sent_at = datetime.now(timezone.utc) - timedelta(seconds=61)
        session.commit()
    with pytest.raises(ValueError, match="Too many"):
        create_challenge(session, user, "192.0.2.22")


def test_failed_email_delivery_is_audited_and_challenge_cannot_be_used(db, monkeypatch):
    import app.api.v1.routes.transaction_pin as routes

    session, user = db
    request = Request({"type": "http", "method": "POST", "scheme": "https", "path": "/api/v1/auth/transaction-pin/reset/request", "headers": [], "query_string": b"", "server": ("test", 443), "client": ("192.0.2.30", 443)})

    def fail_delivery(*_args, **_kwargs):
        raise RuntimeError("provider rejected delivery")

    monkeypatch.setattr(routes, "send_transaction_pin_reset_otp_email", fail_delivery)
    with pytest.raises(HTTPException) as error:
        request_reset(request, user, session)
    assert error.value.status_code == 503
    challenge = session.query(TransactionPinResetChallenge).one()
    assert challenge.status == "delivery_failed"
    assert challenge.attempt_count == 0
