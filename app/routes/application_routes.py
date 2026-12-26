from typing import Optional

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.services import membership_application_service as svc
from app.utils import get_current_admin

router = APIRouter(prefix="/membership-applications", tags=["Membership applications"])


class ApplicationCreate(BaseModel):
    full_name: str = Field(..., min_length=1, max_length=255)
    phone: str = Field(..., min_length=1, max_length=20)
    whatsapp_phone: Optional[str] = Field(default=None, max_length=20)
    email: Optional[str] = Field(default=None, max_length=255)
    country: str = Field(..., min_length=2, max_length=2)
    city: str = Field(..., min_length=1, max_length=100)
    date_of_birth: str = Field(..., min_length=10, max_length=10)  # YYYY-MM-DD
    username: str = Field(..., min_length=1, max_length=30)
    password: str = Field(..., min_length=1, max_length=128)
    note: Optional[str] = Field(default=None, max_length=1000)
    photo_url: Optional[str] = Field(default=None, max_length=500)
    ref: Optional[str] = Field(default=None, max_length=80)  # the member card link it came from


class ApplicationApprove(BaseModel):
    monthly_member: bool = True
    monthly_amount: float = 0
    start_month: str = Field(..., min_length=7, max_length=7)
    admin_notes: Optional[str] = Field(default=None, max_length=1000)


class ApplicationReject(BaseModel):
    rejection_reason: str = Field(..., min_length=1, max_length=1000)
    admin_notes: Optional[str] = Field(default=None, max_length=1000)


def _ip(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


@router.get("/availability")
def availability(ref: Optional[str] = Query(default=None, max_length=80), db: Session = Depends(get_db)):
    """Public: whether people can apply online, and (for a card link) the member's first name."""
    referrer = svc.referrer_from_token(db, ref)
    name = (referrer.full_name or (referrer.user.full_name if referrer.user else "") or "") if referrer else ""
    return {"enabled": svc.is_enabled(db), "referrer_first_name": name.split()[0] if name.strip() else None}


@router.post("/photo")
async def upload_photo(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)):
    """Public: the applicant's photo (JPEG or PNG, up to 3 MB)."""
    content = await file.read()
    return svc.save_photo(db, content, file.filename, _ip(request))


@router.post("", status_code=201)
def submit_application(payload: ApplicationCreate, request: Request, db: Session = Depends(get_db)):
    """Public: someone new applies for membership; an admin approves or rejects it."""
    return svc.submit(db, payload, source_ip=_ip(request))


@router.get("")
def list_applications(
    status: Optional[str] = Query(default="pending"),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    current_admin: dict = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    return svc.list_items(db, status, skip, limit)


@router.get("/{application_id}")
def get_application(application_id: int, current_admin: dict = Depends(get_current_admin), db: Session = Depends(get_db)):
    return svc.get(db, application_id)


@router.post("/{application_id}/approve")
def approve_application(application_id: int, payload: ApplicationApprove,
                        current_admin: dict = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Makes the member record (next Member ID) and the login."""
    return svc.approve(db, current_admin, application_id, monthly_amount=payload.monthly_amount,
                       monthly_member=payload.monthly_member, start_month=payload.start_month,
                       notes=payload.admin_notes)


@router.post("/{application_id}/reject")
def reject_application(application_id: int, payload: ApplicationReject,
                       current_admin: dict = Depends(get_current_admin), db: Session = Depends(get_db)):
    return svc.reject(db, current_admin, application_id, payload.rejection_reason, payload.admin_notes)
