"""Read-only views for superadmins and admins (no new services, nothing changes):

- backup_status: the nightly backup's "last OK" marker and whether the Google Drive copy worked.
- server_version: which code the server runs (git commit and its date).
- checks: one page of green / red checks (duplicates, members waiting, backups, push, WhatsApp,
  scheduler, superadmins without fingerprint sign-in, staff without a member record).
- data_health: members with missing or doubtful details, each with what to fix.
- not_using_app: members with no login, or a login never used, with a free WhatsApp invite link.
- settings_history: who changed a setting, from what to what (already in the audit log).
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import func, text
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.models.models import AuditLog, Member, PasskeyCredential, User, UserRole

BACKUP_ROOT = os.getenv("BACKUP_ROOT", "/root/backups")
REPO_DIR = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ backups

def backup_status() -> dict:
    marker = Path(os.getenv("WIPE_BACKUP_MARKER", os.path.join(BACKUP_ROOT, "last_ok")))
    # os.path.exists/getmtime, not Path.exists: on Python 3.11 Path.exists raises when the
    # folder can't be read (e.g. /root as a non-root user) instead of returning False.
    try:
        mtime = os.path.getmtime(marker)
    except OSError:
        mtime = None
    out = {"installed": mtime is not None, "last_ok_at": None, "age_hours": None, "detail": None,
           "drive": None, "drive_at": None, "ok": False}
    if mtime is not None:
        at = datetime.fromtimestamp(mtime)
        out["last_ok_at"] = at.isoformat(timespec="minutes")
        out["age_hours"] = round((datetime.now() - at).total_seconds() / 3600, 1)
        try:
            out["detail"] = marker.read_text(encoding="utf-8", errors="replace").strip()[:200]
        except OSError:
            pass
        out["ok"] = out["age_hours"] <= 30  # nightly: a day plus some slack
    logs = sorted(glob.glob(os.path.join(BACKUP_ROOT, "logs", "daily_*.log")), key=os.path.getmtime, reverse=True)
    for path in logs[:5]:
        try:
            body = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "Copied to Google Drive" in body or "copy to Google Drive failed" in body:
            out["drive"] = "ok" if "Copied to Google Drive" in body else "failed"
            out["drive_at"] = datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="minutes")
            break
    return out


# ------------------------------------------------------------------ versions

def server_version() -> dict:
    """The git commit the server runs (the deploy does "git pull" in this folder)."""
    try:
        line = subprocess.run(["git", "-C", str(REPO_DIR), "log", "-1", "--format=%h|%cI"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
        sha, when = line.split("|", 1)
        return {"commit": sha, "date": when, "app_version": settings.APP_VERSION}
    except Exception:
        return {"commit": None, "date": None, "app_version": settings.APP_VERSION}


# ------------------------------------------------------------------ checks

def _check(key: str, label: str, ok: bool | None, detail: str, fix: str | None = None) -> dict:
    return {"key": key, "label": label, "state": "ok" if ok else ("warn" if ok is None else "bad"),
            "detail": detail, "fix": fix}


def checks(db: Session) -> dict:
    from app.services import fee_confirm  # noqa: F401  (waiting rule lives there)

    out = []
    from app.services import maintenance_service

    m = maintenance_service.status(db)
    if m["on"]:
        out.append(_check("maintenance", "Maintenance mode", None,
                          "On: nobody but superadmins can save." + (" (a deploy is running)" if m["source"] == "deploy" else ""),
                          "Platform settings → Maintenance → turn it off when you are done." if m["source"] == "switch" else None))
    elif maintenance_service.stale_deploy_flag():
        out.append(_check("maintenance", "Maintenance mode", None,
                          "A deploy left its maintenance flag behind (it no longer counts).",
                          "Check the last deploy on GitHub → Actions."))
    dupes = db.execute(text(
        "SELECT COUNT(*) FROM (SELECT member_id, month FROM challans WHERE UPPER(CAST(type AS TEXT)) = 'MONTHLY' "
        "AND UPPER(CAST(status AS TEXT)) <> 'REJECTED' GROUP BY member_id, month HAVING COUNT(*) > 1) d"
    )).scalar() or 0
    out.append(_check("duplicates", "One payment per member per month", dupes == 0,
                      "No month is entered twice." if not dupes else f"{dupes} member/month pairs have two live payments.",
                      None if not dupes else "Open Payments and reject or cancel the extra one."))

    waiting = db.query(func.count(Member.id)).filter(Member.fee_confirmed == False).scalar() or 0  # noqa: E712
    out.append(_check("waiting_members", "New members waiting for approval", waiting == 0 or None,
                      "None waiting." if not waiting else f"{waiting} new member(s) cannot sign in until approved.",
                      None if not waiting else "Members page → New members to approve."))

    b = backup_status()
    if not b["installed"]:
        out.append(_check("backup", "Nightly backup", None, "No backup marker on this server (or not readable here).",
                          "Run the backup check tool on the PC."))
    else:
        out.append(_check("backup", "Nightly backup", b["ok"],
                          f"Last good backup {b['last_ok_at']} ({b['age_hours']} hours ago).",
                          None if b["ok"] else "The nightly backup did not run: check the server."))
        out.append(_check("drive", "Copy off the server (Google Drive)", b["drive"] == "ok" if b["drive"] else None,
                          {"ok": f"Copied {b['drive_at']}.", "failed": f"The last copy failed ({b['drive_at']})."}.get(b["drive"], "No Drive copy seen in the recent logs."),
                          None if b["drive"] == "ok" else "Check rclone / Google Drive on the server."))

    push = bool(settings.WEB_PUSH_PUBLIC_KEY and settings.WEB_PUSH_PRIVATE_KEY)
    out.append(_check("push", "Phone notifications (web push)", push,
                      "Set up." if push else "Not set up: members only see notifications inside the app."))
    wa = bool(settings.WHATSAPP_ENABLED and settings.WHATSAPP_API_TOKEN and (settings.WHATSAPP_PHONE_NUMBER_ID or settings.WHATSAPP_API_URL))
    out.append(_check("whatsapp", "WhatsApp Business messages", wa or None,
                      "Set up." if wa else "Not set up (optional). Admins can still send reminders from their own WhatsApp."))
    sched = os.getenv("PAYMENT_REMINDER_SCHEDULER", "true").lower() != "false"
    out.append(_check("scheduler", "Automatic reminders and summaries", sched,
                      "Running." if sched else "Switched off (PAYMENT_REMINDER_SCHEDULER=false)."))

    supers = db.query(User).filter(User.role == UserRole.SUPERADMIN, User.is_active == True).all()  # noqa: E712
    with_pk = {uid for (uid,) in db.query(PasskeyCredential.user_id).distinct().all()}
    missing = [u.full_name or u.username for u in supers if u.id not in with_pk]
    out.append(_check("superadmin_passkeys", "Superadmins use fingerprint sign-in", not missing,
                      "All superadmins have it." if not missing else f"Without it: {', '.join(missing)}.",
                      None if not missing else "Profile → Signing in → Turn on for this phone."))

    staff = db.query(User).options(joinedload(User.member)).filter(
        User.role.in_([UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.EXECUTIVE]), User.is_active == True).all()  # noqa: E712
    loose = [u.full_name or u.username for u in staff if u.member is None]
    out.append(_check("staff_members", "Every admin is also a member record", None if loose else True,
                      "Yes." if not loose else f"No member record: {', '.join(loose[:8])}{' …' if len(loose) > 8 else ''}. They can't pay as members.",
                      None if not loose else "Only needed if they pay monthly; otherwise fine."))
    return {"checks": out, "server": server_version(),
            "bad": sum(1 for c in out if c["state"] == "bad"), "warn": sum(1 for c in out if c["state"] == "warn")}


# ------------------------------------------------------------------ data health

def _digits(phone: str | None) -> str:
    return re.sub(r"\D", "", str(phone or ""))


def data_health(db: Session) -> dict:
    members = db.query(Member).options(joinedload(Member.user)).filter(
        func.lower(func.coalesce(Member.status, "active")) == "active").all()

    def row(m, why):
        u = m.user
        return {"member_id": m.id, "member_code": m.member_code, "name": m.full_name,
                "phone": u.phone if u else None, "why": why}

    no_phone = [row(m, "No phone number") for m in members if not _digits(m.user.phone if m.user else None)]
    no_fee = [row(m, "Monthly fee is not set") for m in members
              if getattr(m, "monthly_member", True) is not False and float(m.monthly_amount or 0) <= 0]
    by_phone = defaultdict(list)
    for m in members:
        d = _digits(m.user.phone if m.user else None)
        if len(d) >= 8:
            by_phone[d[-9:]].append(m)
    dup_phone = [row(m, f"Same phone as {', '.join(x.member_code for x in group if x.id != m.id)}")
                 for group in by_phone.values() if len(group) > 1 for m in group]
    no_name = [row(m, "No name") for m in members if not (m.full_name or "").strip()]
    groups = [
        {"key": "no_phone", "title": "No phone number", "hint": "Reminders and WhatsApp can't reach them.", "items": no_phone},
        {"key": "no_fee", "title": "Monthly fee not set", "hint": "They can't pay their monthly fee until it is set.", "items": no_fee},
        {"key": "dup_phone", "title": "Same phone on two members", "hint": "Often a family sharing a phone; check it is right.", "items": dup_phone},
        {"key": "no_name", "title": "No name", "hint": "Add the name so they can be found.", "items": no_name},
    ]
    return {"groups": groups, "total": sum(len(g["items"]) for g in groups), "members_checked": len(members)}


# ------------------------------------------------------------------ members not using the app

def not_using_app(db: Session) -> dict:
    from app.services.settings_service import get_setting, org_name
    from app.utils.invite_share import _normalize_base_url

    base = _normalize_base_url()
    org = org_name(db)
    activation = bool(get_setting(db, "self_activation_enabled"))
    members = db.query(Member).options(joinedload(Member.user)).filter(
        func.lower(func.coalesce(Member.status, "active")) == "active").order_by(Member.member_code.asc()).all()
    no_login, never = [], []
    for m in members:
        u = m.user
        phone = (getattr(u, "whatsapp_phone", None) or (u.phone if u else None)) if u else None
        d = _digits(phone)
        if u is None or not u.is_active:
            msg = (f"Assalamu Alaikum {m.full_name or ''}. {org} has an app where you can see and pay your fees and get "
                   f"receipts. Open {base}/activate and use your member ID {m.member_code}.")
            bucket = no_login
        elif u.last_seen_at is None:
            msg = (f"Assalamu Alaikum {m.full_name or ''}. Your {org} app account is ready: open {base} and sign in "
                   f"with your username {u.username}. Forgot the password? Tap \"Forgot password\".")
            bucket = never
        else:
            continue
        bucket.append({"member_id": m.id, "member_code": m.member_code, "name": m.full_name, "phone": phone,
                       "whatsapp_link": f"https://wa.me/{d}?text={quote(msg)}" if len(d) >= 8 else None})
    return {"activation_enabled": activation, "no_login": no_login, "never_signed_in": never,
            "count": len(no_login) + len(never)}


# ------------------------------------------------------------------ settings history

def settings_history(db: Session, key: str | None = None, limit: int = 50) -> dict:
    q = db.query(AuditLog).options(joinedload(AuditLog.user)).filter(
        AuditLog.action.in_(["app_settings_update", "app_settings_reset"]))
    if key:
        q = q.filter(AuditLog.new_values.like(f'%"{key}"%'))
    rows = q.order_by(AuditLog.id.desc()).limit(limit * 3 if key else limit).all()
    out = []
    for r in rows:
        try:
            old = json.loads(r.old_values or "{}")
            new = json.loads(r.new_values or "{}")
        except ValueError:
            continue
        for k, v in new.items():
            if key and k != key:
                continue
            out.append({"at": r.created_at.isoformat() if r.created_at else None, "key": k,
                        "from": old.get(k), "to": v, "reset": r.action == "app_settings_reset",
                        "by": r.user.actor_label if r.user else None})
    return {"items": out[:limit]}
