"""Authentication session integration tests against a disposable local PostgreSQL DB.

TEST_DATABASE_URL must target the local ``ontime_subdata_test`` database. Each
module run uses a unique schema and applies the repository's Alembic migrations
there; production and shared schemas are never used.
"""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi import BackgroundTasks, HTTPException, Response
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from starlette.requests import Request

import app.models  # noqa: F401
from app.api.v1.routes.admin import admin_login
from app.api.v1.routes.auth import login_with_pin
from app.api.v1.routes.login import (
    login,
    logout_all_customer_sessions,
    logout_customer_session,
)
from app.auth.security import hash_authentication_pin, hash_password
from app.auth.sessions import (
    active_session,
    create_auth_session,
    revoke_session,
    rotate_refresh_token,
)
from app.models.admin import Admin
from app.models.admin_audit_log import AdminAuditLog
from app.models.auth_session import AuthRefreshToken, AuthSession
from app.models.transaction import Transaction
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.admin import AdminLoginRequest
from app.schemas.login import LoginPinRequest, LoginRequest, RefreshTokenRequest


pytestmark = pytest.mark.postgresql
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
LOCAL_TEST_DATABASE = "ontime_subdata_test"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@pytest.fixture(scope="module")
def pg_auth():
    if not TEST_DATABASE_URL:
        pytest.skip("PostgreSQL authentication tests require local TEST_DATABASE_URL.")
    try:
        url = make_url(TEST_DATABASE_URL)
    except Exception:
        pytest.fail("TEST_DATABASE_URL is invalid (value suppressed).")
    if (
        url.get_backend_name() != "postgresql"
        or (url.host or "").lower() not in LOCAL_HOSTS
        or (url.database or "").lower() != LOCAL_TEST_DATABASE
    ):
        pytest.fail(
            "Authentication PostgreSQL tests only allow local ontime_subdata_test; "
            "production and remote databases are prohibited."
        )

    root_engine = create_engine(
        url, poolclass=NullPool, connect_args={"connect_timeout": 5}
    )
    schema = f"auth_it_{uuid.uuid4().hex}"
    engine = None
    try:
        with root_engine.begin() as connection:
            database_name = connection.execute(
                text("SELECT current_database()")
            ).scalar_one()
            if database_name != LOCAL_TEST_DATABASE:
                pytest.fail(
                    "Connected database did not match the local disposable test database."
                )
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        engine = create_engine(
            url,
            pool_size=10,
            max_overflow=10,
            pool_pre_ping=True,
            hide_parameters=True,
            connect_args={"connect_timeout": 5, "options": f"-csearch_path={schema}"},
        )
        config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
        with engine.begin() as connection:
            if (
                connection.execute(text("SELECT current_schema()")).scalar_one()
                != schema
            ):
                pytest.fail(
                    "PostgreSQL did not select the isolated authentication test schema."
                )
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

        yield sessionmaker(bind=engine, expire_on_commit=False, autoflush=False), engine
    finally:
        if engine is not None:
            engine.dispose()
        with root_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        root_engine.dispose()


def _request(path: str = "/api/v1/auth/login") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "headers": [(b"user-agent", b"postgres-auth-test")],
            "query_string": b"",
            "server": ("test", 443),
            "client": ("127.0.0.1", 12345),
        }
    )


def _customer(db, *, pin: str | None = None) -> tuple[User, Wallet]:
    suffix = uuid.uuid4().hex
    user = User(
        id=uuid.uuid4(),
        email=f"auth-{suffix}@example.com",
        password_hash=hash_password("Disposable-Test-Password-9!"),
        referral_code=f"A{suffix[:12]}",
        is_active=True,
        login_pin_hash=hash_authentication_pin(pin) if pin else None,
    )
    wallet = Wallet(
        id=uuid.uuid4(),
        user_id=user.id,
        wallet_number=f"W{suffix[:20]}",
        currency="NGN",
        balance=Decimal("123.45"),
        status="active",
    )
    db.add(user)
    db.flush()
    db.add(wallet)
    db.commit()
    return user, wallet


def test_postgres_parent_session_is_inserted_before_refresh_token(pg_auth):
    sessions, engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db)
        inserts: list[str] = []

        def record_insert(_conn, _cursor, statement, _parameters, _context, _many):
            normalized = statement.lstrip().lower()
            if normalized.startswith("insert into auth_sessions"):
                inserts.append("session")
            elif normalized.startswith("insert into auth_refresh_tokens"):
                inserts.append("refresh")

        event.listen(engine, "before_cursor_execute", record_insert)
        try:
            tokens = create_auth_session(
                db, subject_id=user.id, subject_type="customer", request=_request()
            )
            db.commit()
        finally:
            event.remove(engine, "before_cursor_execute", record_insert)

        assert inserts == ["session", "refresh"]
        session_row = db.scalar(select(AuthSession).where(AuthSession.user_id == user.id))
        assert db.scalar(select(func.count(AuthSession.id)).where(AuthSession.user_id == user.id)) == 1
        assert db.scalar(select(func.count(AuthRefreshToken.id)).where(AuthRefreshToken.session_id == session_row.id)) == 1
        assert tokens["refresh_token"]


