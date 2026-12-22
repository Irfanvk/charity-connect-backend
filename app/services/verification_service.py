"""What the approving admin checked against the bank, saved with the payment.

On approval an admin can record: the date the money reached the bank, the bank / UPI / UTR
reference, the amount actually received, how it was paid, a note, and a bank record file
(a screenshot or PDF of the statement line). Rules:
- A reference already used by another (not rejected) payment is refused unless the admin
  confirms it (e.g. one transfer that really covered two people).
- An amount that differs from the amount due needs a note.
- A payment with a proof warning ("Same proof file / Same UTR as ...") is approved only when the
  approve screen says the approver was shown it (seen_proof_warning); otherwise the warning is
  sent back (409, proof_warning) for the screen to show. What to do about it is up to the approver.
Everything else is optional for older app versions; the approve screen asks for it.
What was shown, what the screenshot said and what the approver entered go into the audit log
(approval_log).
"""
from __future__ import annotations

from datetime import date
from typing import Iterable, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.models import BulkChallanGroup, Challan, ChallanStatus
from app.utils.payment_methods import normalize_payment_method

REFERENCE_PREFIXES = ("uploads/", "/uploads/", "https://")


class Verification(BaseModel):
    received_on: Optional[date] = None
    transaction_ref: Optional[str] = Field(default=None, max_length=100)
    received_amount: Optional[float] = Field(default=None, ge=0)
    payment_method: Optional[str] = Field(default=None, max_length=50)
    verification_note: Optional[str] = Field(default=None, max_length=300)
    bank_record_file_id: Optional[str] = Field(default=None, max_length=500)
    confirm_duplicate_ref: bool = False
    seen_proof_warning: bool = False  # the approve screen showed the proof warning to the approver

    def is_empty(self) -> bool:
        return not any([self.received_on, self.transaction_ref, self.received_amount is not None,
                        self.payment_method, self.verification_note, self.bank_record_file_id])


def _clean(value: Optional[str]) -> Optional[str]:
    cleaned = (value or "").strip()
    return cleaned or None


def reference_used_by(db: Session, ref: str, *, exclude_ids: Iterable[int] = (),
                      exclude_group_id: Optional[str] = None) -> Optional[str]:
    """The payment number that already used this bank reference, if any."""
    exclude = {int(i) for i in exclude_ids}
    rows = (
        db.query(Challan)
        .filter(func.lower(Challan.transaction_ref) == ref.lower(), Challan.status != ChallanStatus.REJECTED)
        .limit(10)
        .all()
    )
    for c in rows:
        if c.id in exclude or (exclude_group_id and c.bulk_group_id == exclude_group_id):
            continue
        who = c.member.member_code if c.member is not None else ""
        return f"{c.challan_no or c.bulk_group_id or f'CH-{c.id}'} ({who})".strip()
    group = (
        db.query(BulkChallanGroup)
        .filter(func.lower(BulkChallanGroup.transaction_ref) == ref.lower(), BulkChallanGroup.status != "rejected")
        .first()
    )
    if group is not None and group.bulk_group_id != exclude_group_id:
        return group.challan_no or group.bulk_group_id
    return None


def proof_warning(challans: list[Challan], group: Optional[BulkChallanGroup] = None) -> Optional[str]:
    if group is not None and group.proof_duplicate_of:
        return group.proof_duplicate_of
    return next((c.proof_duplicate_of for c in challans if c.proof_duplicate_of), None)


def assert_warning_seen(verification: Optional[Verification], challans: list[Challan],
                        group: Optional[BulkChallanGroup] = None) -> None:
    """Nobody approves a payment with a proof warning without being shown it."""
    warning = proof_warning(challans, group)
    if warning and not (verification is not None and verification.seen_proof_warning):
        raise HTTPException(status_code=409, detail={
            "message": f"Please look at this before approving: {warning}.",
            "proof_warning": warning,
        })


