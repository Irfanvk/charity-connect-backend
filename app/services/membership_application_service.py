"""Membership applications: someone new asks to become a member.

They come from a member's card page (QR or shared link: the card's member is noted as
"referred by", for admins only) or from the login page. The person fills in their details,
chooses a username and password, and may add a photo. Nothing is created until an admin
approves: approval makes the member record (next Member ID, the monthly fee and start month the
admin sets) and the login. Rejection needs a reason, which the person sees when they sign in.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import AuditLog, Member, MemberActivation, MembershipApplication, Notification, User
from app.services.member_activation_service import (
    EMAIL_RE, MONTH_RE, USERNAME_RE, _contact_conflicts, name_match, normalize_email, normalize_phone,
)
from app.services.notification_service import NotificationService
from app.services.settings_service import get_setting
from app.utils import hash_password, verify_password
from app.utils.admin_codes import actor_label_for
from app.utils.countries import normalize_city, normalize_country
from app.utils.message_format import with_islamic_greeting

logger = logging.getLogger(__name__)

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"

LIMIT = 5  # applications and photo uploads per device (IP) ...
WINDOW_SECONDS = 60 * 60  # ... per hour
PHOTO_FOLDER = "members/applications"
NOTE_MAX = 1000

_attempts: dict[str, list[float]] = {}
_lock = threading.Lock()


def _err(message: str, code: int = status.HTTP_400_BAD_REQUEST):
    return HTTPException(status_code=code, detail=message)


def _rate_limit(source_ip: str | None) -> None:
    if not source_ip:
        return
    now = time.monotonic()
    with _lock:
        recent = [t for t in _attempts.get(source_ip, []) if now - t < WINDOW_SECONDS]
        if len(recent) >= LIMIT:
            _attempts[source_ip] = recent
            raise _err("Too many tries from this device. Please try again in an hour.",
                       status.HTTP_429_TOO_MANY_REQUESTS)
        recent.append(now)
        _attempts[source_ip] = recent


def reset_rate_limit() -> None:
    """Test helper."""
    with _lock:
        _attempts.clear()


def is_enabled(db: Session) -> bool:
    return bool(get_setting(db, "membership_applications_enabled"))


def referrer_from_token(db: Session, token: str | None) -> Member | None:
    """The active member whose card link the person came from (None if not valid)."""
    if not token:
        return None
    from app.services import member_card

    member_id = member_card.parse_token(str(token).strip())
    member = db.query(Member).filter(Member.id == member_id).first() if member_id else None
    return member if member is not None and member_card.is_active(member) else None


def username_waiting(db: Session, username: str, *, skip_application_id: int | None = None) -> bool:
    """True when a pending activation or application already holds this username."""
    u = username.lower()
    if db.query(MemberActivation.id).filter(func.lower(MemberActivation.username) == u,
                                            MemberActivation.status == PENDING).first():
        return True
    q = db.query(MembershipApplication.id).filter(func.lower(MembershipApplication.username) == u,
                                                  MembershipApplication.status == PENDING)
    if skip_application_id:
        q = q.filter(MembershipApplication.id != skip_application_id)
    return q.first() is not None


def _is_our_photo(url: str | None) -> bool:
    if not url:
        return False
    return f"/{PHOTO_FOLDER}/" in str(url) and ("res.cloudinary.com" in url or str(url).startswith("/uploads/"))


def save_photo(db: Session, content: bytes, filename: str, source_ip: str | None) -> dict:
    """Public: a photo for an application (kept as 'waiting' until the application is decided)."""
    from app.utils.file_handler import PENDING_AVATAR_TAG, save_file, validate_file

    if not is_enabled(db):
        raise _err("Applying for membership online is turned off. Please contact the committee.",
                   status.HTTP_403_FORBIDDEN)
    _rate_limit(source_ip)
    ext = Path(filename or "").suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png"}:
        raise _err("The photo must be a JPEG or PNG picture.")
    try:
        validate_file(content, filename, max_size_mb=3)
    except ValueError as exc:
        raise _err(str(exc)) from exc
    url = save_file(content, PHOTO_FOLDER, filename, tags=[PENDING_AVATAR_TAG], name_hint="application-photo-waiting")
    if url and url.startswith("uploads/"):
        url = "/" + url
    return {"file_url": url}


def submit(db: Session, payload, source_ip: str | None = None) -> dict:
    if not is_enabled(db):
        raise _err("Applying for membership online is turned off. Please contact the committee.",
                   status.HTTP_403_FORBIDDEN)
    _rate_limit(source_ip)

    full_name = " ".join(str(payload.full_name or "").split())
    username = str(payload.username or "").strip().lower()
    phone = normalize_phone(payload.phone)
    email = normalize_email(payload.email)
    whatsapp = normalize_phone(payload.whatsapp_phone)
    note = " ".join(str(payload.note or "").split())[:NOTE_MAX] or None
    try:
        country = normalize_country(payload.country)
        city = normalize_city(payload.city)
    except ValueError as exc:
        raise _err(str(exc))
    if len(full_name) < 2:
        raise _err("Please enter your full name.")
    if not phone or len("".join(ch for ch in phone if ch.isdigit())) < 7:
        raise _err("Please enter a valid mobile number.")
    if email and not EMAIL_RE.match(email):
        raise _err("Please enter a valid email address.")
    if not country or not city:
        raise _err("Please choose the country and city you live in.")
    if not USERNAME_RE.match(username):
        raise _err("Username must be 3-30 characters: letters, numbers, dot, dash or underscore.")
    if len(payload.password or "") < 8:
        raise _err("Password must be at least 8 characters.")
    photo = (payload.photo_url or "").strip() or None
    if photo and not _is_our_photo(photo):
        raise _err("Please add the photo again.")
    from app.utils.birth import check_dob
    dob = check_dob(payload.date_of_birth)
    if dob is None:
        raise _err("Please enter your date of birth.")

    problems = _contact_conflicts(db, None, username=username, phone=phone, email=email)
    if problems:
        if "phone" in problems[0]:
            raise _err("This mobile number already has an account. Please sign in, or use \"Forgot password\".",
                       status.HTTP_409_CONFLICT)
        raise _err(problems[0], status.HTTP_409_CONFLICT)

    # One waiting application per mobile number: sending again updates it.
    own = (
        db.query(MembershipApplication)
        .filter(MembershipApplication.phone == phone, MembershipApplication.status == PENDING)
        .with_for_update()
        .first()
    )
    if username_waiting(db, username, skip_application_id=own.id if own else None):
        raise _err("This username is already taken. Please choose another one.", status.HTTP_409_CONFLICT)

    referrer = referrer_from_token(db, payload.ref)
    is_new = own is None
    item = own or MembershipApplication(status=PENDING)
    old_photo = item.photo_url if own else None
    item.full_name = full_name[:255]
    item.username = username
    item.password_hash = hash_password(payload.password)
    item.phone = phone
    item.email = email
    item.whatsapp_phone = whatsapp
    item.country = country
    item.city = city
    item.date_of_birth = dob
    item.note = note
    item.photo_url = photo
    if referrer is not None or is_new:
        item.referred_by_member_id = referrer.id if referrer else None
    item.came_from = "card" if referrer is not None else (item.came_from or "login")
    item.source_ip = (source_ip or "")[:64] or None
    if is_new:
        db.add(item)
    db.commit()
    db.refresh(item)
    if old_photo and old_photo != photo:
        _delete_photo(old_photo)
    if is_new:
        _notify_admins(db, item)
    return {
        "id": item.id,
        "status": item.status,
        "updated": not is_new,
        "message": "Thank you. Your application has been sent to the committee. "
                   "Sign in with your new username and password to check its status.",
    }


def _delete_photo(url: str | None) -> None:
    if not url or not _is_our_photo(url):
        return
    try:
        from app.utils.file_handler import delete_file

        delete_file(url)
    except Exception:
        logger.exception("Could not delete application photo")


def _notify_admins(db: Session, item: MembershipApplication) -> None:
    try:
        admins = db.query(User).filter(User.is_active == True, User.role.in_(["admin", "superadmin"])).all()  # noqa: E712
        via = f" (from {item.referred_by.member_code}'s card)" if item.referred_by else ""
        created = []
        for admin in admins:
            n = Notification(
                user_id=admin.id,
                title="New membership application",
                message=f"{item.full_name} wants to become a member{via}. Please review.",
                target_role=admin.role,
                category="admin_requests",
                link_url=f"/admin/requests?tab=applications&request={item.id}",
                entity_type="membership_application",
                entity_id=item.id,
            )
            db.add(n)
            created.append(n)
        db.commit()
        for n in created:
            db.refresh(n)
            NotificationService.dispatch_notification(db, n)
    except Exception:
        logger.exception("Failed to notify admins about membership application %s", item.id)


# ── Sign-in status ──

def status_for_login(db: Session, identifier: str, password: str) -> dict | None:
    """If these credentials belong to an application (not an account yet), describe it."""
    ident = (identifier or "").strip().lower()
    if not ident or not password:
        return None
    try:
        rows = (
            db.query(MembershipApplication)
            .filter(
                (func.lower(MembershipApplication.username) == ident) | (func.lower(MembershipApplication.email) == ident),
                MembershipApplication.status.in_([PENDING, REJECTED]),
            )
            .order_by(MembershipApplication.created_at.desc(), MembershipApplication.id.desc())
            .limit(10)
            .all()
        )
    except Exception:
        logger.exception("Application status lookup failed during login")
        db.rollback()
        return None
    rows.sort(key=lambda a: 0 if a.status == PENDING else 1)
    for item in rows:
        if verify_password(password, item.password_hash):
            if item.status == PENDING:
                return {
                    "code": "application_pending",
                    "message": "Your membership application is waiting for the committee to approve it.",
                    "full_name": item.full_name,
                    "submitted_at": item.created_at.isoformat() if item.created_at else None,
                }
            return {
                "code": "application_rejected",
                "message": "Your membership application was not approved.",
                "full_name": item.full_name,
                "reason": item.rejection_reason,
                "reviewed_at": item.reviewed_at.isoformat() if item.reviewed_at else None,
            }
    return None


# ── Admins ──

def _possible_members(db: Session, item: MembershipApplication) -> list[dict]:
    """Members who may be this same person (same mobile or WhatsApp, or the same name)."""
    found: dict[int, dict] = {}
    numbers = {n for n in (item.phone, item.whatsapp_phone) if n}
    if numbers:
        for user in db.query(User).filter((User.phone.in_(numbers)) | (User.whatsapp_phone.in_(numbers))).all():
            if user.member:
                found[user.member.id] = {"member_code": user.member.member_code,
                                         "full_name": user.member.full_name or user.full_name, "why": "same mobile"}
    for member in db.query(Member).filter(Member.full_name.isnot(None)).all():
        if member.id not in found and name_match(item.full_name, member.full_name) == "match":
            found[member.id] = {"member_code": member.member_code, "full_name": member.full_name, "why": "same name"}
    return list(found.values())[:5]


def _serialize(db: Session, item: MembershipApplication, with_checks: bool = True) -> dict:
    data = {
        "id": item.id,
        "status": item.status,
        "full_name": item.full_name,
        "username": item.username,
        "phone": item.phone,
        "email": item.email,
        "whatsapp_phone": item.whatsapp_phone,
        "country": item.country,
        "city": item.city,
        "date_of_birth": item.date_of_birth.isoformat() if item.date_of_birth else None,
        "note": item.note,
        "photo_url": item.photo_url,
        "came_from": item.came_from,
        "referred_by": ({"member_code": item.referred_by.member_code,
                         "full_name": item.referred_by.full_name or (item.referred_by.user.full_name if item.referred_by.user else None)}
                        if item.referred_by else None),
        "rejection_reason": item.rejection_reason,
        "admin_notes": item.admin_notes,
        "reviewed_by_name": item.reviewed_by.actor_label if item.reviewed_by else None,
        "reviewed_at": item.reviewed_at,
        "created_member_code": item.created_member.member_code if item.created_member else None,
        "created_at": item.created_at,
    }
    if with_checks and item.status == PENDING:
        data["checks"] = {
            "conflicts": _contact_conflicts(db, None, username=item.username, phone=item.phone, email=item.email),
            "possible_members": _possible_members(db, item),
        }
    return data


def list_items(db: Session, status_filter: str | None, skip: int, limit: int) -> dict:
    q = db.query(MembershipApplication)
    if status_filter and status_filter.lower() != "all":
        q = q.filter(MembershipApplication.status == status_filter.lower())
    total = q.count()
    rows = q.order_by(MembershipApplication.created_at.desc(), MembershipApplication.id.desc()).offset(skip).limit(limit).all()
    pending = db.query(MembershipApplication).filter(MembershipApplication.status == PENDING).count()
    return {"items": [_serialize(db, r) for r in rows], "total": total, "pending_total": pending}


def _load(db: Session, application_id: int, lock: bool = False) -> MembershipApplication:
    q = db.query(MembershipApplication).filter(MembershipApplication.id == application_id)
    if lock:
        q = q.with_for_update()
    item = q.first()
    if item is None:
        raise _err("Application not found", status.HTTP_404_NOT_FOUND)
    return item


def get(db: Session, application_id: int) -> dict:
    return _serialize(db, _load(db, application_id))


def approve(db: Session, current_admin: dict, application_id: int, *, monthly_amount: float,
            monthly_member: bool, start_month: str, notes: str | None = None) -> dict:
    from app.services.fee_history import MONTHS_AHEAD, PLATFORM_START_MONTH, month_label
    from app.utils.timezone import today_business
    from app.utils.member_codes import next_member_code

    item = _load(db, application_id, lock=True)
    if item.status != PENDING:
        raise _err(f"This application is already {item.status}.", status.HTTP_409_CONFLICT)
    start = (start_month or "").strip()
    if not MONTH_RE.match(start):
        raise _err("Choose the month the membership starts (e.g. 2027-01).")
    today = today_business()
    y, m = today.year, today.month + MONTHS_AHEAD
    latest = f"{y + (m - 1) // 12}-{(m - 1) % 12 + 1:02d}"
    if start < PLATFORM_START_MONTH or start > latest:
        raise _err(f"The start month must be between {month_label(PLATFORM_START_MONTH)} and {month_label(latest)}.")
    amount = float(monthly_amount or 0) if monthly_member else 0.0
    if amount < 0 or amount > 1_000_000:
        raise _err("Enter a valid monthly fee.")
    if monthly_member and amount <= 0:
        raise _err("Enter the monthly fee, or untick \"Monthly member\".")
    problems = _contact_conflicts(db, None, username=item.username, phone=item.phone, email=item.email)
    if problems:
        raise _err(problems[0] + " Reject the application with a reason.", status.HTTP_409_CONFLICT)

    admin_id = int(current_admin.get("user_id"))
    user = User(
        username=item.username,
        password_hash=item.password_hash,
        phone=item.phone,
        email=item.email,
        whatsapp_phone=item.whatsapp_phone,
        role="member",
        full_name=item.full_name,
        is_active=True,
        welcome_pending=True,
    )
    db.add(user)
    db.flush()
    code = next_member_code(db)
    member = Member(
        user_id=user.id,
        member_code=code,
        full_name=item.full_name,
        monthly_amount=amount,
        monthly_member=bool(monthly_member),
        fee_confirmed=True,
        country=item.country,
        city=item.city,
        date_of_birth=item.date_of_birth,
        join_date=datetime(int(start[:4]), int(start[5:7]), 1),
        status="active",
    )
    db.add(member)
    db.flush()

    if item.photo_url:
        try:
            from app.utils.file_handler import rename_file

            user.avatar_url = rename_file(item.photo_url, f"{code}-photo", folder=f"members/{code}") or item.photo_url
        except Exception:
            logger.exception("Could not move application photo")
            user.avatar_url = item.photo_url

    now = datetime.utcnow()
    item.status = APPROVED
    item.admin_notes = (notes or "").strip()[:1000] or None
    item.reviewed_by_admin_id = admin_id
    item.reviewed_at = now
    item.created_member_id = member.id
    item.photo_url = user.avatar_url or item.photo_url

    db.add(AuditLog(
        user_id=admin_id,
        action="membership_application_approved",
        entity_type="MembershipApplication",
        entity_id=item.id,
        new_values=json.dumps({
            "member_code": code, "member_id": member.id, "user_id": user.id, "username": user.username,
            "full_name": item.full_name, "monthly_member": bool(monthly_member), "monthly_amount": amount,
            "start_month": start, "referred_by": item.referred_by.member_code if item.referred_by else None,
        }),
    ))
    fee_line = (f" Your monthly fee is ₹{amount:,.0f}, from {month_label(start)}." if monthly_member
                else " You are not a monthly member.")
    welcome = Notification(
        user_id=user.id,
        title="Welcome! Your membership is approved",
        message=with_islamic_greeting(
            f"Your membership application was approved by {actor_label_for(db, admin_id, staff=False) or 'the committee'}. "
            f"Your Member ID is {code}.{fee_line} You can pay from the app and share your member card."
        ),
        target_role="member",
        category="announcements",
        link_url="/dashboard",
    )
    db.add(welcome)
    db.commit()
    db.refresh(welcome)
    NotificationService.dispatch_notification(db, welcome)
    db.refresh(item)
    return _serialize(db, item)


def reject(db: Session, current_admin: dict, application_id: int, reason: str, notes: str | None = None) -> dict:
    item = _load(db, application_id, lock=True)
    if item.status != PENDING:
        raise _err(f"This application is already {item.status}.", status.HTTP_409_CONFLICT)
    reason = (reason or "").strip()
    min_len = int(get_setting(db, "min_reason_length") or 10)
    if len(reason) < min_len:
        raise _err(f"Please give a reason of at least {min_len} characters.")
    admin_id = int(current_admin.get("user_id"))
    photo = item.photo_url
    item.status = REJECTED
    item.rejection_reason = reason
    item.admin_notes = (notes or "").strip()[:1000] or None
    item.reviewed_by_admin_id = admin_id
    item.reviewed_at = datetime.utcnow()
    item.photo_url = None  # the person's photo is not kept when they are not accepted
    db.add(AuditLog(
        user_id=admin_id,
        action="membership_application_rejected",
        entity_type="MembershipApplication",
        entity_id=item.id,
        new_values=json.dumps({"full_name": item.full_name, "reason": reason, "photo_removed": bool(photo)}),
    ))
    db.commit()
    _delete_photo(photo)
    db.refresh(item)
    return _serialize(db, item)
