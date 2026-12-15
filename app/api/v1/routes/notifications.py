import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.database.database import get_db
from app.models.admin import Admin
from app.models.user import User
from app.models.user_notification import UserNotification
from app.services.admin_audit import create_admin_audit_log


router = APIRouter(tags=["Notifications"])


class AnnouncementRequest(BaseModel):
    title: str = Field(min_length=3, max_length=150)
    message: str = Field(min_length=5, max_length=2000)


@router.get("/notifications")
def list_notifications(
    limit: int = Query(50, ge=1, le=100),
    before: datetime | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = select(UserNotification).where(UserNotification.user_id == user.id)
    if before:
        query = query.where(UserNotification.created_at < before)
    rows = db.scalars(query.order_by(UserNotification.created_at.desc()).limit(limit)).all()
    unread = db.scalar(select(func.count(UserNotification.id)).where(
        UserNotification.user_id == user.id, UserNotification.read_at.is_(None)
    )) or 0
    return {
        "items": [{
            "id": row.id, "event_type": row.event_type, "title": row.title,
            "message": row.message, "transaction_id": row.transaction_id,
            "reference": row.reference, "amount": row.amount,
            "currency": row.currency, "created_at": row.created_at,
            "read_at": row.read_at,
        } for row in rows],
        "unread_count": unread,
    }


@router.get("/notifications/unread-count")
def unread_notification_count(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    count = db.scalar(select(func.count(UserNotification.id)).where(
        UserNotification.user_id == user.id, UserNotification.read_at.is_(None)
    )) or 0
    return {"unread_count": count}


@router.post("/notifications/{notification_id}/read")
def mark_notification_read(
    notification_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.scalar(select(UserNotification).where(
        UserNotification.id == notification_id, UserNotification.user_id == user.id
    ).with_for_update())
    if not row:
        raise HTTPException(status_code=404, detail="Notification not found.")
    if row.read_at is None:
        row.read_at = datetime.now(timezone.utc)
        db.commit()
    return {"success": True, "id": row.id, "read_at": row.read_at}


@router.post("/notifications/read-all")
def mark_all_notifications_read(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    now = datetime.now(timezone.utc)
    result = db.execute(update(UserNotification).where(
        UserNotification.user_id == user.id, UserNotification.read_at.is_(None)
    ).values(read_at=now))
    db.commit()
    return {"success": True, "updated": result.rowcount or 0}


@router.post("/admin/notifications/announcements", status_code=201)
def create_service_announcement(
    payload: AnnouncementRequest,
    request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    announcement_id = uuid.uuid4()
    users = db.scalars(select(User.id).where(User.is_active.is_(True))).all()
    for user_id in users:
        db.add(UserNotification(
            user_id=user_id,
            event_key=f"announcement:{announcement_id}:{user_id}",
            event_type="service_announcement",
            title=payload.title,
            message=payload.message,
        ))
    create_admin_audit_log(
        db, admin, "CUSTOMER_ANNOUNCEMENT_CREATED", "notification", str(announcement_id),
        "Created an in-app announcement for active customer accounts.", request,
        {"recipient_count": len(users), "title": payload.title},
    )
    db.commit()
    return {"success": True, "announcement_id": announcement_id, "recipient_count": len(users)}
