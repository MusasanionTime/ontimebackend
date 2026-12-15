from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import verify_transaction_pin
from app.models.user import User

MAX_TRANSACTION_PIN_ATTEMPTS = 5
TRANSACTION_PIN_LOCK_MINUTES = 15


def verify_transaction_pin_with_lockout(db: Session, user: User, pin: str) -> User:
    """Serialize transaction PIN checks and persist a bounded account lockout."""
    locked_user = db.scalar(
        select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not locked_user or not locked_user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid transaction PIN.")
    if not locked_user.transaction_pin_hash:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Transaction PIN has not been set.")

    now = datetime.now(timezone.utc)
    until = locked_user.transaction_pin_locked_until
    if until is not None:
        until = until.replace(tzinfo=timezone.utc) if until.tzinfo is None else until.astimezone(timezone.utc)
        if until > now:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many incorrect transaction PIN attempts. Try again later.")
        locked_user.transaction_pin_locked_until = None
        locked_user.transaction_pin_failed_attempts = 0

    if not verify_transaction_pin(pin, locked_user.transaction_pin_hash):
        locked_user.transaction_pin_failed_attempts += 1
        if locked_user.transaction_pin_failed_attempts >= MAX_TRANSACTION_PIN_ATTEMPTS:
            locked_user.transaction_pin_failed_attempts = MAX_TRANSACTION_PIN_ATTEMPTS
            locked_user.transaction_pin_locked_until = now + timedelta(minutes=TRANSACTION_PIN_LOCK_MINUTES)
            db.commit()
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many incorrect transaction PIN attempts. Try again in 15 minutes.")
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid transaction PIN.")

    locked_user.transaction_pin_failed_attempts = 0
    locked_user.transaction_pin_locked_until = None
    return locked_user
