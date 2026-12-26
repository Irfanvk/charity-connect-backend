from fastapi import APIRouter, Depends, Request, UploadFile, File, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import MemberActivation, User
from app.services.member_activation_service import MemberActivationService
from app.services import payment_reminder_service
from pydantic import BaseModel, Field
from typing import Optional
from app.schemas import UserLogin, UserRegisterWithInvite, UserResponse, TokenResponse, ChangePasswordRequest
from app.services import AuthService
from app.utils import create_access_token, get_current_user, log_audit
from app.utils.auth import password_fingerprint
from app.utils import storage_paths
from app.utils.file_handler import save_file, validate_file, delete_file
from app.config import settings
from app.services.settings_service import get_setting
from datetime import datetime, timedelta

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post("/login", response_model=TokenResponse)
def login(credentials: UserLogin, request: Request, db: Session = Depends(get_db)):
    """
    Login user and get JWT token.
    """
    source_ip = request.client.host if request.client else None
    user = AuthService.login(db, credentials, source_ip=source_ip)
    from app.services import sign_in_places

    sign_in_places.record(db, user.id, request, "sign_in")
    return _session_for(db, user, bool(credentials.remember_me))


def _session_for(db: Session, user: User, remember_me: bool) -> dict:
    """The sign-in token. "Stay signed in" lasts remember_me_days and stops working when the
    password changes or the account is deactivated (see resolve_session_role)."""
    claims = {"sub": str(user.id), "role": user.role}
    if remember_me:
        access_token_expires = timedelta(days=get_setting(db, "remember_me_days"))
        claims.update({"rm": True, "pwv": password_fingerprint(user.password_hash)})
    else:
        access_token_expires = timedelta(minutes=get_setting(db, "session_timeout_minutes"))
    access_token = create_access_token(data=claims, expires_delta=access_token_expires)
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user,
        "expires_in": int(access_token_expires.total_seconds()),
        "remember_me": bool(remember_me),
    }


# ------------------------------------------------------------------
# FINGERPRINT / FACE SIGN-IN (passkeys)
# ------------------------------------------------------------------
class PasskeyRegisterIn(BaseModel):
    credential: dict
    challenge_token: str = Field(min_length=10, max_length=4000)
    label: Optional[str] = Field(default=None, max_length=80)


class PasskeyLoginIn(BaseModel):
    credential: dict
    challenge_token: str = Field(min_length=10, max_length=4000)


