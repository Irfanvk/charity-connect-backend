import csv
import io
import re
import secrets
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.models import Member, User, Challan, BulkChallanGroup, Campaign
from app.schemas import MemberUpdate, MemberCreate, MemberImportSummary
from fastapi import HTTPException, status
from app.utils import hash_password, generate_member_code


class MemberService:
    """Member management service."""

    @staticmethod
    def _normalize_member_code(code: Optional[str]) -> Optional[str]:
        if not code:
            return None
        raw = str(code).strip().upper()
        # Normalize any numeric or MEM-style code to MEM-XXXX format
        digits = re.sub(r"[^0-9]", "", raw)
        if digits:
            return f"MEM-{int(digits):04d}"
        return raw

    @staticmethod
    def normalize_member_code(code: Optional[str]) -> Optional[str]:
        return MemberService._normalize_member_code(code)

    @staticmethod
    def _normalize_contact(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @staticmethod
    def normalize_contact(value: Optional[str]) -> Optional[str]:
        return MemberService._normalize_contact(value)

    @staticmethod
    def _safe_username_seed(name: Optional[str], fallback: str = "member") -> str:
        base = re.sub(r"[^a-zA-Z0-9]+", "_", (name or "").strip().lower()).strip("_")
        if not base:
            base = fallback
        return base[:24]

    @staticmethod
    def _generate_unique_offline_username(db: Session, _full_name: Optional[str], member_code: str) -> str:
        # Intentionally do NOT embed the member's real name in the username.
        # Name-derived seeds would leak PII into audit logs, notifications and
        # any context where usernames are displayed.  The code_seed is used only
        # as a collision-reduction hint; the random suffix provides uniqueness.
        code_seed = re.sub(r"[^a-zA-Z0-9]", "", member_code.lower())[-6:] or "mem"

        for _ in range(20):
            suffix = secrets.token_hex(4)
            candidate = f"offline_{code_seed}_{suffix}"[:255]
            exists = db.query(User).filter(User.username == candidate).first()
            if not exists:
                return candidate

        return f"offline_{secrets.token_hex(12)}"

    @staticmethod
    def _next_member_code(db: Session) -> str:
        from app.utils.member_codes import next_member_code

        return next_member_code(db)

    @staticmethod
    def _get_or_create_user_for_admin_member(
        db: Session,
        full_name: str,
        phone: Optional[str],
        email: Optional[str],
        member_code: str,
    ) -> tuple[User, bool]:
        """Return (user, created_new_user). Reuses existing user by contact when possible."""
        existing_user = None

        if email:
            existing_user = db.query(User).filter(User.email == email).first()
        if not existing_user and phone:
            existing_user = db.query(User).filter(User.phone == phone).first()

        if existing_user:
            return existing_user, False

        username = MemberService._generate_unique_offline_username(db, full_name, member_code)
        offline_secret = secrets.token_urlsafe(24)
        user = User(
            username=username,
            email=email,
            phone=phone,
            password_hash=hash_password(offline_secret),
            role="member",
            is_active=False,
        )
        db.add(user)
        db.flush()
        return user, True

    @staticmethod
    def _parse_datetime(value) -> Optional[datetime]:
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return value
        raw = str(value).strip()
        if not raw:
            return None
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None

    @staticmethod
    def _si_to_member_code(si_value) -> Optional[str]:
        if si_value in (None, ""):
            return None

        try:
            si_int = int(float(str(si_value).strip()))
            return f"MEM-{si_int:04d}"
        except (TypeError, ValueError):
            return None

    @staticmethod
    def si_to_member_code(si_value) -> Optional[str]:
        return MemberService._si_to_member_code(si_value)

    @staticmethod
    def _parse_month(value: Optional[str]) -> Optional[str]:
        raw = MemberService._normalize_contact(value)
        if not raw:
            return None

        # Canonical format used by challans: YYYY-MM
        if re.match(r"^\d{4}-\d{2}$", raw):
            return raw

        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(raw, fmt).strftime("%Y-%m")
            except ValueError:
                continue

        return None

    @staticmethod
    def parse_month(value: Optional[str]) -> Optional[str]:
        return MemberService._parse_month(value)

    @staticmethod
    def _find_member_by_identifiers(
        db: Session,
        member_code: Optional[str],
        username: Optional[str],
        phone: Optional[str],
        email: Optional[str],
    ) -> Optional[Member]:
        if member_code:
            member = db.query(Member).filter(Member.member_code == member_code).first()
            if member:
                return member

        if username:
            user = db.query(User).filter(User.username == username).first()
            if user:
                member = db.query(Member).filter(Member.user_id == user.id).first()
                if member:
                    return member

        if email:
            user = db.query(User).filter(User.email == email).first()
            if user:
                member = db.query(Member).filter(Member.user_id == user.id).first()
                if member:
                    return member

        if phone:
            user = db.query(User).filter(User.phone == phone).first()
            if user:
                member = db.query(Member).filter(Member.user_id == user.id).first()
                if member:
                    return member

        return None

    @staticmethod
    def find_member_by_identifiers(
        db: Session,
        member_code: Optional[str],
        username: Optional[str],
        phone: Optional[str],
        email: Optional[str],
    ) -> Optional[Member]:
        return MemberService._find_member_by_identifiers(
            db=db,
            member_code=member_code,
            username=username,
            phone=phone,
            email=email,
        )

    @staticmethod
    def _resolve_campaign_for_import(
        db: Session,
        suggested_campaign_name: Optional[str],
        imported_by_user_id: Optional[int],
    ) -> Optional[int]:
        title = MemberService._normalize_contact(suggested_campaign_name)
        if not title:
            return None

        existing = db.query(Campaign).filter(Campaign.title == title).first()
        if existing:
            return existing.id

        created_by_user_id = imported_by_user_id
        if not created_by_user_id:
            admin_user = db.query(User).filter(User.role.in_(["superadmin", "admin"]))\
                .order_by(User.id.asc()).first()
            created_by_user_id = admin_user.id if admin_user else None

        if not created_by_user_id:
            return None

        now = datetime.utcnow()
        campaign = Campaign(
            title=title,
            description="Imported historical one-time/campaign donations",
            target_mode="unlimited",
            target_amount=None,
            min_amount=100.0,
            start_date=now,
            end_date_mode="open",
            end_date=None,
            is_active=False,
            created_by_admin_id=created_by_user_id,
        )
        db.add(campaign)
        db.flush()
        return campaign.id

    @staticmethod
    def resolve_campaign_for_import(
        db: Session,
        suggested_campaign_name: Optional[str],
        imported_by_user_id: Optional[int],
    ) -> Optional[int]:
        return MemberService._resolve_campaign_for_import(
            db=db,
            suggested_campaign_name=suggested_campaign_name,
            imported_by_user_id=imported_by_user_id,
        )

    @staticmethod
    def row_value(row: dict, keys: list[str]):
        return MemberService._row_value(row, keys)

    @staticmethod
    def normalized_row(row: dict) -> dict:
        return MemberService._normalized_row(row)

    @staticmethod
    def read_tabular_rows(file_bytes: bytes, filename: str) -> list[dict]:
        return MemberService._read_tabular_rows(file_bytes, filename)

    @staticmethod
    def get_member(db: Session, member_id: int):
        """Get member by ID."""
        member = db.query(Member).filter(Member.id == member_id).first()

        if not member:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Member not found",
            )

        return member

    @staticmethod
    def get_member_by_code(db: Session, member_code: str):
        """Get member by member code."""
        member = db.query(Member).filter(Member.member_code == member_code).first()

        if not member:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Member not found",
            )

        return member

    @staticmethod
    def get_all_members(
        db: Session,
        skip: int = 0,
        limit: int = 20,
        search: Optional[str] = None,
        status: Optional[str] = None,
        sort_by: str = "full_name",
        sort_order: str = "asc",
        country: Optional[str] = None,
        phone_code: Optional[str] = None,
        phone: Optional[str] = None,
        registered: Optional[str] = None,
    ):
        from sqlalchemy import asc, desc, func, or_
        from app.utils.countries import COUNTRIES, NOT_SET, dial_code_digits

        query = db.query(Member).join(User, Member.user_id == User.id)

        # 🔍 SEARCH (improved)
        if search:
            term = f"%{search.strip()}%"
            query = query.filter(
                Member.full_name.ilike(term) |
                User.username.ilike(term) |
                User.email.ilike(term) |
                Member.member_code.ilike(term) |
                Member.city.ilike(term) |
                User.phone.ilike(term) |
                User.whatsapp_phone.ilike(term)
            )

        # Phone number: digits only, so "050 123 4567", "+971-50..." and "501234567" all match.
        if phone:
            digits = re.sub(r"\D", "", phone).lstrip("0")
            if not digits:
                raise HTTPException(status_code=400, detail="Enter some digits of the phone number")
            like = f"%{digits}%"
            def bare(col):
                return func.replace(func.replace(func.replace(col, " ", ""), "-", ""), "+", "")
            query = query.filter(or_(bare(User.phone).like(like), bare(User.whatsapp_phone).like(like)))

        # Registered = has signed up / activated their account (can sign in).
        if registered:
            flag = registered.strip().lower()
            if flag in ("yes", "true", "1", "registered"):
                query = query.filter(User.is_active.is_(True))
            elif flag in ("no", "false", "0", "not_registered"):
                query = query.filter(or_(User.is_active.is_(False), User.is_active.is_(None)))
            else:
                raise HTTPException(status_code=400, detail="registered must be yes or no")

        # Country the member lives in ("none" = not entered yet)
        if country:
            code = country.strip().upper()
            if code == NOT_SET.upper():
                query = query.filter(or_(Member.country.is_(None), Member.country == ""))
            elif code in COUNTRIES:
                query = query.filter(Member.country == code)
            else:
                raise HTTPException(status_code=400, detail="Unknown country")

        # Country code of the phone number (+971, 971 or AE; "other" = none of the listed codes)
        if phone_code:
            if phone_code.strip().lower() == "other":
                known = {d for _, d in COUNTRIES.values()}
                query = query.filter(or_(User.phone.is_(None), ~or_(*[User.phone.like(f"+{d}%") for d in known])))
            else:
                digits = dial_code_digits(phone_code)
                if not digits:
                    raise HTTPException(status_code=400, detail="Unknown phone country code")
                query = query.filter(User.phone.like(f"+{digits}%"))

        # ✅ ONLY ACTIVE MEMBERS (important for dropdown)
        if status:    
            query = query.filter(Member.status == status)

        # Sorting
        if sort_by in ("name", "full_name"):
            column = Member.full_name
        elif sort_by == "id":
            column = Member.member_code
        else:
            column = User.username

        order_fn = desc if sort_order == "desc" else asc
        query = query.order_by(order_fn(column))

        total = query.count()

        members = query.offset(skip).limit(limit).all()

        # ✅ FORMAT RESPONSE FOR FRONTEND
        return {
            "data": [
                {
                    "id": m.id,
                    "user_id": m.user_id,
                    "full_name": m.full_name or (m.user.username if m.user else None),
                    "username": m.username,
                    "member_id": m.member_code,
                    "member_code": m.member_code,
                    "monthly_amount": m.monthly_amount,
                    "phone": m.phone,
                    "email": m.email,
                    "address": m.address,
                    "country": m.country,
                    "city": m.city,
                    "status": m.status,
                    "is_active": m.user.is_active if m.user else False,
                    "join_date": m.join_date,
                    "created_at": m.created_at,
                    "updated_at": m.updated_at,
                    "avatar_url": m.user.avatar_url if m.user else None,
                }
                for m in members
            ],
            "total": total,
        }

    @staticmethod
    def get_members_summary(db: Session) -> dict:
        total_members = db.query(Member).count()
        active_members = db.query(Member).filter(Member.status == "active").count()
        registered_members = (
            db.query(Member).join(User, Member.user_id == User.id).filter(User.is_active.is_(True)).count()
        )
        return {
            "registered_members": int(registered_members),
            "total_members": int(total_members),
            "active_members": int(active_members),
        }

    @staticmethod
    def get_country_breakdown(db: Session) -> dict:
        """Member counts per country they live in (admin dashboard)."""
        from sqlalchemy import func
        from app.utils.countries import COUNTRIES

        rows = db.query(Member.country, func.count(Member.id)).group_by(Member.country).all()
        countries = []
        not_set = 0
        for code, count in rows:
            if code and code in COUNTRIES:
                countries.append({"country": code, "name": COUNTRIES[code][0], "count": int(count)})
            else:
                not_set += int(count)
        countries.sort(key=lambda c: (-c["count"], c["name"]))
        return {"countries": countries, "not_set": not_set, "total": sum(c["count"] for c in countries) + not_set}

    @staticmethod
    def update_my_location(db: Session, user_id: int, country: str, city: str):
        member = db.query(Member).filter(Member.user_id == user_id).first()
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member profile not found")
        member.country = country
        member.city = city
        db.commit()
        db.refresh(member)
        return member

    @staticmethod
    def create_member(db: Session, member_data: MemberCreate):
        """Create member profile (admin only).

        Supports 2 paths:
        1) Legacy: provide user_id + member_code
        2) Admin onboarding: provide full_name/contact and create or link user automatically
        """
        normalized_code = MemberService._normalize_member_code(
            member_data.member_code or member_data.member_id
        )

        # Legacy path: explicit user_id linking
        if member_data.user_id is not None:
            existing_user = db.query(User).filter(User.id == member_data.user_id).first()
            if not existing_user:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="User not found",
                )

            existing_member = db.query(Member).filter(Member.user_id == member_data.user_id).first()
            if existing_member:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Member profile already exists for this user",
                )

            member_code = normalized_code or MemberService._next_member_code(db)
            duplicate_code = db.query(Member).filter(Member.member_code == member_code).first()
            if duplicate_code:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Member code already in use",
                )

            member = Member(
                user_id=member_data.user_id,
                member_code=member_code,
                monthly_amount=member_data.monthly_amount,
                address=member_data.address,
                country=member_data.country,
                city=member_data.city,
                status=member_data.status or "active",
                join_date=member_data.join_date,
                full_name=member_data.full_name,
            )
            db.add(member)
            db.commit()
            db.refresh(member)
            return member

        # Admin onboarding path for offline members.
        full_name = MemberService._normalize_contact(member_data.full_name)
        desired_username = MemberService._normalize_contact(member_data.username)
        phone = MemberService._normalize_contact(member_data.phone)
        email = MemberService._normalize_contact(member_data.email)

        if not full_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="full_name is required for admin member onboarding",
            )

        if not phone and not email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one contact detail (phone or email) is required",
            )

        member_code = normalized_code or MemberService._next_member_code(db)
        duplicate_code = db.query(Member).filter(Member.member_code == member_code).first()
        if duplicate_code:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Member code already in use",
            )

        user, _created_user = MemberService._get_or_create_user_for_admin_member(
            db=db,
            full_name=full_name,
            phone=phone,
            email=email,
            member_code=member_code,
        )

        existing_member = db.query(Member).filter(Member.user_id == user.id).first()
        if existing_member:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A member profile already exists for this contact/user",
            )

        # Keep imported/offline users non-login by default until they claim via invite registration.
        if user.role != "member":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot link member profile to a non-member user role",
            )

        if user.username.startswith("offline_") or not user.is_active:
            user.username = MemberService._generate_unique_offline_username(db, full_name, member_code)
            user.is_active = False

        if desired_username:
            duplicate_username = db.query(User).filter(User.username == desired_username, User.id != user.id).first()
            if duplicate_username:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Username already in use",
                )
            user.username = desired_username

        if email and not user.email:
            user.email = email
        if phone and not user.phone:
            user.phone = phone
        if full_name and not user.full_name:
            user.full_name = full_name

        member = Member(
            user_id=user.id,
            member_code=member_code,
            monthly_amount=member_data.monthly_amount,
            address=member_data.address,
            country=member_data.country,
            city=member_data.city,
            status=member_data.status or "active",
            join_date=member_data.join_date,
            full_name=full_name,
        )

        db.add(member)
        db.commit()
        db.refresh(member)
        return member

    @staticmethod
    def update_member(db: Session, member_id: int, update_data: MemberUpdate, actor_user_id: int | None = None):
        """Update member information and linked user contact fields."""
        member = MemberService.get_member(db, member_id)
        user = db.query(User).filter(User.id == member.user_id).first()

        update_fields = update_data.dict(exclude_unset=True)

        new_code = MemberService._normalize_member_code(update_fields.get("member_code") or update_fields.get("member_id"))
        if new_code and new_code != member.member_code:
            duplicate_code = db.query(Member).filter(Member.member_code == new_code, Member.id != member.id).first()
            if duplicate_code:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Member code already in use",
                )
            member.member_code = new_code

        if "full_name" in update_fields and update_fields["full_name"] and user:
            member.full_name = update_fields["full_name"].strip()

        if "username" in update_fields and user:
            new_username = MemberService._normalize_contact(update_fields.get("username"))
            if not new_username:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="username cannot be empty",
                )
            if new_username != user.username:
                duplicate_username = db.query(User).filter(User.username == new_username, User.id != user.id).first()
                if duplicate_username:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Username already in use",
                    )
            user.username = new_username

        if "email" in update_fields and user:
            new_email = MemberService._normalize_contact(update_fields.get("email"))
            if new_email and new_email != user.email:
                duplicate_email = db.query(User).filter(User.email == new_email, User.id != user.id).first()
                if duplicate_email:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Email already in use",
                    )
            user.email = new_email

        if "phone" in update_fields and user:
            new_phone = MemberService._normalize_contact(update_fields.get("phone"))
            if new_phone and new_phone != user.phone:
                duplicate_phone = db.query(User).filter(User.phone == new_phone, User.id != user.id).first()
                if duplicate_phone:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Phone already in use",
                    )
            user.phone = new_phone

        old_fee = float(member.monthly_amount or 0)
        for key in ("monthly_amount", "address", "status", "join_date"):
            if key in update_fields and update_fields[key] is not None:
                setattr(member, key, update_fields[key])
        for key in ("country", "city"):
            # An admin may correct these but not clear them: every member must have both.
            if update_fields.get(key):
                setattr(member, key, update_fields[key])

        if update_fields.get("monthly_amount") is not None:
            # The new fee applies from this month (fee history); unpaid months follow their own month's fee.
            from app.services.challan_state import sync_unpaid_monthly_amounts
            from app.services.fee_history import record_change

            db.flush()
            new_fee = float(member.monthly_amount or 0)
            fee_changed = record_change(db, member, old_fee, new_fee, actor_id=actor_user_id, source="admin")
            sync_unpaid_monthly_amounts(db, member)
        else:
            fee_changed = False

        db.commit()
        db.refresh(member)
        if fee_changed:
            from app.services.fee_history import change_start_month, tell_admins

            tell_admins(db, member, old_fee, new_fee, change_start_month(),
                        actor_id=actor_user_id, reason="Changed in Edit member")

        return member

    @staticmethod
    def delete_member(db: Session, member_id: int):
        """Delete a member profile and all related records (superadmin only).

        Everything that points at the member goes too (payments, bulk payments, requests,
        relief claims, reminder log, activation requests), and their login is switched off,
        so a deleted member (e.g. a temporary test member) can no longer sign in.
        """
        from app.models import MemberActivation, MemberRequest, PaymentReminderLog, ReliefApproval, ReliefClaim

        member = MemberService.get_member(db, member_id)
        # Payment records are never deleted with the member: a member with any payment that was
        # handed in, approved or rejected is made inactive instead. Temporary test members
        # (TEST-...) can still be removed completely.
        if not str(member.member_code or "").upper().startswith("TEST-"):
            from app.services.challan_state import submitted_clause

            kept = db.query(Challan).filter(Challan.member_id == member.id, submitted_clause()).count()
            kept += db.query(BulkChallanGroup).filter(BulkChallanGroup.member_id == member.id).count()
            if kept:
                raise HTTPException(
                    status_code=400,
                    detail=(f"{member.member_code} has {kept} payment record(s), which must stay on record. "
                            "Make the member inactive instead."),
                )
        relief_ids = [rid for (rid,) in db.query(ReliefClaim.id).filter(ReliefClaim.member_id == member.id).all()]
        if relief_ids:
            db.query(ReliefApproval).filter(ReliefApproval.claim_id.in_(relief_ids)).delete(synchronize_session=False)
            db.query(ReliefClaim).filter(ReliefClaim.id.in_(relief_ids)).delete(synchronize_session=False)
        for model in (Challan, BulkChallanGroup, MemberRequest, PaymentReminderLog, MemberActivation):
            db.query(model).filter(model.member_id == member.id).delete(synchronize_session=False)
        # "Referred by" notes keep the request but lose the link to the removed member.
        from app.models import MembershipApplication

        db.query(MemberActivation).filter(MemberActivation.referred_by_member_id == member.id).update(
            {"referred_by_member_id": None}, synchronize_session=False)
        db.query(MembershipApplication).filter(MembershipApplication.referred_by_member_id == member.id).update(
            {"referred_by_member_id": None}, synchronize_session=False)
        db.query(MembershipApplication).filter(MembershipApplication.created_member_id == member.id).update(
            {"created_member_id": None}, synchronize_session=False)
        db.flush()
        user = member.user
        if user is not None and str(getattr(user.role, "value", user.role)).lower() in ("member", "executive"):
            user.is_active = False  # admins keep their admin login; only the member side is removed
        db.delete(member)
        db.commit()
        return None

    @staticmethod
    def get_member_for_user(db: Session, user_id: int):
        """Get member associated with user."""
        member = db.query(Member).filter(Member.user_id == user_id).first()

        if not member:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Member profile not found for this user",
            )

        return member

    @staticmethod
    def _read_tabular_rows(file_bytes: bytes, filename: str) -> list[dict]:
        lower_name = filename.lower()

        if lower_name.endswith(".csv"):
            text = file_bytes.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            return [dict(row) for row in reader]

        if lower_name.endswith(".xlsx") or lower_name.endswith(".xlsm"):
            try:
                from openpyxl import load_workbook  # type: ignore[import-not-found]
            except ImportError as exc:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Excel import requires openpyxl package",
                ) from exc

            workbook = load_workbook(io.BytesIO(file_bytes), data_only=True)
            sheet = workbook.active
            rows = list(sheet.iter_rows(values_only=True))
            if not rows:
                return []

            headers = [str(h).strip() if h is not None else "" for h in rows[0]]
            records: list[dict] = []
            for raw in rows[1:]:
                if raw is None:
                    continue
                record = {}
                empty_row = True
                for idx, value in enumerate(raw):
                    key = headers[idx] if idx < len(headers) else f"col_{idx + 1}"
                    if value not in (None, ""):
                        empty_row = False
                    record[key] = value
                if not empty_row:
                    records.append(record)
            return records

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file type. Use .csv or .xlsx",
        )

    @staticmethod
    def _normalized_row(row: dict) -> dict:
        normalized = {}
        for key, value in row.items():
            if key is None:
                continue
            nk = str(key).strip().lower().replace(" ", "_")
            normalized[nk] = value
        return normalized

    @staticmethod
    def _row_value(row: dict, keys: list[str]):
        for key in keys:
            if key in row and row[key] not in (None, ""):
                return row[key]
        return None

    @staticmethod
    def import_members_file(
        db: Session,
        file_bytes: bytes,
        filename: str,
        include_donations: bool = True,
        imported_by_user_id: Optional[int] = None,
        progress_callback=None,
    ) -> MemberImportSummary:
        rows = MemberService._read_tabular_rows(file_bytes, filename)

        total_rows = len(rows)
        members_created = 0
        members_linked_existing = 0
        challans_created = 0
        rows_skipped = 0
        errors: list[str] = []
        if progress_callback:
            progress_callback(5, total_rows, "Preparing member import")

        # Preload lookups to avoid per-row DB roundtrips on remote databases.
        users = db.query(User).all()
        members = db.query(Member).all()

        user_by_username = {str(u.username).strip().lower(): u for u in users if u.username}
        user_by_email = {str(u.email).strip().lower(): u for u in users if u.email}
        user_by_phone = {str(u.phone).strip(): u for u in users if u.phone}
        member_by_code = {str(m.member_code).strip().upper(): m for m in members if m.member_code}
        member_by_user_id = {m.user_id: m for m in members}

        def challan_type_value(raw) -> str:
            return raw.value if hasattr(raw, "value") else str(raw)

        challan_keys = {
            (
                c.member_id,
                challan_type_value(c.type),
                float(c.amount),
                c.month or "",
                c.campaign_id or 0,
            )
            for c in db.query(Challan.member_id, Challan.type, Challan.amount, Challan.month, Challan.campaign_id).all()
        }

        def resolve_member(member_code: Optional[str], username: Optional[str], phone: Optional[str], email: Optional[str]):
            if member_code:
                found = member_by_code.get(member_code)
                if found:
                    return found

            if username:
                user = user_by_username.get(username.lower())
                if user:
                    found = member_by_user_id.get(user.id)
                    if found:
                        return found

            if email:
                user = user_by_email.get(email.lower())
                if user:
                    found = member_by_user_id.get(user.id)
                    if found:
                        return found

            if phone:
                user = user_by_phone.get(phone)
                if user:
                    found = member_by_user_id.get(user.id)
                    if found:
                        return found

            return None

        for idx, raw_row in enumerate(rows, start=2):
            row = MemberService._normalized_row(raw_row)

            try:
                username = MemberService._normalize_contact(
                    MemberService._row_value(row, ["username", "user_name"])
                )
                si_code = MemberService._si_to_member_code(
                    MemberService._row_value(row, ["si_no", "si", "serial_no"])
                )

                member_code = MemberService._normalize_member_code(
                    MemberService._row_value(row, ["member_code", "member_id", "code"])
                ) or si_code
                full_name = MemberService._normalize_contact(
                    MemberService._row_value(row, ["full_name", "name", "member_name"])
                )
                phone = MemberService._normalize_contact(
                    MemberService._row_value(row, ["phone", "mobile", "phone_number"])
                )
                email = MemberService._normalize_contact(
                    MemberService._row_value(row, ["email", "email_address"])
                )
                address = MemberService._normalize_contact(
                    MemberService._row_value(row, ["address", "location", "notes"])
                )
                monthly_amount_raw = MemberService._row_value(row, ["monthly_amount", "monthly", "default_amount"])
                status_value = MemberService._normalize_contact(MemberService._row_value(row, ["status"])) or "active"
                join_date = MemberService._parse_datetime(
                    MemberService._row_value(row, ["join_date", "joined_on", "member_since"])
                )
                if not join_date:
                    join_year = MemberService._row_value(row, ["join_year", "year"])
                    if join_year not in (None, ""):
                        try:
                            join_date = datetime(int(float(str(join_year).strip())), 1, 1)
                        except (TypeError, ValueError):
                            join_date = None

                monthly_amount = 0.0
                if monthly_amount_raw not in (None, ""):
                    monthly_amount = float(monthly_amount_raw)

                has_member_profile_data = bool(full_name or phone or email or monthly_amount_raw not in (None, ""))

                if not has_member_profile_data and not username and not member_code:
                    rows_skipped += 1
                    errors.append(f"Row {idx}: missing identifier fields")
                    continue

                member = resolve_member(member_code, username, phone, email)

                if member:
                    if full_name and not member.full_name:
                        member.full_name = full_name
                    if full_name and member.user and not member.user.full_name:
                        member.user.full_name = full_name
                    members_linked_existing += 1
                elif has_member_profile_data:
                    if not member_code:
                        member_code = MemberService._next_member_code(db)

                    existing_user = None
                    if email:
                        existing_user = user_by_email.get(email.lower())
                    if not existing_user and phone:
                        existing_user = user_by_phone.get(phone)

                    if existing_user:
                        user = existing_user
                        created_new_user = False
                        if full_name and not user.full_name:
                            user.full_name = full_name
                    else:
                        user, created_new_user = MemberService._get_or_create_user_for_admin_member(
                            db=db,
                            full_name=full_name or username or "Member",
                            phone=phone,
                            email=email,
                            member_code=member_code,
                        )
                        if user.username:
                            user_by_username[str(user.username).strip().lower()] = user
                        if user.email:
                            user_by_email[str(user.email).strip().lower()] = user
                        if user.phone:
                            user_by_phone[str(user.phone).strip()] = user

                    if username and user.username.startswith("offline_"):
                        duplicate_username = db.query(User).filter(User.username == username, User.id != user.id).first()
                        if not duplicate_username:
                            user.username = username

                    member = member_by_user_id.get(user.id)
                    if member:
                        members_linked_existing += 1
                    else:
                        member = Member(
                            user_id=user.id,
                            member_code=member_code,
                            monthly_amount=monthly_amount,
                            address=address,
                            status=status_value,
                            join_date=join_date,
                            full_name=full_name,
                        )
                        db.add(member)
                        db.flush()
                        member_by_user_id[user.id] = member
                        if member.member_code:
                            member_by_code[str(member.member_code).strip().upper()] = member
                        members_created += 1
                        if not created_new_user:
                            members_linked_existing += 1

                if not member:
                    rows_skipped += 1
                    errors.append(f"Row {idx}: member not found and insufficient profile data to create one")
                    continue

                if include_donations:
                    donation_type = MemberService._normalize_contact(
                        MemberService._row_value(row, ["type", "donation_type"])
                    )
                    donation_month = MemberService._normalize_contact(
                        MemberService._row_value(row, ["month", "donation_month", "payment_month", "period"])
                    )
                    donation_month = MemberService._parse_month(donation_month)
                    donation_amount_raw = MemberService._row_value(row, ["amount", "donation_amount", "paid_amount"])
                    payment_method = MemberService._normalize_contact(
                        MemberService._row_value(row, ["payment_method", "method"])
                    )
                    donation_status_raw = MemberService._normalize_contact(
                        MemberService._row_value(row, ["donation_status", "status", "challan_status", "payment_status"])
                    )

                    if donation_amount_raw not in (None, ""):
                        donation_amount = float(donation_amount_raw)

                        normalized_status = "generated"
                        raw_status = (donation_status_raw or "generated").lower()
                        if raw_status in ("approved", "paid", "completed"):
                            normalized_status = "approved"
                        elif raw_status in ("pending",):
                            normalized_status = "pending"
                        elif raw_status in ("rejected", "failed"):
                            normalized_status = "rejected"

                        challan_type = "campaign" if (donation_type or "").lower() == "campaign" else "monthly"

                        if challan_type == "monthly" and not donation_month:
                            rows_skipped += 1
                            errors.append(f"Row {idx}: missing valid month for monthly donation")
                            continue

                        campaign_id = None
                        if challan_type == "campaign":
                            campaign_id = MemberService._resolve_campaign_for_import(
                                db,
                                MemberService._row_value(row, ["suggested_campaign_name", "campaign_name"]),
                                imported_by_user_id,
                            )

                        challan_key = (
                            member.id,
                            challan_type,
                            float(donation_amount),
                            donation_month if challan_type == "monthly" else "",
                            campaign_id or 0,
                        )

                        if challan_key not in challan_keys:
                            challan = Challan(
                                member_id=member.id,
                                type=challan_type,
                                month=donation_month if challan_type == "monthly" else None,
                                campaign_id=campaign_id,
                                amount=donation_amount,
                                payment_method=payment_method,
                                status=normalized_status,
                            )
                            if normalized_status == "approved":
                                challan.approved_at = datetime.utcnow()
                            db.add(challan)
                            challan_keys.add(challan_key)
                            challans_created += 1

            except (ValueError, TypeError) as exc:
                rows_skipped += 1
                errors.append(f"Row {idx}: {exc}")

            if progress_callback:
                processed = idx - 1
                progress = 5 + int((processed / max(total_rows, 1)) * 90)
                progress_callback(progress, total_rows, f"Processed {processed}/{total_rows} rows")

        db.commit()
        if progress_callback:
            progress_callback(100, total_rows, "Member import completed")

        return MemberImportSummary(
            total_rows=total_rows,
            members_created=members_created,
            members_linked_existing=members_linked_existing,
            challans_created=challans_created,
            rows_skipped=rows_skipped,
            errors=errors[:50],
        )