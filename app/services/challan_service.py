from sqlalchemy.orm import Session, joinedload
from sqlalchemy import String, cast
from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import case
import json
from app.models import Challan, Member, User, BulkChallanGroup
from app.models.models import ChallanStatus, ChallanType
from app.schemas import ChallanCreate, ChallanReject, ChallanRevert, ChallanUpdate
from app.utils.file_handler import save_file, validate_file
from app.utils.payment_methods import normalize_payment_method
from fastapi import HTTPException, status
from datetime import datetime, date
from app.schemas import ChallanHistoryImportSummary
from typing import Optional
from app.config import settings
from app.services.settings_service import get_setting
from app.utils.timezone import (
    business_to_naive_utc,
    current_month_business,
    now_business,
    to_business,
    today_business,
)

def clean_note(value) -> str | None:
    """A member's or admin's note on a challan: trimmed, single-spaced, at most 500 characters."""
    text = " ".join(str(value or "").split())
    return text[:500] or None


class ChallanService:
    """Challan management service."""

    PLATFORM_START_MONTH = date(2024, 8, 1)
    PLATFORM_START_MONTH_STR = "2024-08"

    SORTABLE_COLUMNS = {
        "created_at": Challan.created_at,
        "updated_at": Challan.updated_at,
        "amount": Challan.amount,
        "status": Challan.status,
        "month": Challan.month,
    }

    @staticmethod
    def _parse_month_start(month: str) -> date:
        try:
            return datetime.strptime(month, "%Y-%m").date().replace(day=1)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid month format. Use YYYY-MM",
            ) from exc

    @staticmethod
    def _ensure_month_not_before_platform(month: str) -> None:
        month_start = ChallanService._parse_month_start(month)
        if month_start < ChallanService.PLATFORM_START_MONTH:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Month must be {ChallanService.PLATFORM_START_MONTH_STR} or later",
            )

    @staticmethod
    def _monthly_visibility_filter():
        return or_(
            Challan.type != ChallanType.MONTHLY,
            Challan.month.is_(None),
            Challan.month >= ChallanService.PLATFORM_START_MONTH_STR,
        )

    @staticmethod
    def _format_month(value: date) -> str:
        return value.strftime("%Y-%m")

    @staticmethod
    def _add_months(value: date, months: int) -> date:
        month_index = (value.month - 1) + months
        year = value.year + (month_index // 12)
        month = (month_index % 12) + 1
        return date(year, month, 1)

    @staticmethod
    def _month_sequence(start_month: date, end_month: date) -> list[str]:
        if start_month > end_month:
            return []

        months: list[str] = []
        cursor = start_month
        while cursor <= end_month:
            months.append(ChallanService._format_month(cursor))
            cursor = ChallanService._add_months(cursor, 1)
        return months

    @staticmethod
    def get_payable_months(
        db: Session,
        member_id: int,
        include_upcoming: bool = False,
        upcoming_count: Optional[int] = None,
        from_month: Optional[str] = None,          # "yyyy-MM" override supplied by the frontend
        include_unpaid_placeholders: bool = False,  # admins: months with a "not paid yet" challan are payable
    ) -> dict:
        member = db.query(Member).filter(Member.id == member_id).first()
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

        today = today_business().replace(day=1)

        # --- Determine start month ---
        # Priority:
        #   1. Explicit from_month query param (frontend picker, e.g. "2026-01")
        #   2. member.join_date month (a join date in the future counts as this month)
        #   3. No join date: the platform start (Aug 2024)
        if from_month:
            try:
                parsed = datetime.strptime(from_month, "%Y-%m").date().replace(day=1)
                start_month = min(parsed, today)   # never start in the future
            except ValueError:
                start_month = today
        elif member.join_date:
            jd = to_business(member.join_date).date().replace(day=1)
            # Trust join_date only when it pre-dates today
            start_month = jd if jd < today else today
        else:
            # No join date known: membership counts from the platform start.
            start_month = ChallanService.PLATFORM_START_MONTH

        if start_month < ChallanService.PLATFORM_START_MONTH:
            start_month = ChallanService.PLATFORM_START_MONTH

        existing_query = db.query(Challan.month).filter(
            Challan.member_id == member_id,
            Challan.type == ChallanType.MONTHLY,
            Challan.status != ChallanStatus.REJECTED,
            Challan.month.isnot(None),
        )
        if include_unpaid_placeholders:
            # Only paid or handed-in months block; "not paid yet" rows can be filled in.
            from app.services.challan_state import submitted_clause

            existing_query = existing_query.filter(submitted_clause())
        existing_monthly = existing_query.all()
        paid_or_existing_months = {row[0] for row in existing_monthly if row and row[0]}
        # Excused months are not owed and not offered (see seasonal.py); a member who is not a
        # monthly member has no monthly months to pay.
        from app.services import seasonal

        sbook = seasonal.Book(db, [member])
        excused_months = sorted(sbook.excused.get(member.id, {}))
        if not seasonal.is_monthly(member):
            return {
                "member_id": member_id, "current_month": today.strftime("%Y-%m"),
                "business_timezone": settings.BUSINESS_TIMEZONE, "pending_months": [],
                "current_month_payable": False, "upcoming_months": [], "all_months": [], "month_fees": {},
                "monthly_member": False, "excused_months": [], "pledge_years": [],
            }
        paid_or_existing_months |= set(excused_months)

        due_through_current = ChallanService._month_sequence(start_month, today)
        pending_months = [m for m in due_through_current if m not in paid_or_existing_months and m != today.strftime("%Y-%m")]
        current_month = today.strftime("%Y-%m")
        current_month_payable = current_month not in paid_or_existing_months

        upcoming_months: list[str] = []
        # upcoming_months_payable is the platform-wide ceiling for advance months
        max_upcoming = int(get_setting(db, "upcoming_months_payable"))
        requested_upcoming = max_upcoming if upcoming_count is None else int(upcoming_count or 0)
        safe_upcoming_count = max(0, min(requested_upcoming, max_upcoming, 36))
        if include_upcoming and safe_upcoming_count > 0:
            for i in range(1, safe_upcoming_count + 1):
                month_value = ChallanService._format_month(ChallanService._add_months(today, i))
                if month_value not in paid_or_existing_months:
                    upcoming_months.append(month_value)
        if include_upcoming and include_unpaid_placeholders:
            # Admins: a later month that already has a "not paid yet" payment can be filled in,
            # however far ahead it is (e.g. 36 months made in advance).
            from app.services.challan_state import submitted_clause
            from sqlalchemy import not_

            far = db.query(Challan.month).filter(
                Challan.member_id == member_id,
                Challan.type == ChallanType.MONTHLY,
                Challan.status.in_([ChallanStatus.GENERATED, ChallanStatus.PENDING]),
                Challan.month > today.strftime("%Y-%m"),
                not_(submitted_clause()),
            ).all()
            extra = {row[0] for row in far if row[0]} - set(upcoming_months) - set(excused_months)
            upcoming_months = sorted(set(upcoming_months) | extra)

        all_months = list(pending_months)
        if current_month_payable:
            all_months.append(current_month)
        all_months.extend(upcoming_months)

        return {
            "member_id": member_id,
            "current_month": current_month,
            "business_timezone": settings.BUSINESS_TIMEZONE,
            "pending_months": pending_months,
            "current_month_payable": current_month_payable,
            "upcoming_months": upcoming_months,
            "all_months": all_months,
            "month_fees": ChallanService._month_fees(db, member_id, all_months),
            "monthly_member": True,
            "excused_months": excused_months,
            # Pledge years: months are not owed one by one; the member pays when able.
            "pledge_years": sorted(sbook.pledges.get(member.id, {})),
        }

    @staticmethod
    def _month_fees(db: Session, member_id: int, months: list[str]) -> dict:
        from app.services.fee_history import FeeBook

        member = db.query(Member).filter(Member.id == member_id).first()
        if member is None:
            return {}
        book = FeeBook(db, [member])
        return {m: book.fee(member, m) for m in months}
    
    @staticmethod
    def create_challan(
        db: Session,
        member_id: int,
        challan_data: ChallanCreate,
        created_by_user_id: int | None = None,
        entry_source: str | None = None,
    ):
        """Create new challan."""
        
        # Verify member exists
        member = db.query(Member).filter(Member.id == member_id).first()
        if not member:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Member not found",
            )
        
        # Validate challan data
        if challan_data.type == ChallanType.MONTHLY and not challan_data.month:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Month required for monthly challans",
            )
        
        if challan_data.type == ChallanType.CAMPAIGN and not challan_data.campaign_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Campaign ID required for campaign challans",
            )
        
        # Check if monthly challan already exists for this month
        if challan_data.type == ChallanType.MONTHLY:
            ChallanService._ensure_month_not_before_platform(challan_data.month)

            payable = ChallanService.get_payable_months(
                db,
                member_id,
                include_upcoming=True,
                from_month=challan_data.month,
            )
            if challan_data.month not in set(payable["all_months"]):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Selected month is not currently payable for this member",
                )

            from app.services.bulk_rules import monthly_amount_for, taken_months

            if taken_months(db, member_id, [challan_data.month]):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Challan already exists for this month",
                )
            amount = monthly_amount_for(member, challan_data.amount, entry_source, challan_data.month, db)
        else:
            amount = challan_data.amount

        new_challan = Challan(
            member_id=member_id,
            type=challan_data.type,
            month=challan_data.month,
            campaign_id=challan_data.campaign_id,
            amount=amount,
            payment_method=normalize_payment_method(challan_data.payment_method),
            created_by_user_id=created_by_user_id,
            entry_source=entry_source,
            entry_notes=clean_note(getattr(challan_data, "notes", None)),
        )
        from app.services.challan_numbers import next_number

        new_challan.challan_no = next_number(db)
        db.add(new_challan)
        db.commit()
        db.refresh(new_challan)
        
        # Add member_name before returning
        db.refresh(new_challan, ["member"])
        if new_challan.member:
            new_challan.member_name = new_challan.member.full_name
        else:
            new_challan.member_name = None
        
        return new_challan

    @staticmethod
    def create_multi_challans(
        db: Session,
        member_id: int,
        months: list[str],
        amount: float,
        proof_type: str = "individual",
        challan_type: ChallanType = ChallanType.MONTHLY,
        campaign_id: int | None = None,
        payment_method: str | None = None,
        notes: str | None = None,
        created_by_user_id: int | None = None,
        entry_source: str | None = None,
        same_number: bool = False,
    ) -> dict:
        """
        Create multiple challans with optional bulk proof routing.
        ``same_number``: one payment paid together later with one proof (one number for all).
        
        If proof_type == 'bulk', returns routing info for bulk challan flow.
        If proof_type == 'individual', creates individual challans immediately.
        """
        
        if not months or len(months) == 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="At least one month must be selected",
            )
        
        # Verify member exists
        member = db.query(Member).filter(Member.id == member_id).first()
        if not member:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Member not found",
            )
        
        # Validate proof_type
        if proof_type not in ["individual", "bulk"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="proof_type must be 'individual' or 'bulk'",
            )
        
        # Validate months are available and in correct format
        payable = ChallanService.get_payable_months(
            db,
            member_id,
            include_upcoming=True,
        )
        available_months = set(payable["all_months"])
        
        invalid_months = [m for m in months if m not in available_months]
        if invalid_months:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"The following months are not available for this member: {invalid_months}",
            )
        
        # Check for existing challans (paid, or waiting for review)
        from app.services.bulk_rules import monthly_amount_for, taken_months

        month_amounts: dict = {}
        if len(set(months)) != len(months):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Each month can be selected only once")
        if challan_type == ChallanType.MONTHLY:
            existing_months = taken_months(db, member_id, months)
            # each month at its own fee (fee history); an admin's own amount applies to all
            month_amounts = {m: monthly_amount_for(member, amount, entry_source, m, db) for m in months}
            amount = month_amounts[months[0]]
        else:
            existing_months = sorted({
                c.month for c in db.query(Challan).filter(
                    Challan.member_id == member_id,
                    Challan.type == challan_type,
                    Challan.month.in_(months),
                    Challan.status.in_([ChallanStatus.GENERATED, ChallanStatus.PENDING]),
                ).all()
            })
        if existing_months:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Challans already exist for months: {existing_months}",
            )
        
        # Route based on proof_type
        if proof_type == "bulk":
            # Return info for bulk challan flow (frontend will call /bulk-create endpoint)
            return {
                "workflow": "bulk",
                "message": f"Ready to create {len(months)} linked challans with shared proof",
                "member_id": member_id,
                "months": months,
                "amount_per_month": amount,
                "total_amount": round(sum(month_amounts.get(m, amount) for m in months), 2),
                "notes": notes,
                "next_step": "POST /challans/bulk-create with months, amount_per_month, and proof file",
            }
        else:
            # Create individual challans
            from app.services.challan_numbers import next_number

            shared_no = next_number(db) if same_number else None
            challan_ids = []
            for month in months:
                new_challan = Challan(
                    member_id=member_id,
                    type=challan_type,
                    month=month,
                    campaign_id=campaign_id,
                    amount=month_amounts.get(month, amount),
                    payment_method=normalize_payment_method(payment_method),
                    created_by_user_id=created_by_user_id,
                    entry_source=entry_source,
                    entry_notes=clean_note(notes),
                    challan_no=shared_no or next_number(db),
                )
                db.add(new_challan)
                db.flush()
                challan_ids.append(new_challan.id)
            
            db.commit()
            
            # Fetch created challans
            created_challans = db.query(Challan).filter(Challan.id.in_(challan_ids)).all()
            for challan in created_challans:
                db.refresh(challan, ["member"])
            
            return {
                "workflow": "individual",
                "message": f"Successfully created {len(challan_ids)} individual challans",
                "created_count": len(challan_ids),
                "challan_ids": challan_ids,
                "challan_numbers": [c.challan_no for c in sorted(created_challans, key=lambda c: c.id)],
                "same_number": bool(same_number),
                "member_id": member_id,
                "total_amount": round(sum(float(c.amount or 0) for c in created_challans), 2),
                # What was really saved, month by month: the member's pay screen shows these
                # (amount and months), never what the phone assumed.
                "items": [
                    {"id": c.id, "month": c.month, "amount": float(c.amount or 0), "challan_no": c.challan_no}
                    for c in sorted(created_challans, key=lambda c: c.month or "")
                ],
                "next_step": "Upload proof files for each challan individually",
            }

    @staticmethod
    def _normalize_import_status(raw_status: str | None) -> str:
        normalized_status = "generated"
        current = (raw_status or "generated").lower()
        if current in ("approved", "paid", "completed"):
            normalized_status = "approved"
        elif current in ("pending",):
            normalized_status = "pending"
        elif current in ("rejected", "failed"):
            normalized_status = "rejected"
        return normalized_status

    @staticmethod
    def import_challan_history_file(
        db: Session,
        file_bytes: bytes,
        filename: str,
        progress_callback=None,
    ) -> ChallanHistoryImportSummary:
        from app.services.member_service import MemberService

        rows = MemberService.read_tabular_rows(file_bytes, filename)

        total_rows = len(rows)
        challans_created = 0
        members_linked_existing = 0
        rows_skipped = 0
        errors: list[str] = []
        if progress_callback:
            progress_callback(5, total_rows, "Preparing challan history import")

        # Preload member/user lookup maps to avoid per-row database roundtrips.
        users = db.query(User).all()
        members = db.query(Member).all()
        member_by_code = {str(m.member_code).strip().upper(): m for m in members if m.member_code}
        member_by_user_id = {m.user_id: m for m in members}
        user_by_username = {str(u.username).strip().lower(): u for u in users if u.username}
        user_by_email = {str(u.email).strip().lower(): u for u in users if u.email}
        user_by_phone = {str(u.phone).strip(): u for u in users if u.phone}

        def resolve_member(member_code: str | None, username: str | None, phone: str | None, email: str | None):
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

        existing_monthly_keys = {
            (c.member_id, c.month, float(c.amount))
            for c in db.query(Challan.member_id, Challan.month, Challan.amount)
            .filter(Challan.type == ChallanType.MONTHLY)
            .all()
        }
        # One live payment per member per month (the database refuses a second one).
        live_months = {
            (c.member_id, c.month)
            for c in db.query(Challan.member_id, Challan.month)
            .filter(Challan.type == ChallanType.MONTHLY, Challan.status != ChallanStatus.REJECTED)
            .all()
        }

        for idx, raw_row in enumerate(rows, start=2):
            row = MemberService.normalized_row(raw_row)

            try:
                username = MemberService.normalize_contact(
                    MemberService.row_value(row, ["username", "user_name"])
                )
                member_code = MemberService.normalize_member_code(
                    MemberService.row_value(row, ["member_code", "member_id", "code"])
                )
                si_code = MemberService.si_to_member_code(
                    MemberService.row_value(row, ["si_no", "si", "serial_no"])
                )
                member_code = member_code or si_code

                phone = MemberService.normalize_contact(MemberService.row_value(row, ["phone", "mobile"]))
                email = MemberService.normalize_contact(MemberService.row_value(row, ["email", "email_address"]))
                member = resolve_member(member_code, username, phone, email)

                if not member:
                    rows_skipped += 1
                    errors.append(f"Row {idx}: member not found for identifier fields")
                    continue

                members_linked_existing += 1

                donation_month = MemberService.normalize_contact(
                    MemberService.row_value(row, ["month", "donation_month", "payment_month", "period"])
                )
                donation_month = MemberService.parse_month(donation_month)
                if not donation_month:
                    rows_skipped += 1
                    errors.append(f"Row {idx}: missing valid month for monthly challan")
                    continue

                if donation_month < ChallanService.PLATFORM_START_MONTH_STR:
                    rows_skipped += 1
                    errors.append(
                        f"Row {idx}: month {donation_month} is before {ChallanService.PLATFORM_START_MONTH_STR}"
                    )
                    continue

                donation_amount_raw = MemberService.row_value(row, ["amount", "donation_amount", "paid_amount"])
                if donation_amount_raw in (None, ""):
                    rows_skipped += 1
                    errors.append(f"Row {idx}: amount is required")
                    continue

                donation_amount = float(donation_amount_raw)
                payment_method = MemberService.normalize_contact(
                    MemberService.row_value(row, ["payment_method", "method"])
                )
                raw_status = MemberService.normalize_contact(
                    MemberService.row_value(row, ["status", "donation_status", "challan_status", "payment_status"])
                )
                normalized_status = ChallanService._normalize_import_status(raw_status)

                duplicate_key = (member.id, donation_month, float(donation_amount))
                if duplicate_key in existing_monthly_keys:
                    continue
                if (member.id, donation_month) in live_months and normalized_status != "rejected":
                    rows_skipped += 1
                    errors.append(f"Row {idx}: {member.member_code} already has a payment for {donation_month}")
                    continue

                challan = Challan(
                    member_id=member.id,
                    type=ChallanType.MONTHLY,
                    month=donation_month,
                    amount=donation_amount,
                    payment_method=payment_method,
                    status=normalized_status,
                    entry_source="import",
                )
                if normalized_status == "approved":
                    challan.approved_at = datetime.utcnow()
                db.add(challan)
                existing_monthly_keys.add(duplicate_key)
                if normalized_status != "rejected":
                    live_months.add((member.id, donation_month))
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
            progress_callback(100, total_rows, "Challan history import completed")

        return ChallanHistoryImportSummary(
            total_rows=total_rows,
            challans_created=challans_created,
            members_linked_existing=members_linked_existing,
            rows_skipped=rows_skipped,
            errors=errors[:50],
        )
    
    @staticmethod
    def upload_proof(db: Session, challan_id: int, file_content: bytes, filename: str,
                     uploaded_by: int | None = None):
        """Upload payment proof for challan (``uploaded_by``: who handed it in)."""
        
        challan = db.query(Challan).filter(Challan.id == challan_id).first()
        if not challan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Challan not found",
            )
        
        if challan.status not in [ChallanStatus.GENERATED, ChallanStatus.PENDING, ChallanStatus.REJECTED]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot upload proof for this challan status",
            )
        
        # Validate file
        validate_file(file_content, filename, max_size_mb=get_setting(db, "proof_max_upload_mb"))
        
        # Save privately, named by the payment number, and check the file was not used before
        from app.services import proof_service

        proof_path, sha = proof_service.store_proof(
            db, file_content, filename, user_id=None, name_hint=challan.challan_no or f"CH-{challan.id}",
        )
        proof_service.mark_challan(db, challan, sha, ref=proof_path)
        
        # Update challan
        challan.proof_path = proof_path
        challan.proof_uploaded_at = datetime.utcnow()
        challan.proof_uploaded_by_user_id = uploaded_by
        challan.status = ChallanStatus.PENDING
        challan.rejection_reason = None
        challan.approved_by_admin_id = None
        challan.approved_at = None
        
        db.commit()
        db.refresh(challan)
        
        # Add member_name before returning
        db.refresh(challan, ["member"])
        if challan.member:
            challan.member_name = challan.member.full_name
        else:
            challan.member_name = None
        
        return challan
    
    @staticmethod
    def approve_challan(db: Session, challan_id: int, approved_by_admin_id: int):
        """Approve challan."""
        
        challan = db.query(Challan).filter(Challan.id == challan_id).first()
        if not challan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Challan not found",
            )
        
        if challan.status != ChallanStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only pending challans can be approved",
            )
        
        challan.status = ChallanStatus.APPROVED
        challan.approved_by_admin_id = approved_by_admin_id
        challan.approved_at = datetime.utcnow()
        
        db.commit()
        db.refresh(challan)
        
        # Add member_name before returning
        db.refresh(challan, ["member"])
        if challan.member:
            challan.member_name = challan.member.full_name
        else:
            challan.member_name = None
        
        return challan
    
    @staticmethod
    def reject_challan(db: Session, challan_id: int, reject_data: ChallanReject, actor_id: int | None = None):
        """Reject challan."""
        
        challan = db.query(Challan).filter(Challan.id == challan_id).first()
        if not challan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Challan not found",
            )
        
        if challan.status not in (ChallanStatus.PENDING, ChallanStatus.APPROVED):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only pending or approved challans can be rejected",
            )
        
        if challan.status == ChallanStatus.APPROVED:
            challan.reversed_at = datetime.utcnow()
            challan.reversed_by_admin_id = actor_id
            challan.reversal_reason = reject_data.rejection_reason

        challan.status = ChallanStatus.REJECTED
        challan.rejection_reason = reject_data.rejection_reason
        challan.rejected_by_admin_id = actor_id
        challan.rejected_at = datetime.utcnow()
        challan.approved_by_admin_id = None
        challan.approved_at = None
        
        db.commit()
        db.refresh(challan)
        
        # Add member_name before returning
        db.refresh(challan, ["member"])
        if challan.member:
            challan.member_name = challan.member.full_name
        else:
            challan.member_name = None
        
        return challan

    @staticmethod
    def revert_challan(db: Session, challan_id: int, reason: str | None = None, actor_id: int | None = None):
        """Revert an approved or rejected challan back to pending."""

        challan = db.query(Challan).filter(Challan.id == challan_id).first()
        if not challan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Challan not found",
            )

        if challan.status not in (ChallanStatus.APPROVED, ChallanStatus.REJECTED):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only approved or rejected challans can be reverted",
            )

        if challan.status == ChallanStatus.APPROVED:
            challan.reversed_at = datetime.utcnow()
            challan.reversed_by_admin_id = actor_id
            challan.reversal_reason = reason

        challan.status = ChallanStatus.PENDING
        challan.approved_by_admin_id = None
        challan.approved_at = None
        challan.rejection_reason = None

        db.commit()
        db.refresh(challan)

        db.refresh(challan, ["member"])
        if challan.member:
            challan.member_name = challan.member.full_name
        else:
            challan.member_name = None

        return challan

    @staticmethod
    def update_challan(db: Session, challan_id: int, update_data: ChallanUpdate):
        """Update mutable challan fields."""
        challan = db.query(Challan).filter(Challan.id == challan_id).first()
        if not challan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Challan not found",
            )

        if challan.status == ChallanStatus.APPROVED:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Approved challans cannot be edited",
            )

        changes = update_data.dict(exclude_unset=True)

        if challan.type == ChallanType.MONTHLY and "month" in changes:
            requested_month = changes.get("month")
            payable = ChallanService.get_payable_months(
                db,
                member_id=challan.member_id,
                include_upcoming=True,
                from_month=requested_month,
            )
            if requested_month not in set(payable["all_months"]):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Selected month is not currently payable for this member",
                )

            duplicate = db.query(Challan).filter(
                Challan.id != challan_id,
                Challan.member_id == challan.member_id,
                Challan.type == ChallanType.MONTHLY,
                Challan.month == requested_month,
                Challan.status != ChallanStatus.REJECTED,
            ).first()
            if duplicate:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Another challan already exists for this month",
                )

        if "payment_method" in changes:
            changes["payment_method"] = normalize_payment_method(changes["payment_method"])

        for key, value in changes.items():
            setattr(challan, key, value)

        db.commit()
        db.refresh(challan)
        
        # Add member_name before returning
        db.refresh(challan, ["member"])
        if challan.member:
            challan.member_name = challan.member.full_name
        else:
            challan.member_name = None
        
        return challan

    @staticmethod
    def delete_challan(db: Session, challan_id: int):
        """Delete challan only before approval; keep bulk group metadata in sync."""
        challan = db.query(Challan).filter(Challan.id == challan_id).first()
        if not challan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Challan not found",
            )

        if challan.status == ChallanStatus.APPROVED:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Approved challans cannot be deleted",
            )
        # A payment that was approved once and then moved back stays on record for good: it can
        # be rejected with a reason, never deleted.
        if challan.reversed_at is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This payment was approved before, so it stays on record. Reject it with a reason instead.",
            )

        bulk_group_id = challan.bulk_group_id
        challan_month = challan.month
        challan_amount = float(challan.amount or 0)

        if bulk_group_id:
            bulk_group = db.query(BulkChallanGroup).filter(
                BulkChallanGroup.bulk_group_id == bulk_group_id
            ).first()
            if bulk_group:
                try:
                    challan_ids = json.loads(bulk_group.challan_ids_list or "[]")
                    if not isinstance(challan_ids, list):
                        challan_ids = []
                except Exception:
                    challan_ids = []

                try:
                    months = json.loads(bulk_group.months_list or "[]")
                    if not isinstance(months, list):
                        months = []
                except Exception:
                    months = []

                challan_ids = [cid for cid in challan_ids if int(cid) != int(challan_id)]
                if challan_month:
                    removed = False
                    new_months = []
                    for m in months:
                        if not removed and m == challan_month:
                            removed = True
                            continue
                        new_months.append(m)
                    months = new_months

                if not challan_ids:
                    db.delete(bulk_group)
                else:
                    bulk_group.challan_ids_list = json.dumps(challan_ids)
                    bulk_group.months_list = json.dumps(months)
                    bulk_group.total_amount = max(0.0, float(bulk_group.total_amount or 0) - challan_amount)

        db.delete(challan)
        db.commit()

        return {"deleted_id": challan_id, "message": "Challan deleted successfully"}
    
    @staticmethod
    def get_challan(db: Session, challan_id: int):
        """Get challan by ID."""
        challan = db.query(Challan).filter(Challan.id == challan_id).first()
        
        if not challan:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Challan not found",
            )
        
        return challan
    
    @staticmethod
    def get_member_challans(
        db: Session,
        member_id: int,
        skip: int = 0,
        limit: int = 100,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ):
        """Get all challans for a member."""
        query = db.query(Challan).filter(Challan.member_id == member_id)
        query = query.filter(ChallanService._monthly_visibility_filter())
        
        # Eagerly load member relationship
        from sqlalchemy.orm import joinedload
        query = query.options(joinedload(Challan.member))
        
        sort_column = ChallanService.SORTABLE_COLUMNS.get(sort_by, Challan.created_at)
        query = query.order_by(sort_column.desc() if sort_order == "desc" else sort_column.asc())
        
        items = query.offset(skip).limit(limit).all()
        
        # Add member_name to each challan
        for challan in items:
            if challan.member:
                challan.member_name = challan.member.full_name
            else:
                challan.member_name = None
        
        return items
    
    @staticmethod
    def get_all_challans(
        db: Session,
        skip: int = 0,
        limit: int = 100,
        # ── existing param (kept for backward compat) ──────────────────────
        status_filter: str = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        # ── new filter params sent by the frontend ─────────────────────────
        search: str = None,
        member_id: int = None,
        created_by: str = None,
        has_proof: bool = None,
        submitted: bool = None,
    ):
        """Get all challans with optional server-side filtering.

        Frontend sends these query-string params:
          status      → maps to status_filter
          search      → ILIKE on challan_number + member_name (via Member join)
          member_id   → scope to a single member (non-admin users)
          created_by  → scope by creator email (fallback when member_id unknown)
          has_proof   → true = proof_uploaded_at IS NOT NULL
        """
        query = db.query(Challan)
        query = query.filter(ChallanService._monthly_visibility_filter())
        member_joined = False
        user_joined = False

        def ensure_member_join(q):
            nonlocal member_joined
            if not member_joined:
                q = q.outerjoin(Member, Challan.member_id == Member.id)
                member_joined = True
            return q

        def ensure_user_join(q):
            nonlocal user_joined
            q = ensure_member_join(q)
            if not user_joined:
                q = q.outerjoin(User, Member.user_id == User.id)
                user_joined = True
            return q

        # ── status ──────────────────────────────────────────────────────────
        # Accept both the legacy `status_filter` kwarg and a bare `status`
        # string — the router may pass either depending on how it reads params.
        if status_filter:
            query = query.filter(Challan.status == status_filter)

        # ── has_proof ────────────────────────────────────────────────────────
        # Frontend sends has_proof=true for the "Proof Uploaded" tab.
        # URLSearchParams serialises booleans as the strings "true"/"false",
        # so we normalise here just in case the router passes a string.
        if has_proof is not None:
            # Coerce string → bool in case FastAPI didn't auto-convert
            _has_proof = has_proof if isinstance(has_proof, bool) else str(has_proof).lower() == "true"
            if _has_proof:
                query = query.filter(Challan.proof_uploaded_at.isnot(None))
            else:
                query = query.filter(Challan.proof_uploaded_at.is_(None))

        # ── submitted ────────────────────────────────────────────────────────
        # true = something was handed in (proof, bulk payment or admin-recorded);
        # false = "not paid yet" (e.g. months the 2026-04 import marked pending).
        if submitted is not None:
            from app.services.challan_state import submitted_clause
            query = query.filter(submitted_clause() if submitted else ~submitted_clause())

        # ── member_id scoping ────────────────────────────────────────────────
        if member_id is not None:
            query = query.filter(Challan.member_id == member_id)

        # ── created_by scoping (email fallback for non-members) ──────────────
        if created_by:
            term = f"%{created_by.strip()}%"
            query = ensure_user_join(query)
            query = query.filter(
                or_(
                    User.email.ilike(term),
                    User.username.ilike(term),
                )
            )

        # ── search ───────────────────────────────────────────────────────────
        # Searches challan_number directly on the Challan table.
        # Also searches member full_name via a JOIN on the Member table.
        if search:
            term = f"%{search.strip()}%"
            query = ensure_user_join(query)
            query = query.filter(
                or_(
                    cast(Challan.id, String).ilike(term),
                    Challan.challan_no.ilike(term),
                    Challan.month.ilike(term),
                    Member.member_code.ilike(term),
                    User.username.ilike(term),
                    User.email.ilike(term),
                )
            )

        total = query.order_by(None).count()

        # ── sorting ──────────────────────────────────────────────────────────
        sort_column = ChallanService.SORTABLE_COLUMNS.get(sort_by, Challan.created_at)
        query = query.order_by(
            sort_column.desc() if sort_order == "desc" else sort_column.asc()
        )

        # ── ensure member is joined for member_name ──────────────────────────
        query = ensure_member_join(query)

        items = query.offset(skip).limit(limit).all()
        
        # ── add member_name to each challan ──────────────────────────────────
        for challan in items:
            if challan.member:
                # Member.full_name returns user.username if user exists
                challan.member_name = challan.member.full_name
            else:
                challan.member_name = None

        return {
            "items": items,
            "total": int(total),
            "skip": int(skip),
            "limit": int(limit),
        }

    @staticmethod
    def get_challan_summary(
        db: Session,
        month: str | None = None,
        member_id: int | None = None,
    ) -> dict:
        base_query = db.query(Challan)
        base_query = base_query.filter(ChallanService._monthly_visibility_filter())
        if member_id is not None:
            base_query = base_query.filter(Challan.member_id == member_id)

        total_challans, approved_count, pending_count = base_query.with_entities(
            func.coalesce(func.sum(case((Challan.id.isnot(None), 1), else_=0)), 0),
            func.coalesce(func.sum(case((Challan.status == ChallanStatus.APPROVED, 1), else_=0)), 0),
            func.coalesce(func.sum(case((Challan.status == ChallanStatus.PENDING, 1), else_=0)), 0),
        ).one()

        total_collected = base_query.filter(
            Challan.status == ChallanStatus.APPROVED
        ).with_entities(func.coalesce(func.sum(Challan.amount), 0.0)).scalar() or 0.0

        monthly_query = base_query.filter(Challan.status == ChallanStatus.APPROVED)
        # Default to the current calendar month when no month is specified so that
        # monthly_collection always reflects monthly (not campaign) payments.
        target_month = month or current_month_business()
        monthly_query = monthly_query.filter(
            Challan.type == ChallanType.MONTHLY,
            Challan.month == target_month,
        )

        monthly_collection = monthly_query.with_entities(
            func.coalesce(func.sum(Challan.amount), 0.0)
        ).scalar() or 0.0

        return {
            "total_challans": int(total_challans),
            "approved_count": int(approved_count),
            "pending_count": int(pending_count),
            "total_collected": float(total_collected),
            "monthly_collection": float(monthly_collection),
        }

    @staticmethod
    def get_outstanding_receivables(
        db: Session,
        skip: int = 0,
        limit: int = 100,
        member_id: int | None = None,
    ) -> dict:
        explicit_query = db.query(Challan).filter(
            func.lower(cast(Challan.status, String)).in_([
                ChallanStatus.PENDING.value,
                ChallanStatus.GENERATED.value,
            ])
        )
        explicit_query = explicit_query.filter(ChallanService._monthly_visibility_filter())
        if member_id is not None:
            explicit_query = explicit_query.filter(Challan.member_id == member_id)

        explicit_items = explicit_query.options(joinedload(Challan.member)).all()
        for challan in explicit_items:
            challan.member_name = challan.member.full_name if challan.member else None

        due_members_query = db.query(Member).join(User, User.id == Member.user_id).filter(
            Member.status == "active",
            User.is_active == True,
            Member.monthly_amount > 0,
        )
        if member_id is not None:
            due_members_query = due_members_query.filter(Member.id == member_id)

        inferred_items = []
        today = today_business().replace(day=1)
        from app.services.fee_history import FeeBook

        due_members = due_members_query.all()
        fee_book = FeeBook(db, due_members)
        for member in due_members:
            payable = ChallanService.get_payable_months(db, member.id)
            for month in payable["all_months"]:
                month_start = ChallanService._parse_month_start(month)
                inferred_items.append({
                    "id": -((member.id * 100000) + (month_start.year * 12) + month_start.month),
                    "member_id": member.id,
                    "member_name": member.full_name or (member.user.full_name if member.user else None) or (member.user.username if member.user else None),
                    "type": ChallanType.MONTHLY,
                    "month": month,
                    "campaign_id": None,
                    "amount": fee_book.fee(member, month),
                    "payment_method": None,
                    "proof_path": None,
                    "status": ChallanStatus.GENERATED,
                    "rejection_reason": None,
                    "bulk_group_id": None,
                    "created_at": datetime.combine(month_start, datetime.min.time()),
                    "proof_uploaded_at": None,
                    "approved_at": None,
                    "updated_at": datetime.utcnow(),
                    "is_inferred_due": True,
                })

        combined_items = [*explicit_items, *inferred_items]
        combined_items.sort(
            key=lambda item: (
                item["month"] if isinstance(item, dict) else (item.month or ""),
                item["id"] if isinstance(item, dict) else item.id,
            ),
            reverse=True,
        )
        total = len(combined_items)
        total_amount = sum(
            float(item["amount"] if isinstance(item, dict) else item.amount)
            for item in combined_items
        )
        items = combined_items[skip:skip + limit]

        return {
            "items": items,
            "total": int(total),
            "total_amount": float(total_amount),
            "skip": int(skip),
            "limit": int(limit),
        }

    @staticmethod
    def get_collection_stats(
        db: Session,
        member_id: int | None = None,
    ) -> dict:
        """Aggregate approved-challan amounts by time period."""
        from datetime import timedelta

        # Period boundaries are business-time midnights, converted to naive UTC
        # to compare against the UTC-stored timestamps.
        now = now_business()
        today_start_local = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start_local = today_start_local - timedelta(days=today_start_local.weekday())
        today_start = business_to_naive_utc(today_start_local)
        week_start = business_to_naive_utc(week_start_local)
        month_start = business_to_naive_utc(today_start_local.replace(day=1))
        year_start = business_to_naive_utc(today_start_local.replace(month=1, day=1))

        base = db.query(Challan).filter(Challan.status == ChallanStatus.APPROVED)
        base = base.filter(ChallanService._monthly_visibility_filter())
        if member_id is not None:
            base = base.filter(Challan.member_id == member_id)

        # Use approved_at when available, fall back to created_at
        effective_date = func.coalesce(Challan.approved_at, Challan.created_at)

        all_time = base.with_entities(
            func.coalesce(func.sum(Challan.amount), 0.0)
        ).scalar() or 0.0

        this_year = base.filter(effective_date >= year_start).with_entities(
            func.coalesce(func.sum(Challan.amount), 0.0)
        ).scalar() or 0.0

        this_month = base.filter(effective_date >= month_start).with_entities(
            func.coalesce(func.sum(Challan.amount), 0.0)
        ).scalar() or 0.0

        this_week = base.filter(effective_date >= week_start).with_entities(
            func.coalesce(func.sum(Challan.amount), 0.0)
        ).scalar() or 0.0

        today = base.filter(effective_date >= today_start).with_entities(
            func.coalesce(func.sum(Challan.amount), 0.0)
        ).scalar() or 0.0

        return {
            "today": float(today),
            "this_week": float(this_week),
            "this_month": float(this_month),
            "this_year": float(this_year),
            "all_time": float(all_time),
        }