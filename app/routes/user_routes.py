from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import User
from app.schemas import DeviceStatusUpdate, UserResponse, UserRole, UserUpdate
from app.services.notification_service import NotificationService
from app.utils import get_current_admin, get_current_user, log_audit
from typing import List, Optional

router = APIRouter(prefix="/users", tags=["Users"])


@router.post("/me/device-status", status_code=204)
def report_device_status(
    payload: DeviceStatusUpdate,
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Record the current device's notification permission for superadmin monitoring."""
    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.notification_permission = payload.notification_permission
    user.notification_permission_updated_at = datetime.utcnow()
    user.device_display_mode = payload.device_display_mode
    user.last_activity_user_agent = request.headers.get("user-agent", "")[:500]
    if payload.app_version:
        user.app_version = payload.app_version
        user.app_version_seen_at = datetime.utcnow()
    db.add(user)
    db.commit()
    # Sent each time the app opens: note the approximate place (Sign-in locations, admins only).
    from app.services import sign_in_places

    sign_in_places.record(db, user.id, request, "app_open")


@router.get("/", response_model=List[UserResponse])
def get_all_users(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    role: Optional[UserRole] = None,
    is_active: Optional[bool] = None,
    search: Optional[str] = None,
    _current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """
    Get all users with optional filtering (Admin only).
    """
    query = db.query(User)

    if role is not None:
        query = query.filter(User.role == role)
    if is_active is not None:
        query = query.filter(User.is_active == is_active)
    if search:
        pattern = f"%{search}%"
        query = query.filter((User.username.ilike(pattern)) | (User.email.ilike(pattern)))

    return query.order_by(User.created_at.desc()).offset(skip).limit(limit).all()


@router.get("/{user_id}", response_model=UserResponse)
def get_user_by_id(
    user_id: int,
    _current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Get single user by ID (Admin only)."""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.put("/{user_id}", response_model=UserResponse)
def update_user(
    user_id: int,
    payload: UserUpdate,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """
    Update user details (Admin only).
    
    Role updates require superadmin privileges.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    updates = payload.dict(exclude_unset=True)

    # Only allow safe fields to be updated
    allowed_fields = {"username", "full_name", "email", "phone", "role", "is_active"}
    updates = {k: v for k, v in updates.items() if k in allowed_fields}
    
    # Security: Role updates require superadmin
    if 'role' in updates:
        if current_user["role"] != "superadmin":
            raise HTTPException(
                status_code=403, 
                detail="Only superadmin can update user roles"
            )
        
        # Prevent self-demotion safeguard
        if user_id == current_user["user_id"] and updates['role'] != "superadmin":
            raise HTTPException(
                status_code=400, 
                detail="Cannot demote your own superadmin role"
            )
    
    old_values = {k: getattr(user, k) for k in updates}
    for key, value in updates.items():
        setattr(user, key, value)

    db.commit()
    db.refresh(user)

    log_audit(
        db,
        user_id=current_user["user_id"],
        action="user_update",
        entity_type="User",
        entity_id=user_id,
        old_values=old_values,
        new_values=updates,
        auto_commit=True,
    )
    new_role = getattr(updates.get("role"), "value", updates.get("role"))
    old_role = getattr(old_values.get("role"), "value", old_values.get("role"))
    if new_role is not None and str(new_role) != str(old_role):
        NotificationService.notify_security_event(db, user.id, "role_changed")
    if updates.get("is_active") is False and old_values.get("is_active"):
        NotificationService.notify_security_event(db, user.id, "account_deactivated")
    return user