def test_postgres_customer_password_login_keeps_wallet_unchanged(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        user, wallet = _customer(db)
        response = login(
            LoginRequest(email=user.email, password="Disposable-Test-Password-9!"),
            BackgroundTasks(),
            _request(),
            Response(),
            db,
        )
        assert response.access_token and response.refresh_token
        web_response = Response()
        web_login = login(
            LoginRequest(email=user.email, password="Disposable-Test-Password-9!"),
            BackgroundTasks(),
            _request("/api/v1/auth/web/login"),
            web_response,
            db,
        )
        assert web_login.access_token and web_login.refresh_token is None
        assert "ontime_customer_refresh=" in web_response.headers["set-cookie"]
        db.refresh(wallet)
        assert wallet.balance == Decimal("123.45")
        assert db.scalar(select(func.count(Transaction.id))) == 0
        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(AuthSession.user_id == user.id)
            )
            == 2
        )


def test_postgres_customer_pin_login_and_invalid_pin(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db, pin="482917")
        response = login_with_pin(
            LoginPinRequest(identifier=user.email, pin="482917"),
            _request("/api/v1/auth/login-pin/login"),
            Response(),
            db,
        )
        assert response.access_token and response.refresh_token
        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(AuthSession.user_id == user.id)
            )
            == 1
        )

    with sessions() as db:
        user = db.scalar(select(User).where(User.email == user.email))
        with pytest.raises(HTTPException) as error:
            login_with_pin(
                LoginPinRequest(identifier=user.email, pin="111111"),
                _request("/api/v1/auth/login-pin/login"),
                Response(),
                db,
            )
        assert error.value.status_code == 401
        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(AuthSession.user_id == user.id)
            )
            == 1
        )


def test_postgres_admin_login_creates_session_atomically(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        suffix = uuid.uuid4().hex
        admin = Admin(
            id=uuid.uuid4(),
            email=f"admin-{suffix}@example.com",
            password_hash=hash_password("Disposable-Admin-Password-9!"),
            role="admin",
            is_active=True,
        )
        db.add(admin)
        db.commit()

        response = admin_login(
            AdminLoginRequest(
                email=admin.email, password="Disposable-Admin-Password-9!"
            ),
            _request("/api/v1/admin/login"),
            Response(),
            db,
        )
        assert response.access_token and response.refresh_token
        web_response = Response()
        web_login = admin_login(
            AdminLoginRequest(
                email=admin.email, password="Disposable-Admin-Password-9!"
            ),
            _request("/api/v1/admin/web/login"),
            web_response,
            db,
        )
        assert web_login.access_token and web_login.refresh_token is None
        assert "ontime_admin_refresh=" in web_response.headers["set-cookie"]
        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(
                    AuthSession.admin_id == admin.id
                )
            )
            == 2
        )


def test_postgres_failed_admin_session_insert_rolls_back_audit_and_parent(
    pg_auth, monkeypatch
):
    import app.auth.sessions as auth_sessions

    sessions, _engine = pg_auth
    with sessions() as db:
        suffix = uuid.uuid4().hex
        admin = Admin(
            id=uuid.uuid4(),
            email=f"rollback-admin-{suffix}@example.com",
            password_hash=hash_password("Disposable-Admin-Password-9!"),
            role="admin",
            is_active=True,
        )
        db.add(admin)
        db.commit()
        monkeypatch.setattr(
            auth_sessions.secrets,
            "token_urlsafe",
            lambda _size: "fixed-admin-refresh-token-for-test",
        )
        create_auth_session(
            db, subject_id=admin.id, subject_type="admin", request=_request()
        )
        db.commit()

        with pytest.raises(IntegrityError):
            admin_login(
                AdminLoginRequest(
                    email=admin.email, password="Disposable-Admin-Password-9!"
                ),
                _request("/api/v1/admin/login"),
                Response(),
                db,
            )

        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(
                    AuthSession.admin_id == admin.id
                )
            )
            == 1
        )
        assert (
            db.scalar(
                select(func.count(AdminAuditLog.id)).where(
                    AdminAuditLog.admin_id == admin.id
                )
            )
            == 0
        )
        db.refresh(admin)
        assert admin.last_login_at is None


