from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth.security import create_access_token
from app.core.config import settings
from app.models.auth_session import AuthRefreshToken, AuthSession
from app.models.admin import Admin
from app.models.user import User


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_auth_session(
    db: Session,
    *,
    subject_id: uuid.UUID,
    subject_type: str,
    request: Request,
) -> dict:
    now = _now()
    expires_at = now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    session_id = uuid.uuid4()
    refresh_token = secrets.token_urlsafe(48)
    auth_session = AuthSession(
        id=session_id,
        family_id=uuid.uuid4(),
        user_id=subject_id if subject_type == "customer" else None,
        admin_id=subject_id if subject_type == "admin" else None,
        created_at=now,
        last_used_at=now,
        expires_at=expires_at,
        user_agent=(request.headers.get("user-agent") or "")[:300] or None,
        ip_address=(request.client.host if request.client else None),
    )
    try:
        # There is no ORM relationship between these two mapped classes, so
        # flush the parent explicitly before inserting its foreign-key child.
        db.add(auth_session)
        db.flush()
        if auth_session.id is None:
            raise RuntimeError("Authentication session ID was not persisted.")

        refresh_row = AuthRefreshToken(
            id=uuid.uuid4(),
            session_id=auth_session.id,
            token_hash=_token_hash(refresh_token),
            created_at=now,
            expires_at=expires_at,
        )
        db.add(refresh_row)
        db.flush()
    except Exception:
        # The caller owns the commit. A failed insert must undo the full unit
        # of work so neither a parent nor a refresh token is left behind.
        db.rollback()
        raise
    return {
        "access_token": create_access_token(str(subject_id), str(session_id)),
        "refresh_token": refresh_token,
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "refresh_expires_at": expires_at,
    }