def approval_log(verification: Optional[Verification], challans: list[Challan],
                 group: Optional[BulkChallanGroup] = None) -> dict:
    """For the audit log: the warning shown, and what the screenshot said next to what was entered."""
    owner = group if group is not None else (challans[0] if challans else None)
    if owner is None:
        return {}
    read = {"transaction_ref": owner.proof_utr,
            "received_on": owner.proof_paid_on.isoformat() if owner.proof_paid_on else None,
            "received_amount": owner.proof_amount}
    entered = {"transaction_ref": owner.transaction_ref,
               "received_on": owner.received_on.isoformat() if owner.received_on else None,
               "received_amount": getattr(owner, "received_amount", None)}
    changed = [k for k, v in read.items() if v is not None and entered.get(k) is not None and (
        abs(float(v) - float(entered[k])) > 0.005 if k == "received_amount" else str(v).lower() != str(entered[k]).lower())]
    out = {"proof_warning": proof_warning(challans, group),
           "proof_warning_seen": bool(verification is not None and verification.seen_proof_warning),
           "duplicate_ref_confirmed": bool(verification is not None and verification.confirm_duplicate_ref)}
    if any(v is not None for v in read.values()):
        out["read_from_screenshot"] = read
        out["changed_from_screenshot"] = changed
    return out


def apply(db: Session, verification: Optional[Verification], challans: list[Challan],
          group: Optional[BulkChallanGroup] = None) -> None:
    """Check and save what the admin verified on the payment's challans (and bulk group). No commit."""
    assert_warning_seen(verification, challans, group)
    if verification is None or verification.is_empty():
        return
    ref = _clean(verification.transaction_ref)
    if ref and not verification.confirm_duplicate_ref:
        used = reference_used_by(db, ref, exclude_ids=[c.id for c in challans],
                                 exclude_group_id=group.bulk_group_id if group is not None else None)
        if used:
            raise HTTPException(status_code=409, detail={
                "message": f"This bank reference was already used for {used}. Check it, or confirm to approve anyway.",
                "duplicate_of": used,
            })
    expected = float(group.total_amount) if group is not None else sum(float(c.amount or 0) for c in challans)
    note = _clean(verification.verification_note)
    received = verification.received_amount
    if received is not None and abs(float(received) - expected) > 0.5 and not note:
        raise HTTPException(
            status_code=400,
            detail=f"The amount received (₹{received:,.0f}) is not the amount due (₹{expected:,.0f}). Add a note explaining why.",
        )
    if verification.received_on and verification.received_on > date.today():
        raise HTTPException(status_code=400, detail="The date received cannot be in the future.")
    record = _clean(verification.bank_record_file_id)
    if record and (not record.startswith(REFERENCE_PREFIXES) or ".." in record):
        raise HTTPException(status_code=400, detail="The bank record must be a file uploaded through the app.")
    method = normalize_payment_method(verification.payment_method)

    if record:
        # Name the file after the payment: payments/<year>/PG-2026-0042-bank-record-xxxx
        from app.services import proof_service
        from app.utils import storage_paths

        number = (group.challan_no if group is not None else None) or next(
            (c.challan_no for c in challans if c.challan_no), None) or (f"CH-{challans[0].id}" if challans else None)
        own_proofs = {c.proof_path for c in challans} | ({group.proof_file_id} if group is not None else set())
        if number and record not in own_proofs:  # the proof itself keeps its name
            record = proof_service.move_upload(db, record, storage_paths.payment_folder(number),
                                               f"{number}-bank-record", own_number=number)

    targets = list(challans) + ([group] if group is not None else [])
    for target in targets:
        if verification.received_on:
            target.received_on = verification.received_on
        if ref:
            target.transaction_ref = ref
        if method:
            target.payment_method = method
        if note:
            target.verification_note = note
        if record:
            target.bank_record_path = record
    if received is not None:
        if group is not None:
            group.received_amount = float(received)
        elif len(challans) == 1:
            challans[0].received_amount = float(received)