def test_postgres_refresh_rotation_and_reuse_revocation(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db)
        issued = create_auth_session(
            db, subject_id=user.id, subject_type="customer", request=_request()
        )
        db.commit()
        rotated = rotate_refresh_token(
            db, issued["refresh_token"], expected_subject_type="customer"
        )
        assert rotated["refresh_token"] != issued["refresh_token"]
        assert db.scalar(select(func.count(AuthRefreshToken.id)).where(AuthRefreshToken.session_id == uuid.UUID(rotated["session_id"]))) == 2
        with pytest.raises(HTTPException):
            rotate_refresh_token(
                db, issued["refresh_token"], expected_subject_type="customer"
            )
        assert (
            active_session(
                db,
                rotated["session_id"],
                subject_id=str(user.id),
                subject_type="customer",
            )
            is None
        )


def test_postgres_multiple_device_sessions_are_independent(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db)
        first = create_auth_session(
            db, subject_id=user.id, subject_type="customer", request=_request()
        )
        db.commit()
        second = create_auth_session(
            db, subject_id=user.id, subject_type="customer", request=_request()
        )
        db.commit()
        assert first["refresh_token"] != second["refresh_token"]
        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(AuthSession.user_id == user.id)
            )
            == 2
        )


def test_postgres_concurrent_customer_login_requests_create_two_sessions(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db)
        email = user.email

    barrier = threading.Barrier(2)

    def do_login():
        with sessions() as db:
            barrier.wait(timeout=10)
            response = login(
                LoginRequest(email=email, password="Disposable-Test-Password-9!"),
                BackgroundTasks(),
                _request(),
                Response(),
                db,
            )
            return response.access_token, response.refresh_token

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _i: do_login(), range(2)))
    assert all(access and refresh for access, refresh in results)
    with sessions() as db:
        user = db.scalar(select(User).where(User.email == email))
        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(AuthSession.user_id == user.id)
            )
            == 2
        )
        session_ids = select(AuthSession.id).where(AuthSession.user_id == user.id)
        assert db.scalar(select(func.count(AuthRefreshToken.id)).where(AuthRefreshToken.session_id.in_(session_ids))) == 2


def test_postgres_failed_refresh_insert_rolls_back_parent_session(pg_auth, monkeypatch):
    import app.auth.sessions as auth_sessions

    sessions, _engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db)
        monkeypatch.setattr(
            auth_sessions.secrets,
            "token_urlsafe",
            lambda _size: "fixed-refresh-token-for-test",
        )
        issued = create_auth_session(
            db, subject_id=user.id, subject_type="customer", request=_request()
        )
        db.commit()
        assert issued["refresh_token"] == "fixed-refresh-token-for-test"

        with pytest.raises(IntegrityError):
            create_auth_session(
                db, subject_id=user.id, subject_type="customer", request=_request()
            )

        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(AuthSession.user_id == user.id)
            )
            == 1
        )
        session_ids = select(AuthSession.id).where(AuthSession.user_id == user.id)
        assert db.scalar(select(func.count(AuthRefreshToken.id)).where(AuthRefreshToken.session_id.in_(session_ids))) == 1


def test_postgres_logout_and_session_revocation_revoke_refresh_tokens(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db)
        issued = create_auth_session(
            db, subject_id=user.id, subject_type="customer", request=_request()
        )
        db.commit()
        logout_customer_session(
            _request("/api/v1/auth/logout"),
            Response(),
            RefreshTokenRequest(refresh_token=issued["refresh_token"]),
            db,
        )
        session_row = db.scalar(select(AuthSession).where(AuthSession.user_id == user.id))
        row = db.scalar(select(AuthRefreshToken).where(AuthRefreshToken.session_id == session_row.id))
        assert row.revoked_at is not None
        auth_session = db.get(AuthSession, row.session_id)
        assert auth_session.revoked_at is not None

        second = create_auth_session(
            db, subject_id=user.id, subject_type="customer", request=_request()
        )
        db.commit()
        second_id = uuid.UUID(
            __import__(
                "app.auth.security", fromlist=["decode_access_claims"]
            ).decode_access_claims(second["access_token"])["sid"]
        )
        assert revoke_session(db, second_id)
        db.commit()
        assert (
            active_session(
                db, str(second_id), subject_id=str(user.id), subject_type="customer"
            )
            is None
        )


def test_postgres_logout_all_revokes_every_device_session(pg_auth):
    sessions, _engine = pg_auth
    with sessions() as db:
        user, _wallet = _customer(db)
        for _ in range(2):
            create_auth_session(
                db, subject_id=user.id, subject_type="customer", request=_request()
            )
            db.commit()
        response = logout_all_customer_sessions(user, db)
        assert response == {"success": True, "revoked_sessions": 2}
        assert (
            db.scalar(
                select(func.count(AuthSession.id)).where(
                    AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None)
                )
            )
            == 0
        )


def test_sqlalchemy_engine_suppresses_bound_parameters_in_logs(pg_auth):
    _sessions, engine = pg_auth
    assert engine.hide_parameters is True
