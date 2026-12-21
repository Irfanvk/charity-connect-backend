"""Tools that save admins time (no new services, no extra cost):

- review_queue: every payment waiting to be checked, oldest first, one list (single payments and
  bulk payments), each saying whether THIS admin may approve it (own payment, entered or
  collected it, moved it back...) so the queue skips what someone else must check.
- search: one box for a name, member ID, phone, payment number or bank reference.
- remind_dues: one tap reminds every member who owes N+ months (app notification, at most once
  a day each); members without app notifications come back with a WhatsApp chat link that the
  admin sends from their own WhatsApp (free).
- monthly summary: on the 1st, admins get last month's numbers in one notification.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from urllib.parse import quote

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.models.models import (
    AuditLog, BulkChallanGroup, Challan, ChallanStatus, ChallanType, FundUtilization, Member, Notification,
    NudgeLog, PushSubscription, User, UserRole,
)
from app.services.challan_state import submitted_clause
from app.utils.timezone import now_business, today_business

logger = logging.getLogger(__name__)
ADMIN_ROLES = (UserRole.ADMIN, UserRole.SUPERADMIN)


def _inr(value) -> str:
    v = float(value or 0)
    return f"₹{v:,.0f}" if v.is_integer() else f"₹{v:,.2f}"


def _month_label(month: str | None) -> str:
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%b %Y")
    except (TypeError, ValueError):
        return month or ""


def _claim(db: Session, key: str) -> bool:
    db.add(NudgeLog(key=key))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _notify(db: Session, user: User, title: str, message: str, link: str, category: str, kind: str = "payment") -> None:
    from app.services.notification_service import NotificationService

    n = Notification(user_id=user.id, title=title, message=message, target_role=user.role, type=kind,
                     category=category, link_url=link)
    db.add(n)
    db.commit()
    db.refresh(n)
    try:
        NotificationService.dispatch_notification(db, n)
    except Exception:
        logger.exception("Push for notification %s failed", n.id)


# ------------------------------------------------------------------ review queue

def _blocked_reason(db: Session, current_user: dict, challans: list[Challan], group: BulkChallanGroup | None) -> str | None:
    from app.services import payment_history
    from app.utils.permissions import is_own_member_record

    uid = int(current_user.get("user_id"))
    if str(current_user.get("role", "")).lower() == "executive":
        return "Executives follow up; an admin approves."
    first = challans[0] if challans else None
    member_id = group.member_id if group is not None else (first.member_id if first else None)
    if is_own_member_record(db, current_user, member_id):
        return "Your own payment: another admin checks it."
    creator = group.created_by_user_id if group is not None else None
    for c in challans:
        if (c.entry_source or "") == "admin" and c.created_by_user_id and int(c.created_by_user_id) == uid:
            return "You entered it: another admin checks it."
        if str(getattr(c, "payment_method", "") or "").lower() == "cash" and c.collected_by_user_id and int(c.collected_by_user_id) == uid:
            return "You collected the cash: another admin checks it."
    if group is not None and creator and int(creator) == uid:
        return "You entered it: another admin checks it."
    if uid in payment_history.people_who_changed_it(db, challans, group):
        return "You moved it back or changed it: another admin checks it."
    return None


def _item_common(member: Member | None) -> dict:
    return {
        "member_id": member.id if member else None,
        "member_code": member.member_code if member else None,
        "member_name": member.full_name if member else None,
    }


def review_queue(db: Session, current_user: dict, limit: int = 200) -> dict:
    singles = (
        db.query(Challan)
        .options(joinedload(Challan.member), joinedload(Challan.campaign))
        .filter(Challan.status == ChallanStatus.PENDING, submitted_clause(), Challan.bulk_group_id.is_(None))
        .order_by(func.coalesce(Challan.proof_uploaded_at, Challan.created_at).asc(), Challan.id.asc())
        .limit(limit)
        .all()
    )
    groups = (
        db.query(BulkChallanGroup)
        .filter(BulkChallanGroup.status == "pending_approval")
        .order_by(BulkChallanGroup.created_at.asc())
        .limit(limit)
        .all()
    )
    group_rows: dict[str, list[Challan]] = {}
    if groups:
        for c in db.query(Challan).filter(Challan.bulk_group_id.in_([g.bulk_group_id for g in groups])).all():
            group_rows.setdefault(c.bulk_group_id, []).append(c)
    members = {m.id: m for m in db.query(Member).filter(Member.id.in_(
        {c.member_id for c in singles} | {g.member_id for g in groups})).all()} if (singles or groups) else {}

    from app.models.models import User as U

    def who(uid):
        if not uid:
            return None
        u = db.query(U).filter(U.id == uid).first()
        return u.actor_label if u else None

    items = []
    for c in singles:
        campaign = c.type == ChallanType.CAMPAIGN
        items.append({
            "kind": "single", "id": c.id, "bulk_group_id": None,
            "challan_no": c.challan_no or f"CH-{c.id}",
            **_item_common(members.get(c.member_id)),
            "type": "campaign" if campaign else "monthly",
            "months": [c.month] if c.month else [],
            "campaign_name": c.campaign.title if campaign and c.campaign is not None else None,
            "amount": float(c.amount or 0),
            "payment_method": c.payment_method, "transaction_ref": c.transaction_ref,
            "received_on": c.received_on.isoformat() if c.received_on else None,
            "proof_duplicate_of": getattr(c, "proof_duplicate_of", None),
            "proof_utr": getattr(c, "proof_utr", None),
            "proof_paid_on": c.proof_paid_on.isoformat() if getattr(c, "proof_paid_on", None) else None,
            "proof_amount": getattr(c, "proof_amount", None),
            "entry_source": c.entry_source,
            "reversed_at": c.reversed_at.isoformat() if c.reversed_at else None,
            "reversal_reason": c.reversal_reason, "reversed_by_name": who(c.reversed_by_admin_id),
            "sent_at": (c.proof_uploaded_at or c.created_at).isoformat() if (c.proof_uploaded_at or c.created_at) else None,
            "blocked_reason": _blocked_reason(db, current_user, [c], None),
        })
    for g in groups:
        rows = group_rows.get(g.bulk_group_id, [])
        try:
            months = sorted(json.loads(g.months_list or "[]"))
        except ValueError:
            months = sorted(c.month for c in rows if c.month)
        items.append({
            "kind": "bulk", "id": None, "bulk_group_id": g.bulk_group_id,
            "challan_no": g.challan_no or g.bulk_group_id,
            **_item_common(members.get(g.member_id)),
            "type": "monthly", "months": months, "campaign_name": None,
            "amount": float(g.total_amount or 0),
            "payment_method": g.payment_method, "transaction_ref": g.transaction_ref,
            "received_on": g.received_on.isoformat() if g.received_on else None,
            "proof_duplicate_of": getattr(g, "proof_duplicate_of", None),
            "proof_utr": getattr(g, "proof_utr", None),
            "proof_paid_on": g.proof_paid_on.isoformat() if getattr(g, "proof_paid_on", None) else None,
            "proof_amount": getattr(g, "proof_amount", None),
            "entry_source": rows[0].entry_source if rows else None,
            "reversed_at": g.reversed_at.isoformat() if g.reversed_at else None,
            "reversal_reason": g.reversal_reason, "reversed_by_name": who(g.reversed_by_admin_id),
            "sent_at": g.created_at.isoformat() if g.created_at else None,
            "blocked_reason": _blocked_reason(db, current_user, rows, g) if rows else "This payment has no months left.",
        })
    items.sort(key=lambda i: i["sent_at"] or "")
    mine = [i for i in items if not i["blocked_reason"]]
    return {"items": items, "count": len(items), "can_check": len(mine)}


# ------------------------------------------------------------------ search

def search(db: Session, q: str, limit: int = 8) -> dict:
    term = (q or "").strip()
    if len(term) < 2:
        return {"members": [], "payments": [], "q": term}
    like = f"%{term.lower()}%"
    digits = "".join(ch for ch in term if ch.isdigit())
    member_q = (
        db.query(Member).outerjoin(User, User.id == Member.user_id)
        .filter(or_(
            func.lower(func.coalesce(Member.full_name, "")).like(like),
            func.lower(Member.member_code).like(like),
            func.lower(func.coalesce(User.username, "")).like(like),
            *( [func.coalesce(User.phone, "").like(f"%{digits}%")] if len(digits) >= 4 else [] ),
        ))
        .order_by(Member.member_code.asc())
        .limit(limit)
    )
    members = [{
        "id": m.id, "member_code": m.member_code, "name": m.full_name,
        "phone": m.user.phone if m.user else None, "status": m.status or "active",
    } for m in member_q.all()]

    pay_filters = [func.lower(func.coalesce(Challan.challan_no, "")).like(like),
                   func.lower(func.coalesce(Challan.transaction_ref, "")).like(like)]
    if term.upper().startswith("CH-") and term[3:].isdigit():
        pay_filters.append(Challan.id == int(term[3:]))
    pays = (
        db.query(Challan).options(joinedload(Challan.member))
        .filter(or_(*pay_filters)).order_by(Challan.id.desc()).limit(limit * 3).all()
    )
    seen = set()
    payments = []
    for c in pays:
        key = c.bulk_group_id or c.challan_no or f"CH-{c.id}"
        if key in seen:
            continue
        seen.add(key)
        payments.append({
            "id": c.id, "bulk_group_id": c.bulk_group_id, "number": c.challan_no or f"CH-{c.id}",
            "member_code": c.member.member_code if c.member else None,
            "member_name": c.member.full_name if c.member else None,
            "month": c.month, "amount": float(c.amount or 0),
            "status": getattr(c.status, "value", c.status), "transaction_ref": c.transaction_ref,
        })
        if len(payments) >= limit:
            break
    return {"members": members, "payments": payments, "q": term}


# ------------------------------------------------------------------ remind everyone who owes

def _wa_link(phone: str | None, text: str) -> str | None:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return f"https://wa.me/{digits}?text={quote(text)}" if len(digits) >= 8 else None


def remind_dues(db: Session, current_user: dict, min_months: int = 2, send: bool = False) -> dict:
    """Preview (send=False) or send (send=True) a reminder to every active member owing
    min_months+ months. Each member gets at most one such reminder a day."""
    from app.services import report_service
    from app.services.settings_service import org_name
    from app.utils.invite_share import _normalize_base_url

    min_months = max(1, min(int(min_months or 2), 24))
    data = report_service.dues(db, min_months=min_months, status="active", sort="amount_desc")
    rows = [r for r in data["members"] if r["months_due"] >= min_months and r["amount_due"] > 0]
    members = {m.id: m for m in db.query(Member).options(joinedload(Member.user)).filter(
        Member.id.in_([r["id"] for r in rows])).all()} if rows else {}
    with_push = {uid for (uid,) in db.query(PushSubscription.user_id).filter(
        PushSubscription.is_active == True).distinct().all()}  # noqa: E712
    today = today_business().isoformat()
    link = f"{_normalize_base_url()}/Challans?pay=1"
    org = org_name(db)
    out, sent, already = [], 0, 0
    for r in rows:
        m = members.get(r["id"])
        user = m.user if m else None
        months_text = ", ".join(_month_label(x) for x in r["due_months"][:6]) + (
            f" and {len(r['due_months']) - 6} more" if len(r["due_months"]) > 6 else "")
        message = (
            f"Assalamu Alaikum {r['name']}. A gentle reminder from {org}: {_inr(r['amount_due'])} is due for "
            f"{r['months_due']} month{'s' if r['months_due'] != 1 else ''} ({months_text}). "
            f"Pay in the app: {link}"
        )
        status = "no_login"
        if user is not None and user.is_active:
            if send:
                if _claim(db, f"dues-remind:{m.id}:{today}"):
                    _notify(db, user, "Payment reminder", message, "/Challans?pay=1", "reminders")
                    sent += 1
                    status = "sent"
                else:
                    already += 1
                    status = "already_today"
            else:
                status = "will_send"
        out.append({
            "member_id": r["id"], "member_code": r["member_code"], "name": r["name"],
            "months_due": r["months_due"], "amount_due": r["amount_due"],
            "has_app_notifications": bool(user and user.id in with_push),
            "status": status,
            "whatsapp_link": _wa_link(r.get("whatsapp_phone") or r.get("phone"), message),
        })
    if send:
        db.add(AuditLog(user_id=current_user.get("user_id"), action="dues_reminder_sent", entity_type="Member",
                        entity_id=0, new_values=json.dumps({"min_months": min_months, "sent": sent,
                                                            "already_today": already, "members": len(out)})))
        db.commit()
    return {"min_months": min_months, "members": out, "count": len(out), "sent": sent, "already_today": already,
            "without_app_notifications": sum(1 for o in out if not o["has_app_notifications"])}


# ------------------------------------------------------------------ monthly summary

def month_summary(db: Session, month: str) -> dict:
    """Numbers for one month: collected (approved, by date received), waiting now, owed now, fund use."""
    from app.services import report_service

    start = datetime.strptime(month, "%Y-%m").date()
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    when = func.coalesce(Challan.received_on, func.date(Challan.approved_at))
    paid = db.query(func.coalesce(func.sum(Challan.amount), 0), func.count(func.distinct(Challan.member_id))).filter(
        Challan.status == ChallanStatus.APPROVED, when >= start, when < end).one()
    waiting = db.query(func.coalesce(func.sum(Challan.amount), 0), func.count(Challan.id)).filter(
        Challan.status == ChallanStatus.PENDING, submitted_clause()).one()
    fund = db.query(func.coalesce(func.sum(FundUtilization.amount), 0)).filter(
        FundUtilization.status == "approved", FundUtilization.date >= start, FundUtilization.date < end).scalar()
    dues = report_service.dues(db, min_months=1, status="active")
    return {
        "month": month, "collected": float(paid[0] or 0), "paying_members": int(paid[1] or 0),
        "waiting_amount": float(waiting[0] or 0), "waiting_count": int(waiting[1] or 0),
        "owed_amount": float(dues["total_amount_due"] or 0), "owing_members": int(dues["members_with_dues"] or 0),
        "fund_used": float(fund or 0),
    }


def run_monthly_summary(db: Session) -> dict:
    now = now_business()
    if now.day != 1 or now.hour < 9:
        return {"status": "not_today"}
    last = (now.date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    if not _claim(db, f"monthly-summary:{last}"):
        return {"status": "already_sent"}
    s = month_summary(db, last)
    message = (
        f"{_month_label(last)}: {_inr(s['collected'])} collected from {s['paying_members']} members. "
        f"Now: {_inr(s['waiting_amount'])} waiting to be checked ({s['waiting_count']}), "
        f"{_inr(s['owed_amount'])} still owed by {s['owing_members']} members. "
        f"Fund use in {_month_label(last)}: {_inr(s['fund_used'])}."
    )
    admins = db.query(User).filter(User.role.in_(ADMIN_ROLES), User.is_active == True).all()  # noqa: E712
    for admin in admins:
        try:
            _notify(db, admin, f"Monthly summary · {_month_label(last)}", message, "/Reports", "admin_payment_reviews", "info")
        except Exception:
            logger.exception("Monthly summary failed for admin %s", admin.id)
            db.rollback()
    return {"status": "sent", "admins": len(admins), **s}


def run_for_now() -> dict:
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        return run_monthly_summary(db)
    finally:
        db.close()
