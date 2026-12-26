from fastapi import APIRouter, Body, Depends, HTTPException, Query
from typing import Optional
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import func
import json
from datetime import datetime, timedelta
from pathlib import Path

from app.database import get_db
from app.schemas.schemas import (
    BulkChallanListResponse,
    BulkChallanListItem,
    BulkChallanApprove,
    BulkChallanApproveResponse,
    BulkChallanReject,
    ChallanRevert,
    BulkChallanRejectResponse,
    BulkChallanDetails,
    BulkChallanLinkedChallan,
    SystemWipeRequest,
    WipeAskIn,
    WipeApproveIn,
    SystemWipeResponse,
    AppSettingsResponse,
)
from app.models.models import (
    BulkChallanGroup,
    Challan,
    ChallanStatus,
    ChallanType,
    Member,
    User,
    AuditLog,
    Invite,
    Campaign,
    Notification,
    MemberRequest,
    AppSetting,
    PushSubscription,
)
from app.utils.auth import get_current_user, get_current_admin, get_current_staff, get_current_superadmin, is_staff, verify_password
from app.utils.audit import log_audit
from app.utils.permissions import assert_not_self, assert_different_actor, assert_can_verify_entry, require_reason
from app.config import settings
from app.services.notification_service import NotificationService
from app.services import settings_service
from app.services.bulk_rules import internal_error, taken_months
from app.services.web_push_service import device_type_from_user_agent
from app.utils.admin_codes import actor_label, actor_label_for, actor_labels

# ✅ admin router — prefix="/admin"
router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/reports/cash-collected")
def cash_collected_report(
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    current_user: dict = Depends(get_current_staff),
    db: Session = Depends(get_db),
):
    """Cash collected per collecting admin for an IST month (by received_on, falling back to created_at)."""
    from app.utils.timezone import to_business

    rows = (
        db.query(Challan)
        .filter(Challan.payment_method == "cash", Challan.collected_by_user_id.isnot(None))
        .all()
    )
    totals: dict[int, dict] = {}
    for c in rows:
        day = c.received_on or to_business(c.created_at).date()
        if day.strftime("%Y-%m") != month or c.status == ChallanStatus.REJECTED:
            continue
        entry = totals.setdefault(
            c.collected_by_user_id,
            {"collected_by_user_id": c.collected_by_user_id, "count": 0, "pending_amount": 0.0, "approved_amount": 0.0},
        )
        entry["count"] += 1
        if c.status == ChallanStatus.APPROVED:
            entry["approved_amount"] += float(c.amount or 0)
        else:
            entry["pending_amount"] += float(c.amount or 0)
    names = actor_labels(db, totals.keys())
    collectors = []
    for uid, entry in totals.items():
        entry["collected_by_name"] = names.get(uid)
        collectors.append(entry)
    collectors.sort(key=lambda e: -(e["pending_amount"] + e["approved_amount"]))
    return {
        "month": month,
        "collectors": collectors,
        "total_pending_amount": sum(e["pending_amount"] for e in collectors),
        "total_approved_amount": sum(e["approved_amount"] for e in collectors),
    }

def _is_admin_role(current_user: dict) -> bool:
    role = str(current_user.get("role", "")).lower()
    return role in ["admin", "superadmin"]


def _build_proof_url(proof_file_id: str | None) -> str | None:
    if not proof_file_id:
        return None
    cleaned = str(proof_file_id).strip()
    if not cleaned or cleaned.startswith("no-proof:"):
        return None
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        from app.utils.file_handler import signed_url

        return signed_url(cleaned)  # private proofs: a short-lived link
    if cleaned.startswith("/"):
        return cleaned
    if cleaned.startswith("uploads/"):
        return f"/{cleaned}"
    return f"/uploads/proofs/{cleaned}"


# ─── App Settings ─────────────────────────────────────────────────────────────

def _role_of(current_user: dict) -> str:
    return str(current_user.get("role", "")).lower()


def _settings_response(db: Session, current_user: dict) -> AppSettingsResponse:
    is_admin = _role_of(current_user) in ("admin", "superadmin")
    items: list[dict] = []
    if is_admin:
        from app.models.models import AppSetting

        names = actor_labels(db, [r[0] for r in db.query(AppSetting.updated_by_user_id).distinct().all()])
        items = [settings_service.serialize_setting(db, key, names) for key in settings_service.SETTINGS_REGISTRY]
    return AppSettingsResponse(
        member_stats_visible=bool(settings_service.get_setting(db, "member_stats_visible")),
        can_edit=_role_of(current_user) == "superadmin",
        settings=items,
    )