@router.get("/passkeys")
def list_my_passkeys(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.models.models import PasskeyCredential
    from app.services import passkey_service

    rows = (db.query(PasskeyCredential).filter(PasskeyCredential.user_id == current_user["user_id"])
            .order_by(PasskeyCredential.created_at.desc()).all())
    return {"items": [passkey_service.serialize(r) for r in rows]}


@router.post("/passkeys/register/options")
def passkey_register_options(request: Request, current_user: dict = Depends(get_current_user),
                             db: Session = Depends(get_db)):
    from app.services import passkey_service

    user = AuthService.get_current_user(db, current_user["user_id"])
    return passkey_service.registration_options(db, request, user)


@router.post("/passkeys/register")
def passkey_register(payload: PasskeyRegisterIn, request: Request, current_user: dict = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    from app.services import passkey_service

    user = AuthService.get_current_user(db, current_user["user_id"])
    row = passkey_service.register(db, request, user, payload.credential, payload.challenge_token, payload.label)
    log_audit(db, user_id=user.id, action="passkey_added", entity_type="User", entity_id=user.id,
              new_values={"passkey_id": row.id, "label": row.label}, auto_commit=True)
    return passkey_service.serialize(row)


@router.delete("/passkeys/{passkey_id}")
def passkey_remove(passkey_id: int, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.models.models import PasskeyCredential

    row = db.query(PasskeyCredential).filter(PasskeyCredential.id == passkey_id,
                                             PasskeyCredential.user_id == current_user["user_id"]).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    label = row.label
    db.delete(row)
    db.commit()
    log_audit(db, user_id=current_user["user_id"], action="passkey_removed", entity_type="User",
              entity_id=current_user["user_id"], old_values={"passkey_id": passkey_id, "label": label}, auto_commit=True)
    return {"removed": passkey_id}


@router.post("/passkeys/login/options")
def passkey_login_options(request: Request):
    from app.services import passkey_service

    return passkey_service.authentication_options(request)


@router.post("/passkeys/login", response_model=TokenResponse)
def passkey_login(payload: PasskeyLoginIn, request: Request, db: Session = Depends(get_db)):
    """Signed in with the phone's fingerprint / face: always "stay signed in" on that phone."""
    from app.services import passkey_service

    user = passkey_service.authenticate(db, request, payload.credential, payload.challenge_token)
    from app.services import sign_in_places

    sign_in_places.record(db, user.id, request, "sign_in")
    return _session_for(db, user, True)


@router.post("/register", response_model=TokenResponse, status_code=201)
def register(registration: UserRegisterWithInvite, db: Session = Depends(get_db)):
    """
    Register new user with valid invite code.
    """
    user = AuthService.register_with_invite(db, registration)

    access_token_expires = timedelta(minutes=get_setting(db, "session_timeout_minutes"))
    access_token = create_access_token(
        data={"sub": str(user.id), "role": user.role},
        expires_delta=access_token_expires,
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user,
    }


@router.get("/check-username")
def check_username_availability(
    username: str = Query(..., min_length=3, max_length=30),
    db: Session = Depends(get_db),
):
    """
    Check if a username is available (public endpoint — no auth required).
    Returns {"available": true} if the username is not yet taken.
    """
    exists = db.query(User).filter(func.lower(User.username) == func.lower(username)).first()
    if exists is None:
        exists = db.query(MemberActivation).filter(
            func.lower(MemberActivation.username) == func.lower(username),
            MemberActivation.status == "pending",
        ).first()
    if exists is None:
        from app.models import MembershipApplication

        exists = db.query(MembershipApplication).filter(
            func.lower(MembershipApplication.username) == func.lower(username),
            MembershipApplication.status == "pending",
        ).first()
    return {"available": exists is None, "username": username}


@router.get("/me", response_model=UserResponse)
def get_current_user_info(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Get current authenticated user details.
    """
    user = AuthService.get_current_user(db, current_user["user_id"])
    from app.models import Member

    has_member = db.query(Member.id).filter(Member.user_id == user.id).first() is not None
    user.can_change_photo = photo_change_is_direct(db, current_user.get("role"), has_member)
    return user


@router.put("/me/language")
def set_my_language(payload: dict, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """The app language for this account (en, ml or kn); it follows the person to every device."""
    lang = str((payload or {}).get("language") or "").strip().lower()
    if lang not in ("en", "ml", "kn"):
        raise HTTPException(status_code=400, detail="Language must be en, ml or kn")
    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    user.preferred_language = lang
    db.commit()
    return {"language": lang}


@router.get("/me/welcome")
def get_welcome(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Welcome summary shown once after a self-activation is approved."""
    return MemberActivationService.welcome_summary(db, int(current_user["user_id"]))


@router.post("/me/welcome/seen")
def welcome_seen(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    return MemberActivationService.mark_welcome_seen(db, int(current_user["user_id"]))


class OnboardingPayload(BaseModel):
    address: Optional[str] = Field(default=None, max_length=1000)
    payment_reminder_enabled: Optional[bool] = None
    payment_reminder_day: Optional[int] = Field(default=None, ge=1, le=28)


@router.post("/me/onboarding")
def complete_onboarding(
    payload: OnboardingPayload,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save the first-login setup form on the server (any device sees it as done).

    The address is saved directly only when the member has none yet; changing an
    existing address still goes through an admin-approved profile request.
    """
    user = db.get(User, int(current_user["user_id"]))
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    member = user.member
    address = " ".join(str(payload.address or "").split()) or None
    address_saved = False
    address_needs_approval = False
    if address and member is not None:
        if not (member.address or "").strip():
            member.address = address
            address_saved = True
        elif member.address.strip() != address:
            address_needs_approval = True
    payment_reminder_service.save_preferences(user, payload.payment_reminder_enabled, payload.payment_reminder_day)
    if user.onboarding_completed_at is None:
        user.onboarding_completed_at = datetime.utcnow()
    db.commit()
    db.refresh(user)
    return {
        "onboarding_completed_at": user.onboarding_completed_at,
        "address_saved": address_saved,
        "address_needs_approval": address_needs_approval,
        "payment_reminder": payment_reminder_service.preferences_for(db, user),
    }


@router.post("/logout")
def logout():
    """
    Logout user (token is invalidated on frontend).
    """
    return {"message": "Logged out successfully"}


@router.post("/change-password")
def change_password(
    body: ChangePasswordRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Change current user's password."""
    user = AuthService.change_password(
        db,
        user_id=current_user["user_id"],
        current_password=body.current_password,
        new_password=body.new_password,
    )
    return {"message": "Password updated successfully.", "username": user.username}


def photo_change_is_direct(db: Session, role: str | None, has_member: bool) -> bool:
    """Whether this person changes their own photo straight away (else: a request an admin approves).
    The superadmin decides in Settings: one switch for members, one for admins and executives.
    An account with no member record (e.g. a superadmin who is not a member) always changes it directly."""
    from app.services.settings_service import get_setting

    role = str(role or "").lower()
    if role == "member":
        return bool(get_setting(db, "members_can_change_photo"))
    if not has_member:
        return True
    return bool(get_setting(db, "admins_can_change_photo"))


def _require_photo_request(db: Session, current_user: dict) -> None:
    from app.models import Member

    has_member = db.query(Member.id).filter(Member.user_id == int(current_user["user_id"])).first() is not None
    if not photo_change_is_direct(db, current_user.get("role"), has_member):
        raise HTTPException(
            status_code=403,
            detail="Photo changes are approved by an admin: please send a profile update request",
        )


@router.post("/me/avatar", response_model=UserResponse)
async def upload_avatar(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Upload or update the current user's profile avatar.

    Every photo change is approved by an admin: anyone with a member record (admins too)
    sends a profile update request instead. Only accounts without a member record
    (e.g. a superadmin who is not a member) change their photo directly.
    """
    _require_photo_request(db, current_user)

    content = await file.read()

    try:
        validate_file(content, file.filename, max_size_mb=2)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    ext = (file.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in ("jpg", "jpeg", "png"):
        raise HTTPException(status_code=400, detail="Only JPG and PNG images are allowed")

    from app.models.models import Member

    code = db.query(Member.member_code).filter(Member.user_id == current_user["user_id"]).scalar()
    label = storage_paths.member_label(code, current_user["user_id"])
    saved_path = save_file(content, storage_paths.member_folder(code, current_user["user_id"]), file.filename,
                           name_hint=f"{label}-{storage_paths.PHOTO}")
    avatar_url = saved_path if saved_path.startswith("http") else f"/{saved_path}"

    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    old_url = user.avatar_url
    user.avatar_url = avatar_url
    db.commit()
    db.refresh(user)
    log_audit(db, user_id=user.id, action="profile_photo_changed", entity_type="User", entity_id=user.id,
              old_values={"avatar_url": old_url}, new_values={"avatar_url": avatar_url}, auto_commit=True)
    return user


@router.delete("/me/avatar", response_model=UserResponse)
def remove_avatar(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove the current user's profile avatar (same approval rule as uploading)."""
    _require_photo_request(db, current_user)

    user = db.query(User).filter(User.id == current_user["user_id"]).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    previous_avatar_url = user.avatar_url
    user.avatar_url = None
    db.commit()
    db.refresh(user)
    log_audit(db, user_id=user.id, action="profile_photo_removed", entity_type="User", entity_id=user.id,
              old_values={"avatar_url": previous_avatar_url}, new_values={"avatar_url": None}, auto_commit=True)
    if previous_avatar_url:
        delete_file(previous_avatar_url)
    return user
