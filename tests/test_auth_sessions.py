import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

import app.models  # noqa: F401
from app.auth.security import decode_access_claims, hash_authentication_pin, verify_authentication_pin
from app.auth.security import create_access_token
from app.auth.sessions import active_session, create_auth_session, rotate_refresh_token
from app.api.v1.routes.auth import login_with_pin
from app.database.base import Base
from app.models.auth_session import AuthRefreshToken, AuthSession
from app.models.user import User
from app.schemas.login import LoginPinRequest


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    user_id = uuid.uuid4()
    session.add(User(
        id=user_id,
        email=f"auth-{uuid.uuid4().hex}@test.invalid",
        password_hash="test-only",
        referral_code=f"A{uuid.uuid4().hex[:12]}",
        is_active=True,
    ))
    session.commit()
    try:
        yield session, user_id
    finally:
        session.close()
        engine.dispose()


def request():
    return Request({
        "type": "http",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/auth/login",
        "headers": [(b"user-agent", b"test-agent")],
        "query_string": b"",
        "server": ("test", 443),
        "client": ("127.0.0.1", 12345),
    })


def test_refresh_tokens_are_stored_as_hashes_and_rotated(db):
    session, user_id = db
    issued = create_auth_session(session, subject_id=user_id, subject_type="customer", request=request())
    session.commit()

    stored = session.query(AuthRefreshToken).one()
    assert stored.token_hash != issued["refresh_token"]
    rotated = rotate_refresh_token(session, issued["refresh_token"], expected_subject_type="customer")

    assert rotated["refresh_token"] != issued["refresh_token"]
    assert rotated["expires_in"] == 15 * 60
    claims = decode_access_claims(rotated["access_token"])
    assert claims["sid"] == rotated["session_id"]
    assert active_session(session, claims["sid"], subject_id=str(user_id), subject_type="customer")
    assert session.query(AuthRefreshToken).count() == 2


def test_parent_session_insert_is_flushed_before_refresh_token(db):
    session, user_id = db
    statements = []

    def capture_insert(_conn, _cursor, statement, _parameters, _context, _many):
        normalized = statement.lstrip().lower()
        if normalized.startswith("insert into auth_sessions"):
            statements.append("session")
        elif normalized.startswith("insert into auth_refresh_tokens"):
            statements.append("refresh")

    event.listen(session.get_bind(), "before_cursor_execute", capture_insert)
    try:
        create_auth_session(session, subject_id=user_id, subject_type="customer", request=request())
        session.commit()
    finally:
        event.remove(session.get_bind(), "before_cursor_execute", capture_insert)
    assert statements == ["session", "refresh"]


def test_failed_refresh_insert_rolls_back_parent_session(db, monkeypatch):
    import app.auth.sessions as auth_sessions
    from sqlalchemy.exc import IntegrityError

    session, user_id = db
    monkeypatch.setattr(auth_sessions.secrets, "token_urlsafe", lambda _size: "same-refresh-token")
    issued = create_auth_session(session, subject_id=user_id, subject_type="customer", request=request())
    session.commit()
    with pytest.raises(IntegrityError):
        create_auth_session(session, subject_id=user_id, subject_type="customer", request=request())
    assert session.query(AuthSession).count() == 1
    assert session.query(AuthRefreshToken).count() == 1
    assert session.query(AuthRefreshToken).one().token_hash != issued["refresh_token"]


def test_sqlalchemy_hides_bound_parameters_in_database_errors():
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    engine = create_engine("sqlite:///:memory:", hide_parameters=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("CREATE TABLE protected_values (value TEXT UNIQUE)"))
            connection.commit()
            connection.execute(text("INSERT INTO protected_values (value) VALUES (:value)"), {"value": "do-not-log-this"})
            connection.commit()
            with pytest.raises(IntegrityError) as error:
                connection.execute(text("INSERT INTO protected_values (value) VALUES (:value)"), {"value": "do-not-log-this"})
            assert "do-not-log-this" not in str(error.value)
            assert "[SQL parameters hidden due to hide_parameters=True]" in str(error.value)
            connection.rollback()
    finally:
        engine.dispose()


def test_reuse_of_rotated_refresh_token_revokes_the_device_session(db):
    session, user_id = db
    issued = create_auth_session(session, subject_id=user_id, subject_type="customer", request=request())
    session.commit()
    rotated = rotate_refresh_token(session, issued["refresh_token"], expected_subject_type="customer")

    with pytest.raises(HTTPException) as error:
        rotate_refresh_token(session, issued["refresh_token"], expected_subject_type="customer")

    assert error.value.status_code == 401
    claims = decode_access_claims(rotated["access_token"])
    assert active_session(session, claims["sid"], subject_id=str(user_id), subject_type="customer") is None
    auth_session = session.get(AuthSession, uuid.UUID(claims["sid"]))
    assert auth_session.revoked_at is not None


def test_refresh_token_cannot_cross_customer_admin_session_types(db):
    session, user_id = db
    issued = create_auth_session(session, subject_id=user_id, subject_type="customer", request=request())
    session.commit()

    with pytest.raises(HTTPException) as error:
        rotate_refresh_token(session, issued["refresh_token"], expected_subject_type="admin")

    assert error.value.status_code == 401
    assert session.query(AuthRefreshToken).one().revoked_at is None


def test_login_pin_is_hashed_and_common_combinations_are_rejected():
    hashed = hash_authentication_pin("482917")
    assert hashed != "482917"
    assert verify_authentication_pin("482917", hashed)
    assert not verify_authentication_pin("482918", hashed)
    with pytest.raises(ValueError):
        hash_authentication_pin("123456")


def test_login_pin_lockout_and_successful_session_creation(db):
    from datetime import timedelta
    from fastapi import Response

    session, user_id = db
    user = session.get(User, user_id)
    user.login_pin_hash = hash_authentication_pin("482917")
    session.commit()
    login_payload = LoginPinRequest(identifier=user.email, pin="111111")
    for _ in range(5):
        with pytest.raises(HTTPException) as error:
            login_with_pin(login_payload, request(), Response(), session)
        assert error.value.status_code == 401
    session.refresh(user)
    assert user.login_pin_failed_attempts == 5
    assert user.login_pin_locked_until is not None
    with pytest.raises(HTTPException) as locked:
        login_with_pin(LoginPinRequest(identifier=user.email, pin="482917"), request(), Response(), session)
    assert locked.value.status_code == 429

    user.login_pin_locked_until = datetime.now(timezone.utc) - timedelta(minutes=16)
    session.commit()
    response = login_with_pin(LoginPinRequest(identifier=user.email, pin="482917"), request(), Response(), session)
    assert response.refresh_token
    assert decode_access_claims(response.access_token)["sub"] == str(user_id)
