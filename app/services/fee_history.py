"""Monthly fee history: what a member's fee was in any month.

Rules (agreed with the committee):
- Everyone starts with their current fee for every month (no guessing from old payments).
- A fee change always applies from NEXT month (India time). This month and earlier keep the
  fee that applied then; next month and later take the new fee.
- members.monthly_amount is always the fee of the current month: it changes by itself when
  the new month begins (apply_due_changes, run by the daily scheduler and on startup).
- The first change of a member writes two entries: the old fee from the member's start month
  (join month, not before Aug 2024), and the new fee from next month. Changing it again in the
  same month replaces the waiting change (back to today's fee cancels it).

Lookup: the fee for month M is the latest entry with effective_from <= M (ties: the entry
saved last). Before the first entry, the first entry's fee. No entries: members.monthly_amount.
Reports load all entries once (``FeeBook``) instead of asking per month.

Admins can also set a fee FROM A CHOSEN MONTH (``change_from_month``; earlier or later than next
month), with a reason. Months not paid yet from that month on take the new fee; paid or sent
months keep what was paid. Later entries it overrides stay in the history marked "replaced".
If the fee before that month was ₹500 or more, the new fee may not be below ₹500 (FEE_FLOOR).
Members see their own fee history.
"""
from __future__ import annotations

from bisect import bisect_right
from typing import Iterable, Optional

from sqlalchemy.orm import Session

import re
from datetime import datetime

from fastapi import HTTPException

from app.models.models import Member, MemberFee
from app.utils.timezone import current_month_business, to_business

PLATFORM_START_MONTH = "2024-08"
FEE_FLOOR = 500.0
MONTHS_AHEAD = 12
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def start_month(member: Member) -> str:
    if member.join_date:
        month = to_business(member.join_date).strftime("%Y-%m") if hasattr(member.join_date, "hour") \
            else member.join_date.strftime("%Y-%m")
        return max(month, PLATFORM_START_MONTH)
    return PLATFORM_START_MONTH


class FeeBook:
    """Fee timelines for many members, loaded in one query."""

    def __init__(self, db: Session, members: Iterable[Member]):
        self._members = {m.id: m for m in members}
        self._lines: dict[int, tuple[list[str], list[float]]] = {}
        ids = list(self._members)
        if ids:
            rows = (
                db.query(MemberFee.member_id, MemberFee.effective_from, MemberFee.amount)
                .filter(MemberFee.member_id.in_(ids), MemberFee.replaced_at.is_(None))
                .order_by(MemberFee.member_id, MemberFee.effective_from, MemberFee.id)
                .all()
            )
            grouped: dict[int, list[tuple[str, float]]] = {}
            for mid, eff, amount in rows:
                line = grouped.setdefault(mid, [])
                if line and line[-1][0] == eff:
                    line[-1] = (eff, float(amount))  # same month changed twice: the later one counts
                else:
                    line.append((eff, float(amount)))
            for mid, line in grouped.items():
                self._lines[mid] = ([e for e, _ in line], [a for _, a in line])

    def fee(self, member_or_id, month: Optional[str]) -> float:
        member = member_or_id if isinstance(member_or_id, Member) else self._members.get(member_or_id)
        mid = member.id if member is not None else member_or_id
        current = float(member.monthly_amount or 0) if member is not None else 0.0
        line = self._lines.get(mid)
        if not line or not month:
            return current
        months, amounts = line
        i = bisect_right(months, month) - 1
        return amounts[max(i, 0)]

    def varies(self, member_id: int, first: str, last: str) -> bool:
        """Did the fee change between these months (inclusive)?"""
        line = self._lines.get(member_id)
        if not line:
            return False
        return any(first < eff <= last for eff in line[0])


def fee_for(db: Session, member: Member, month: Optional[str]) -> float:
    return FeeBook(db, [member]).fee(member, month)


def _iso(value) -> Optional[str]:
    return value.isoformat() + "Z" if value else None


def history(db: Session, member: Member, *, for_member: bool = False) -> list[dict]:
    """The fee timeline (entries in force), plus entries an admin's "from a month" change replaced
    (``replaced: True``), oldest first. ``for_member``: who changed it shows as "the committee"."""
    rows = (
        db.query(MemberFee).filter(MemberFee.member_id == member.id)
        .order_by(MemberFee.effective_from, MemberFee.id).all()
    )
    if not rows:
        return [{"amount": float(member.monthly_amount or 0), "effective_from": start_month(member),
                 "source": "start", "changed_by": None, "note": None, "created_at": None,
                 "old_amount": None, "replaced": False, "replaced_at": None}]
    from app.utils.admin_codes import actor_labels

    labels = actor_labels(db, [r.changed_by_user_id for r in rows])

    def item(r: MemberFee) -> dict:
        who = labels.get(r.changed_by_user_id)
        if for_member and r.changed_by_user_id:
            who = "the committee"
        return {
            "amount": float(r.amount), "effective_from": r.effective_from, "source": r.source,
            "changed_by": who, "note": r.note, "created_at": _iso(r.created_at),
            "old_amount": float(r.old_amount) if r.old_amount is not None else None,
            "replaced": r.replaced_at is not None, "replaced_at": _iso(r.replaced_at),
        }

    out = []
    for r in rows:
        if r.replaced_at is not None:
            continue
        if out and out[-1]["effective_from"] == r.effective_from:
            out.pop()  # changed twice in one month: only the last one applies
        out.append(item(r))
    out.extend(item(r) for r in rows if r.replaced_at is not None)
    out.sort(key=lambda h: (h["effective_from"], h["created_at"] or ""))
    return out


