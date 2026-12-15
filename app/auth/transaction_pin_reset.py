import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.security import hash_transaction_pin
from app.auth.transaction_pin import verify_transaction_pin_with_lockout
from app.core.config import settings
from app.models.transaction_pin_reset import TransactionPinResetChallenge
from app.models.user_notification import UserNotification
from app.models.user import User

OTP_TTL = timedelta(minutes=5)
AUTH_TTL = timedelta(minutes=10)
RESEND_SECONDS = 60
MAX_ATTEMPTS = 5
ACCOUNT_REQUESTS_PER_HOUR = 5
IP_REQUESTS_PER_HOUR = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _digest(value: str, purpose: str) -> str:
    msg = f"transaction-pin-reset:{purpose}:{value}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()


def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    visible = local[:1] or "*"
    return f"{visible}{'*' * max(2, min(len(local) - 1, 8))}@{domain}"


def create_challenge(db: Session, user: User, request_ip: str | None) -> tuple[TransactionPinResetChallenge, str]:
    locked = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if not locked or not locked.is_active or not locked.is_verified or not locked.email:
        raise ValueError("A verified account email is required for transaction PIN recovery.")

    now = _now()
    hour_ago = now - timedelta(hours=1)
    account_count = db.scalar(select(func.count(TransactionPinResetChallenge.id)).where(
        TransactionPinResetChallenge.user_id == locked.id,
        TransactionPinResetChallenge.created_at >= hour_ago,
    )) or 0
    if account_count >= ACCOUNT_REQUESTS_PER_HOUR:
        raise ValueError("Too many reset requests. Try again later.")
    if request_ip:
        ip_count = db.scalar(select(func.count(TransactionPinResetChallenge.id)).where(
            TransactionPinResetChallenge.request_ip == request_ip,
            TransactionPinResetChallenge.created_at >= hour_ago,
        )) or 0
        if ip_count >= IP_REQUESTS_PER_HOUR:
            raise ValueError("Too many reset requests. Try again later.")

    last = db.scalar(select(TransactionPinResetChallenge).where(
        TransactionPinResetChallenge.user_id == locked.id,
    ).order_by(TransactionPinResetChallenge.created_at.desc()).limit(1).with_for_update())
    if last and (now - _utc(last.last_sent_at)).total_seconds() < RESEND_SECONDS:
        raise ValueError("Please wait before requesting another code.")

    db.query(TransactionPinResetChallenge).filter(
        TransactionPinResetChallenge.user_id == locked.id,
        TransactionPinResetChallenge.status.in_(("pending", "authorized")),
    ).update({"status": "invalidated"}, synchronize_session=False)

    otp = f"{secrets.randbelow(1_000_000):06d}"
    challenge = TransactionPinResetChallenge(
        user_id=locked.id,
        purpose="transaction_pin_reset",
        otp_hash=_digest(otp, "otp"),
        destination_masked=_mask_email(locked.email),
        request_ip=request_ip,
        status="pending",
        attempt_count=0,
        last_sent_at=now,
        expires_at=now + OTP_TTL,
    )
    db.add(challenge)
    db.flush()
    return challenge, otp


def verify_challenge(db: Session, user: User, challenge_id, otp: str) -> str:
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    challenge = db.scalar(select(TransactionPinResetChallenge).where(
        TransactionPinResetChallenge.id == challenge_id,
        TransactionPinResetChallenge.user_id == user.id,
        TransactionPinResetChallenge.purpose == "transaction_pin_reset",
    ).with_for_update())
    now = _now()
    if not locked_user or not locked_user.is_active or not challenge or challenge.status != "pending":
        raise ValueError("Invalid or expired verification code.")
    if _utc(challenge.expires_at) <= now:
        challenge.status = "expired"
        db.commit()
        raise ValueError("Invalid or expired verification code.")
    if challenge.attempt_count >= MAX_ATTEMPTS:
        challenge.status = "locked"
        db.commit()
        raise ValueError("Invalid or expired verification code.")
    if not hmac.compare_digest(challenge.otp_hash, _digest(otp, "otp")):
        challenge.attempt_count += 1
        if challenge.attempt_count >= MAX_ATTEMPTS:
            challenge.status = "locked"
        db.commit()
        raise ValueError("Invalid or expired verification code.")

    authorization = secrets.token_urlsafe(32)
    challenge.otp_hash = _digest(secrets.token_urlsafe(32), "consumed-otp")
    challenge.authorization_hash = _digest(authorization, "authorization")
    challenge.verified_at = now
    challenge.authorization_expires_at = now + AUTH_TTL
    challenge.status = "authorized"
    db.commit()
    return authorization


def reset_transaction_pin(db: Session, user: User, challenge_id, authorization: str, pin: str) -> None:
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    challenge = db.scalar(select(TransactionPinResetChallenge).where(
        TransactionPinResetChallenge.id == challenge_id,
        TransactionPinResetChallenge.user_id == user.id,
        TransactionPinResetChallenge.purpose == "transaction_pin_reset",
    ).with_for_update())
    now = _now()
    expected = _digest(authorization, "authorization")
    if (not locked_user or not locked_user.is_active or not challenge
            or challenge.status != "authorized" or challenge.consumed_at is not None
            or challenge.authorization_hash is None
            or not hmac.compare_digest(challenge.authorization_hash, expected)
            or challenge.authorization_expires_at is None
            or _utc(challenge.authorization_expires_at) <= now):
        raise ValueError("Invalid or expired reset authorization.")

    locked_user.transaction_pin_hash = hash_transaction_pin(pin)
    locked_user.transaction_pin_failed_attempts = 0
    locked_user.transaction_pin_locked_until = None
    challenge.authorization_hash = None
    challenge.consumed_at = now
    challenge.completed_at = now
    challenge.status = "completed"
    db.query(TransactionPinResetChallenge).filter(
        TransactionPinResetChallenge.user_id == locked_user.id,
        TransactionPinResetChallenge.id != challenge.id,
        TransactionPinResetChallenge.status.in_(("pending", "authorized")),
    ).update({"status": "invalidated"}, synchronize_session=False)
    db.add(UserNotification(
        user_id=locked_user.id,
        event_key=f"transaction_pin_reset:{challenge.id}",
        event_type="security_transaction_pin_reset",
        title="Transaction PIN Changed",
        message=f"Your ONTIME transaction PIN was successfully reset on {now.strftime('%Y-%m-%d %H:%M UTC')}. If you did not authorize this change, contact customer support immediately.",
    ))
    db.commit()


def change_transaction_pin(db: Session, user: User, current_pin: str, new_pin: str) -> None:
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if not locked_user or not locked_user.transaction_pin_hash:
        raise ValueError("Transaction PIN is not configured.")
    locked_user = verify_transaction_pin_with_lockout(db, locked_user, current_pin)
    locked_user.transaction_pin_hash = hash_transaction_pin(new_pin)
    db.commit()
