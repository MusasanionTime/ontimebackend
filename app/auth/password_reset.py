
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import hash_password
from app.auth.sessions import revoke_subject_sessions
from app.auth.security import hash_authentication_pin, validate_authentication_pin
from app.core.config import settings
from app.models.password_reset_token import PasswordResetToken
from app.models.user import User


# ============================================================
# PASSWORD RESET CONFIGURATION
# ============================================================

OTP_EXPIRE_MINUTES = 5
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60

RESET_AUTH_EXPIRE_MINUTES = 10


# ============================================================
# TIME UTILITIES
# ============================================================

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


# ============================================================
# TOKEN GENERATION
# ============================================================

def generate_reset_otp() -> str:
    """Generate a cryptographically secure six-digit OTP."""
    return f"{secrets.randbelow(1_000_000):06d}"


def generate_reset_authorization_token() -> str:
    """Generate a high-entropy password reset authorization token."""
    return secrets.token_urlsafe(32)


# ============================================================
# SECURE TOKEN HASHING
# ============================================================

def hash_reset_secret(value: str, purpose: str) -> str:
    """
    Generate a keyed HMAC-SHA256 hash.

    The OTP and authorization token are never stored in plaintext.
    Different purposes produce different hashes.
    """

    message = (
        f"password-reset:{purpose}:{value}"
    ).encode("utf-8")

    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


# ============================================================
# CREATE PASSWORD RESET OTP
# ============================================================

def create_password_reset_otp(
    db: Session,
    user: User,
) -> tuple[PasswordResetToken, str]:
    """
    Create a new six-digit password reset OTP.

    Security:
    - Locks the user record.
    - Enforces the 60-second resend cooldown.
    - Invalidates previous unused reset requests.
    - Stores only the keyed OTP hash.
    - OTP expires after five minutes.
    """

    locked_user = db.scalar(
        select(User)
        .where(User.id == user.id)
        .with_for_update()
    )

    if not locked_user or not locked_user.is_active:
        raise ValueError("Password reset is unavailable.")

    now = utc_now()

    # Find the most recent reset request.
    previous_request = db.scalar(
        select(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == locked_user.id
        )
        .order_by(
            PasswordResetToken.created_at.desc()
        )
        .limit(1)
        .with_for_update()
    )

    # Enforce resend cooldown.
    if previous_request and previous_request.last_sent_at:
        elapsed = (now - _as_utc(previous_request.last_sent_at)).total_seconds()

        if elapsed < OTP_RESEND_COOLDOWN_SECONDS:
            raise ValueError(
                "Please wait before requesting another OTP."
            )

    # Invalidate previous unused OTPs and authorization tokens.
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == locked_user.id,
        PasswordResetToken.used_at.is_(None),
    ).update(
        {"used_at": now},
        synchronize_session=False,
    )

    # Generate the new OTP.
    otp = generate_reset_otp()

    reset_request = PasswordResetToken(
        user_id=locked_user.id,
        token_hash=hash_reset_secret(
            otp,
            "otp",
        ),
        expires_at=(
            now + timedelta(minutes=OTP_EXPIRE_MINUTES)
        ),
        used_at=None,
        attempt_count=0,
        last_sent_at=now,
        verified_at=None,
    )

    db.add(reset_request)
    db.flush()

    return reset_request, otp


# ============================================================
# VERIFY PASSWORD RESET OTP
# ============================================================