def rotate_refresh_token(db: Session, refresh_token: str, *, expected_subject_type: str) -> dict:
    if not refresh_token or len(refresh_token) > 256:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")
    token_hash = _token_hash(refresh_token)
    token_row = db.scalar(
        select(AuthRefreshToken)
        .where(AuthRefreshToken.token_hash == token_hash)
        .with_for_update()
    )
    if not token_row:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")
    auth_session = db.scalar(
        select(AuthSession)
        .where(AuthSession.id == token_row.session_id)
        .with_for_update()
    )
    if not auth_session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")
    if (expected_subject_type == "customer" and auth_session.user_id is None) or (
        expected_subject_type == "admin" and auth_session.admin_id is None
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token.")

    subject = db.get(User if expected_subject_type == "customer" else Admin,
                     auth_session.user_id if expected_subject_type == "customer" else auth_session.admin_id)
    if not subject or not subject.is_active:
        auth_session.revoked_at = _now()
        token_row.revoked_at = _now()
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is inactive.")

    now = _now()
    if token_row.revoked_at is not None:
        # A previously rotated token being presented again indicates token
        # theft. Revoke the complete device session before rejecting it.
        if token_row.replaced_by_hash:
            db.execute(
                update(AuthSession)
                .where(AuthSession.family_id == auth_session.family_id)
                .values(revoked_at=now)
            )
            db.execute(
                update(AuthRefreshToken)
                .where(AuthRefreshToken.session_id == auth_session.id)
                .where(AuthRefreshToken.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token has been revoked.")
    if auth_session.revoked_at is not None or _as_utc(auth_session.expires_at) <= now or _as_utc(token_row.expires_at) <= now:
        auth_session.revoked_at = auth_session.revoked_at or now
        token_row.revoked_at = token_row.revoked_at or now
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token has expired or been revoked.")

    new_token = secrets.token_urlsafe(48)
    new_hash = _token_hash(new_token)
    new_expiry = now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    token_row.revoked_at = now
    token_row.replaced_by_hash = new_hash
    auth_session.last_used_at = now
    auth_session.expires_at = new_expiry
    refresh_row = AuthRefreshToken(
        id=uuid.uuid4(),
        session_id=auth_session.id,
        token_hash=new_hash,
        created_at=now,
        expires_at=new_expiry,
    )
    db.add(refresh_row)
    subject_id = auth_session.user_id or auth_session.admin_id
    try:
        db.flush()
    except Exception:
        db.rollback()
        raise
    access_token = create_access_token(str(subject_id), str(auth_session.id))
    db.commit()
    return {
        "access_token": access_token,
        "refresh_token": new_token,
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "refresh_expires_at": new_expiry,
        "session_id": str(auth_session.id),
        "subject_id": str(subject_id),
        "subject_type": expected_subject_type,
    }


def revoke_refresh_token(db: Session, refresh_token: str | None) -> None:
    if not refresh_token:
        return
    row = db.scalar(
        select(AuthRefreshToken)
        .where(AuthRefreshToken.token_hash == _token_hash(refresh_token))
        .with_for_update()
    )
    if row:
        session = db.scalar(
            select(AuthSession).where(AuthSession.id == row.session_id).with_for_update()
        )
        if session:
            session.revoked_at = session.revoked_at or _now()
        db.execute(
            update(AuthRefreshToken)
            .where(AuthRefreshToken.session_id == row.session_id)
            .where(AuthRefreshToken.revoked_at.is_(None))
            .values(revoked_at=_now())
        )


def revoke_subject_sessions(db: Session, *, subject_id: uuid.UUID, subject_type: str) -> int:
    now = _now()
    subject_column = AuthSession.user_id if subject_type == "customer" else AuthSession.admin_id
    session_ids = select(AuthSession.id).where(subject_column == subject_id)
    result = db.execute(
        update(AuthSession).where(AuthSession.id.in_(session_ids)).where(AuthSession.revoked_at.is_(None)).values(revoked_at=now)
    )
    db.execute(
        update(AuthRefreshToken)
        .where(AuthRefreshToken.session_id.in_(session_ids))
        .where(AuthRefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    return result.rowcount or 0


def revoke_session(db: Session, session_id: uuid.UUID) -> bool:
    auth_session = db.scalar(select(AuthSession).where(AuthSession.id == session_id).with_for_update())
    if not auth_session:
        return False
    now = _now()
    auth_session.revoked_at = auth_session.revoked_at or now
    db.execute(
        update(AuthRefreshToken)
        .where(AuthRefreshToken.session_id == session_id)
        .where(AuthRefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    return True


def active_session(
    db: Session,
    session_id: str,
    *,
    subject_id: str | None = None,
    subject_type: str | None = None,
) -> AuthSession | None:
    try:
        parsed_id = uuid.UUID(session_id)
    except (ValueError, TypeError):
        return None
    row = db.get(AuthSession, parsed_id)
    if not row or row.revoked_at is not None or _as_utc(row.expires_at) <= _now():
        return None
    if subject_id and str(row.user_id or row.admin_id) != subject_id:
        return None
    if subject_type == "customer" and row.user_id is None:
        return None
    if subject_type == "admin" and row.admin_id is None:
        return None
    return row


def get_request_refresh_token(request: Request, body_token: str | None = None, *, admin: bool = False) -> str | None:
    cookie_name = "ontime_admin_refresh" if admin else "ontime_customer_refresh"
    return request.cookies.get(cookie_name) or body_token


def verify_csrf(request: Request, *, admin: bool = False) -> None:
    cookie_name = "ontime_admin_csrf" if admin else "ontime_customer_csrf"
    cookie_value = request.cookies.get(cookie_name, "")
    header_value = request.headers.get("x-csrf-token", "")
    if not cookie_value or not header_value or not secrets.compare_digest(cookie_value, header_value):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF validation failed.")


def set_refresh_cookies(response, refresh_token: str, *, admin: bool = False) -> str:
    secure = settings.FRONTEND_URL.lower().startswith("https://")
    same_site = "none" if secure else "lax"
    refresh_cookie = "ontime_admin_refresh" if admin else "ontime_customer_refresh"
    csrf_cookie = "ontime_admin_csrf" if admin else "ontime_customer_csrf"
    csrf_token = secrets.token_urlsafe(32)
    max_age = settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60
    response.set_cookie(refresh_cookie, refresh_token, max_age=max_age, httponly=True, secure=secure, samesite=same_site, path="/api/v1")
    response.set_cookie(csrf_cookie, csrf_token, max_age=max_age, httponly=False, secure=secure, samesite=same_site, path="/")
    return csrf_token


def clear_refresh_cookies(response, *, admin: bool = False) -> None:
    secure = settings.FRONTEND_URL.lower().startswith("https://")
    same_site = "none" if secure else "lax"
    refresh_cookie = "ontime_admin_refresh" if admin else "ontime_customer_refresh"
    csrf_cookie = "ontime_admin_csrf" if admin else "ontime_customer_csrf"
    response.delete_cookie(refresh_cookie, path="/api/v1", secure=secure, httponly=True, samesite=same_site)
    response.delete_cookie(csrf_cookie, path="/", secure=secure, httponly=False, samesite=same_site)
