
import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.password_reset import (
    create_password_reset_otp,
    verify_password_reset_otp,
    reset_password,
    set_login_pin_with_authorization,
)
from app.auth.security import hash_password, hash_transaction_pin, verify_authentication_pin
from app.auth.sessions import active_session, create_auth_session, revoke_session, set_refresh_cookies
from app.database.database import get_db
from app.models.user import User
from app.models.wallet import Wallet
from app.models.auth_session import AuthSession
from app.referral.service import (
    create_referral_for_user,
    generate_referral_code,
)
from app.services.email_service import send_password_reset_otp_email
from app.schemas.auth import RegisterRequest, RegisterResponse
from app.schemas.password_reset import (
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    VerifyResetOTPRequest,
    VerifyResetOTPResponse,
    ResetPasswordRequest,
    ResetPasswordResponse,
)
from app.schemas.transaction_pin import (
    SetTransactionPinRequest,
    TransactionPinResponse,
)
from app.schemas.login import LoginPinRequest, LoginResponse, SetLoginPinRequest
from app.wallet.number import generate_wallet_number


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)


# ============================================================
# REGISTER
# ============================================================


@router.post(
    "/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
)
def register(
    payload: RegisterRequest,
    db: Session = Depends(get_db),
):
    try:
        # 1. Check for an existing email
        existing_user = db.scalar(
            select(User).where(User.email == payload.email)
        )

        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists.",
            )

        # 2. Check for an existing phone number
        if payload.phone:
            existing_phone = db.scalar(
                select(User).where(User.phone == payload.phone)
            )

            if existing_phone:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This phone number is already registered.",
                )

        # 3. Validate an optional referral code
        referrer_code = (
            payload.referral_code.strip().upper()
            if payload.referral_code
            else None
        )

        referrer = None

        if referrer_code:
            referrer = db.scalar(
                select(User).where(
                    User.referral_code == referrer_code
                )
            )

            if not referrer:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid referral code.",
                )

            if not referrer.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="This referral account is inactive.",
                )

        # 4. Create the customer account
        user = User(
            id=uuid.uuid4(),
            email=payload.email,
            phone=payload.phone,
            password_hash=hash_password(payload.password),
            first_name=payload.first_name,
            last_name=payload.last_name,
            referral_code=generate_referral_code(db),
            referred_by_id=referrer.id if referrer else None,
            is_verified=False,
            is_active=True,
        )

        db.add(user)
        db.flush()

        # 5. Automatically create the customer's NGN wallet
        wallet = Wallet(
            id=uuid.uuid4(),
            user_id=user.id,
            wallet_number=generate_wallet_number(db),
            currency="NGN",
            balance=0,
            status="active",
        )

        db.add(wallet)
        db.flush()

        # 6. Record the referral relationship
        if referrer:
            create_referral_for_user(
                db,
                referrer_code=referrer.referral_code,
                referred_user_id=user.id,
            )

        # 7. Commit account, wallet and referral together
        db.commit()

        db.refresh(user)
        db.refresh(wallet)

        return RegisterResponse(
            id=str(user.id),
            email=user.email,
            wallet_currency=wallet.currency,
            wallet_number=wallet.wallet_number,
            referral_code=user.referral_code,
            account_number=None,
            bank_name=None,
            bank_code=None,
            message=(
                "ONTIME SUBDATA account and internal wallet "
                "created successfully."
            ),
        )

    except HTTPException:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        logger.exception("User registration failed")
        raise


# ============================================================
# GET CURRENT USER
# ============================================================


@router.get("/me")
def get_me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    wallet = db.scalar(
        select(Wallet).where(
            Wallet.user_id == current_user.id
        )
    )

    return {
        "id": str(current_user.id),
        "email": current_user.email,
        "phone": current_user.phone,
        "wallet_number": wallet.wallet_number if wallet else None,
        "referral_code": current_user.referral_code,
        "first_name": current_user.first_name,
        "last_name": current_user.last_name,
        "is_verified": current_user.is_verified,
        "is_active": current_user.is_active,
        "created_at": current_user.created_at,
        "has_transaction_pin": (
            current_user.transaction_pin_hash is not None
        ),
        "has_login_pin": current_user.login_pin_hash is not None,
        "login_pin_set_at": current_user.login_pin_set_at,
    }