def verify_password_reset_otp(
    db: Session,
    email: str,
    otp: str,
) -> str:
    """
    Verify the latest active OTP.

    Returns:
        A one-time password reset authorization token.

    Security:
    - Locks the user and reset request.
    - Maximum five incorrect attempts.
    - Persists incorrect attempts.
    - Rejects expired OTPs.
    - Rejects previously verified OTPs.
    - Replaces OTP hash with authorization-token hash.
    """

    # Lock the user first to serialize reset operations.
    user = db.scalar(
        select(User)
        .where(User.email == email)
        .with_for_update()
    )

    if not user or not user.is_active:
        raise ValueError(
            "Invalid or expired verification code."
        )

    # Find the latest unused, unverified reset request.
    reset_request = db.scalar(
        select(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.verified_at.is_(None),
        )
        .order_by(
            PasswordResetToken.created_at.desc()
        )
        .limit(1)
        .with_for_update()
    )

    now = utc_now()

    if not reset_request:
        raise ValueError(
            "Invalid or expired verification code."
        )

    # Reject expired OTP.
    if _as_utc(reset_request.expires_at) <= now:
        reset_request.used_at = now
        db.commit()

        raise ValueError(
            "Invalid or expired verification code."
        )

    # Enforce maximum attempts.
    if reset_request.attempt_count >= OTP_MAX_ATTEMPTS:
        reset_request.used_at = now
        db.commit()

        raise ValueError(
            "Invalid or expired verification code."
        )

    submitted_hash = hash_reset_secret(
        otp,
        "otp",
    )

    # Incorrect OTP.
    if not hmac.compare_digest(
        reset_request.token_hash,
        submitted_hash,
    ):
        reset_request.attempt_count += 1

        # Invalidate after the fifth incorrect attempt.
        if reset_request.attempt_count >= OTP_MAX_ATTEMPTS:
            reset_request.used_at = now

        # Commit before raising so the attempt is preserved.
        db.commit()

        raise ValueError(
            "Invalid or expired verification code."
        )

    # Generate a separate reset authorization token.
    authorization_token = (
        generate_reset_authorization_token()
    )

    # Replace the OTP hash with the authorization hash.
    reset_request.token_hash = hash_reset_secret(
        authorization_token,
        "authorization",
    )

    reset_request.verified_at = now

    reset_request.expires_at = (
        now + timedelta(
            minutes=RESET_AUTH_EXPIRE_MINUTES
        )
    )

    db.commit()

    return authorization_token


# ============================================================
# RESET PASSWORD
# ============================================================

def reset_password(
    db: Session,
    token: str,
    new_password: str,
) -> User:
    """
    Consume a verified, short-lived authorization token.

    Security:
    - Authorization token must be valid.
    - Authorization must have been verified.
    - Authorization expires after ten minutes.
    - Authorization can only be used once.
    - User and reset records are locked.
    """

    authorization_hash = hash_reset_secret(
        token,
        "authorization",
    )

    # Locate the authorization record without locking it yet.
    initial_request = db.scalar(
        select(PasswordResetToken)
        .where(
            PasswordResetToken.token_hash == authorization_hash
        )
    )

    if not initial_request:
        raise ValueError(
            "Invalid or expired password reset authorization."
        )

    # Follow the same lock order as OTP creation and verification:
    # user first, then reset request.
    user = db.scalar(
        select(User)
        .where(User.id == initial_request.user_id)
        .with_for_update()
    )

    if not user or not user.is_active:
        raise ValueError(
            "Invalid password reset authorization."
        )

    reset_request = db.scalar(
        select(PasswordResetToken)
        .where(
            PasswordResetToken.id == initial_request.id,
            PasswordResetToken.token_hash == authorization_hash,
        )
        .with_for_update()
    )

    now = utc_now()

    if (
        not reset_request
        or reset_request.used_at is not None
        or reset_request.verified_at is None
        or _as_utc(reset_request.expires_at) <= now
    ):
        raise ValueError(
            "Invalid or expired password reset authorization."
        )

    # Update password using the existing password hashing system.
    user.password_hash = hash_password(
        new_password
    )
    revoke_subject_sessions(db, subject_id=user.id, subject_type="customer")

    # Mark authorization as consumed.
    reset_request.used_at = now

    db.commit()
    db.refresh(user)

    return user


def set_login_pin_with_authorization(db: Session, token: str, pin: str) -> User:
    """Consume the same verified email OTP authorization used for recovery."""
    validate_authentication_pin(pin)
    authorization_hash = hash_reset_secret(token, "authorization")
    initial = db.scalar(select(PasswordResetToken).where(PasswordResetToken.token_hash == authorization_hash))
    if not initial:
        raise ValueError("Invalid or expired verification authorization.")
    user = db.scalar(select(User).where(User.id == initial.user_id).with_for_update())
    reset = db.scalar(select(PasswordResetToken).where(PasswordResetToken.id == initial.id).with_for_update())
    now = utc_now()
    if not user or not user.is_active or not reset or reset.used_at or not reset.verified_at or _as_utc(reset.expires_at) <= now:
        raise ValueError("Invalid or expired verification authorization.")
    user.login_pin_hash = hash_authentication_pin(pin)
    user.login_pin_failed_attempts = 0
    user.login_pin_locked_until = None
    user.login_pin_set_at = now
    reset.used_at = now
    revoke_subject_sessions(db, subject_id=user.id, subject_type="customer")
    db.commit()
    db.refresh(user)
    return user
