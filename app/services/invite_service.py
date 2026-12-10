from sqlalchemy.orm import Session, joinedload, object_session
from sqlalchemy import asc, desc
from kombu.exceptions import OperationalError
from app.models import Invite, User
from app.schemas import InviteCreate, InviteValidate
from app.schemas.schemas import InviteUpdate
from app.utils import generate_invite_code
from app.utils.invite_share import (
    build_invite_expiry_label,
    build_invite_registration_url,
    build_invite_share_message,
    build_invite_whatsapp_share_url,
)
from app.config import settings
from app.services.whatsapp_service import send_whatsapp_message
from app.workers.runtime import can_enqueue_celery_tasks
from fastapi import HTTPException, status
from datetime import datetime, timedelta, timezone
from app.services.settings_service import get_setting
from app.utils.phones import find_users_by_phone, mask_email, mask_phone, phones_match


class InviteService:
    """Invite management service."""

    @staticmethod
    def _normalize_phone(phone: str | None) -> str | None:
        """Normalize phone by trimming and removing all whitespace characters."""
        if phone is None:
            return None
        cleaned = "".join(str(phone).split())
        return cleaned or None

    @staticmethod
    def _normalize_email(value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip().lower()
        return cleaned or None

    @staticmethod
    def _to_utc_naive(dt: datetime) -> datetime:
        """Convert datetime to UTC-naive for consistent DB comparisons/storage."""
        if dt.tzinfo is None:
            return dt
        return dt.astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _find_existing_member_user_for_invite(db: Session, invite: Invite) -> User | None:
        candidates: list[User] = []

        normalized_email = InviteService._normalize_email(invite.email)
        normalized_phone = InviteService._normalize_phone(invite.phone)

        if normalized_email:
            user = db.query(User).filter(User.email == normalized_email).first()
            if user:
                candidates.append(user)

        if normalized_phone:
            # +971 50 123 4567, 00971501234567 and 0501234567 are the same mobile
            for user in find_users_by_phone(db, normalized_phone):
                if user not in candidates:
                    candidates.append(user)

        for user in candidates:
            # str() of the role enum is "UserRole.MEMBER", so compare its value
            if str(getattr(user.role, "value", user.role)).lower() == "member" and user.member is not None:
                return user

        return None

    @staticmethod
    def match_contacts(db: Session, email: str | None = None, phone: str | None = None) -> dict | None:
        """Admin creating an invite: is this email/mobile a member already on record?"""
        fake = Invite(email=InviteService._normalize_email(email), phone=InviteService._normalize_phone(phone))
        user = InviteService._find_existing_member_user_for_invite(db, fake)
        if user is None:
            return None
        m = user.member
        return {
            "member_id": m.id,
            "member_code": m.member_code,
            "full_name": m.full_name or user.full_name or user.username,
            "has_account": bool(user.is_active),
        }

    @staticmethod
    def signup_preview(db: Session, invite: Invite) -> dict:
        """What the sign-up page may show for a usable invite (only to someone holding the code).

        New member: the email/mobile the admin typed, to fill in (locked) on the form.
        Existing member: name and member ID, the contacts on record partly hidden, which check
        proves it is them (the full mobile matching the one on record, or the email when there is no mobile),
        and whether their country/city is still missing."""
        user = InviteService._find_existing_member_user_for_invite(db, invite)
        if user is None:
            return {"registration_mode": "new_member", "invite_email": invite.email, "invite_phone": invite.phone}
        m = user.member
        return {
            "registration_mode": "existing_member",
            "has_account": bool(user.is_active),
            "member": {
                "full_name": m.full_name or user.full_name or "",
                "member_code": m.member_code,
                "phone_hint": mask_phone(user.phone),
                "email_hint": mask_email(user.email),
                "check": "phone_full" if user.phone else "email",
                "needs_location": not (m.country and (m.city or "").strip()),
            },
        }
    
    @staticmethod
    def _enrich_invite(invite: Invite) -> Invite:
        """Add computed fields to invite object."""
        # Add invited_by from created_by relationship
        if hasattr(invite, 'created_by') and invite.created_by:
            invite.invited_by = invite.created_by.actor_label
        else:
            invite.invited_by = None

        invite.registration_url = build_invite_registration_url(invite.invite_code)
        invite.expiry_label = build_invite_expiry_label(invite.expiry_date)
        invite_db = object_session(invite)
        invite.share_message = build_invite_share_message(invite.invite_code, invite.expiry_date, invite_db)
        invite.whatsapp_share_url = build_invite_whatsapp_share_url(invite.invite_code, invite.expiry_date, invite_db)
        
        # Add status based on is_used
        invite.status = "used" if invite.is_used else "pending"
        
        return invite
    
    @staticmethod
    def create_invite(db: Session, invite_data: InviteCreate, admin_id: int):
        """Create new invite code."""
        
        # Verify admin exists
        admin = db.query(User).filter(User.id == admin_id).first()
        if not admin:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Admin not found",
            )
        
        # Generate unique invite code
        while True:
            invite_code = generate_invite_code()
            existing = db.query(Invite).filter(Invite.invite_code == invite_code).first()
            if not existing:
                break

        expiry_date = invite_data.expiry_date or invite_data.expires_at
        if expiry_date is None:
            expiry_date = datetime.utcnow() + timedelta(days=get_setting(db, "invite_default_expiry_days"))

        expiry_date = InviteService._to_utc_naive(expiry_date)

        if expiry_date < datetime.utcnow():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Expiry date must be in the future",
            )
        
        normalized_email = InviteService._normalize_email(invite_data.email)
        normalized_phone = InviteService._normalize_phone(invite_data.phone)

        new_invite = Invite(
            invite_code=invite_code,
            email=normalized_email,
            phone=normalized_phone,
            expiry_date=expiry_date,
            created_by_admin_id=admin_id,
        )
        
        db.add(new_invite)
        db.commit()
        db.refresh(new_invite)

        if new_invite.phone and settings.WHATSAPP_ENABLED:
            invite_message = build_invite_share_message(new_invite.invite_code, new_invite.expiry_date, db)

            try:
                if can_enqueue_celery_tasks():
                    from app.workers.tasks import send_invite_message

                    send_invite_message.delay(
                        new_invite.phone,
                        new_invite.invite_code,
                        new_invite.expiry_date.isoformat(),
                    )
                else:
                    send_whatsapp_message(new_invite.phone, invite_message)
            except (ImportError, OperationalError, OSError, RuntimeError):
                send_whatsapp_message(new_invite.phone, invite_message)
        
        # Reload with relationship to get invited_by
        invite_with_relation = db.query(Invite).options(joinedload(Invite.created_by)).filter(Invite.id == new_invite.id).first()
        return InviteService._enrich_invite(invite_with_relation)
    
    @staticmethod
    def invite_status(db: Session, invite_code: str) -> str:
        code = str(invite_code or "").strip().upper()
        invite = db.query(Invite).filter(Invite.invite_code == code).first() if code else None
        if invite is None:
            return "not_found"
        if invite.is_used:
            return "used"
        if InviteService._to_utc_naive(invite.expiry_date) < datetime.utcnow():
            return "expired"
        return "valid"

    @staticmethod
    def invite_mode(db: Session, invite_code: str) -> str | None:
        """new_member | existing_member for a usable invite (decides whether the fee box is shown)."""
        code = str(invite_code or "").strip().upper()
        invite = db.query(Invite).filter(Invite.invite_code == code).first() if code else None
        if invite is None:
            return None
        return "existing_member" if InviteService._find_existing_member_user_for_invite(db, invite) else "new_member"

    @staticmethod
    def validate_invite(db: Session, validate_data: InviteValidate):
        """Validate if invite code matches email or phone."""
        
        invite = db.query(Invite).filter(
            Invite.invite_code == validate_data.invite_code
        ).first()
        
        if not invite:
            return {"valid": False, "message": "Invite code not found"}
        
        if invite.is_used:
            return {"valid": False, "message": "Invite code already used"}
        
        invite_expiry = InviteService._to_utc_naive(invite.expiry_date)
        if invite_expiry < datetime.utcnow():
            return {"valid": False, "message": "Invite code expired"}
        
        # Check if email or phone matches
        normalized_input = (validate_data.email_or_phone or "").strip()
        normalized_input_email = InviteService._normalize_email(normalized_input)
        normalized_input_phone = InviteService._normalize_phone(normalized_input)
        existing_member_user = InviteService._find_existing_member_user_for_invite(db, invite)
        allow_monthly_amount = existing_member_user is None
        registration_mode = "new_member" if allow_monthly_amount else "existing_member"

        if invite.email and InviteService._normalize_email(invite.email) == normalized_input_email:
            return {
                "valid": True,
                "message": "Invite valid for email",
                "type": "email",
                "allow_monthly_amount": allow_monthly_amount,
                "registration_mode": registration_mode,
            }
        
        if invite.phone and phones_match(invite.phone, normalized_input_phone):
            return {
                "valid": True,
                "message": "Invite valid for phone",
                "type": "phone",
                "allow_monthly_amount": allow_monthly_amount,
                "registration_mode": registration_mode,
            }
        
        return {"valid": False, "message": "Email or phone does not match"}
    
    @staticmethod
    def get_pending_invites(db: Session):
        """Get all pending (unused) invite codes."""
        invites = db.query(Invite).options(joinedload(Invite.created_by)).filter(Invite.is_used == False).all()
        return [InviteService._enrich_invite(invite) for invite in invites]

    @staticmethod
    def get_all_invites(
        db: Session,
        skip: int = 0,
        limit: int = 100,
        is_used: bool = None,
        email: str = None,
        phone: str = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ):
        """Get all invites with filtering/sorting/pagination."""
        query = db.query(Invite).options(joinedload(Invite.created_by))

        if is_used is not None:
            query = query.filter(Invite.is_used == is_used)
        if email:
            query = query.filter(Invite.email.ilike(f"%{email}%"))
        if phone:
            query = query.filter(Invite.phone.ilike(f"%{phone}%"))

        sort_columns = {
            "created_at": Invite.created_at,
            "expiry_date": Invite.expiry_date,
            "invite_code": Invite.invite_code,
        }
        column = sort_columns.get(sort_by, Invite.created_at)
        query = query.order_by(desc(column) if sort_order.lower() == "desc" else asc(column))

        invites = query.offset(skip).limit(limit).all()
        return [InviteService._enrich_invite(invite) for invite in invites]

    @staticmethod
    def get_invite_by_id(db: Session, invite_id: int):
        """Get invite by ID."""
        invite = db.query(Invite).options(joinedload(Invite.created_by)).filter(Invite.id == invite_id).first()
        if not invite:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invite not found",
            )
        return InviteService._enrich_invite(invite)

    @staticmethod
    def update_invite(db: Session, invite_id: int, update_data: InviteUpdate):
        """Update invite metadata."""
        invite = InviteService.get_invite_by_id(db, invite_id)

        expiry_date = update_data.expiry_date or update_data.expires_at
        if expiry_date is not None:
            expiry_date = InviteService._to_utc_naive(expiry_date)
            if expiry_date < datetime.utcnow():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Expiry date must be in the future",
                )
            invite.expiry_date = expiry_date

        if update_data.email is not None:
            invite.email = InviteService._normalize_email(update_data.email)
        if update_data.phone is not None:
            invite.phone = InviteService._normalize_phone(update_data.phone)

        db.commit()
        db.refresh(invite)
        
        # Reload with relationship to get invited_by
        invite_with_relation = db.query(Invite).options(joinedload(Invite.created_by)).filter(Invite.id == invite.id).first()
        return InviteService._enrich_invite(invite_with_relation)
    
    @staticmethod
    def delete_invite(db: Session, invite_id: int):
        """Delete an invite code."""
        invite = db.query(Invite).filter(Invite.id == invite_id).first()
        
        if not invite:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invite not found",
            )
        
        if invite.is_used:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot delete used invite",
            )
        
        db.delete(invite)
        db.commit()
        
        return {"message": "Invite deleted"}
