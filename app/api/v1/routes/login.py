from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.security import verify_password
from app.auth.sessions import (
    clear_refresh_cookies,
    create_auth_session,
    get_request_refresh_token,
    revoke_refresh_token,
    revoke_subject_sessions,
    rotate_refresh_token,
    set_refresh_cookies,
    verify_csrf,
)
from app.database.database import get_db
from app.models.user import User
from app.schemas.login import LoginRequest, LoginResponse, RefreshTokenRequest
from app.topify.provisioning import provision_topify_account_after_login

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)


@router.post(
    "/login",
    response_model=LoginResponse,
)
@router.post("/web/login", response_model=LoginResponse)
def login(
    data: LoginRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    user = db.scalar(
        select(User).where(User.email == data.email)
    )

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not verify_password(
        data.password,
        user.password_hash,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive",
        )

    session_tokens = create_auth_session(
        db, subject_id=user.id, subject_type="customer", request=request
    )
    db.commit()
    is_web = request.url.path.endswith("/web/login")
    csrf_token = set_refresh_cookies(response, session_tokens["refresh_token"]) if is_web else None

    # The response is sent before this task contacts Topify. Its own session
    # keeps provider failures isolated from authentication and the login DB.
    background_tasks.add_task(
        provision_topify_account_after_login,
        user.id,
    )

    return LoginResponse(
        access_token=session_tokens["access_token"],
        refresh_token=None if is_web else session_tokens["refresh_token"],
        expires_in=session_tokens["expires_in"],
        csrf_token=csrf_token,
    )


@router.post("/refresh", response_model=LoginResponse)
@router.post("/web/refresh", response_model=LoginResponse)
def refresh_customer_session(
    request: Request,
    response: Response,
    payload: RefreshTokenRequest | None = None,
    db: Session = Depends(get_db),
):
    is_web = request.url.path.endswith("/web/refresh") or bool(request.cookies.get("ontime_customer_refresh"))
    if is_web:
        verify_csrf(request)
    refresh_token = get_request_refresh_token(request, payload.refresh_token if payload else None)
    tokens = rotate_refresh_token(db, refresh_token or "", expected_subject_type="customer")
    if is_web:
        csrf_token = set_refresh_cookies(response, tokens["refresh_token"])
        return LoginResponse(access_token=tokens["access_token"], expires_in=tokens["expires_in"], csrf_token=csrf_token)
    return LoginResponse(access_token=tokens["access_token"], refresh_token=tokens["refresh_token"], expires_in=tokens["expires_in"])


@router.post("/logout")
@router.post("/web/logout")
def logout_customer_session(
    request: Request,
    response: Response,
    payload: RefreshTokenRequest | None = None,
    db: Session = Depends(get_db),
):
    is_web = request.url.path.endswith("/web/logout") or bool(request.cookies.get("ontime_customer_refresh"))
    if is_web:
        verify_csrf(request)
    revoke_refresh_token(db, get_request_refresh_token(request, payload.refresh_token if payload else None))
    db.commit()
    if is_web:
        clear_refresh_cookies(response)
    return {"success": True}


@router.post("/logout-all")
def logout_all_customer_sessions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    count = revoke_subject_sessions(db, subject_id=current_user.id, subject_type="customer")
    db.commit()
    return {"success": True, "revoked_sessions": count}