def prev_month(month: str) -> str:
    year, mon = (int(x) for x in month.split("-"))
    return f"{year - 1}-12" if mon == 1 else f"{year}-{mon - 1:02d}"


def next_month(month: str) -> str:
    year, mon = (int(x) for x in month.split("-"))
    return f"{year + 1}-01" if mon == 12 else f"{year}-{mon + 1:02d}"


def change_start_month() -> str:
    """The month a normal fee change (request, Edit member) starts: next month."""
    return next_month(current_month_business())


def record_change(db: Session, member: Member, old_amount, new_amount, *, actor_id: Optional[int] = None,
                  source: str = "admin", note: Optional[str] = None) -> bool:
    """Save a fee change that starts NEXT month. Call after the new amount was put on the
    member; members.monthly_amount is set back to this month's fee. No commit."""
    old = float(old_amount or 0)
    new = float(new_amount or 0)
    member.monthly_amount = old  # this month keeps its fee; apply_due_changes switches it next month
    starts = change_start_month()
    if abs(fee_for(db, member, starts) - new) < 0.005:
        return False  # already the fee from next month
    if not db.query(MemberFee.id).filter(MemberFee.member_id == member.id).first():
        if abs(old - new) < 0.005:
            return False
        db.add(MemberFee(member_id=member.id, amount=old, effective_from=start_month(member), source="start"))
    db.add(MemberFee(member_id=member.id, amount=new, effective_from=starts, source=source,
                     changed_by_user_id=actor_id, note=(note or "").strip()[:300] or None))
    db.flush()
    return True


def upcoming(db: Session, member: Member) -> Optional[dict]:
    """A change waiting to start (next month), if any: {amount, effective_from}."""
    month = current_month_business()
    book = FeeBook(db, [member])
    nxt = next_month(month)
    if abs(book.fee(member, nxt) - book.fee(member, month)) < 0.005 or not book.varies(member.id, month, nxt):
        return None
    return {"amount": book.fee(member, nxt), "effective_from": nxt}


def apply_due_changes(db: Session) -> int:
    """Make members.monthly_amount the fee of the current month for everyone with a fee history
    (a change that was waiting for this month starts now). Re-prices their unpaid months. Commits."""
    from app.services.challan_state import sync_unpaid_monthly_amounts

    month = current_month_business()
    ids = [mid for (mid,) in db.query(MemberFee.member_id).distinct().all()]
    if not ids:
        return 0
    members = db.query(Member).filter(Member.id.in_(ids)).all()
    book = FeeBook(db, members)
    changed = 0
    for member in members:
        fee = book.fee(member, month)
        if fee > 0 and abs(float(member.monthly_amount or 0) - fee) > 0.005:
            member.monthly_amount = fee
            sync_unpaid_monthly_amounts(db, member)
            changed += 1
    if changed:
        db.commit()
    return changed


def run_for_now() -> int:
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        return apply_due_changes(db)
    finally:
        db.close()


