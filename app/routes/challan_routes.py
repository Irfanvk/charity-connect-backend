from fastapi import HTTPException
from app.models.models import ChallanStatus
from fastapi import APIRouter, Depends, status as http_status, UploadFile, File, Form, Query
from sqlalchemy.orm import Session
from app.database import get_db, SessionLocal
from app.schemas import ChallanCreate, ChallanResponse, ChallanApprove, ChallanReject, ChallanRevert, ChallanUpdate, ChallanHistoryImportSummary, ChallanSummaryResponse, ChallanListResponse, OutstandingReceivablesResponse, ChallanPayableMonthsResponse, ImportJobCreateResponse, ImportJobStatusResponse, CollectionStatsResponse, MultiChallanCreate
from app.services import ChallanService, MemberService
from app.services.notification_service import NotificationService
from app.services.import_job_service import ImportJobService
from app.utils import get_current_user, get_current_admin, get_current_staff, get_current_superadmin, is_staff, log_audit
from app.utils.permissions import assert_not_self, assert_different_actor, assert_can_verify_entry, is_own_member_record, require_reason
from app.services.settings_service import get_setting
from typing import List, Optional
from pydantic import BaseModel
from app.services import admin_payment_service

router = APIRouter(prefix="/challans", tags=["Challans"])


def _assert_creator_for_pending_admin_entry(current_user: dict, challan, action: str) -> None:
    """Only the admin who entered a still-pending admin-recorded payment may edit or delete it."""
    if getattr(challan, "entry_source", None) != "admin":
        return
    if str(getattr(challan.status, "value", challan.status)).lower() not in ("pending", "generated"):
        return
    if challan.created_by_user_id != current_user.get("user_id"):
        raise HTTPException(
            status_code=403,
            detail=f"Only the admin who recorded this payment can {action} it while it is pending.",
        )


def _not_part_of_bulk(db: Session, challan, action: str) -> None:
    """A month of a bulk (several months, one proof) payment is approved, rejected or moved back
    as a whole, from its bulk payment; doing one month alone leaves the group behind (no
    receipt, "Approve all" still offered)."""
    if not getattr(challan, "bulk_group_id", None):
        return
    from app.models.models import BulkChallanGroup

    group = db.query(BulkChallanGroup).filter(BulkChallanGroup.bulk_group_id == challan.bulk_group_id).first()
    if group is None:
        return  # an old group that no longer exists: the month stands alone
    number = group.challan_no or group.bulk_group_id
    raise HTTPException(status_code=400, detail=(
        f"This month is part of payment {number} (bulk {group.bulk_group_id}, several months with one proof). "
        f"Please {action} the whole payment from its bulk payment details."))


def _is_admin(current_user: dict) -> bool:
    """Admin or superadmin: may edit and approve."""
    return current_user.get("role") in ["admin", "superadmin"]


def _is_staff(current_user: dict) -> bool:
    """Admin, superadmin or executive: may see every member's payments and help members
    (create payments, upload proof). Executives never approve, reject or edit amounts."""
    return is_staff(current_user)


