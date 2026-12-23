from fastapi import APIRouter, Depends, status, HTTPException, Query, UploadFile, File
from sqlalchemy.orm import Session
from app.database import get_db, SessionLocal
from app.schemas import MemberResponse, MemberUpdate, MemberLocationUpdate, MemberCreate, MemberImportSummary, MemberSummaryResponse, MemberCommunityView, ImportJobCreateResponse, ImportJobStatusResponse
from app.models.models import Member as MemberModel
from app.services import MemberService
from app.services.import_job_service import ImportJobService
from app.utils import get_current_user, get_current_admin, get_current_staff, get_current_superadmin, log_audit
from typing import List
from pydantic import BaseModel

router = APIRouter(prefix="/members", tags=["Members"])


def _is_admin(current_user: dict) -> bool:
    """Admins and executives may look at every member (only admins change them)."""
    return current_user.get("role") in ["admin", "superadmin", "executive"]


@router.get("/summary", response_model=MemberSummaryResponse)
def get_members_summary(
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get aggregate member counts for dashboard cards (accessible to all authenticated users)."""
    return MemberService.get_members_summary(db)


@router.get("/community", response_model=List[MemberCommunityView])
def get_community_directory(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=300, ge=1, le=500),
    search: str | None = Query(default=None),
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Member directory for every signed-in user. Members get names and join dates only (and
    search by name); staff also get member IDs and status."""
    staff = _is_admin(_current_user)  # admin, superadmin or executive
    query = db.query(MemberModel)
    if search:
        like = f"%{search}%"
        match = MemberModel.full_name.ilike(like)
        query = query.filter(match | MemberModel.member_code.ilike(like) if staff else match)
    records = query.order_by(MemberModel.full_name).offset(skip).limit(limit).all()
    if staff:
        return records
    return [MemberCommunityView(id=m.id, full_name=m.full_name, join_date=m.join_date) for m in records]


@router.get("/")
def get_members(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=500),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),   # <-- ADD THIS
    sort_by: str = Query(default="full_name"),
    sort_order: str = Query(default="asc"),
    country: str | None = Query(default=None, description="ISO code where the member lives, or 'none'"),
    phone_code: str | None = Query(default=None, description="Phone country code, e.g. 971 or +971, or 'other'"),
    phone: str | None = Query(default=None, description="Digits of the phone or WhatsApp number"),
    registered: str | None = Query(default=None, description="yes = has an account, no = not registered yet"),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get members:
    - Admin: all members
    - Member: only their own profile (as list)
    """
    if _is_admin(current_user):
        return MemberService.get_all_members(
            db=db,
            skip=skip,
            limit=limit,
            search=search,
            status=status,
            sort_by=sort_by,
            sort_order=sort_order,
            country=country,
            phone_code=phone_code,
            phone=phone,
            registered=registered,
        )
    else:
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if not member:
            raise HTTPException(status_code=404, detail="Member profile not found")
        return [member]


@router.get("/me", response_model=MemberResponse)
def get_my_profile(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get current user's member profile."""
    member = MemberService.get_member_for_user(db, current_user["user_id"])
    return member


