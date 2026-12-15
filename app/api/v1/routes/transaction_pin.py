import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.auth.transaction_pin_reset import (
    change_transaction_pin,
    create_challenge,
    reset_transaction_pin,
    verify_challenge,
)
from app.database.database import get_db
from app.models.admin import Admin
from app.models.transaction_pin_reset import TransactionPinResetChallenge
from app.models.user import User
from app.services.email_service import send_transaction_pin_reset_otp_email
from app.services.email_service import send_transaction_pin_changed_email

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Transaction PIN"])


class VerifyCode(BaseModel):
    challenge_id: uuid.UUID
    otp: str = Field(min_length=6, max_length=6)

    @field_validator("otp")
    @classmethod
    def digits(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("Verification code must contain six digits.")
        return value


class ConfirmReset(BaseModel):
    challenge_id: uuid.UUID
    reset_token: str = Field(min_length=32, max_length=128)
    new_pin: str = Field(min_length=4, max_length=4)
    confirm_pin: str = Field(min_length=4, max_length=4)

    @field_validator("new_pin", "confirm_pin")
    @classmethod
    def four_digits(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("Transaction PIN must contain exactly four digits.")
        return value


class ChangePin(BaseModel):
    current_pin: str = Field(min_length=4, max_length=4)
    new_pin: str = Field(min_length=4, max_length=4)
    confirm_pin: str = Field(min_length=4, max_length=4)

    @field_validator("current_pin", "new_pin", "confirm_pin")
    @classmethod
    def four_digits(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("Transaction PIN must contain exactly four digits.")
        return value


@router.post("/auth/transaction-pin/reset/request")
def request_reset(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        challenge, otp = create_challenge(db, user, request.client.host if request.client else None)
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=429 if "wait" in str(exc).lower() or "too many" in str(exc).lower() else 400, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        logger.error("Transaction PIN reset challenge could not be recorded")
        raise HTTPException(status_code=503, detail="Could not send a verification code. Please try again later.")

    try:
        send_transaction_pin_reset_otp_email(str(user.email), otp)
    except Exception:
        # Keep failed delivery attempts in the audit/rate-limit history, and
        # ensure a code possibly delivered before a timeout cannot be used.
        challenge.status = "delivery_failed"
        db.commit()
        logger.error("Transaction PIN reset code delivery failed")
        raise HTTPException(status_code=503, detail="Could not send a verification code. Please try again later.")

    return {"message": "A verification code was sent to your verified email.", "challenge_id": str(challenge.id), "destination_masked": challenge.destination_masked, "expires_in_seconds": 300, "resend_after_seconds": 60}


@router.post("/auth/transaction-pin/reset/verify")
def verify_reset(payload: VerifyCode, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        token = verify_challenge(db, user, payload.challenge_id, payload.otp)
        return {"message": "Verification successful.", "reset_token": token, "expires_in_seconds": 600}
    except ValueError as exc:
        # The verification service commits failed attempts before raising.
        raise HTTPException(status_code=400, detail="Invalid or expired verification code.") from exc
    except Exception:
        db.rollback()
        logger.error("Transaction PIN reset verification failed")
        raise HTTPException(status_code=500, detail="Unable to verify the code. Please try again.")


@router.post("/auth/transaction-pin/reset/confirm")
def confirm_reset(payload: ConfirmReset, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.new_pin != payload.confirm_pin:
        raise HTTPException(status_code=422, detail="The PIN entries do not match.")
    try:
        reset_transaction_pin(db, user, payload.challenge_id, payload.reset_token, payload.new_pin)
        try:
            send_transaction_pin_changed_email(str(user.email))
        except Exception:
            # The database notification is durable; a delivery failure must not undo the PIN change.
            logger.error("Transaction PIN security email delivery failed")
        return {"message": "Transaction PIN reset successfully."}
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid or expired reset authorization.") from exc
    except Exception:
        db.rollback()
        logger.error("Transaction PIN reset completion failed")
        raise HTTPException(status_code=500, detail="Unable to reset the transaction PIN. Please try again.")


@router.post("/auth/transaction-pin/change")
def change_pin(payload: ChangePin, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.new_pin != payload.confirm_pin:
        raise HTTPException(status_code=422, detail="The PIN entries do not match.")
    try:
        change_transaction_pin(db, user, payload.current_pin, payload.new_pin)
        return {"message": "Transaction PIN changed successfully."}
    except HTTPException:
        db.rollback()
        raise
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        logger.error("Transaction PIN change failed")
        raise HTTPException(status_code=500, detail="Unable to change the transaction PIN. Please try again.")


@router.get("/admin/security/transaction-pin-resets")
def list_pin_reset_audit(page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100), admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db)):
    query = select(TransactionPinResetChallenge, User).join(User, User.id == TransactionPinResetChallenge.user_id)
    total = db.query(TransactionPinResetChallenge).count()
    rows = db.execute(query.order_by(TransactionPinResetChallenge.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    now = datetime.now(timezone.utc)
    return {"items": [{
        "customer_id": str(challenge.user_id), "customer_email": account.email,
        "requested_at": challenge.created_at,
        "status": "expired" if challenge.status == "pending" and (challenge.expires_at.replace(tzinfo=timezone.utc) if challenge.expires_at.tzinfo is None else challenge.expires_at) <= now else challenge.status,
        "verification_method": challenge.verification_method,
        "completed_at": challenge.completed_at,
        "attempt_count": challenge.attempt_count,
        "suspicious": challenge.attempt_count >= 5 or challenge.status == "locked",
        "expires_at": challenge.expires_at,
    } for challenge, account in rows], "total": total, "page": page, "page_size": page_size}
