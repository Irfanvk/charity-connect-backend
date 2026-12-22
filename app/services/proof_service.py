"""Payment proofs: stored privately, named after the payment, and checked for reuse.

- New proofs go to private storage in payments/<year>/, named by the payment number
  (payments/2026/PG-2026-0042-xxxx) or, when the payment does not exist yet, by the member ID
  and day (payments/2026/MEM-0012-20261120-xxxx; moved and renamed once the number is known).
  See app.utils.storage_paths.
  They open only through short-lived links (file_handler.signed_url).
- Every proof's fingerprint (SHA-256 of the file) is kept. When the same file was already
  used for another payment, the new payment gets a note ("Same proof file as PG-2627-0003 ...")
  that admins see before approving.
- The UTR printed on a screenshot is read on upload (app.utils.receipt_reader; members type
  nothing). The same receipt sent again as a new file (screenshotted again, cropped, sent through
  WhatsApp) keeps its UTR, so the note also says "Same UTR 8666... as PG-2026-0003 ...". The UTR,
  date paid and amount read fill in the approve window for admins (hints they check and can change).
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import func, or_, true
from sqlalchemy.orm import Session

from app.models.models import BulkChallanGroup, Challan, ChallanStatus, Member, ProofFile
from app.utils import storage_paths
from app.utils.file_handler import file_sha256, rename_file, save_file
from app.utils.receipt_reader import Receipt, read_receipt

logger = logging.getLogger(__name__)


def member_hint(db: Session, user_id: int | None) -> str | None:
    """MEM-0012-20261120 for a member's own upload (the payment number is not known yet)."""
    if user_id is None:
        return None
    code = db.query(Member.member_code).filter(Member.user_id == user_id).scalar()
    day = datetime.utcnow().strftime("%Y%m%d")
    return f"{code}-{day}" if code else f"user{user_id}-{day}"


def store_proof(db: Session, content: bytes, filename: str, *, user_id: int | None,
                name_hint: str | None) -> tuple[str, str]:
    """Save privately and remember the fingerprint. Returns (stored URL, sha256). Caller commits."""
    sha = file_sha256(content)
    read = read_receipt(content)
    ref = save_file(content, storage_paths.payment_folder(name_hint), filename, name_hint=name_hint, private=True)
    db.add(ProofFile(ref=ref, sha256=sha, utr=read.utr, paid_on=read.paid_on, paid_amount=read.amount,
                     user_id=user_id))
    db.flush()
    return ref, sha


def sha_for_ref(db: Session, ref: str | None) -> str | None:
    if not ref:
        return None
    return db.query(ProofFile.sha256).filter(ProofFile.ref == ref).scalar()


def utr_for_ref(db: Session, ref: str | None) -> str | None:
    if not ref:
        return None
    return db.query(ProofFile.utr).filter(ProofFile.ref == ref).scalar()


def receipt_for_ref(db: Session, ref: str | None) -> Receipt:
    """What was read from a stored proof (all None when nothing was read)."""
    row = db.query(ProofFile.utr, ProofFile.paid_on, ProofFile.paid_amount).filter(ProofFile.ref == ref).first() \
        if ref else None
    return Receipt(*row) if row else Receipt()


def _copy_read(target, read: Receipt) -> None:
    target.proof_utr = read.utr
    target.proof_paid_on = read.paid_on
    target.proof_amount = read.amount


def _describe(c: Challan) -> str:
    who = c.member.member_code if c.member is not None else f"member {c.member_id}"
    if c.month:
        try:
            what = datetime.strptime(c.month, "%Y-%m").strftime("%b %Y")
        except ValueError:
            what = c.month
    else:
        what = c.campaign.title if c.campaign is not None else "donation"
    return f"{c.challan_no or f'CH-{c.id}'} ({who}, {what})"


def _other_payments(challans: list, groups: list, exclude: set, exclude_group_id: str | None) -> list[str]:
    """Describe other (not rejected) payments once each; rows of a bulk payment count as that payment."""
    others = [c for c in challans if c.id not in exclude and (exclude_group_id is None or c.bulk_group_id != exclude_group_id)]
    other_groups = [g for g in groups if g.bulk_group_id != exclude_group_id]
    group_ids = {g.bulk_group_id for g in other_groups}
    others = [c for c in others if c.bulk_group_id not in group_ids]
    parts = [_describe(c) for c in others[:3]]
    parts += [f"{g.challan_no or g.bulk_group_id} (bulk payment)" for g in other_groups[:2]]
    return parts