@router.put("/me/location", response_model=MemberResponse)
def update_my_location(
    payload: MemberLocationUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Set the signed-in member's country and city. Both are required for every member."""
    if not payload.country:
        raise HTTPException(status_code=400, detail="Please choose the country you live in.")
    if not payload.city:
        raise HTTPException(status_code=400, detail="Please enter your city.")
    member = MemberService.update_my_location(db, current_user["user_id"], payload.country, payload.city)
    log_audit(
        db,
        user_id=current_user.get("user_id"),
        action="member_location_update",
        entity_type="Member",
        entity_id=member.id,
        new_values={"country": member.country, "city": member.city},
        auto_commit=True,
    )
    return member


class DateOfBirthIn(BaseModel):
    date_of_birth: str
    reason: str = ""


@router.put("/me/date-of-birth", response_model=MemberResponse)
def set_my_date_of_birth(
    payload: DateOfBirthIn,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The signed-in member's date of birth, once. After that only an admin can change it
    (with a reason, logged)."""
    from app.utils.birth import check_dob

    member = MemberService.get_member_for_user(db, current_user["user_id"])
    if member.date_of_birth is not None:
        raise HTTPException(status_code=409, detail="Your date of birth is already saved. Ask an admin if it is wrong.")
    member.date_of_birth = check_dob(payload.date_of_birth)
    if member.date_of_birth is None:
        raise HTTPException(status_code=400, detail="Please enter your date of birth.")
    log_audit(db, user_id=current_user.get("user_id"), action="member_dob_set", entity_type="Member",
              entity_id=member.id, new_values={"date_of_birth": member.date_of_birth.isoformat()}, auto_commit=False)
    db.commit()
    db.refresh(member)
    return member


@router.put("/{member_id}/date-of-birth", response_model=MemberResponse)
def set_member_date_of_birth(
    member_id: int,
    payload: DateOfBirthIn,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Admins: enter or correct a member's date of birth. Correcting one already saved needs a
    reason; not for your own record once saved (another admin does it). Old and new are logged."""
    from app.utils.birth import check_dob
    from app.utils.permissions import is_own_member_record

    member = MemberService.get_member(db, member_id)
    new = check_dob(payload.date_of_birth)
    if new is None:
        raise HTTPException(status_code=400, detail="Please enter the date of birth.")
    old = member.date_of_birth
    reason = (payload.reason or "").strip()
    if old is not None:
        if is_own_member_record(db, current_user, member_id):
            raise HTTPException(status_code=403, detail="You cannot change your own date of birth. Another admin must do this.")
        if len(reason) < 3:
            raise HTTPException(status_code=400, detail="Please give a reason for changing the date of birth.")
        if old == new:
            return member
    member.date_of_birth = new
    log_audit(db, user_id=current_user.get("user_id"), action="member_dob_change" if old else "member_dob_set",
              entity_type="Member", entity_id=member.id,
              old_values={"date_of_birth": old.isoformat() if old else None},
              new_values={"date_of_birth": new.isoformat(), "reason": reason or None}, auto_commit=False)
    db.commit()
    db.refresh(member)
    return member


@router.get("/stats/countries")
def get_country_breakdown(
    _current_user: dict = Depends(get_current_staff),
    db: Session = Depends(get_db),
):
    """Member counts per country they live in (admins and superadmins)."""
    return MemberService.get_country_breakdown(db)


@router.get("/code/{member_code}", response_model=MemberResponse)
def get_member_by_code(
    member_code: str,
    current_user: dict = Depends(get_current_staff),
    db: Session = Depends(get_db),
):
    """Get member details by member code (Admin only)."""
    _ = current_user
    member = MemberService.get_member_by_code(db, member_code)
    return member


@router.post("/", response_model=MemberResponse, status_code=status.HTTP_201_CREATED)
def create_member(
    payload: MemberCreate,
    _current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Create member profile (Admin or Superadmin). Members may be offline (no app login)."""
    member = MemberService.create_member(db, payload)
    log_audit(
        db,
        user_id=_current_user.get("user_id"),
        action="member_create",
        entity_type="Member",
        entity_id=member.id,
        new_values={
            "member_code": member.member_code,
            "status": member.status,
            "created_by_user_id": _current_user.get("user_id"),
            "created_by_role": _current_user.get("role"),
            "offline": not payload.user_id and not payload.email,
        },
        auto_commit=True,
    )
    return member


@router.post("/import", response_model=MemberImportSummary, status_code=status.HTTP_201_CREATED)
def import_members(
    file: UploadFile = File(...),
    include_donations: bool = Query(default=True),
    current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """
    Import members from CSV/XLSX (Superadmin only).

    Supported member columns:
    - member_code/member_id/code/si_no, full_name/name/member_name, username,
      phone/mobile, email, address/location/notes, monthly_amount, join_date/join_year, status

    Optional donation columns (when include_donations=true):
    - type, month/donation_month/payment_month/period,
      amount/donation_amount/paid_amount, payment_method, donation_status,
      suggested_campaign_name
    """
    content = file.file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    result = MemberService.import_members_file(
        db=db,
        file_bytes=content,
        filename=file.filename or "import.csv",
        include_donations=include_donations,
        imported_by_user_id=current_user.get("user_id"),
    )
    log_audit(
        db,
        user_id=current_user.get("user_id"),
        action="members_import",
        entity_type="Member",
        new_values={"filename": file.filename, "members_created": result.members_created, "rows_skipped": result.rows_skipped},
        auto_commit=True,
    )
    return result


@router.post("/import/jobs", response_model=ImportJobCreateResponse, status_code=status.HTTP_202_ACCEPTED)
def import_members_async(
    file: UploadFile = File(...),
    include_donations: bool = Query(default=True),
    current_user: dict = Depends(get_current_superadmin),
):
    content = file.file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    filename = file.filename or "import.csv"
    job_id = ImportJobService.create_job(job_type="members_import", filename=filename)
    imported_by_user_id = current_user.get("user_id")

    def _runner():
        db_bg = SessionLocal()
        try:
            summary = MemberService.import_members_file(
                db=db_bg,
                file_bytes=content,
                filename=filename,
                include_donations=include_donations,
                imported_by_user_id=imported_by_user_id,
                progress_callback=lambda progress, _total, message: ImportJobService.update_progress(
                    job_id,
                    progress=progress,
                    message=message,
                ),
            )
            if hasattr(summary, "model_dump"):
                return summary.model_dump()
            return summary.dict()
        finally:
            db_bg.close()

    ImportJobService.run_in_thread(job_id=job_id, runner=_runner)
    return ImportJobCreateResponse(job_id=job_id, status="queued", message="Member import job queued")


@router.get("/import/jobs/{job_id}", response_model=ImportJobStatusResponse)
def get_member_import_job_status(
    job_id: str,
    _current_user: dict = Depends(get_current_superadmin),
):
    job = ImportJobService.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Import job not found")
    return ImportJobStatusResponse(**job)


@router.get("/{member_id}/sign-in-locations")
def get_member_sign_in_locations(
    member_id: int,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Admins and superadmins: the member's last places they signed in from (approximate),
    next to where they say they live. Each look is logged."""
    from app.services import sign_in_places

    member = MemberService.get_member(db, member_id)
    log_audit(db, user_id=current_user.get("user_id"), action="sign_in_locations_viewed", entity_type="Member",
              entity_id=member.id, old_values=None, new_values=None)
    db.commit()
    return sign_in_places.member_places(db, member)


@router.get("/{member_id}/fees")
def get_member_fee_history(
    member_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The member's monthly fee over time (each fee applies from its month on): admins and
    executives for any member, a member for their own (who changed it shows as "the committee")."""
    from app.services.fee_history import history, upcoming
    from app.utils import is_staff

    member = MemberService.get_member(db, member_id)
    staff = is_staff(current_user)
    if not staff and member.user_id != current_user.get("user_id"):
        raise HTTPException(status_code=403, detail="You are not allowed to see this member's fee.")
    return {"member_id": member.id, "current_fee": float(member.monthly_amount or 0),
            "upcoming": upcoming(db, member), "history": history(db, member, for_member=not staff)}


@router.get("/card-check/{token}")
def check_member_card(token: str, db: Session = Depends(get_db)):
    """Public (behind the card's QR code): is this member card genuine, and is the member
    active today? Shows only what is printed on the card."""
    from app.services import member_card

    return member_card.public_view(db, token)


@router.get("/{member_id}/card")
def get_member_card(
    member_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The member ID card details: a member for their own card, admins and executives for any
    member (to make the card for someone who cannot)."""
    from app.services import member_card
    from app.utils import is_staff

    member = MemberService.get_member(db, member_id)
    if not is_staff(current_user) and member.user_id != current_user.get("user_id"):
        raise HTTPException(status_code=403, detail="You can only see your own member card.")
    return member_card.card_for(db, member)


class FeeChangeFromMonth(BaseModel):
    amount: float
    effective_from: str
    reason: str
    dry_run: bool = False


@router.post("/{member_id}/fee-change")
def change_member_fee_from_month(
    member_id: int,
    payload: FeeChangeFromMonth,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Admins: set the member's monthly fee from a chosen month (dry_run = preview only).
    Months not paid yet from that month on take the new fee; paid or sent months keep theirs.
    Logged, kept in the fee history (members see it) and the member is notified."""
    from app.services import fee_history
    from app.services.notification_service import NotificationService
    from app.utils.permissions import is_own_member_record
    from app.models.models import User

    member = MemberService.get_member(db, member_id)
    if is_own_member_record(db, current_user, member.id):
        raise HTTPException(status_code=403, detail="You cannot change your own fee. Another admin must do this.")
    result = fee_history.change_from_month(db, member, payload.amount, payload.effective_from, payload.reason,
                                           actor_id=current_user.get("user_id"), dry_run=payload.dry_run)
    if payload.dry_run:
        db.rollback()
        return result
    log_audit(db, user_id=current_user.get("user_id"), action="member_fee_change_from_month", entity_type="Member",
              entity_id=member.id,
              old_values={"fee_at_month": result["old_fee_at_month"], "fee_before": result["fee_before"]},
              new_values={"amount": result["amount"], "effective_from": result["effective_from"],
                          "reason": payload.reason.strip(), "replaced": result["replaced"],
                          "unpaid_repriced": [{k: r[k] for k in ("number", "month", "from", "to")}
                                              for r in result["unpaid_repriced"]],
                          "paid_months_kept": result["paid_months_kept"]})
    db.commit()
    user = db.query(User).filter(User.id == member.user_id).first() if member.user_id else None
    if user is not None:
        y, m = result["effective_from"].split("-")
        months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        text = (f"The committee set your monthly fee to ₹{result['amount']:,.0f} from {months[int(m) - 1]} {y} "
                f"(was ₹{result['old_fee_at_month']:,.0f}). Reason: {payload.reason.strip()}")
        if result["unpaid_repriced"]:
            text += f" {len(result['unpaid_repriced'])} month(s) not paid yet now show the new fee."
        try:
            NotificationService._send_status_notification(
                db, user.id, "Monthly fee changed", text, "info",
                category="requests", link_url="/Profile", entity_type="member", entity_id=member.id,
            )
        except Exception:  # the change is saved; a failed notification must not undo it
            pass
    fee_history.tell_admins(db, member, result["old_fee_at_month"], result["amount"], result["effective_from"],
                            actor_id=current_user.get("user_id"), reason=payload.reason)
    return result


@router.get("/{member_id}", response_model=MemberResponse)
def get_member(
    member_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    member = MemberService.get_member(db, member_id)

    if not _is_admin(current_user) and member.user_id != current_user["user_id"]:
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to access this profile",
        )

    return member


@router.put("/{member_id}", response_model=MemberResponse)
def update_member(
    member_id: int,
    update_data: MemberUpdate,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Update member information (Admin only)."""
    _ = current_user
    member = MemberService.update_member(db, member_id, update_data, actor_user_id=current_user.get("user_id"))
    log_audit(
        db,
        user_id=current_user.get("user_id"),
        action="member_update",
        entity_type="Member",
        entity_id=member_id,
        new_values=update_data.dict(exclude_unset=True),
        auto_commit=True,
    )
    return member


@router.delete("/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_member(
    member_id: int,
    _current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Delete member profile (Admin only)."""
    member = MemberService.get_member(db, member_id)
    log_audit(
        db,
        user_id=_current_user.get("user_id"),
        action="member_delete",
        entity_type="Member",
        entity_id=member_id,
        old_values={"member_code": member.member_code},
    )
    MemberService.delete_member(db, member_id)