def change_from_month(db: Session, member: Member, amount, effective_from: str, reason: Optional[str], *,
                      actor_id: Optional[int], dry_run: bool = False) -> dict:
    """An admin sets the member's fee from a chosen month (past or up to 12 months ahead).

    Months not paid yet from that month on take the new fee; paid or sent months keep what was
    paid. Later fee entries are overridden: kept, marked replaced. No commit (dry_run: the caller
    rolls back). Returns what changed (or would change)."""
    from app.models.models import Challan
    from app.services.challan_state import unpaid_monthly_clause

    month = (effective_from or "").strip()
    if not _MONTH.match(month):
        raise HTTPException(status_code=400, detail="Choose the month the new fee starts from.")
    first = start_month(member)
    now = current_month_business()
    if month < first:
        raise HTTPException(status_code=400, detail=f"The member's first month is {first}; choose that month or later.")
    last = now
    for _ in range(MONTHS_AHEAD):
        last = next_month(last)
    if month > last:
        raise HTTPException(status_code=400, detail="Choose a month at most 12 months ahead.")
    try:
        new = round(float(amount), 2)
    except (TypeError, ValueError):
        new = 0
    if new <= 0 or new > 1_000_000:
        raise HTTPException(status_code=400, detail="Enter the new monthly fee.")
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise HTTPException(status_code=400, detail="Write the reason for the change (the member sees it).")
    if getattr(member, "monthly_member", True) is False:
        raise HTTPException(status_code=400, detail="This member is not a monthly member.")

    book = FeeBook(db, [member])
    before = book.fee(member, prev_month(month) if month > first else month)
    old_at_month = book.fee(member, month)
    if before >= FEE_FLOOR and new < FEE_FLOOR:
        raise HTTPException(status_code=400, detail=(
            f"The fee before this was ₹{before:,.0f}, so the new fee cannot be below ₹{FEE_FLOOR:,.0f}."))

    active = (db.query(MemberFee)
              .filter(MemberFee.member_id == member.id, MemberFee.replaced_at.is_(None))
              .order_by(MemberFee.effective_from, MemberFee.id).all())
    overridden = [r for r in active if r.effective_from >= month]
    later = [r for r in overridden if r.effective_from > month]
    if abs(old_at_month - new) < 0.005 and not later:
        raise HTTPException(status_code=400, detail=f"The fee is already ₹{new:,.0f} from that month.")

    if not active:
        db.add(MemberFee(member_id=member.id, amount=float(member.monthly_amount or 0),
                         effective_from=first, source="start"))
    entry = MemberFee(member_id=member.id, amount=new, effective_from=month, source="admin_from_month",
                      changed_by_user_id=actor_id, note=reason[:300], old_amount=old_at_month)
    db.add(entry)
    db.flush()
    stamp = datetime.utcnow()
    for r in overridden:
        r.replaced_at = stamp
        r.replaced_by_fee_id = entry.id
    db.flush()

    book = FeeBook(db, [member])
    member.monthly_amount = book.fee(member, now)
    repriced, kept = [], 0
    for c in (db.query(Challan).filter(Challan.member_id == member.id, unpaid_monthly_clause())
              .order_by(Challan.month).all()):
        fee = book.fee(member, c.month)
        if fee > 0 and abs(float(c.amount or 0) - fee) > 0.005:
            repriced.append({"id": c.id, "number": c.challan_no or f"CH-{c.id}", "month": c.month,
                             "from": float(c.amount or 0), "to": fee})
            if not dry_run:
                c.amount = fee
    from app.services.challan_state import is_submitted
    from app.models.models import ChallanType
    for c in (db.query(Challan).filter(Challan.member_id == member.id, Challan.type == ChallanType.MONTHLY,
                                       Challan.month >= month).all()):
        if is_submitted(c) and getattr(c.status, "value", c.status) != "rejected":
            kept += 1
    return {
        "member_id": member.id, "effective_from": month, "amount": new, "fee_before": before,
        "old_fee_at_month": old_at_month, "current_fee": float(member.monthly_amount or 0),
        "replaced": [{"effective_from": r.effective_from, "amount": float(r.amount)} for r in later],
        "unpaid_repriced": repriced, "paid_months_kept": kept, "fee_id": entry.id, "dry_run": dry_run,
    }


_MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def month_label(month: str) -> str:
    """"2026-01" -> "Jan 2026"."""
    try:
        y, m = month.split("-")
        return f"{_MONTH_NAMES[int(m) - 1]} {y}"
    except (ValueError, IndexError, AttributeError):
        return str(month)


def tell_admins(db: Session, member: Member, old_amount, new_amount, effective_from: str, *,
                actor_id: Optional[int], reason: Optional[str] = None) -> int:
    """Tell every active admin and superadmin that a member's monthly fee changed (who, from when,
    old and new fee, by whom, why). Call after the change is committed; never raises.
    The member themself is told separately. Returns how many admins were told."""
    from app.models.models import User
    from app.services.notification_service import NotificationService
    from app.utils.admin_codes import actor_label_for

    try:
        name = member.full_name
        user = db.query(User).filter(User.id == member.user_id).first() if member.user_id else None
        if user is not None:
            name = user.full_name or user.username or name
        who = " ".join(x for x in (member.member_code, name) if x) or f"Member #{member.id}"
        by = actor_label_for(db, actor_id, staff=True)
        text = (f"{who}: monthly fee set to ₹{float(new_amount or 0):,.0f} from {month_label(effective_from)} "
                f"(was ₹{float(old_amount or 0):,.0f})")
        text += f", by {by}." if by else "."
        if (reason or "").strip():
            text += f" Reason: {reason.strip()}"
        admins = (db.query(User.id)
                  .filter(User.is_active == True, User.role.in_(["admin", "superadmin"]))  # noqa: E712
                  .all())
    except Exception:
        return 0
    told = 0
    for (admin_id,) in admins:
        if admin_id == member.user_id:
            continue  # their own fee: they get the member's notification
        NotificationService._send_status_notification(
            db, admin_id, "Member fee changed", text, "info",
            category="admin_requests", link_url="/Members", entity_type="member", entity_id=member.id,
        )
        told += 1
    return told
