"""Payments a member started but never finished (no proof handed in).

A challan is "unfinished" when the member created it themselves (entry_source
"self"), it is still generated/pending, and nothing was handed in (see
challan_state.submitted_clause). The "not paid yet" rows from the 2026-04
import and admin entries are never included.

- Members get a reminder 48 hours after creating one, and one follow-up at 7 days.
  Several due on the same run are sent as one notification.
- Admins get one summary each morning (from 09:00 IST) listing those open 48+ hours.
- A month that was since paid with another challan is a leftover: no reminders,
  shown to admins as "already paid" so they can cancel it.
Every send is logged in ``nudge_logs`` by a unique key, so nothing goes twice.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, not_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.models.models import (
    Challan, ChallanStatus, ChallanType, Member, Notification, NudgeLog, User, UserRole,
)
from app.services.challan_state import submitted_clause
from app.services.settings_service import get_setting
from app.utils.timezone import now_business, now_utc

logger = logging.getLogger(__name__)

FIRST_AFTER = timedelta(hours=48)
FOLLOW_UP_AFTER = timedelta(days=7)
MIN_GAP = timedelta(days=3)          # never two reminders for one challan closer than this
DIGEST_FROM_HOUR = 9                 # IST
DIGEST_MAX_LINES = 8
MEMBER_LINK = "/Challans?unfinished=1"
ADMIN_LINK = "/Unfinished"


def _now_naive(db: Session) -> datetime:
    """"Now" on the database's own clock, the one that stamped created_at / sent_at
    (server_default now() follows the database's time zone, which may not be UTC)."""
    value = db.query(func.now()).scalar()
    if isinstance(value, str):  # SQLite returns text in UTC
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return now_utc().replace(tzinfo=None)


def _unfinished_clause():
    # created_by_user_id: the 2026-04 import also marked its "not paid yet" rows "self",
    # but without a creator; a payment a member really started always has one.
    return and_(
        func.coalesce(Challan.entry_source, "") == "self",
        Challan.created_by_user_id.isnot(None),
        Challan.status.in_([ChallanStatus.GENERATED, ChallanStatus.PENDING]),
        not_(submitted_clause()),
    )


def _paid_months(db: Session, member_ids: set[int]) -> set[tuple[int, str]]:
    """(member_id, month) pairs already approved or handed in with another challan."""
    if not member_ids:
        return set()
    rows = db.query(Challan.member_id, Challan.month).filter(
        Challan.member_id.in_(member_ids),
        Challan.type == ChallanType.MONTHLY,
        Challan.status.in_([ChallanStatus.APPROVED, ChallanStatus.PENDING]),
        submitted_clause(),
    ).all()
    return {(m, month) for m, month in rows if month}


def _sent_keys(db: Session, prefixes: list[str]) -> dict[str, datetime]:
    if not prefixes:
        return {}
    rows = db.query(NudgeLog.key, NudgeLog.sent_at).filter(NudgeLog.key.in_(prefixes)).all()
    return {k: t for k, t in rows}


def _amount(value) -> str:
    v = float(value or 0)
    return f"₹{v:,.0f}" if v.is_integer() else f"₹{v:,.2f}"


def _month_label(month: str | None) -> str:
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%b %Y")
    except (TypeError, ValueError):
        return month or ""


def _what(challan: Challan) -> str:
    if challan.type == ChallanType.MONTHLY:
        return _month_label(challan.month)
    title = challan.campaign.title if challan.campaign is not None else "a campaign"
    return title


def _key(challan_id: int, kind: str) -> str:
    return f"challan:{challan_id}:{kind}"


def _log(db: Session, key: str) -> bool:
    """Claim a key. False if it was already used (another run sent it)."""
    db.add(NudgeLog(key=key))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _notify(db: Session, user_id: int, role, title: str, message: str, link: str, category: str) -> None:
    from app.services.notification_service import NotificationService

    notification = Notification(
        user_id=user_id, title=title, message=message, target_role=role,
        type="payment", category=category, link_url=link,
    )
    db.add(notification)
    db.commit()
    db.refresh(notification)
    try:
        NotificationService.dispatch_notification(db, notification)
    except Exception:
        logger.exception("Push for unfinished-payment notification %s failed", notification.id)


def _rows(db: Session, member_id: int | None = None):
    query = (
        db.query(Challan)
        .options(joinedload(Challan.member).joinedload(Member.user), joinedload(Challan.campaign))
        .filter(_unfinished_clause())
    )
    if member_id is not None:
        query = query.filter(Challan.member_id == member_id)
    return query.order_by(Challan.created_at.asc(), Challan.id.asc()).all()


def list_unfinished(db: Session, min_hours: int = 48, member_id: int | None = None) -> dict:
    now = _now_naive(db)
    challans = [c for c in _rows(db, member_id) if c.created_at is None or now - c.created_at >= timedelta(hours=min_hours)]
    paid = _paid_months(db, {c.member_id for c in challans})
    keys = []
    for c in challans:
        keys += [_key(c.id, "48h"), _key(c.id, "7d"), _key(c.id, f"manual:{now_business().date().isoformat()}")]
    sent = _sent_keys(db, keys)
    items = []
    for c in challans:
        member = c.member
        user = member.user if member is not None else None
        hours = int((now - c.created_at).total_seconds() // 3600) if c.created_at else None
        reminders = [k for k in ("48h", "7d") if _key(c.id, k) in sent]
        items.append({
            "id": c.id,
            "challan_no": c.challan_no or f"CH-{c.id}",
            "member_id": c.member_id,
            "member_code": member.member_code if member is not None else None,
            "member_name": (member.full_name if member is not None else None) or (user.full_name if user else None),
            "phone": user.phone if user else None,
            "type": c.type.value if hasattr(c.type, "value") else c.type,
            "month": c.month,
            "campaign_id": c.campaign_id,
            "campaign_title": c.campaign.title if c.campaign is not None else None,
            "what": _what(c),
            "amount": float(c.amount or 0),
            # real UTC time, worked out from the age (created_at follows the database clock)
            "created_at": (now_utc() - (now - c.created_at)).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"
            if c.created_at else None,
            "hours_open": hours,
            "reminders_sent": reminders,
            "reminded_today": _key(c.id, f"manual:{now_business().date().isoformat()}") in sent,
            "already_paid": c.type == ChallanType.MONTHLY and (c.member_id, c.month) in paid,
        })
    return {"items": items, "count": len(items), "min_hours": min_hours}


def _member_message(member: Member, user: User, challans: list[Challan], follow_up: bool) -> tuple[str, str]:
    name = (member.full_name or user.full_name or "").strip()
    lines = ", ".join(f"{_what(c)} ({_amount(c.amount)})" for c in challans)
    many = len(challans) > 1
    title = "Gentle reminder: payment not finished" if follow_up else "Your payment is not finished"
    body = (
        f"Assalamu Alaikum{(' ' + name) if name else ''}. "
        f"You started {'these payments' if many else 'a payment'} but no proof has been uploaded yet: {lines}. "
        f"Please open My payments and upload the proof, or cancel {'them' if many else 'it'} if you started "
        f"{'them' if many else 'it'} by mistake."
    )
    return title, body


def run_member_reminders(db: Session) -> dict:
    now = _now_naive(db)
    challans = _rows(db)
    paid = _paid_months(db, {c.member_id for c in challans})
    keys = [k for c in challans for k in (_key(c.id, "48h"), _key(c.id, "7d"))]
    sent = _sent_keys(db, keys)

    due: dict[int, dict[str, list[Challan]]] = {}
    for c in challans:
        member = c.member
        user = member.user if member is not None else None
        if c.created_at is None or user is None or not user.is_active:
            continue
        if c.type == ChallanType.MONTHLY and (c.member_id, c.month) in paid:
            continue
        age = now - c.created_at
        first_at = sent.get(_key(c.id, "48h"))
        if first_at is None:
            if age >= FIRST_AFTER:
                due.setdefault(c.member_id, {}).setdefault("48h", []).append(c)
        elif _key(c.id, "7d") not in sent and age >= FOLLOW_UP_AFTER and now - first_at >= MIN_GAP:
            due.setdefault(c.member_id, {}).setdefault("7d", []).append(c)

    counts = {"members": 0, "first": 0, "follow_up": 0}
    for groups in due.values():
        for kind, items in groups.items():
            claimed = [c for c in items if _log(db, _key(c.id, kind))]
            if not claimed:
                continue
            member = claimed[0].member
            title, body = _member_message(member, member.user, claimed, follow_up=(kind == "7d"))
            try:
                _notify(db, member.user.id, member.user.role, title, body, MEMBER_LINK, "reminders")
            except Exception:
                logger.exception("Unfinished-payment reminder failed for member %s", member.id)
                db.rollback()
                continue
            counts["members"] += 1
            counts["first" if kind == "48h" else "follow_up"] += len(claimed)
    return counts


def run_admin_digest(db: Session) -> dict:
    now_ist = now_business()
    if now_ist.hour < DIGEST_FROM_HOUR:
        return {"status": "too_early"}
    data = list_unfinished(db, min_hours=48)
    if not data["items"]:
        return {"status": "nothing_open"}
    if not _log(db, f"admin-digest:{now_ist.date().isoformat()}"):
        return {"status": "already_sent"}

    open_items = [i for i in data["items"] if not i["already_paid"]]
    leftovers = len(data["items"]) - len(open_items)
    by_member: dict[int, list[dict]] = {}
    for item in open_items:
        by_member.setdefault(item["member_id"], []).append(item)
    lines = []
    for items in list(by_member.values())[:DIGEST_MAX_LINES]:
        who = items[0]["member_code"] or items[0]["member_name"] or "Member"
        lines.append(f"{who} ({', '.join(i['what'] for i in items)})")
    more = len(by_member) - len(lines)
    parts = []
    if open_items:
        parts.append(
            f"{len(open_items)} payment{'s' if len(open_items) != 1 else ''} started by "
            f"{len(by_member)} member{'s' if len(by_member) != 1 else ''} not finished for 2+ days: "
            + "; ".join(lines) + (f"; and {more} more" if more > 0 else "") + "."
        )
    if leftovers:
        parts.append(f"{leftovers} leftover{'s' if leftovers != 1 else ''} for months already paid can be cancelled.")
    message = " ".join(parts)

    from app.services.notification_service import NotificationService

    admins = db.query(User).filter(User.role.in_([UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.EXECUTIVE]), User.is_active == True).all()  # noqa: E712
    for admin in admins:
        try:
            _notify(db, admin.id, admin.role, "Unfinished payments", message, ADMIN_LINK, "admin_payment_reviews")
        except Exception:
            logger.exception("Unfinished-payment summary failed for admin %s", admin.id)
            db.rollback()
    return {"status": "sent", "admins": len(admins), "open": len(open_items), "leftovers": leftovers}


def remind_now(db: Session, current_user: dict, challan_id: int) -> dict:
    """An admin sends one reminder now for this challan (at most once a day)."""
    challan = db.query(Challan).filter(Challan.id == challan_id).filter(_unfinished_clause()).first()
    if challan is None:
        raise HTTPException(status_code=404, detail="This payment is no longer unfinished")
    member = challan.member
    user = member.user if member is not None else None
    if user is None or not user.is_active:
        raise HTTPException(status_code=400, detail="This member has no active login to send a reminder to")
    if not _log(db, _key(challan.id, f"manual:{now_business().date().isoformat()}")):
        raise HTTPException(status_code=409, detail="A reminder for this payment was already sent today")
    title, body = _member_message(member, user, [challan], follow_up=True)
    _notify(db, user.id, user.role, title, body, MEMBER_LINK, "reminders")
    from app.utils.audit import log_audit

    log_audit(
        db, user_id=current_user.get("user_id"), action="challan_unfinished_remind",
        entity_type="Challan", entity_id=challan.id,
        new_values={"member_id": challan.member_id, "what": _what(challan)}, auto_commit=True,
    )
    return {"status": "sent", "challan_id": challan.id}


CANCEL_MAX = 500


def cancel_many(db: Session, current_user: dict, challan_ids: list[int], reason: str | None) -> dict:
    """An admin cancels many unfinished payments at once (any members). Only payments still
    unfinished (no proof, never approved) are cancelled; the rest are skipped with why. Each
    one is logged like a single cancel; each member gets ONE notification listing theirs."""
    from app.services.challan_service import ChallanService
    from app.services.notification_service import NotificationService
    from app.utils.audit import log_audit
    from app.utils.permissions import is_own_member_record

    ids = sorted({int(i) for i in challan_ids or []})
    if not ids:
        raise HTTPException(status_code=400, detail="Pick at least one payment.")
    if len(ids) > CANCEL_MAX:
        raise HTTPException(status_code=400, detail=f"Pick at most {CANCEL_MAX} payments at a time.")
    reason = (reason or "").strip()[:300] or None
    rows = {c.id: c for c in db.query(Challan).options(joinedload(Challan.member).joinedload(Member.user))
            .filter(Challan.id.in_(ids)).filter(_unfinished_clause()).all()}
    skipped = []
    by_member: dict[int, list[tuple[str, float]]] = {}
    owners: dict[int, int] = {}
    cancelled = []
    own_cache: dict[int, bool] = {}
    for cid in ids:
        c = rows.get(cid)
        if c is None:
            skipped.append({"id": cid, "why": "No longer unfinished (proof handed in, approved or already cancelled)."})
            continue
        if c.reversed_at is not None:
            skipped.append({"id": cid, "why": "Was approved before, so it stays on record."})
            continue
        if c.member_id not in own_cache:
            own_cache[c.member_id] = is_own_member_record(db, current_user, c.member_id)
        if own_cache[c.member_id]:
            skipped.append({"id": cid, "why": "Your own payment: another admin must cancel it."})
            continue
        snapshot = {"status": getattr(c.status, "value", c.status), "member_id": c.member_id,
                    "amount": float(c.amount or 0), "month": c.month, "challan_no": c.challan_no}
        what, amount = _what(c), float(c.amount or 0)
        owner = c.member.user if c.member is not None else None
        member_id = c.member_id
        ChallanService.delete_challan(db, cid)
        log_audit(db, user_id=current_user.get("user_id"), action="challan_delete", entity_type="Challan",
                  entity_id=cid, old_values=snapshot,
                  new_values={"deleted": True, "reason": reason, "bulk": True, "from": "unfinished_payments"},
                  auto_commit=True)
        cancelled.append(cid)
        if owner is not None and owner.is_active and owner.id != current_user.get("user_id"):
            owners[member_id] = owner.id
            by_member.setdefault(member_id, []).append((what, amount))

    for member_id, items in by_member.items():
        lines = ", ".join(f"{w} (₹{a:,.0f})" for w, a in items)
        many = len(items) > 1
        message = (f"An admin cancelled your unfinished payment{'s' if many else ''} for {lines}."
                   + (f" Reason: {reason.rstrip('.')}." if reason else "")
                   + " You can start a new payment any time from My payments.")
        NotificationService._send_status_notification(
            db, owners[member_id], "Payment cancelled" if not many else "Payments cancelled", message, "payment",
            category="reminders", link_url="/Challans",
        )
    return {"cancelled": len(cancelled), "challan_ids": cancelled, "members": len({rows[i].member_id for i in cancelled}) if cancelled else 0,
            "skipped": skipped}


WEEKLY_OLD_DAYS = 30


def run_weekly_cleanup(db: Session) -> dict:
    """Sundays (from 09:00 IST): tell admins and superadmins how many unfinished payments are
    old (30+ days) or leftovers for months already paid, so they can clean them up."""
    now_ist = now_business()
    if now_ist.weekday() != 6 or now_ist.hour < DIGEST_FROM_HOUR:
        return {"status": "not_sunday_morning"}
    data = list_unfinished(db, min_hours=0)
    old = [i for i in data["items"] if (i["hours_open"] or 0) >= WEEKLY_OLD_DAYS * 24 and not i["already_paid"]]
    leftovers = [i for i in data["items"] if i["already_paid"]]
    if not old and not leftovers:
        return {"status": "nothing_old"}
    if not _log(db, f"admin-weekly-cleanup:{now_ist.date().isoformat()}"):
        return {"status": "already_sent"}
    members = {i["member_id"] for i in old + leftovers}
    many = [m for m in members if sum(1 for i in data["items"] if i["member_id"] == m) >= 3]
    parts = [f"{len(data['items'])} unfinished payment{'s' if len(data['items']) != 1 else ''} in all."]
    if old:
        parts.append(f"{len(old)} open {WEEKLY_OLD_DAYS}+ days.")
    if leftovers:
        parts.append(f"{len(leftovers)} for months already paid (safe to cancel).")
    if many:
        parts.append(f"{len(many)} member{'s' if len(many) != 1 else ''} with 3 or more.")
    parts.append("Open Unfinished payments to cancel them in one go.")
    message = " ".join(parts)
    admins = db.query(User).filter(User.role.in_([UserRole.ADMIN, UserRole.SUPERADMIN]), User.is_active == True).all()  # noqa: E712
    for admin in admins:
        try:
            _notify(db, admin.id, admin.role, "Weekly clean-up: unfinished payments", message, ADMIN_LINK + "?min=720",
                    "admin_payment_reviews")
        except Exception:
            logger.exception("Weekly clean-up summary failed for admin %s", admin.id)
            db.rollback()
    return {"status": "sent", "admins": len(admins), "old": len(old), "leftovers": len(leftovers)}


def run_for_now() -> dict:
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        try:
            moved_back = run_moved_back_reminder(db)
        except Exception:
            logger.exception("Moved-back reminder failed")
            db.rollback()
            moved_back = {"status": "failed"}
        if not get_setting(db, "unfinished_payment_reminders"):
            return {"status": "disabled", "moved_back": moved_back}
        try:
            weekly = run_weekly_cleanup(db)
        except Exception:
            logger.exception("Weekly clean-up summary failed")
            db.rollback()
            weekly = {"status": "failed"}
        return {"members": run_member_reminders(db), "admins": run_admin_digest(db), "moved_back": moved_back,
                "weekly": weekly}
    finally:
        db.close()


# ------------------------------------------------------------------ moved back, not approved again

MOVED_BACK_REMIND_AFTER_DAYS = 7
MOVED_BACK_LINK = "/Unfinished?view=moved-back"


def list_moved_back(db: Session) -> dict:
    """Payments that were approved, then moved back for checking, and are still waiting (oldest first)."""
    from app.models.models import BulkChallanGroup

    now = datetime.utcnow()  # reversed_at is stored in UTC
    groups = (
        db.query(BulkChallanGroup)
        .filter(BulkChallanGroup.reversed_at.isnot(None), BulkChallanGroup.status == "pending_approval")
        .all()
    )
    group_ids = {g.bulk_group_id for g in groups}
    challans = (
        db.query(Challan)
        .options(joinedload(Challan.member).joinedload(Member.user), joinedload(Challan.campaign))
        .filter(Challan.reversed_at.isnot(None), Challan.status == ChallanStatus.PENDING)
        .all()
    )
    users = {}

    def who(user_id):
        if not user_id:
            return None
        if user_id not in users:
            users[user_id] = db.query(User).filter(User.id == user_id).first()
        u = users[user_id]
        return u.actor_label if u is not None else None

    def when(value):
        return value.isoformat(timespec="seconds") + "Z" if value else None

    items = []
    for g in groups:
        member = db.query(Member).filter(Member.id == g.member_id).first()
        months = sorted(c.month for c in challans if c.bulk_group_id == g.bulk_group_id and c.month)
        if not months:
            try:
                import json

                months = sorted(json.loads(g.months_list or "[]"))
            except ValueError:
                months = []
        what = (f"{_month_label(months[0])} – {_month_label(months[-1])} ({len(months)} months)"
                if len(months) > 1 else (_month_label(months[0]) if months else "Monthly fee"))
        items.append({
            "kind": "bulk", "id": None, "bulk_group_id": g.bulk_group_id,
            "number": g.challan_no or g.bulk_group_id,
            "member_id": g.member_id,
            "member_code": member.member_code if member is not None else None,
            "member_name": member.full_name if member is not None else None,
            "what": what, "amount": float(g.total_amount or 0),
            "moved_back_at": when(g.reversed_at), "days": (now - g.reversed_at).days,
            "reason": g.reversal_reason, "moved_back_by": who(g.reversed_by_admin_id),
        })
    for c in challans:
        if c.bulk_group_id and c.bulk_group_id in group_ids:
            continue
        member = c.member
        items.append({
            "kind": "single", "id": c.id, "bulk_group_id": None,
            "number": c.challan_no or f"CH-{c.id}",
            "member_id": c.member_id,
            "member_code": member.member_code if member is not None else None,
            "member_name": member.full_name if member is not None else None,
            "what": _what(c), "amount": float(c.amount or 0),
            "moved_back_at": when(c.reversed_at), "days": (now - c.reversed_at).days,
            "reason": c.reversal_reason, "moved_back_by": who(c.reversed_by_admin_id),
        })
    items.sort(key=lambda i: i["moved_back_at"] or "")
    return {"items": items, "count": len(items), "remind_after_days": MOVED_BACK_REMIND_AFTER_DAYS}


def run_moved_back_reminder(db: Session) -> dict:
    """Once a week per payment, tell admins about payments moved back 7+ days ago and not approved again."""
    if now_business().hour < DIGEST_FROM_HOUR:
        return {"status": "too_early"}
    due = []
    for item in list_moved_back(db)["items"]:
        if item["days"] < MOVED_BACK_REMIND_AFTER_DAYS:
            continue
        ref = item["bulk_group_id"] or item["id"]
        week = item["days"] // MOVED_BACK_REMIND_AFTER_DAYS
        if _log(db, f"moved-back:{item['kind']}:{ref}:{(item['moved_back_at'] or '')[:10]}:{week}"):
            due.append(item)
    if not due:
        return {"status": "nothing_due"}
    lines = [f"{i['member_code'] or i['member_name'] or 'Member'} ({i['what']}, {i['days']} days)" for i in due[:DIGEST_MAX_LINES]]
    more = len(due) - len(lines)
    message = (
        f"{len(due)} payment{'s' if len(due) != 1 else ''} moved back for checking "
        f"{'are' if len(due) != 1 else 'is'} still not approved again: " + "; ".join(lines)
        + (f"; and {more} more" if more > 0 else "") + ". Until approved, this money is not counted."
    )
    admins = db.query(User).filter(User.role.in_([UserRole.ADMIN, UserRole.SUPERADMIN]), User.is_active == True).all()  # noqa: E712
    for admin in admins:
        try:
            _notify(db, admin.id, admin.role, "Payments waiting to be approved again", message,
                    MOVED_BACK_LINK, "admin_payment_reviews")
        except Exception:
            logger.exception("Moved-back reminder failed for admin %s", admin.id)
            db.rollback()
    return {"status": "sent", "payments": len(due), "admins": len(admins)}