@router.get("/settings", response_model=AppSettingsResponse)
def get_app_settings(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Superadmin/admin: full registry (admins read-only). Members: member_stats_visible only."""
    return _settings_response(db, current_user)


@router.put("/settings", response_model=AppSettingsResponse)
def update_app_settings(
    payload: dict = Body(...),
    current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Update platform settings (superadmin only). Partial map {key: value}, all-or-nothing."""
    changes = {k: v for k, v in payload.items() if v is not None}
    diff = settings_service.update_settings(db, changes, current_user.get("user_id"))
    if diff:
        log_audit(
            db,
            user_id=current_user.get("user_id"),
            action="app_settings_update",
            entity_type="AppSetting",
            old_values={key: old for key, (old, _new) in diff.items()},
            new_values={key: new for key, (_old, new) in diff.items()},
            auto_commit=True,
        )
    return _settings_response(db, current_user)


@router.post("/settings/{key}/reset", response_model=AppSettingsResponse)
def reset_app_setting(
    key: str,
    current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Restore a setting to its default (superadmin only)."""
    if key not in settings_service.SETTINGS_REGISTRY:
        raise HTTPException(status_code=404, detail="Unknown setting")
    old, new = settings_service.reset_setting(db, key, current_user.get("user_id"))
    log_audit(
        db,
        user_id=current_user.get("user_id"),
        action="app_settings_reset",
        entity_type="AppSetting",
        old_values={key: old},
        new_values={key: new},
        auto_commit=True,
    )
    return _settings_response(db, current_user)


# ─── Dashboard Charts ─────────────────────────────────────────────────────────

@router.get("/dashboard/charts")
def get_dashboard_charts(
    months: int = Query(default=12, ge=1, le=24),
    top_limit: int = Query(default=10, ge=1, le=25),
    current_user: dict = Depends(get_current_staff),
    db: Session = Depends(get_db),
):
    """
    Chart-ready aggregates for admin dashboard widgets.

    Returns:
    - campaign_progress: collected vs target for each campaign
    - monthly_donations: approved monthly challan totals for the last N months
    - top_donors:        top N members by total approved payments
    """
    _ = current_user

    # Campaign progress
    campaign_rows = (
        db.query(
            Campaign.id,
            Campaign.title,
            Campaign.target_amount,
            func.coalesce(func.sum(Challan.amount), 0.0).label("collected_amount"),
        )
        .outerjoin(
            Challan,
            (Challan.campaign_id == Campaign.id)
            & (Challan.status == ChallanStatus.APPROVED)
            & (Challan.type == ChallanType.CAMPAIGN),
        )
        .group_by(Campaign.id, Campaign.title, Campaign.target_amount)
        .order_by(Campaign.created_at.desc())
        .all()
    )

    campaign_progress = []
    for row in campaign_rows:
        collected = float(row.collected_amount or 0.0)
        target_amount = float(row.target_amount) if row.target_amount is not None else None
        progress_percent = (
            round((collected / target_amount) * 100.0, 2)
            if target_amount and target_amount > 0
            else None
        )
        campaign_progress.append({
            "campaign_id": row.id,
            "title": row.title,
            "target_amount": target_amount,
            "collected_amount": collected,
            "progress_percent": progress_percent,
        })

    # Monthly donation totals
    monthly_rows = (
        db.query(
            Challan.month,
            func.coalesce(func.sum(Challan.amount), 0.0).label("total_amount"),
        )
        .filter(
            Challan.type == ChallanType.MONTHLY,
            Challan.status == ChallanStatus.APPROVED,
            Challan.month.isnot(None),
        )
        .group_by(Challan.month)
        .order_by(Challan.month.desc())
        .limit(months)
        .all()
    )

    monthly_donations = [
        {"month": row.month, "amount": float(row.total_amount or 0.0)}
        for row in reversed(monthly_rows)
    ]

    # Top donors
    top_donor_rows = (
        db.query(
            Member.id.label("member_id"),
            Member.member_code,
            Member.full_name,
            User.username,
            func.coalesce(func.sum(Challan.amount), 0.0).label("total_amount"),
        )
        .join(Challan, Challan.member_id == Member.id)
        .join(User, User.id == Member.user_id)
        .filter(Challan.status == ChallanStatus.APPROVED)
        .group_by(Member.id, Member.member_code, Member.full_name, User.username)
        .order_by(func.sum(Challan.amount).desc())
        .limit(top_limit)
        .all()
    )

    top_donors = [
        {
            "member_id": row.member_id,
            "member_code": row.member_code,
            "name": row.username,
            "full_name": row.full_name,
            "total_amount": float(row.total_amount or 0.0),
        }
        for row in top_donor_rows
    ]

    return {
        "campaign_progress": campaign_progress,
        "monthly_donations": monthly_donations,
        "top_donors": top_donors,
    }


@router.get("/user-monitoring")
def get_user_monitoring(
    current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Return superadmin-only user activity and notification enrollment status."""
    _ = current_user
    users = db.query(User).order_by(User.last_seen_at.desc().nullslast(), User.created_at.desc()).all()
    subscriptions_by_user: dict[int, list[PushSubscription]] = {}
    for subscription in db.query(PushSubscription).filter(PushSubscription.is_active == True).all():
        subscriptions_by_user.setdefault(subscription.user_id, []).append(subscription)

    monitoring_rows = []
    for user in users:
        subscriptions = subscriptions_by_user.get(user.id, [])
        permission = user.notification_permission or "unknown"
        if subscriptions:
            notification_status = "enabled"
        elif permission == "denied":
            notification_status = "disabled"
        elif permission == "granted":
            notification_status = "permission_granted_no_subscription"
        elif permission == "default":
            notification_status = "not_requested"
        else:
            notification_status = permission

        monitoring_rows.append({
            "user_id": user.id,
            "full_name": user.full_name,
            "username": user.username,
            "email": user.email,
            "phone": user.phone,
            "role": user.role.value if hasattr(user.role, "value") else user.role,
            "is_active": bool(user.is_active),
            "last_seen_at": user.last_seen_at.isoformat() if user.last_seen_at else None,
            "notification_permission": permission,
            "notification_permission_updated_at": user.notification_permission_updated_at.isoformat() if user.notification_permission_updated_at else None,
            "device_display_mode": user.device_display_mode,
            "notification_status": notification_status,
            "push_devices": [
                {
                    "user_agent": subscription.user_agent,
                    "last_synced_at": subscription.updated_at.isoformat() if subscription.updated_at else None,
                }
                for subscription in subscriptions
            ],
        })

    return {
        "web_push_configured": settings.web_push_configured,
        "users": monitoring_rows,
    }


@router.get("/notifications/delivery-preview")
def get_notification_delivery_preview(
    target_type: str = Query(default="all", pattern="^(all|admins)$"),
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """
    Preview how many recipients of a would-be broadcast have a working Web Push
    subscription vs. will only see the notification in-app (e.g. iOS PWA users,
    who have no background push support). Mirrors the audience resolution used
    by NotificationService.create_notification so counts match the real send.
    """
    _ = current_user
    query = db.query(User).filter(User.is_active == True)
    if target_type == "admins":
        query = query.filter(User.role == "admin")
    recipients = query.all()

    active_user_ids = {
        row[0]
        for row in db.query(PushSubscription.user_id)
        .filter(PushSubscription.is_active == True)
        .distinct()
        .all()
    }

    push_enabled_count = sum(1 for user in recipients if user.id in active_user_ids)
    total_recipients = len(recipients)

    return {
        "target_type": target_type,
        "total_recipients": total_recipients,
        "push_enabled_count": push_enabled_count,
        "in_app_only_count": total_recipients - push_enabled_count,
        "web_push_configured": settings.web_push_configured,
    }


@router.get("/notifications/delivery-overview")
def get_notification_delivery_overview(
    search: str = Query(default="", max_length=100),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=25, ge=1, le=100),
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Push delivery visibility. Superadmin: everyone. Admin: only their own devices."""
    is_super = str(current_user.get("role", "")).lower() == "superadmin"
    since = datetime.utcnow() - timedelta(days=7)

    user_query = db.query(User)
    if not is_super:
        user_query = user_query.filter(User.id == int(current_user["user_id"]))
    users = user_query.all()
    user_ids = [u.id for u in users]
    subs_by_user: dict[int, list[PushSubscription]] = {}
    if user_ids:
        for sub in db.query(PushSubscription).filter(PushSubscription.user_id.in_(user_ids)).all():
            subs_by_user.setdefault(sub.user_id, []).append(sub)

    by_role: dict[str, int] = {}
    by_device: dict[str, int] = {}
    permission_states: dict[str, int] = {}
    display_modes = {"installed": 0, "browser": 0, "unknown": 0}
    failures_7d = 0
    by_app_version: dict[str, int] = {}
    rows = []
    term = search.strip().lower()
    # Builds are named YYYYMMDD.HHMM-<commit>, so the largest is the newest one seen.
    latest_app_version = max((u.app_version for u in users if u.app_version), default=None)

    for user in users:
        role = user.role.value if hasattr(user.role, "value") else str(user.role)
        subs = subs_by_user.get(user.id, [])
        active = [s for s in subs if s.is_active]
        if active:
            by_role[role] = by_role.get(role, 0) + 1
            for device_type in {device_type_from_user_agent(s.user_agent) for s in active}:
                by_device[device_type] = by_device.get(device_type, 0) + 1
        permission = user.notification_permission or "unknown"
        permission_states[permission] = permission_states.get(permission, 0) + 1
        mode = (user.device_display_mode or "").lower()
        if mode in ("standalone", "fullscreen", "minimal-ui"):
            display_modes["installed"] += 1
        elif mode:
            display_modes["browser"] += 1
        else:
            display_modes["unknown"] += 1
        failures_7d += sum(1 for s in subs if s.last_failure_at and s.last_failure_at >= since)
        version_key = user.app_version or "not reported"
        by_app_version[version_key] = by_app_version.get(version_key, 0) + 1

        last_success = max((s.last_success_at for s in subs if s.last_success_at), default=None)
        failed_subs = [s for s in subs if s.last_failure_at]
        last_failed = max(failed_subs, key=lambda s: s.last_failure_at) if failed_subs else None
        haystack = f"{user.full_name or ''} {user.username or ''} {role}".lower()
        if term and term not in haystack:
            continue
        rows.append({
            "user_id": user.id,
            "full_name": user.full_name,
            "username": user.username,
            "role": role,
            "notification_permission": permission,
            "device_display_mode": user.device_display_mode,
            "app_version": user.app_version,
            "app_version_seen_at": user.app_version_seen_at.isoformat() if user.app_version_seen_at else None,
            "on_latest_version": bool(latest_app_version and user.app_version == latest_app_version),
            "devices": [
                {
                    "label": s.device_label or "Device",
                    "type": device_type_from_user_agent(s.user_agent),
                    "is_active": bool(s.is_active),
                    "last_success_at": s.last_success_at.isoformat() if s.last_success_at else None,
                    "last_failure_at": s.last_failure_at.isoformat() if s.last_failure_at else None,
                    "last_failure_reason": s.last_failure_reason,
                }
                for s in subs
            ],
            "last_success_at": last_success.isoformat() if last_success else None,
            "last_failure_at": last_failed.last_failure_at.isoformat() if last_failed else None,
            "last_failure_reason": last_failed.last_failure_reason if last_failed else None,
        })

    rows.sort(key=lambda r: (r["full_name"] or r["username"] or "").lower())
    return {
        "scope": "all" if is_super else "own",
        "web_push_configured": settings.web_push_configured,
        "vapid_key_id": settings.vapid_key_id,
        "users_with_active_subscription": sum(by_role.values()),
        "by_role": by_role,
        "by_device_type": by_device,
        "permission_states": permission_states,
        "display_modes": display_modes,
        "failures_last_7_days": failures_7d,
        "latest_app_version": latest_app_version,
        "by_app_version": by_app_version,
        "users_on_latest_version": by_app_version.get(latest_app_version, 0) if latest_app_version else 0,
        "total": len(rows),
        "users": rows[skip: skip + limit],
    }


# ─── System Wipe ──────────────────────────────────────────────────────────────
@router.post("/system/wipe/requests")
def ask_for_system_wipe(
    payload: WipeAskIn,
    current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Step 1: a superadmin asks for a wipe (purpose + password). Another superadmin must approve."""
    from app.services import wipe_guard

    row = wipe_guard.request(db, current_user["user_id"], payload.purpose, payload.password)
    log_audit(db, user_id=current_user["user_id"], action="system_wipe_requested", entity_type="System",
              entity_id=row.id, new_values={"purpose": row.purpose}, auto_commit=True)
    others = [u.id for u in db.query(User).filter(User.role == "superadmin", User.is_active.is_(True),
                                                  User.id != current_user["user_id"]).all()]
    for uid in others:
        NotificationService._send_status_notification(
            db, uid, "System wipe needs your approval",
            f"A superadmin asked to wipe all data. Purpose: {row.purpose}. Approve only if you agree.",
            "warning", category="admin_requests", entity_type="system_wipe", entity_id=row.id,
        )
    return {**wipe_guard.serialize(row), "approvers_told": len(others)}


@router.get("/system/wipe/requests")
def list_system_wipe_requests(
    _current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    from app.models.models import WipeApproval
    from app.services import wipe_guard

    rows = db.query(WipeApproval).order_by(WipeApproval.id.desc()).limit(20).all()
    return [wipe_guard.serialize(r) for r in rows]


@router.post("/system/wipe/requests/{request_id}/approve")
def approve_system_wipe(
    request_id: int,
    payload: WipeApproveIn,
    current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """Step 2: a different superadmin approves (with their own password), within 24 hours."""
    from app.services import wipe_guard

    row = wipe_guard.approve(db, request_id, current_user["user_id"], payload.password)
    log_audit(db, user_id=current_user["user_id"], action="system_wipe_approved", entity_type="System",
              entity_id=row.id, new_values={"purpose": row.purpose, "requested_by": row.requested_by_user_id},
              auto_commit=True)
    return wipe_guard.serialize(row)


@router.post("/system/wipe", response_model=SystemWipeResponse)
def wipe_system_data(
    payload: SystemWipeRequest,
    current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """
    Superadmin-only destructive wipe.

    Deletes all operational data and storage files, while preserving:
    - superadmin users always
    - admin users optionally (keep_admins=true)
    """
    _ = current_user

    if (payload.confirm_text or "").strip().upper() != "WIPE":
        raise HTTPException(status_code=400, detail="Invalid confirmation text. Type WIPE to proceed.")

    purpose = (payload.purpose or "").strip()
    if not purpose:
        raise HTTPException(status_code=400, detail="Purpose is required before wipe.")

    if len(payload.password_attempts or []) != 3:
        raise HTTPException(status_code=400, detail="Exactly 3 password entries are required.")

    actor = db.query(User).filter(User.id == current_user.get("user_id")).first()
    if not actor:
        raise HTTPException(status_code=404, detail="Acting superadmin not found.")

    for attempt in payload.password_attempts:
        raw_attempt = str(attempt or "").strip()
        if not raw_attempt:
            raise HTTPException(status_code=400, detail="All password confirmation fields are required.")
        if not verify_password(raw_attempt, actor.password_hash):
            raise HTTPException(status_code=403, detail="Password verification failed.")

    # Step 3: approved by another superadmin, and a database backup from the last hour.
    from app.services import wipe_guard

    backup_note = wipe_guard.check_fresh_backup()
    approval = wipe_guard.use(db, payload.wipe_request_id, actor.id)
    db.commit()

    keep_roles = ["superadmin"]
    if payload.keep_admins:
        keep_roles.append("admin")

    try:
        members_deleted      = db.query(Member).count()
        challans_deleted     = db.query(Challan).count()
        campaigns_deleted    = db.query(Campaign).count()
        invites_deleted      = db.query(Invite).count()
        notifications_deleted = db.query(Notification).count()
        requests_deleted     = db.query(MemberRequest).count()
        audit_logs_deleted   = db.query(AuditLog).count()
        bulk_groups_deleted  = db.query(BulkChallanGroup).count()
        users_deleted        = db.query(User).filter(~User.role.in_(keep_roles)).count()

        # Order matters: delete child tables before parents to satisfy FK constraints
        from app.models.models import SignInPlace

        db.query(SignInPlace).filter(SignInPlace.user_id.in_(
            db.query(User.id).filter(~User.role.in_(keep_roles)))).delete(synchronize_session=False)
        db.query(AuditLog).delete(synchronize_session=False)
        db.query(MemberRequest).delete(synchronize_session=False)
        db.query(Notification).delete(synchronize_session=False)
        db.query(Challan).delete(synchronize_session=False)
        db.query(BulkChallanGroup).delete(synchronize_session=False)
        db.query(Member).delete(synchronize_session=False)
        db.query(Invite).delete(synchronize_session=False)
        db.query(Campaign).delete(synchronize_session=False)
        db.query(User).filter(~User.role.in_(keep_roles)).delete(synchronize_session=False)
        db.commit()

        deleted_at = datetime.utcnow().isoformat()
        wipe_audit = AuditLog(
            user_id=current_user.get("user_id"),
            action="system_wipe",
            entity_type="System",
            entity_id=0,
            new_values=json.dumps({
                "purpose": purpose,
                "deleted_at": deleted_at,
                "performed_by": {"user_id": actor.id, "role": str(actor.role)},
                "keep_admins": payload.keep_admins,
                "wipe_files": payload.wipe_files,
                "wipe_request_id": approval.id,
                "approved_by_user_id": approval.approved_by_user_id,
                "backup": backup_note,
                "users_deleted": users_deleted,
                "members_deleted": members_deleted,
                "challans_deleted": challans_deleted,
                "campaigns_deleted": campaigns_deleted,
            }),
        )
        db.add(wipe_audit)
        db.commit()

        files_deleted = 0
        if payload.wipe_files:
            uploads_dir = Path(__file__).resolve().parent.parent / "uploads"
            if uploads_dir.exists():
                for file_path in uploads_dir.rglob("*"):
                    if file_path.is_file():
                        file_path.unlink(missing_ok=True)
                        files_deleted += 1

        kept_superadmins = db.query(User).filter(User.role == "superadmin").count()
        kept_admins      = db.query(User).filter(User.role == "admin").count()

        return SystemWipeResponse(
            users_deleted=users_deleted,
            members_deleted=members_deleted,
            challans_deleted=challans_deleted,
            campaigns_deleted=campaigns_deleted,
            invites_deleted=invites_deleted,
            notifications_deleted=notifications_deleted,
            requests_deleted=requests_deleted,
            audit_logs_deleted=audit_logs_deleted,
            bulk_groups_deleted=bulk_groups_deleted,
            files_deleted=files_deleted,
            kept_superadmins=kept_superadmins,
            kept_admins=kept_admins,
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Wipe operation failed: {e}") from e


# ─── Bulk Operations ──────────────────────────────────────────────────────────

BULK_STATUSES = ("pending_approval", "approved", "rejected")


def _member_display_name(member, user) -> str | None:
    return (
        (getattr(member, "full_name", None) or "").strip()
        or (getattr(user, "full_name", None) or "").strip()
        or getattr(user, "username", None)
    )


def _lock_bulk_group(db: Session, bulk_group_id: str):
    """Load the group with a row lock, so two admins cannot approve or reject it at once."""
    bulk_group = (
        db.query(BulkChallanGroup)
        .filter(BulkChallanGroup.bulk_group_id == bulk_group_id)
        .with_for_update()
        .first()
    )
    if not bulk_group:
        raise HTTPException(status_code=404, detail="Bulk operation not found")
    return bulk_group


def _group_challans(db: Session, bulk_group) -> tuple[list[int], list]:
    challan_ids = json.loads(bulk_group.challan_ids_list) if bulk_group.challan_ids_list else []
    challans = db.query(Challan).filter(Challan.id.in_(challan_ids)).all() if challan_ids else []
    return challan_ids, challans


def _assert_months_free(db: Session, bulk_group, challans, action: str) -> None:
    """Refuse if any month of this group was paid or submitted again in another payment."""
    months = [c.month for c in challans if c.month]
    clash = taken_months(db, bulk_group.member_id, months, exclude_ids=[c.id for c in challans])
    if clash:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"Cannot {action}: these months already have another payment",
                "duplicate_months": clash,
            },
        )


@router.get("/bulk-pending-review", response_model=BulkChallanListResponse)
def get_pending_bulk_operations(
    days: int | None = Query(default=None, ge=1, le=3650),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    sort_by: str = "created_at",
    order: str = "desc",
    status: str = Query(default="pending_approval"),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Bulk payments for admin review (Admin only).

    status: pending_approval (default), approved, rejected or all. Pending payments
    are never hidden by age; ``days`` only narrows the list when given.
    """
    if not is_staff(current_user):  # executives may look, not decide
        raise HTTPException(status_code=403, detail="Admin access required")
    if status != "all" and status not in BULK_STATUSES:
        raise HTTPException(status_code=400, detail="status must be pending_approval, approved, rejected or all")

    base_query = db.query(BulkChallanGroup)
    if status != "all":
        base_query = base_query.filter(BulkChallanGroup.status == status)
    if days is not None:
        base_query = base_query.filter(BulkChallanGroup.created_at >= datetime.utcnow() - timedelta(days=days))
    query = base_query

    if sort_by == "member_name":
        query = query.join(Member).join(User, Member.user_id == User.id)
        query = query.order_by(User.username.asc() if order == "asc" else User.username.desc())
    elif sort_by == "total_amount":
        query = query.order_by(
            BulkChallanGroup.total_amount.asc() if order == "asc" else BulkChallanGroup.total_amount.desc()
        )
    else:
        query = query.order_by(
            BulkChallanGroup.created_at.asc() if order == "asc" else BulkChallanGroup.created_at.desc()
        )

    total = base_query.count()
    total_pending = (
        total if status == "pending_approval" and days is None
        else db.query(BulkChallanGroup).filter(BulkChallanGroup.status == "pending_approval").count()
    )
    bulk_groups   = query.offset(skip).limit(limit).all()

    member_ids  = {group.member_id for group in bulk_groups}
    creator_ids = {group.created_by_user_id for group in bulk_groups}
    creator_ids.update(group.approved_by_admin_id for group in bulk_groups if group.approved_by_admin_id)
    creator_ids.discard(None)

    members = (
        db.query(Member).filter(Member.id.in_(member_ids)).all() if member_ids else []
    )
    members_by_id = {member.id: member for member in members}

    user_ids = {member.user_id for member in members}
    user_ids.update(creator_ids)
    users = db.query(User).filter(User.id.in_(user_ids)).all() if user_ids else []
    users_by_id = {user.id: user for user in users}

    items = []
    for group in bulk_groups:
        member     = members_by_id.get(group.member_id)
        user       = users_by_id.get(member.user_id) if member else None
        created_by = users_by_id.get(group.created_by_user_id)
        months     = json.loads(group.months_list) if group.months_list else []
        proof_url  = _build_proof_url(group.proof_file_id)

        approved_by = users_by_id.get(group.approved_by_admin_id) if group.approved_by_admin_id else None
        group_challan_ids = json.loads(group.challan_ids_list) if group.challan_ids_list else []
        items.append(BulkChallanListItem(
            bulk_group_id=group.bulk_group_id,
            challan_no=group.challan_no,
            proof_duplicate_of=group.proof_duplicate_of,
            proof_utr=group.proof_utr,
            proof_paid_on=group.proof_paid_on,
            proof_amount=group.proof_amount,
            member_id=group.member_id,
            member_name=_member_display_name(member, user),
            member_code=getattr(member, "member_code", None) if member else None,
            member_email=user.email if user else None,
            member_user_id=member.user_id if member else None,
            approved_by_admin_id=group.approved_by_admin_id,
            months=months,
            months_count=len(months),
            total_amount=group.total_amount,
            amount_per_month=group.amount_per_month,
            proof_file_id=group.proof_file_id,
            proof_url=proof_url,
            status=group.status,
            created_at=group.created_at,
            created_by_email=created_by.email if created_by else None,
            created_by_user_id=group.created_by_user_id,
            created_by_name=actor_label(created_by),
            entered_by_admin=bool(created_by and member and created_by.id != member.user_id),
            has_proof=proof_url is not None,
            notes=group.notes,
            approved_at=group.approved_at,
            approved_by_name=actor_label(approved_by),
            rejected_at=group.rejected_at,
            rejected_by_name=actor_label_for(db, group.rejected_by_admin_id),
            rejection_reason=group.rejection_reason,
            reversal_reason=group.reversal_reason,
            challans_missing=len(group_challan_ids) > 0 and not db.query(Challan.id).filter(Challan.id.in_(group_challan_ids)).first(),
        ))

    return BulkChallanListResponse(pending=total_pending, total=total, bulk_operations=items)


@router.get("/bulk/{bulk_group_id}", response_model=BulkChallanDetails)
def get_bulk_challan_details(
    bulk_group_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Get detailed information about a specific bulk operation (Admin only)."""
    if not is_staff(current_user):  # executives may look, not decide
        raise HTTPException(status_code=403, detail="Admin access required")

    bulk_group = db.query(BulkChallanGroup).filter(
        BulkChallanGroup.bulk_group_id == bulk_group_id
    ).first()
    if not bulk_group:
        raise HTTPException(status_code=404, detail="Bulk operation not found")

    member      = db.query(Member).filter(Member.id == bulk_group.member_id).first()
    user        = db.query(User).filter(User.id == member.user_id).first() if member else None
    created_by  = db.query(User).filter(User.id == bulk_group.created_by_user_id).first()
    approved_by = (
        db.query(User).filter(User.id == bulk_group.approved_by_admin_id).first()
        if bulk_group.approved_by_admin_id else None
    )

    months      = json.loads(bulk_group.months_list) if bulk_group.months_list else []
    challan_ids = json.loads(bulk_group.challan_ids_list) if bulk_group.challan_ids_list else []

    linked       = db.query(Challan).filter(Challan.id.in_(challan_ids)).all() if challan_ids else []
    linked_by_id = {challan.id: challan for challan in linked}
    linked_challans = [
        BulkChallanLinkedChallan(
            challan_id=c.id,
            month=c.month,
            amount=c.amount,
            status=c.status,
            created_at=c.created_at,
        )
        for cid in challan_ids
        if (c := linked_by_id.get(cid)) is not None
    ]

    proof_url = _build_proof_url(bulk_group.proof_file_id)
    return BulkChallanDetails(
        bulk_group_id=bulk_group.bulk_group_id,
        challan_no=bulk_group.challan_no,
        proof_duplicate_of=bulk_group.proof_duplicate_of,
        proof_utr=bulk_group.proof_utr,
        proof_paid_on=bulk_group.proof_paid_on,
        proof_amount=bulk_group.proof_amount,
        member_id=bulk_group.member_id,
        member_name=_member_display_name(member, user),
        member_code=getattr(member, "member_code", None) if member else None,
        member_user_id=member.user_id if member else None,
        member_email=user.email if user else None,
        created_by_user_id=bulk_group.created_by_user_id,
        created_by_name=actor_label(created_by),
        entered_by_admin=bool(created_by and member and created_by.id != member.user_id),
        has_proof=proof_url is not None,
        rejection_reason=bulk_group.rejection_reason,
        rejected_at=bulk_group.rejected_at,
        reversal_reason=bulk_group.reversal_reason,
        months=months,
        total_amount=bulk_group.total_amount,
        amount_per_month=bulk_group.amount_per_month,
        proof_file_id=bulk_group.proof_file_id,
        proof_url=proof_url,
        status=bulk_group.status,
        created_at=bulk_group.created_at,
        created_by_email=created_by.email if created_by else None,
        approved_at=bulk_group.approved_at,
        approved_by=actor_label(approved_by),
        approved_by_name=actor_label(approved_by),
        rejected_by_name=actor_label_for(db, bulk_group.rejected_by_admin_id),
        admin_notes=bulk_group.admin_notes,
        notes=bulk_group.notes,
        linked_challans=linked_challans,
    )


@router.patch("/bulk/{bulk_group_id}/approve", response_model=BulkChallanApproveResponse)
def approve_bulk_challans(
    bulk_group_id: str,
    request: BulkChallanApprove,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Approve all challans in a bulk group (Admin only)."""
    if not _is_admin_role(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    admin_user_id = current_user.get("user_id")
    admin_user    = db.query(User).filter(User.id == admin_user_id).first()

    if not request.approved:
        raise HTTPException(
            status_code=422,
            detail=[{"loc": ["body", "approved"], "msg": "Must be true to approve", "type": "value_error"}],
        )

    bulk_group = _lock_bulk_group(db, bulk_group_id)
    if bulk_group.status == "approved":
        raise HTTPException(status_code=400, detail="Bulk operation already approved")
    if bulk_group.status == "rejected":
        raise HTTPException(status_code=400, detail="Cannot approve rejected bulk operation")
    assert_not_self(db, current_user, bulk_group.member_id, "approve")
    group_challan_ids, group_challans = _group_challans(db, bulk_group)
    if not group_challans:
        raise HTTPException(status_code=400, detail="This bulk payment has no months left to approve")
    for group_challan in group_challans:
        assert_can_verify_entry(current_user, group_challan)
    # Also covers groups an admin entered before entry_source was recorded on bulk payments.
    if bulk_group.created_by_user_id is not None and int(bulk_group.created_by_user_id) == int(admin_user_id):
        raise HTTPException(status_code=403, detail="Payments entered by an admin must be verified by a different admin.")
    _assert_months_free(db, bulk_group, group_challans, "approve")
    from app.services import payment_history

    payment_history.assert_can_approve_again(db, admin_user_id, group_challans, bulk_group)
    payment_history.assert_date_for_approve_again(group_challans, bulk_group, request)
    from app.services import verification_service

    verification_service.apply(db, request, group_challans, bulk_group)  # checked against the bank

    try:
        challan_ids = group_challan_ids
        approved_ids = []

        for challan_id in challan_ids:
            challan = db.query(Challan).filter(Challan.id == challan_id).first()
            if challan and challan.status not in (ChallanStatus.APPROVED, ChallanStatus.REJECTED):
                challan.status              = ChallanStatus.APPROVED
                challan.approved_by_admin_id = admin_user_id
                challan.approved_at         = datetime.utcnow()
                approved_ids.append(challan_id)

        bulk_group.status              = "approved"
        bulk_group.approved_by_admin_id = admin_user_id
        bulk_group.approved_at         = datetime.utcnow()
        bulk_group.admin_notes         = request.admin_notes

        months = json.loads(bulk_group.months_list) if bulk_group.months_list else []

        db.add(AuditLog(
            user_id=admin_user_id,
            action="bulk_approve",
            entity_type="BulkChallanGroup",
            entity_id=bulk_group.id,
            old_values=json.dumps({"status": "pending_approval"}),
            new_values=json.dumps({
                "status": "approved",
                "actor_user_id": admin_user_id,
                "member_id": bulk_group.member_id,
                "months": months,
                "total_amount": bulk_group.total_amount,
                "admin_notes": request.admin_notes,
                "received_on": str(bulk_group.received_on) if bulk_group.received_on else None,
                "transaction_ref": bulk_group.transaction_ref,
                "received_amount": bulk_group.received_amount,
                "payment_method": bulk_group.payment_method,
                "verification_note": bulk_group.verification_note,
                "approved_challan_count": len(approved_ids),
                "skipped_challan_count": len(challan_ids) - len(approved_ids),
                **verification_service.approval_log(request, group_challans, bulk_group),
            }),
        ))
        db.commit()
        db.refresh(bulk_group)

        NotificationService.notify_bulk_status_change(db, bulk_group, "approved", actor_id=admin_user_id)
        NotificationService.send_payment_receipt_whatsapp(
            db, db.query(Challan).filter(Challan.id.in_(approved_ids)).all()
        )

        return BulkChallanApproveResponse(
            bulk_group_id=bulk_group.bulk_group_id,
            status="approved",
            approved_challans=len(approved_ids),
            challan_ids=challan_ids,
            months_approved=months,
            total_amount_approved=bulk_group.total_amount,
            approved_by=admin_user.email if admin_user else None,
            approved_at=bulk_group.approved_at,
            admin_notes=request.admin_notes,
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise internal_error(e, "Bulk review") from e


@router.patch("/bulk/{bulk_group_id}/reject", response_model=BulkChallanRejectResponse)
def reject_bulk_challans(
    bulk_group_id: str,
    request: BulkChallanReject,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Reject all challans in a bulk group and delete associated records (Admin only)."""
    if not _is_admin_role(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    admin_user_id = current_user.get("user_id")
    admin_user    = db.query(User).filter(User.id == admin_user_id).first()

    reason = require_reason(request.reason, "Rejection reason", db)
    request.reason = reason
    if request.action not in ["delete", "reject"]:
        raise HTTPException(
            status_code=422,
            detail=[{"loc": ["body", "action"], "msg": "Invalid action. Must be 'delete' or 'reject'", "type": "value_error"}],
        )
    # Records are always kept: "delete" from older app versions is treated as "reject",
    # so the member keeps the history and the reason.
    request.action = "reject"

    bulk_group = _lock_bulk_group(db, bulk_group_id)
    if bulk_group.status == "rejected":
        raise HTTPException(status_code=400, detail="Bulk operation already rejected")
    assert_not_self(db, current_user, bulk_group.member_id, "reject")

    old_group_status = bulk_group.status
    was_approved = old_group_status == "approved"
    if was_approved:
        assert_different_actor(admin_user_id, bulk_group.approved_by_admin_id, "Rejection")

    try:
        challan_ids = json.loads(bulk_group.challan_ids_list) if bulk_group.challan_ids_list else []
        now = datetime.utcnow()

        for challan_id in challan_ids:
            challan = db.query(Challan).filter(Challan.id == challan_id).first()
            if challan:
                if challan.status == ChallanStatus.APPROVED:
                    challan.reversed_at = now
                    challan.reversed_by_admin_id = admin_user_id
                    challan.reversal_reason = reason
                    challan.approved_by_admin_id = None
                    challan.approved_at = None
                challan.status           = ChallanStatus.REJECTED
                challan.rejection_reason = request.reason
                challan.rejected_by_admin_id = admin_user_id
                challan.rejected_at = now

        if was_approved:
            bulk_group.reversed_at = now
            bulk_group.reversed_by_admin_id = admin_user_id
            bulk_group.reversal_reason = reason
            bulk_group.approved_by_admin_id = None
            bulk_group.approved_at = None
        bulk_group.status           = "rejected"
        bulk_group.rejection_reason = request.reason
        bulk_group.rejected_at      = now
        bulk_group.rejected_by_admin_id = admin_user_id

        months = json.loads(bulk_group.months_list) if bulk_group.months_list else []

        db.add(AuditLog(
            user_id=admin_user_id,
            action="bulk_reject",
            entity_type="BulkChallanGroup",
            entity_id=bulk_group.id,
            old_values=json.dumps({"status": old_group_status}),
            new_values=json.dumps({
                "status": "rejected",
                "action": request.action,
                "reason": request.reason,
                "actor_user_id": admin_user_id,
                "member_id": bulk_group.member_id,
                "months": months,
            }),
        ))
        db.commit()
        db.refresh(bulk_group)

        NotificationService.notify_bulk_status_change(db, bulk_group, "rejected", request.reason, actor_id=admin_user_id)

        return BulkChallanRejectResponse(
            bulk_group_id=bulk_group.bulk_group_id,
            status="rejected",
            rejected_challans=len(challan_ids),
            challan_ids=challan_ids,
            rejected_at=bulk_group.rejected_at,
            reason=request.reason,
            rejected_by=actor_label(admin_user),
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise internal_error(e, "Bulk review") from e


@router.patch("/bulk/{bulk_group_id}/revert")
def revert_bulk_challans(
    bulk_group_id: str,
    request: ChallanRevert,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Revert an approved or rejected bulk group back to pending review (Admin only)."""
    if not _is_admin_role(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    admin_user_id = current_user.get("user_id")
    reason = require_reason(request.reason, "Reason", db)

    bulk_group = _lock_bulk_group(db, bulk_group_id)
    assert_not_self(db, current_user, bulk_group.member_id, "revert")

    old_status = bulk_group.status
    if old_status not in ("approved", "rejected"):
        raise HTTPException(status_code=400, detail="Only approved or rejected bulk operations can be reverted")
    _, group_challans = _group_challans(db, bulk_group)
    if not group_challans:
        raise HTTPException(
            status_code=400,
            detail="The months of this bulk payment were deleted earlier, so it cannot be sent back for review.",
        )
    if old_status == "rejected":
        _assert_months_free(db, bulk_group, group_challans, "send this payment back for review")
    was_approved = old_status == "approved"
    if was_approved:
        assert_different_actor(admin_user_id, bulk_group.approved_by_admin_id, "Reversal")

    try:
        challan_ids = json.loads(bulk_group.challan_ids_list) if bulk_group.challan_ids_list else []
        now = datetime.utcnow()
        for challan_id in challan_ids:
            challan = db.query(Challan).filter(Challan.id == challan_id).first()
            if challan and challan.status in (ChallanStatus.APPROVED, ChallanStatus.REJECTED):
                if challan.status == ChallanStatus.APPROVED:
                    challan.reversed_at = now
                    challan.reversed_by_admin_id = admin_user_id
                    challan.reversal_reason = reason
                challan.status = ChallanStatus.PENDING
                challan.approved_by_admin_id = None
                challan.approved_at = None
                challan.rejection_reason = None

        if was_approved:
            bulk_group.reversed_at = now
            bulk_group.reversed_by_admin_id = admin_user_id
            bulk_group.reversal_reason = reason
        bulk_group.status = "pending_approval"
        bulk_group.approved_by_admin_id = None
        bulk_group.approved_at = None
        bulk_group.rejection_reason = None
        bulk_group.rejected_at = None

        db.add(AuditLog(
            user_id=admin_user_id,
            action="bulk_revert",
            entity_type="BulkChallanGroup",
            entity_id=bulk_group.id,
            old_values=json.dumps({"status": old_status}),
            new_values=json.dumps({
                "status": "pending_approval",
                "reason": reason,
                "actor_user_id": admin_user_id,
                "member_id": bulk_group.member_id,
            }),
        ))
        db.commit()
        db.refresh(bulk_group)

        NotificationService.notify_bulk_status_change(db, bulk_group, "reverted", reason, actor_id=admin_user_id)

        return {
            "bulk_group_id": bulk_group.bulk_group_id,
            "status": bulk_group.status,
            "challan_ids": challan_ids,
            "reason": reason,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise internal_error(e, "Bulk review") from e

# ------------------------------------------------------------------
# WHO IS WHO (STAFF ONLY): the committee with their codes
# ------------------------------------------------------------------
@router.get("/staff-directory")
def staff_directory(
    current_user: dict = Depends(get_current_staff),
    db: Session = Depends(get_db),
):
    """Active superadmins, admins and executives with the code the app shows for them
    ("A12", "E7"), so staff can tell who did what. Members never get this list."""
    from app.models.models import UserRole
    from app.utils.admin_codes import staff_code

    order = {"superadmin": 0, "admin": 1, "executive": 2}
    people = (
        db.query(User)
        .filter(User.role.in_([UserRole.SUPERADMIN, UserRole.ADMIN, UserRole.EXECUTIVE]), User.is_active == True)  # noqa: E712
        .all()
    )
    rows = []
    for u in people:
        role = u.role.value if hasattr(u.role, "value") else str(u.role)
        member = getattr(u, "member", None)
        rows.append({
            "user_id": u.id,
            "code": staff_code(u),
            "name": (member.full_name if member is not None and member.full_name else None) or u.full_name or u.username,
            "role": role,
            "member_code": member.member_code if member is not None else None,
            "is_you": u.id == current_user.get("user_id"),
        })
    rows.sort(key=lambda r: (order.get(r["role"], 9), str(r["name"] or "").lower()))
    return {"items": rows, "count": len(rows)}


# ------------------------------------------------------------------
# ADMIN TIME SAVERS: review queue, search, remind everyone who owes, monthly summary
# ------------------------------------------------------------------
class RemindDuesIn(BaseModel):
    min_months: int = 2


@router.get("/review-queue")
def get_review_queue(current_user: dict = Depends(get_current_staff), db: Session = Depends(get_db)):
    """Every payment waiting to be checked, oldest first, with blocked_reason when this admin
    may not approve it (own payment, entered or collected it, moved it back)."""
    from app.services import admin_tools

    return admin_tools.review_queue(db, current_user)


@router.get("/search")
def admin_search(q: str = Query(default="", max_length=80), current_user: dict = Depends(get_current_staff),
                 db: Session = Depends(get_db)):
    """One box: member name, member ID, phone, payment number, bank reference (UTR) or CH-<id>."""
    from app.services import admin_tools

    return admin_tools.search(db, q)


@router.get("/remind-dues")
def preview_remind_dues(min_months: int = Query(default=2, ge=1, le=24),
                        current_user: dict = Depends(get_current_staff), db: Session = Depends(get_db)):
    from app.services import admin_tools

    return admin_tools.remind_dues(db, current_user, min_months=min_months, send=False)


@router.post("/remind-dues")
def send_remind_dues(payload: RemindDuesIn, current_user: dict = Depends(get_current_staff), db: Session = Depends(get_db)):
    """App notification to every active member owing min_months+ months (once a day each).
    Members without app notifications come back with a free WhatsApp chat link."""
    from app.services import admin_tools

    return admin_tools.remind_dues(db, current_user, min_months=payload.min_months, send=True)


@router.get("/monthly-summary")
def get_monthly_summary(month: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
                        current_user: dict = Depends(get_current_admin), db: Session = Depends(get_db)):
    from app.services import admin_tools
    from app.utils.timezone import today_business

    if not month:
        month = (today_business().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    return admin_tools.month_summary(db, month)



# ------------------------------------------------------------------
# HEALTH, DATA QUALITY, MEMBERS NOT USING THE APP, SETTINGS HISTORY (read-only)
# ------------------------------------------------------------------
@router.get("/health")
def get_health_checks(current_user: dict = Depends(get_current_superadmin), db: Session = Depends(get_db)):
    """Green / red checks: duplicates, waiting members, backups, push, WhatsApp, scheduler,
    superadmins without fingerprint sign-in, staff without a member record; plus the server version."""
    from app.services import health_service

    return health_service.checks(db)


@router.get("/backup-status")
def get_backup_status(current_user: dict = Depends(get_current_superadmin)):
    from app.services import health_service

    return health_service.backup_status()


@router.get("/data-health")
def get_data_health(current_user: dict = Depends(get_current_staff), db: Session = Depends(get_db)):
    """Active members with missing or doubtful details (no phone, no fee, shared phone, no name)."""
    from app.services import health_service

    return health_service.data_health(db)


@router.get("/not-using-app")
def get_members_not_using_app(current_user: dict = Depends(get_current_staff), db: Session = Depends(get_db)):
    """Active members with no login, or a login never used, each with a free WhatsApp invite link."""
    from app.services import health_service

    return health_service.not_using_app(db)


@router.get("/settings-history")
def get_settings_history(key: Optional[str] = Query(default=None, max_length=80),
                         current_user: dict = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Who changed a setting, from what to what (from the audit log)."""
    from app.services import health_service

    return health_service.settings_history(db, key)


# ── Sign-in locations (admins and superadmins) ──────────────────────────────────────────────
@router.get("/sign-in-locations")
def sign_in_locations(
    search: str = Query(default="", max_length=100),
    country: str = Query(default="", max_length=2),
    only_different: bool = False,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Every member: where they say they live and where they last signed in from (approximate,
    from the connection). Members signing in from another country come first."""
    from app.services import sign_in_places

    return sign_in_places.overview(db, search=search, country=country, only_different=only_different,
                                   skip=skip, limit=limit)


# ── App versions (admins and superadmins) ──────────────────────────────────────────────────
@router.get("/app-versions")
def app_versions(current_user: dict = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Every active user with the app build their phone last reported, the kind of phone and
    when they last opened the app, so admins can tell who is behind (often iPhones)."""
    from sqlalchemy.orm import joinedload
    from app.services.web_push_service import device_label_from_user_agent

    users = (
        db.query(User).options(joinedload(User.member))
        .filter(User.is_active == True)  # noqa: E712
        .all()
    )
    rows = []
    for user in users:
        role = user.role.value if hasattr(user.role, "value") else str(user.role)
        mode = (user.device_display_mode or "").lower()
        agent = user.last_activity_user_agent
        rows.append({
            "user_id": user.id,
            "full_name": user.full_name,
            "username": user.username,
            "member_code": user.member.member_code if user.member else None,
            "role": role,
            "app_version": user.app_version,
            "app_version_seen_at": user.app_version_seen_at.isoformat() if user.app_version_seen_at else None,
            "device_type": device_type_from_user_agent(agent) if agent else None,
            "device_label": device_label_from_user_agent(agent) if agent else None,
            "installed": mode in ("standalone", "fullscreen", "minimal-ui") if mode else None,
        })
    rows.sort(key=lambda r: (r["full_name"] or r["username"] or "").lower())
    # Builds are named YYYYMMDD.HHMM-<commit>, so the largest is the newest one seen.
    newest_seen = max((r["app_version"] for r in rows if r["app_version"]), default=None)
    return {"newest_seen": newest_seen, "total": len(rows), "users": rows}