@router.get("/summary", response_model=ChallanSummaryResponse)
def get_challan_summary(
    month: Optional[str] = Query(default=None),
    member_id: Optional[int] = Query(default=None),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get aggregate challan metrics for dashboard cards."""
    summary_member_id = member_id
    if not _is_staff(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if not member:
            raise HTTPException(status_code=404, detail="Member not found")
        summary_member_id = member.id

    return ChallanService.get_challan_summary(db, month=month, member_id=summary_member_id)


@router.get("/outstanding", response_model=OutstandingReceivablesResponse)
def get_outstanding_receivables(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return aggregate unpaid challans with a paginated drill-down list."""
    member_id = None
    if not _is_staff(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if not member:
            raise HTTPException(status_code=404, detail="Member not found")
        member_id = member.id

    return ChallanService.get_outstanding_receivables(
        db, skip=skip, limit=limit, member_id=member_id
    )


@router.get("/collection-stats", response_model=CollectionStatsResponse)
def get_collection_stats(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Aggregated collection amounts by period: today, this week, this month, this year, all-time.
    Members are scoped to their own challans; admins see org-wide totals.
    """
    stats_member_id = None
    if not _is_staff(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if not member:
            raise HTTPException(status_code=404, detail="Member not found")
        stats_member_id = member.id

    return ChallanService.get_collection_stats(db, member_id=stats_member_id)


@router.get("/community-stats", response_model=CollectionStatsResponse)
def get_community_collection_stats(
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Org-wide collection totals by period for the community/transparency page.
    Accessible to all authenticated users.
    """
    return ChallanService.get_collection_stats(db, member_id=None)


@router.get("/community-passbook")
def get_community_passbook(
    year: Optional[int] = Query(default=None, ge=2000, le=2100),
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Group passbook for one year: money in and spent per month, opening and closing balance."""
    from app.services import community_service
    return community_service.passbook(db, year)


@router.get("/community-paid-this-month")
def get_community_paid_this_month(
    _current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Counts only: how many monthly members have paid this month (no names)."""
    from app.services import community_service
    return community_service.paid_this_month(db)


@router.post("/import/history", response_model=ChallanHistoryImportSummary, status_code=http_status.HTTP_201_CREATED)
def import_challan_history(
    file: UploadFile = File(...),
    _current_user: dict = Depends(get_current_superadmin),
    db: Session = Depends(get_db),
):
    """
    Import historical monthly challans from CSV/XLSX (Superadmin only).

    Supported columns include:
    - username/member_code/si_no (member match)
    - month/period
    - amount
    - status
    - payment_method
    """
    content = file.file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    result = ChallanService.import_challan_history_file(
        db=db,
        file_bytes=content,
        filename=file.filename or "challan_history.csv",
    )
    log_audit(
        db,
        user_id=_current_user.get("user_id"),
        action="challan_history_import",
        entity_type="Challan",
        new_values={"filename": file.filename, "challans_created": result.challans_created, "rows_skipped": result.rows_skipped},
        auto_commit=True,
    )
    return result


@router.post("/import/history/jobs", response_model=ImportJobCreateResponse, status_code=http_status.HTTP_202_ACCEPTED)
def import_challan_history_async(
    file: UploadFile = File(...),
    _current_user: dict = Depends(get_current_superadmin),
):
    content = file.file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    filename = file.filename or "challan_history.csv"
    job_id = ImportJobService.create_job(job_type="challan_history_import", filename=filename)

    def _runner():
        db_bg = SessionLocal()
        try:
            summary = ChallanService.import_challan_history_file(
                db=db_bg,
                file_bytes=content,
                filename=filename,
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
    return ImportJobCreateResponse(job_id=job_id, status="queued", message="Challan history import job queued")


@router.get("/import/history/jobs/{job_id}", response_model=ImportJobStatusResponse)
def get_challan_import_job_status(
    job_id: str,
    _current_user: dict = Depends(get_current_superadmin),
):
    job = ImportJobService.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Import job not found")
    return ImportJobStatusResponse(**job)


# ------------------------------------------------------------------
# CREATE CHALLAN (MEMBER)
# ------------------------------------------------------------------
@router.post("/", response_model=ChallanResponse, status_code=http_status.HTTP_201_CREATED)
def create_challan(
    challan_data: ChallanCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Create a new challan.
    - Member: can create only for self
    - Admin/Superadmin: can create for any member via member_id
    """
    if _is_staff(current_user):
        if challan_data.member_id is None:
            raise HTTPException(status_code=400, detail="member_id is required for admin challan creation")

        member = MemberService.get_member(db, challan_data.member_id)
    else:
        try:
            member = MemberService.get_member_for_user(db, current_user["user_id"])
        except HTTPException as exc:
            raise HTTPException(
                status_code=404,
                detail="No member record found for your account. Please contact admin."
            ) from exc

        if challan_data.member_id is not None and challan_data.member_id != member.id:
            raise HTTPException(status_code=403, detail="Not authorized to create challan for another member")

    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    if member.status != "active":
        raise HTTPException(status_code=400, detail="Cannot create challan for inactive member")

    entry_source = "admin" if _is_staff(current_user) and not is_own_member_record(db, current_user, member.id) else "self"
    challan = ChallanService.create_challan(
        db,
        member.id,
        challan_data,
        created_by_user_id=current_user.get("user_id"),
        entry_source=entry_source,
    )
    if _is_staff(current_user):
        log_audit(
            db,
            user_id=current_user.get("user_id"),
            action="challan_create",
            entity_type="Challan",
            entity_id=challan.id,
            new_values={"member_id": member.id, "type": str(challan_data.type), "amount": challan_data.amount},
            auto_commit=True,
        )
    return challan


@router.post("/multi", response_model=dict, status_code=http_status.HTTP_201_CREATED)
def create_multi_challans(
    challan_data: MultiChallanCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Create multiple challans with option to use individual or bulk proof.
    
    Request body:
    {
        "months": ["2026-01", "2026-02", "2026-03"],
        "amount": 500,
        "type": "monthly",  # optional, default: "monthly"
        "proof_type": "bulk",  # "individual" or "bulk"
        "campaign_id": null,  # optional, for campaign challans
        "payment_method": "upi",  # optional
        "member_id": null,  # optional for members (auto-filled), required for admins
        "notes": "Payment proof description"  # optional, for bulk
    }
    
    Response for bulk:
    {
        "workflow": "bulk",
        "message": "Ready to create 6 linked challans with shared proof",
        "member_id": 123,
        "months": [...],
        "total_amount": 3000,
        "next_step": "POST /challans/bulk-create with proof file"
    }
    
    Response for individual:
    {
        "workflow": "individual",
        "message": "Successfully created 6 individual challans",
        "created_count": 6,
        "challan_ids": [1, 2, 3, 4, 5, 6],
        "total_amount": 3000,
        "next_step": "Upload proof files for each challan"
    }
    """
    
    # Determine target member
    if _is_staff(current_user):
        if challan_data.member_id is None:
            raise HTTPException(status_code=400, detail="member_id is required for admin")
        
        member = MemberService.get_member(db, challan_data.member_id)
        target_member_id = challan_data.member_id
    else:
        try:
            member = MemberService.get_member_for_user(db, current_user["user_id"])
            target_member_id = member.id
        except HTTPException as exc:
            raise HTTPException(
                status_code=404,
                detail="No member record found for your account. Please contact admin."
            ) from exc
        
        if challan_data.member_id is not None and challan_data.member_id != member.id:
            raise HTTPException(status_code=403, detail="Not authorized to create challans for another member")
    
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    
    if member.status != "active":
        raise HTTPException(status_code=400, detail="Cannot create challans for inactive member")
    
    # Create multi-challans with routing
    result = ChallanService.create_multi_challans(
        db=db,
        member_id=target_member_id,
        months=challan_data.months,
        amount=challan_data.amount,
        proof_type=challan_data.proof_type,
        challan_type=challan_data.type,
        campaign_id=challan_data.campaign_id,
        payment_method=challan_data.payment_method,
        notes=challan_data.notes,
        created_by_user_id=current_user.get("user_id"),
        entry_source="admin" if _is_staff(current_user) and not is_own_member_record(db, current_user, target_member_id) else "self",
        same_number=challan_data.same_number,
    )
    
    # Log audit
    if _is_staff(current_user):
        log_audit(
            db,
            user_id=current_user.get("user_id"),
            action="multi_challan_create",
            entity_type="Challan",
            entity_id=target_member_id,
            new_values={
                "months": challan_data.months,
                "proof_type": challan_data.proof_type,
                "total_amount": result.get("total_amount"),
            },
            auto_commit=True,
        )
    
    return result


@router.post("/admin-record", response_model=List[ChallanResponse], status_code=http_status.HTTP_201_CREATED)
def admin_record_payment(
    member_id: int = Form(...),
    type: str = Form("monthly"),
    months: List[str] = Form(default=[]),
    campaign_id: Optional[int] = Form(default=None),
    amount_per_month: Optional[float] = Form(default=None),
    amount: Optional[float] = Form(default=None),
    payment_method: Optional[str] = Form(default=None),
    transaction_ref: Optional[str] = Form(default=None),
    received_on: Optional[str] = Form(default=None),
    collected_by_user_id: Optional[int] = Form(default=None),
    entry_notes: Optional[str] = Form(default=None),
    proof_file_id: Optional[str] = Form(default=None),
    proof_file: Optional[UploadFile] = File(default=None),
    current_user: dict = Depends(get_current_staff),  # executives too; an admin approves it
    db: Session = Depends(get_db),
):
    """Admin/superadmin records a payment for a member; it stays PENDING until a different admin verifies it."""
    created = admin_payment_service.record_payment(
        db,
        current_user,
        member_id=member_id,
        challan_type=type,
        months=admin_payment_service.parse_months(months),
        campaign_id=campaign_id,
        amount_per_month=amount_per_month,
        amount=amount,
        payment_method=payment_method,
        transaction_ref=transaction_ref,
        received_on=received_on,
        collected_by_user_id=collected_by_user_id,
        entry_notes=entry_notes,
        proof_file=proof_file,
        proof_file_id=proof_file_id,
    )
    first = created[0]
    log_audit(
        db,
        user_id=current_user.get("user_id"),
        action="challan_admin_record",
        entity_type="Challan",
        entity_id=first.id,
        new_values={
            "challan_ids": [c.id for c in created],
            "member_id": member_id,
            "type": type,
            "months": [c.month for c in created if c.month],
            "total_amount": sum(float(c.amount) for c in created),
            "payment_method": first.payment_method,
            "transaction_ref": first.transaction_ref,
            "received_on": str(first.received_on),
            "collected_by_user_id": first.collected_by_user_id,
            "status": "pending",
            "actor_role": current_user.get("role"),
        },
        auto_commit=True,
    )
    NotificationService.notify_admin_recorded_payment(
        db, created, current_user.get("user_id"), current_user.get("username")
    )
    return created


@router.get("/unfinished", response_model=dict)
def get_unfinished_payments(
    min_hours: int = Query(default=48, ge=0, le=24 * 365),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Payments members started without handing in proof. Admins: everyone's, open at least
    ``min_hours``. Members: their own, any age."""
    from app.services import unfinished_service

    if _is_staff(current_user):
        return unfinished_service.list_unfinished(db, min_hours=min_hours)
    member = MemberService.get_member_for_user(db, current_user["user_id"])
    if member is None:
        return {"items": [], "count": 0, "min_hours": 0}
    return unfinished_service.list_unfinished(db, min_hours=0, member_id=member.id)


class ManyChallans(BaseModel):
    challan_ids: List[int]
    reason: Optional[str] = None


def _open_unpaid(db: Session, current_user: dict, ids: list[int], action: str):
    """Several "not paid yet" payments of one member (nothing handed in, never approved)."""
    from app.models.models import Challan as ChallanModel
    from app.services.challan_state import is_submitted

    ids = sorted({int(i) for i in ids or []})
    if len(ids) < 2:
        raise HTTPException(status_code=400, detail="Pick at least two payments.")
    if len(ids) > 60:
        raise HTTPException(status_code=400, detail="Pick at most 60 payments at a time.")
    rows = db.query(ChallanModel).filter(ChallanModel.id.in_(ids)).with_for_update().all()
    if len(rows) != len(ids):
        raise HTTPException(status_code=404, detail="Some of these payments no longer exist. Please refresh.")
    if len({c.member_id for c in rows}) != 1:
        raise HTTPException(status_code=400, detail="These payments belong to different members.")
    for c in rows:
        status = getattr(c.status, "value", c.status)
        if status not in ("generated", "pending") or is_submitted(c) or c.reversed_at is not None:
            raise HTTPException(status_code=409, detail=(
                f"{c.challan_no or f'CH-{c.id}'} already has a proof or was approved, so it cannot be {action}. Please refresh."))
        if c.bulk_group_id:
            raise HTTPException(status_code=409, detail=f"{c.challan_no or f'CH-{c.id}'} is already part of a bulk payment.")
    assert_not_self(db, current_user, rows[0].member_id, action)
    for c in rows:
        _assert_creator_for_pending_admin_entry(current_user, c, action)
    return rows


@router.post("/join", response_model=dict)
def join_into_one_payment(
    payload: ManyChallans,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Join several "not paid yet" monthly payments of one member into one payment (one payment
    number). The member then pays and uploads one proof for all, which makes it one bulk payment."""
    from app.models.models import ChallanType

    rows = _open_unpaid(db, current_user, payload.challan_ids, "joined")
    if any(c.type != ChallanType.MONTHLY for c in rows):
        raise HTTPException(status_code=400, detail="Only monthly payments can be joined.")
    months = [c.month for c in rows]
    if len(set(months)) != len(months):
        raise HTTPException(status_code=400, detail="Each month can be in the payment only once.")
    if len(rows) > 36:
        raise HTTPException(status_code=400, detail="Join at most 36 months into one payment.")
    rows.sort(key=lambda c: c.month or "")
    number = next((c.challan_no for c in rows if c.challan_no), None)
    if number is None:
        from app.services.challan_numbers import next_number

        number = next_number(db)
    for c in rows:
        old = c.challan_no
        c.challan_no = number
        log_audit(db, user_id=current_user.get("user_id"), action="challan_join", entity_type="Challan",
                  entity_id=c.id, old_values={"challan_no": old},
                  new_values={"challan_no": number, "months": len(rows)})
    db.commit()
    return {"challan_no": number, "challan_ids": [c.id for c in rows], "months": [c.month for c in rows],
            "total_amount": round(sum(float(c.amount or 0) for c in rows), 2)}


class CancelUnfinished(BaseModel):
    challan_ids: List[int]
    reason: Optional[str] = None


@router.post("/unfinished/cancel", response_model=dict)
def cancel_unfinished_payments(
    payload: CancelUnfinished,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Admins: cancel many unfinished payments at once (any members, up to 500). Payments that
    are no longer unfinished are skipped; each cancel is logged; each member is told once."""
    from app.services import unfinished_service

    return unfinished_service.cancel_many(db, current_user, payload.challan_ids, payload.reason)


@router.post("/cancel-many", response_model=dict)
def cancel_many_payments(
    payload: ManyChallans,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Cancel several "not paid yet" payments of one member at once (e.g. made by mistake).
    Only payments with nothing handed in; each is logged like a single cancel."""
    rows = _open_unpaid(db, current_user, payload.challan_ids, "cancelled")
    reason = (payload.reason or "").strip() or None
    ids = [c.id for c in rows]
    for challan_id in ids:
        delete_challan(challan_id, current_user=current_user, db=db, reason=reason)
    return {"cancelled": len(ids), "challan_ids": ids}


PAY_ATTEMPT_REASONS = {
    "cancelled": "Cancelled it",
    "failed": "The UPI app said it failed",
    "balance": "Not enough balance",
    "declined": "The UPI app declined or blocked it",
    "limit": "Over the daily limit",
    "no_app": "The UPI app did not open",
    "other": "Other",
}
PAY_ATTEMPT_OUTCOMES = ("not_paid", "pending")
PAY_ATTEMPTS_PER_DAY = 20


class PayAttempt(BaseModel):
    challan_ids: List[int]
    outcome: str
    reason: Optional[str] = None
    note: Optional[str] = None
    app: Optional[str] = None


@router.post("/pay-attempt", response_model=dict)
def record_pay_attempt(
    payload: PayAttempt,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The member came back from the UPI app and said the payment did NOT go through (with the
    reason) or is still pending. Only written to the payment's history: nothing is marked paid
    or changed, and admins still check the bank as usual."""
    from datetime import datetime, timedelta
    from app.models.models import AuditLog, Challan as ChallanModel
    from app.services.challan_state import is_submitted

    outcome = (payload.outcome or "").strip()
    if outcome not in PAY_ATTEMPT_OUTCOMES:
        raise HTTPException(status_code=400, detail="Unknown result.")
    reason = (payload.reason or "").strip() or None
    note = (payload.note or "").strip()[:200] or None
    if outcome == "not_paid":
        if reason not in PAY_ATTEMPT_REASONS:
            raise HTTPException(status_code=400, detail="Please choose what happened.")
        if reason == "other" and not note:
            raise HTTPException(status_code=400, detail="Please write what happened.")
    else:
        reason = None
    app_name = (payload.app or "").strip()[:20] or None

    ids = sorted({int(i) for i in payload.challan_ids or []})
    if not ids or len(ids) > 36:
        raise HTTPException(status_code=400, detail="Pick the payment.")
    member = MemberService.get_member_for_user(db, current_user["user_id"])
    rows = db.query(ChallanModel).filter(ChallanModel.id.in_(ids)).all()
    if len(rows) != len(ids) or any(c.member_id != member.id for c in rows):
        raise HTTPException(status_code=404, detail="Payment not found.")
    for c in rows:
        status = getattr(c.status, "value", c.status)
        if status not in ("generated", "pending") or is_submitted(c):
            raise HTTPException(status_code=409, detail=(
                f"{c.challan_no or f'CH-{c.id}'} already has a screenshot or was checked. Please refresh."))

    since = datetime.utcnow() - timedelta(days=1)
    recent = db.query(AuditLog).filter(
        AuditLog.action == "challan_pay_attempt", AuditLog.entity_type == "Challan",
        AuditLog.entity_id == rows[0].id, AuditLog.created_at >= since).count()
    if recent >= PAY_ATTEMPTS_PER_DAY:
        raise HTTPException(status_code=429, detail="Too many tries today. Please try again tomorrow or ask an admin.")

    values = {"outcome": outcome, "reason": reason, "reason_text": PAY_ATTEMPT_REASONS.get(reason) if reason else None,
              "note": note, "app": app_name, "payment_method": "upi"}
    for c in rows:
        log_audit(db, user_id=current_user.get("user_id"), action="challan_pay_attempt", entity_type="Challan",
                  entity_id=c.id, new_values=values)
    db.commit()
    return {"saved": True, "outcome": outcome, "reason": values["reason_text"]}


@router.get("/moved-back", response_model=dict)
def get_moved_back_payments(
    current_user: dict = Depends(get_current_staff),
    db: Session = Depends(get_db),
):
    """Payments that were approved, moved back and are not approved again yet (oldest first)."""
    from app.services import unfinished_service

    return unfinished_service.list_moved_back(db)


@router.get("/reference-check", response_model=dict)
def check_reference(
    ref: str = Query(..., min_length=1, max_length=100),
    challan_id: Optional[int] = None,
    bulk_group_id: Optional[str] = None,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Was this bank / UPI reference already used for another (not rejected) payment? Lets the
    approve screen show "approve anyway" before approving, instead of after."""
    from app.services import verification_service

    exclude_ids = [challan_id] if challan_id is not None else []
    if bulk_group_id:
        from app.models.models import BulkChallanGroup

        group = db.query(BulkChallanGroup).filter(BulkChallanGroup.bulk_group_id == bulk_group_id).first()
        if group is not None and group.challan_ids_list:
            import json as _json

            exclude_ids += [int(i) for i in _json.loads(group.challan_ids_list)]
    used = verification_service.reference_used_by(db, ref.strip(), exclude_ids=exclude_ids,
                                                  exclude_group_id=bulk_group_id)
    return {"duplicate_of": used}


@router.get("/bulk/{bulk_group_id}/history", response_model=dict)
def get_bulk_payment_history(
    bulk_group_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The story of a bulk payment (several months, one proof)."""
    from app.models.models import BulkChallanGroup
    from app.services import payment_history

    group = db.query(BulkChallanGroup).filter(BulkChallanGroup.bulk_group_id == bulk_group_id).first()
    if group is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    _assert_can_see_member(db, current_user, group.member_id)
    return payment_history.history(db, group=group, viewer_id=current_user.get("user_id"),
                                   viewer_is_staff=_is_staff(current_user))


@router.get("/{challan_id}/history", response_model=dict)
def get_payment_history(
    challan_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The story of a payment: created, proof, approved, moved back (why), changed, approved again."""
    from app.services import payment_history

    challan = ChallanService.get_challan(db, challan_id)
    _assert_can_see_member(db, current_user, challan.member_id)
    return payment_history.history(db, challan=challan, viewer_id=current_user.get("user_id"),
                                   viewer_is_staff=_is_staff(current_user))


def _assert_can_see_member(db: Session, current_user: dict, member_id: int) -> None:
    if _is_staff(current_user):
        return
    member = MemberService.get_member_for_user(db, current_user["user_id"])
    if member is None or member.id != member_id:
        raise HTTPException(status_code=403, detail="Not authorized to see this payment")


@router.post("/{challan_id}/remind", response_model=dict)
def remind_unfinished_payment(
    challan_id: int,
    current_user: dict = Depends(get_current_staff),
    db: Session = Depends(get_db),
):
    """Admin or executive: send the member a reminder for this unfinished payment now (once a day)."""
    from app.services import unfinished_service

    return unfinished_service.remind_now(db, current_user, challan_id)


@router.get("/payable-months", response_model=ChallanPayableMonthsResponse)
def get_payable_months(
    member_id: Optional[int] = Query(default=None),
    include_upcoming: bool = Query(default=False),
    upcoming_count: Optional[int] = Query(default=None, ge=0, le=36),
    from_month: Optional[str] = Query(default=None, description="Start month override yyyy-MM"),
    include_unpaid_placeholders: bool = Query(default=False, description="Admins: list 'not paid yet' months too"),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return pending/current payable months and optional upcoming payable months."""
    target_member_id = member_id

    if _is_staff(current_user):
        if target_member_id is None:
            raise HTTPException(status_code=400, detail="member_id is required for admin")
    else:
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if not member:
            raise HTTPException(status_code=404, detail="Member not found")
        target_member_id = member.id

    return ChallanService.get_payable_months(
        db,
        member_id=target_member_id,
        include_upcoming=include_upcoming,
        upcoming_count=upcoming_count,
        from_month=from_month,
        include_unpaid_placeholders=include_unpaid_placeholders and _is_staff(current_user),
    )


# ------------------------------------------------------------------
# UPLOAD PAYMENT PROOF (MEMBER – OWN CHALLAN ONLY)
# ------------------------------------------------------------------
@router.post("/{challan_id}/upload-proof", response_model=ChallanResponse)
def upload_proof(
    challan_id: int,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Upload payment proof for a challan.
    - Member: owner only
    - Admin/Superadmin: any member challan
    """
    challan = ChallanService.get_challan(db, challan_id)

    if not _is_staff(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if challan.member_id != member.id:
            raise HTTPException(status_code=403, detail="Not authorized to upload proof")

    allowed_types = ["image/jpeg", "image/png", "application/pdf"]
    if file.content_type not in allowed_types:
        raise HTTPException(status_code=400, detail="Invalid file type")

    max_mb = get_setting(db, "proof_max_upload_mb")
    content = file.file.read()
    if len(content) > max_mb * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"File too large (max {max_mb}MB)")

    old_proof = challan.proof_path
    result = ChallanService.upload_proof(db, challan_id, content, file.filename,
                                         uploaded_by=current_user["user_id"])
    log_audit(
        db,
        user_id=current_user.get("user_id"),
        action="challan_proof_upload",
        entity_type="Challan",
        entity_id=challan_id,
        old_values={"proof": old_proof} if old_proof else None,
        new_values={"status": "pending", "proof": result.proof_path, "duplicate_of": result.proof_duplicate_of},
        auto_commit=True,
    )
    NotificationService.notify_admins_proof_uploaded(
        db,
        challan.member,
        [result.month] if result.month else [],
        current_user["user_id"],
        challan_id=challan_id,
        warning=result.proof_duplicate_of,
    )
    return result


# ------------------------------------------------------------------
# GET CHALLANS (ADMIN: ALL WITH FILTERS, MEMBER: OWN WITH FILTERS)
# ------------------------------------------------------------------
@router.get("/", response_model=ChallanListResponse)
def get_challans(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    # ── existing ────────────────────────────────────────────────────
    # FastAPI reads ?status=approved from the URL into this param.
    # Named "status" (not "status_filter") to match what the frontend sends.
    status: Optional[str] = Query(default=None),
    sort_by: str = Query(default="created_at"),
    sort_order: str = Query(default="desc"),
    # ── new filter params sent by the frontend ───────────────────────
    search: Optional[str] = Query(default=None),      # ?search=john
    member_id: Optional[int] = Query(default=None),   # ?member_id=5  (non-admin scoping)
    created_by: Optional[str] = Query(default=None),  # ?created_by=user@email.com
    has_proof: Optional[bool] = Query(default=None),  # ?has_proof=true
    submitted: Optional[bool] = Query(default=None),  # ?submitted=true: only payments actually handed in
    # ────────────────────────────────────────────────────────────────
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get challans with server-side filtering.
    - Admin/Superadmin: all challans, all filters available
    - Member: only their own challans (member_id / created_by ignored —
      always scoped to the logged-in member)
    """
    if _is_staff(current_user):
        # Admin path — all filters are honoured
        return ChallanService.get_all_challans(
            db,
            skip=skip,
            limit=limit,
            status_filter=status,
            sort_by=sort_by,
            sort_order=sort_order,
            search=search,
            member_id=member_id,
            created_by=created_by,
            has_proof=has_proof,
            submitted=submitted,
        )
    else:
        # Member path — always scope to this member, still honour
        # status / search / has_proof filters from the frontend
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if not member:
            raise HTTPException(status_code=404, detail="Member not found")

        return ChallanService.get_all_challans(
            db,
            skip=skip,
            limit=limit,
            status_filter=status,
            sort_by=sort_by,
            sort_order=sort_order,
            search=search,
            member_id=member.id,   # always override with the real member id
            created_by=None,       # member_id is definitive, no need for email fallback
            has_proof=has_proof,
            submitted=submitted,
        )


# ------------------------------------------------------------------
# GET MEMBER CHALLANS (ADMIN OR SELF)
# ------------------------------------------------------------------
@router.get("/member/{member_id}", response_model=List[ChallanResponse])
def get_member_challans(
    member_id: int,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    sort_by: str = Query(default="created_at"),
    sort_order: str = Query(default="desc"),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get challans for a specific member (admin or self).
    """
    if not _is_staff(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if member.id != member_id:
            raise HTTPException(status_code=403, detail="Access denied")

    return ChallanService.get_member_challans(
        db, member_id, skip, limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )


# ------------------------------------------------------------------
# GET SINGLE CHALLAN (ADMIN OR OWNER)
# ------------------------------------------------------------------
@router.get("/{challan_id}", response_model=ChallanResponse)
def get_challan(
    challan_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Get challan details (admin or owner).
    """
    challan = ChallanService.get_challan(db, challan_id)

    if not _is_staff(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if member is None:
            raise HTTPException(status_code=404, detail="Member not found")
        if challan.member_id != member.id:
            raise HTTPException(status_code=403, detail="Access denied")

    return challan


# ------------------------------------------------------------------
# UPDATE CHALLAN (ADMIN OR OWNER)
# ------------------------------------------------------------------
@router.put("/{challan_id}", response_model=ChallanResponse)
@router.patch("/{challan_id}", response_model=ChallanResponse)
def update_challan(
    challan_id: int,
    update_data: ChallanUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update challan (admin or owner)."""
    challan = ChallanService.get_challan(db, challan_id)

    if not _is_admin(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if challan.member_id != member.id:
            raise HTTPException(status_code=403, detail="Not authorized to update this challan")

    # Members may only update non-sensitive fields (payment_method).
    # Amount, month, and campaign_id changes are admin-only.
    if not _is_admin(current_user):
        admin_only_fields = {"amount", "month", "campaign_id"}
        requested_fields = set(update_data.dict(exclude_unset=True).keys())
        forbidden = requested_fields & admin_only_fields
        if forbidden:
            raise HTTPException(
                status_code=403,
                detail=f"Members cannot update: {', '.join(sorted(forbidden))}",
            )

    _assert_creator_for_pending_admin_entry(current_user, challan, "edit")
    old_status = challan.status
    changes = update_data.dict(exclude_unset=True)
    before = {field: getattr(challan, field, None) for field in changes}
    before = {k: (v.value if hasattr(v, "value") else v) for k, v in before.items()}
    if _is_admin(current_user) and {"amount", "month", "campaign_id"} & set(changes):
        assert_not_self(db, current_user, challan.member_id, "edit")
    result = ChallanService.update_challan(db, challan_id, update_data)
    if _is_admin(current_user):
        log_audit(
            db,
            user_id=current_user.get("user_id"),
            action="challan_update",
            entity_type="Challan",
            entity_id=challan_id,
            old_values={"status": getattr(old_status, "value", old_status), **before},
            new_values={"status": getattr(old_status, "value", old_status), **changes},
            auto_commit=True,
        )
    return result


# ------------------------------------------------------------------
# APPROVE CHALLAN (ADMIN ONLY)
# ------------------------------------------------------------------
@router.patch("/{challan_id}/approve", response_model=ChallanResponse)
def approve_challan(
    challan_id: int,
    approve_data: ChallanApprove,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    challan = ChallanService.get_challan(db, challan_id)
    assert_not_self(db, current_user, challan.member_id, "approve")
    assert_can_verify_entry(current_user, challan)
    _not_part_of_bulk(db, challan, "approve")
    from app.services import payment_history

    payment_history.assert_can_approve_again(db, current_user.get("user_id"), [challan])
    payment_history.assert_date_for_approve_again([challan], None, approve_data)

    if challan.status != ChallanStatus.PENDING.value:
        raise HTTPException(status_code=400, detail="Challan already processed")

    admin_id = current_user.get("user_id")
    from app.services import verification_service

    verification_service.apply(db, approve_data, [challan])  # checked against the bank
    result = ChallanService.approve_challan(db, challan_id, admin_id)
    log_audit(
        db,
        user_id=admin_id,
        action="challan_approve",
        entity_type="Challan",
        entity_id=challan_id,
        old_values={"status": "pending"},
        new_values={
            "status": "approved", "member_id": challan.member_id, "amount": float(challan.amount),
            "received_on": str(challan.received_on) if challan.received_on else None,
            "transaction_ref": challan.transaction_ref, "received_amount": challan.received_amount,
            "payment_method": challan.payment_method, "verification_note": challan.verification_note,
            **verification_service.approval_log(approve_data, [challan]),
        },
        auto_commit=True,
    )
    NotificationService.notify_challan_status_change(db, challan, "approved", actor_id=admin_id)
    NotificationService.send_payment_receipt_whatsapp(db, [challan])
    return result


# ------------------------------------------------------------------
# REJECT CHALLAN (ADMIN ONLY)
# ------------------------------------------------------------------
@router.patch("/{challan_id}/reject", response_model=ChallanResponse)
def reject_challan(
    reject_data: ChallanReject,
    challan_id: int,
    _current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    challan = ChallanService.get_challan(db, challan_id)
    assert_not_self(db, _current_user, challan.member_id, "reject")
    _not_part_of_bulk(db, challan, "reject")
    require_reason(reject_data.rejection_reason, "Rejection reason", db)
    if challan.status not in (ChallanStatus.PENDING.value, ChallanStatus.APPROVED.value):
        raise HTTPException(status_code=400, detail="Only pending or approved challans can be rejected")

    old_status = challan.status
    if old_status == ChallanStatus.APPROVED.value:
        assert_different_actor(_current_user.get("user_id"), challan.approved_by_admin_id, "Rejection")
    result = ChallanService.reject_challan(db, challan_id, reject_data, actor_id=_current_user.get("user_id"))
    log_audit(
        db,
        user_id=_current_user.get("user_id"),
        action="challan_reject",
        entity_type="Challan",
        entity_id=challan_id,
        old_values={"status": old_status},
        new_values={"status": "rejected", "reason": reject_data.rejection_reason, "member_id": challan.member_id},
        auto_commit=True,
    )
    NotificationService.notify_challan_status_change(  # members see "admin (A12)", not the name
        db, challan, "rejected", reject_data.rejection_reason, actor_id=_current_user.get("user_id")
    )
    return result


# ------------------------------------------------------------------
# REVERT CHALLAN TO PENDING (ADMIN ONLY)
# ------------------------------------------------------------------
@router.patch("/{challan_id}/revert", response_model=ChallanResponse)
def revert_challan(
    challan_id: int,
    revert_data: ChallanRevert,
    current_user: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    challan = ChallanService.get_challan(db, challan_id)
    assert_not_self(db, current_user, challan.member_id, "revert")
    _not_part_of_bulk(db, challan, "move back")
    require_reason(revert_data.reason, "Reason", db)
    if challan.status not in (ChallanStatus.APPROVED.value, ChallanStatus.REJECTED.value):
        raise HTTPException(status_code=400, detail="Only approved or rejected challans can be reverted")

    old_status = challan.status
    if old_status == ChallanStatus.APPROVED.value:
        assert_different_actor(current_user.get("user_id"), challan.approved_by_admin_id, "Reversal")
    result = ChallanService.revert_challan(
        db, challan_id, reason=revert_data.reason, actor_id=current_user.get("user_id")
    )
    log_audit(
        db,
        user_id=current_user.get("user_id"),
        action="challan_revert",
        entity_type="Challan",
        entity_id=challan_id,
        old_values={"status": old_status},
        new_values={"status": "pending", "reason": revert_data.reason},
        auto_commit=True,
    )
    NotificationService.notify_challan_status_change(db, challan, "reverted", revert_data.reason,
                                                   actor_id=current_user.get("user_id"))
    return result


# ------------------------------------------------------------------
# DELETE CHALLAN (ADMIN OR OWNER, BEFORE APPROVAL)
# ------------------------------------------------------------------
@router.delete("/{challan_id}")
def delete_challan(
    challan_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
    reason: Optional[str] = Query(default=None, max_length=300),
):
    """Delete challan (admin or owner) before approval. An admin cancelling a payment the
    member started gets an optional ``reason``, sent to the member."""
    challan = ChallanService.get_challan(db, challan_id)

    own_entry = (
        is_staff(current_user) and challan.created_by_user_id == current_user.get("user_id")
        and challan.status != ChallanStatus.APPROVED.value
    )
    if not _is_admin(current_user) and own_entry and not is_own_member_record(db, current_user, challan.member_id):
        pass  # an executive removing a payment they made for a member by mistake (not yet approved)
    elif not _is_admin(current_user):
        member = MemberService.get_member_for_user(db, current_user["user_id"])
        if member is None or challan.member_id != member.id:
            raise HTTPException(status_code=403, detail="Not authorized to delete this challan")
    else:
        assert_not_self(db, current_user, challan.member_id, "delete")
        _assert_creator_for_pending_admin_entry(current_user, challan, "delete")

    deleted_snapshot = {
        "status": challan.status,
        "member_id": challan.member_id,
        "amount": float(challan.amount or 0),
        "month": challan.month,
    }
    reason = (reason or "").strip() or None
    # An admin cancelling a payment the member started themself: tell the member.
    tell_member = None
    if (
        _is_admin(current_user) and (challan.entry_source or "") == "self"
        and challan.created_by_user_id is not None and challan.member is not None
    ):
        from app.services.unfinished_service import _what

        owner = challan.member.user
        if owner is not None and owner.is_active and owner.id != current_user.get("user_id"):
            tell_member = (owner.id, _what(challan), float(challan.amount or 0))
    result = ChallanService.delete_challan(db, challan_id)

    if tell_member:
        user_id, what, amount = tell_member
        message = f"An admin cancelled your unfinished payment for {what} (₹{amount:,.0f})."
        if reason:
            message += f" Reason: {reason.rstrip('.')}."
        message += " You can start a new payment any time from My payments."
        NotificationService._send_status_notification(
            db, user_id, "Payment cancelled", message, "payment", category="reminders", link_url="/Challans",
        )

    if _is_admin(current_user):
        log_audit(
            db,
            user_id=current_user.get("user_id"),
            action="challan_delete",
            entity_type="Challan",
            entity_id=challan_id,
            old_values=deleted_snapshot,
            new_values={"deleted": True, "reason": reason},
            auto_commit=True,
        )

    return result