@router.post("/login-pin/login", response_model=LoginResponse)
@router.post("/web/login-pin/login", response_model=LoginResponse)
def login_with_pin(
    payload: LoginPinRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    identifier = payload.identifier.strip()
    user = db.scalar(
        select(User).where(or_(User.email == identifier.lower(), User.phone == identifier)).with_for_update()
    )
    if not user or not user.is_active or not user.login_pin_hash:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid login details.")
    now = datetime.now(timezone.utc)
    locked_until = user.login_pin_locked_until
    if locked_until and locked_until.tzinfo is None:
        locked_until = locked_until.replace(tzinfo=timezone.utc)
    if locked_until and locked_until > now:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many incorrect PIN attempts. Try again later.")
    if not verify_authentication_pin(payload.pin, user.login_pin_hash):
        user.login_pin_failed_attempts += 1
        if user.login_pin_failed_attempts >= 5:
            user.login_pin_locked_until = now + timedelta(minutes=15)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid login details.")
    user.login_pin_failed_attempts = 0
    user.login_pin_locked_until = None
    tokens = create_auth_session(db, subject_id=user.id, subject_type="customer", request=request)
    db.commit()
    is_web = request.url.path.endswith("/web/login-pin/login")
    csrf_token = set_refresh_cookies(response, tokens["refresh_token"]) if is_web else None
    return LoginResponse(
        access_token=tokens["access_token"],
        refresh_token=None if is_web else tokens["refresh_token"],
        expires_in=tokens["expires_in"],
        csrf_token=csrf_token,
    )


@router.post("/login-pin/setup/complete")
def complete_login_pin_setup(payload: SetLoginPinRequest, db: Session = Depends(get_db)):
    try:
        set_login_pin_with_authorization(db, payload.reset_token, payload.pin)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid, expired, or weak PIN setup authorization.") from exc
    return {"success": True, "message": "Login PIN has been set. Sign in again using the new PIN."}


@router.get("/sessions")
def list_customer_sessions(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    sessions = db.scalars(
        select(AuthSession).where(AuthSession.user_id == current_user.id).order_by(AuthSession.last_used_at.desc())
    ).all()
    return [{
        "id": str(row.id),
        "created_at": row.created_at,
        "last_used_at": row.last_used_at,
        "expires_at": row.expires_at,
        "revoked_at": row.revoked_at,
        "user_agent": row.user_agent,
        "ip_address": row.ip_address,
        "is_active": active_session(db, str(row.id), subject_id=str(current_user.id), subject_type="customer") is not None,
    } for row in sessions]


@router.delete("/sessions/{session_id}")
def revoke_customer_session(session_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        parsed_id = uuid.UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Session not found.") from exc
    row = db.scalar(select(AuthSession).where(AuthSession.id == parsed_id, AuthSession.user_id == current_user.id).with_for_update())
    if not row:
        raise HTTPException(status_code=404, detail="Session not found.")
    revoke_session(db, parsed_id)
    db.commit()
    return {"success": True}


# ============================================================
# SET TRANSACTION PIN
# ============================================================


@router.post(
    "/transaction-pin",
    response_model=TransactionPinResponse,
)
def set_transaction_pin(
    payload: SetTransactionPinRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        current_user.transaction_pin_hash = hash_transaction_pin(
            payload.pin
        )
        current_user.transaction_pin_failed_attempts = 0
        current_user.transaction_pin_locked_until = None

        db.add(current_user)
        db.commit()

        return TransactionPinResponse(
            message="Transaction PIN set successfully.",
            pin_set=True,
        )

    except Exception:
        db.rollback()
        logger.exception("Setting transaction PIN failed")
        raise


# ============================================================
# FORGOT PASSWORD - SEND OTP
# ============================================================


@router.post(
    "/forgot-password",
    response_model=ForgotPasswordResponse,
)
def forgot_password(
    payload: ForgotPasswordRequest,
    db: Session = Depends(get_db),
):
    generic_message = (
        "If an account exists with this email, "
        "a password reset code has been sent."
    )

    # Find the account without revealing whether it exists
    user = db.scalar(
        select(User).where(User.email == payload.email)
    )

    if not user or not user.is_active:
        return ForgotPasswordResponse(
            message=generic_message
        )

    try:
        # Generate and store the OTP
        reset_request, otp = create_password_reset_otp(
            db=db,
            user=user,
        )

        # Send OTP through Brevo SMTP
        send_password_reset_otp_email(
            recipient_email=str(user.email),
            otp=otp,
        )

        # Commit only after the email service accepts the message
        db.commit()

    except ValueError:
        db.rollback()

        return ForgotPasswordResponse(
            message=generic_message
        )

    except Exception:
        db.rollback()

        # Never log OTPs or SMTP credentials
        logger.exception(
            "Password reset email delivery failed"
        )

        return ForgotPasswordResponse(
            message=generic_message
        )

    return ForgotPasswordResponse(
        message=generic_message
    )


# ============================================================
# VERIFY PASSWORD RESET OTP
# ============================================================


@router.post(
    "/verify-reset-otp",
    response_model=VerifyResetOTPResponse,
)
def verify_reset_otp(
    payload: VerifyResetOTPRequest,
    db: Session = Depends(get_db),
):
    try:
        reset_token = verify_password_reset_otp(
            db=db,
            email=str(payload.email),
            otp=payload.otp,
        )

    except ValueError as exc:
        db.rollback()

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification code.",
        ) from exc

    except Exception:
        db.rollback()

        logger.exception(
            "Password reset OTP verification failed"
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to verify the code. Please try again.",
        )

    return VerifyResetOTPResponse(
        message=(
            "Verification successful. "
            "You can now reset your password."
        ),
        reset_token=reset_token,
    )


# ============================================================
# RESET PASSWORD
# ============================================================


@router.post(
    "/reset-password",
    response_model=ResetPasswordResponse,
)
def reset_user_password(
    payload: ResetPasswordRequest,
    db: Session = Depends(get_db),
):
    try:
        reset_password(
            db=db,
            token=payload.token,
            new_password=payload.new_password,
        )

    except ValueError as exc:
        db.rollback()

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Invalid or expired password reset authorization."
            ),
        ) from exc

    except Exception:
        db.rollback()

        logger.exception("Password reset failed")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to reset password. Please try again.",
        )

    return ResetPasswordResponse(
        message="Password has been reset successfully."
    )