def duplicate_note(db: Session, sha: str | None, *, exclude_challan_ids=(), exclude_group_id: str | None = None,
                   ref: str | None = None) -> str | None:
    """'Same proof file as ...' when another (not rejected) payment used this file, and/or
    'Same UTR ... as ...' when another payment's proof shows (or its admin typed) the same UTR."""
    exclude = {int(i) for i in exclude_challan_ids if i is not None}
    notes = []
    seen_rows, seen_groups = set(), set()
    if sha:
        challans = (db.query(Challan).filter(Challan.proof_sha256 == sha, Challan.status != ChallanStatus.REJECTED)
                    .order_by(Challan.id.asc()).limit(20).all())
        groups = (db.query(BulkChallanGroup)
                  .filter(BulkChallanGroup.proof_sha256 == sha, BulkChallanGroup.status != "rejected").all())
        parts = _other_payments(challans, groups, exclude, exclude_group_id)
        if parts:
            notes.append("Same proof file as " + "; ".join(parts))
        seen_rows = {c.id for c in challans}
        seen_groups = {g.bulk_group_id for g in groups}
    utr = utr_for_ref(db, ref)
    if utr:
        refs = [r for (r,) in db.query(ProofFile.ref).filter(ProofFile.utr == utr, ProofFile.ref != ref).all()]
        same = [func.lower(Challan.transaction_ref) == utr.lower(), Challan.proof_utr == utr]
        if refs:
            same.append(Challan.proof_path.in_(refs))
        challans = (db.query(Challan).filter(or_(*same), Challan.status != ChallanStatus.REJECTED)
                    .order_by(Challan.id.asc()).limit(20).all())
        same_g = [func.lower(BulkChallanGroup.transaction_ref) == utr.lower(), BulkChallanGroup.proof_utr == utr]
        if refs:
            same_g.append(BulkChallanGroup.proof_file_id.in_(refs))
        groups = db.query(BulkChallanGroup).filter(or_(*same_g), BulkChallanGroup.status != "rejected").all()
        challans = [c for c in challans if c.id not in seen_rows]
        groups = [g for g in groups if g.bulk_group_id not in seen_groups]
        parts = _other_payments(challans, groups, exclude, exclude_group_id)
        if parts:
            notes.append(f"Same UTR {utr} as " + "; ".join(parts))
    return "; ".join(notes)[:250] if notes else None


def mark_challan(db: Session, challan: Challan, sha: str | None, ref: str | None = None) -> None:
    challan.proof_sha256 = sha
    _copy_read(challan, receipt_for_ref(db, ref))
    challan.proof_duplicate_of = duplicate_note(db, sha, exclude_challan_ids=[challan.id],
                                                exclude_group_id=challan.bulk_group_id, ref=ref)


def mark_group(db: Session, group: BulkChallanGroup, challans, ref: str | None) -> None:
    """Fingerprint a bulk payment from its (already uploaded) proof, and name the file after it."""
    sha = sha_for_ref(db, ref)
    note = duplicate_note(db, sha, exclude_challan_ids=[c.id for c in challans],
                          exclude_group_id=group.bulk_group_id, ref=ref)
    read = receipt_for_ref(db, ref)
    group.proof_sha256 = sha
    group.proof_duplicate_of = note
    _copy_read(group, read)
    for c in challans:
        c.proof_sha256 = sha
        c.proof_duplicate_of = note
        _copy_read(c, read)
    if ref and group.challan_no:
        new_ref = name_after(db, ref, group.challan_no)
        if new_ref != ref:
            group.proof_file_id = new_ref
            for c in challans:
                if c.proof_path == ref:
                    c.proof_path = new_ref


def name_after(db: Session, ref: str | None, number: str | None) -> str | None:
    """Move a proof chosen before its payment had a number to payments/<year>/<number>-xxxx."""
    if not number:
        return ref
    return move_upload(db, ref, storage_paths.payment_folder(number), number, own_number=number)


def _used_elsewhere(db: Session, ref: str, own_number: str | None) -> bool:
    """Is the file already the proof or bank record of another payment? Then it must keep its link."""
    def other(column):
        return or_(column.is_(None), column != own_number) if own_number else true()

    return bool(
        db.query(Challan.id).filter(or_(Challan.proof_path == ref, Challan.bank_record_path == ref),
                                    other(Challan.challan_no)).first()
        or db.query(BulkChallanGroup.id).filter(
            or_(BulkChallanGroup.proof_file_id == ref, BulkChallanGroup.bank_record_path == ref),
            other(BulkChallanGroup.challan_no)).first()
    )


def move_upload(db: Session, ref: str | None, folder: str, name_hint: str,
                own_number: str | None = None) -> str | None:
    """Move a file uploaded through /files/upload to its own folder and name (a payment, a relief
    claim). Updates the upload list; the caller updates its own rows and commits. Best effort:
    returns the old link when the file can't be moved, or when another payment (not numbered
    ``own_number``) already uses it."""
    if not ref or _used_elsewhere(db, ref, own_number):
        return ref
    new_ref = rename_file(ref, name_hint, folder=folder)
    if new_ref and new_ref != ref:
        row = db.query(ProofFile).filter(ProofFile.ref == ref).first()
        if row is not None:
            row.ref = new_ref
        return new_ref
    return ref
