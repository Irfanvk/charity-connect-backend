"""Admins set a member's fee from a chosen month: unpaid months from then on take it, paid months
keep theirs, later entries are kept but marked replaced, the ₹500 floor, history for members."""
import json
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.models import (AuditLog, Challan, ChallanStatus, ChallanType, Member, MemberFee, Notification, User,
                               UserRole)
from app.routes import member_routes
from app.services import fee_history
from app.utils.auth import create_access_token


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setattr(fee_history, "current_month_business", lambda: "2026-12")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(member_routes.router)

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    db = Session()
    admin = User(username="adm", password_hash="x", role=UserRole.ADMIN, full_name="Admin One", is_active=True)
    mem = User(username="mem", password_hash="x", role=UserRole.MEMBER, full_name="Mem Ber", is_active=True)
    oth = User(username="oth", password_hash="x", role=UserRole.MEMBER, full_name="Oth Er", is_active=True)
    db.add_all([admin, mem, oth])
    db.flush()
    member = Member(user_id=mem.id, member_code="MEM-0050", full_name="Mem Ber", monthly_amount=500,
                    status="active", join_date=date(2024, 8, 1))
    other = Member(user_id=oth.id, member_code="MEM-0051", full_name="Oth Er", monthly_amount=500,
                   status="active", join_date=date(2024, 8, 1))
    admin_member = Member(user_id=admin.id, member_code="MEM-0001", full_name="Admin One", monthly_amount=500,
                          status="active", join_date=date(2024, 8, 1))
    db.add_all([member, other, admin_member])
    db.flush()
    rows = {}
    for month, status, proof in (("2025-11", ChallanStatus.GENERATED, None), ("2025-12", ChallanStatus.GENERATED, None),
                                 ("2026-01", ChallanStatus.GENERATED, None), ("2026-02", ChallanStatus.GENERATED, None),
                                 ("2026-03", ChallanStatus.APPROVED, "x.png"), ("2026-04", ChallanStatus.PENDING, "y.png")):
        c = Challan(member_id=member.id, type=ChallanType.MONTHLY, month=month, amount=500, status=status,
                    entry_source="self", created_by_user_id=mem.id, proof_path=proof)
        db.add(c)
        rows[month] = c
    db.commit()

    def tok(u, role):
        return {"Authorization": "Bearer " + create_access_token({"sub": str(u.id), "role": role})}

    yield {"c": TestClient(app), "db": db, "member": member, "other": other, "admin_member": admin_member,
           "rows": rows, "admin": tok(admin, "admin"), "mem": tok(mem, "member"), "oth": tok(oth, "member")}
    db.close()


def _change(env, member=None, who="admin", **body):
    body = {"amount": 700, "effective_from": "2026-01", "reason": "Asked to pay more from 2026", **body}
    return env["c"].post(f"/members/{(member or env['member']).id}/fee-change", json=body, headers=env[who])


def _amounts(env):
    env["db"].expire_all()
    return {m: env["db"].get(Challan, c.id).amount for m, c in env["rows"].items()}


def test_preview_changes_nothing(env):
    r = _change(env, dry_run=True)
    assert r.status_code == 200, r.text
    out = r.json()
    assert [x["month"] for x in out["unpaid_repriced"]] == ["2026-01", "2026-02"]
    assert out["paid_months_kept"] == 2 and out["old_fee_at_month"] == 500
    assert set(_amounts(env).values()) == {500}
    assert env["db"].query(MemberFee).count() == 0
    assert env["db"].query(AuditLog).count() == 0


def test_change_from_a_past_month(env):
    r = _change(env)
    assert r.status_code == 200, r.text
    assert _amounts(env) == {"2025-11": 500, "2025-12": 500, "2026-01": 700, "2026-02": 700,
                             "2026-03": 500, "2026-04": 500}
    db = env["db"]
    assert db.get(Member, env["member"].id).monthly_amount == 700
    book = fee_history.FeeBook(db, [db.get(Member, env["member"].id)])
    assert book.fee(env["member"].id, "2025-12") == 500 and book.fee(env["member"].id, "2026-01") == 700
    log = db.query(AuditLog).filter(AuditLog.action == "member_fee_change_from_month").one()
    v = json.loads(log.new_values)
    assert v["effective_from"] == "2026-01" and v["reason"] == "Asked to pay more from 2026"
    assert [x["month"] for x in v["unpaid_repriced"]] == ["2026-01", "2026-02"]
    note = db.query(Notification).filter(Notification.title == "Monthly fee changed").one()
    assert "₹700 from Jan 2026" in note.message and "Reason: Asked to pay more" in note.message


def test_floor_500(env):
    assert "cannot be below ₹500" in _change(env, amount=450).json()["detail"]
    db = env["db"]
    db.get(Member, env["member"].id).monthly_amount = 400
    db.commit()
    assert _change(env, amount=300).status_code == 200  # was below 500 before: no floor


def test_later_change_is_replaced_not_deleted(env):
    db = env["db"]
    db.add_all([MemberFee(member_id=env["member"].id, amount=500, effective_from="2024-08", source="start"),
                MemberFee(member_id=env["member"].id, amount=800, effective_from="2027-01", source="request")])
    db.commit()
    out = _change(env, effective_from="2026-06").json()
    assert out["replaced"] == [{"effective_from": "2027-01", "amount": 800.0}]
    assert db.query(MemberFee).count() == 3
    book = fee_history.FeeBook(db, [db.get(Member, env["member"].id)])
    assert book.fee(env["member"].id, "2027-02") == 700
    hist = env["c"].get(f"/members/{env['member'].id}/fees", headers=env["admin"]).json()["history"]
    assert [(h["effective_from"], h["amount"], h["replaced"]) for h in hist] == [
        ("2024-08", 500, False), ("2026-06", 700, False), ("2027-01", 800, True)]
    assert hist[1]["old_amount"] == 500 and hist[1]["note"] == "Asked to pay more from 2026"


def test_who_can_do_and_see_it(env):
    assert _change(env, who="mem").status_code == 403
    assert _change(env, member=env["admin_member"]).status_code == 403  # not your own fee
    _change(env)
    own = env["c"].get(f"/members/{env['member'].id}/fees", headers=env["mem"])
    assert own.status_code == 200
    changed = [h for h in own.json()["history"] if h["source"] == "admin_from_month"][0]
    assert changed["changed_by"] == "the committee" and changed["note"]
    assert env["c"].get(f"/members/{env['member'].id}/fees", headers=env["oth"]).status_code == 403


def test_input_rules(env):
    assert _change(env, reason="").status_code == 400
    assert _change(env, effective_from="2024-01").status_code == 400  # before the first month
    assert _change(env, effective_from="2028-06").status_code == 400  # more than 12 months ahead
    assert _change(env, effective_from="2026-13").status_code == 400
    assert _change(env, amount=500).status_code == 400  # already ₹500 then


def test_member_and_all_admins_are_told(env):
    db = env["db"]
    sup = User(username="sup", password_hash="x", role=UserRole.SUPERADMIN, full_name="Sup Er", is_active=True)
    exe = User(username="exe", password_hash="x", role=UserRole.EXECUTIVE, full_name="Exe Cutive", is_active=True)
    off = User(username="off", password_hash="x", role=UserRole.ADMIN, full_name="Old Admin", is_active=False)
    db.add_all([sup, exe, off])
    db.commit()
    assert _change(env, amount=700, effective_from="2026-01").status_code == 200
    db.expire_all()
    member_note = db.query(Notification).filter(Notification.title == "Monthly fee changed").all()
    admin_notes = db.query(Notification).filter(Notification.title == "Member fee changed").all()
    assert [n.user_id for n in member_note] == [env["member"].user_id]
    told = {n.user_id for n in admin_notes}
    adm_id = db.query(User).filter(User.username == "adm").one().id
    assert told == {adm_id, sup.id}  # active admins and superadmins; not executives, not switched-off admins
    text = admin_notes[0].message
    assert "MEM-0050" in text and "₹700 from Jan 2026" in text and "was ₹500" in text
    assert "Asked to pay more" in text and "admin (" in text


def test_preview_tells_nobody(env):
    assert _change(env, dry_run=True).status_code == 200
    assert env["db"].query(Notification).filter(Notification.title == "Member fee changed").count() == 0


def test_approved_fee_request_tells_admins(env):
    from app.models.models import MemberRequest, RequestStatus, RequestType
    from app.services.request_service import RequestService

    db = env["db"]
    sup = User(username="sup2", password_hash="x", role=UserRole.SUPERADMIN, full_name="Sup Er", is_active=True)
    db.add(sup)
    db.flush()
    req = MemberRequest(member_id=env["member"].id, user_id=env["member"].user_id,
                        request_type=RequestType.MONTHLY_AMOUNT_CHANGE, status=RequestStatus.PENDING,
                        message="Please make it 800", requested_amount=800, current_amount=500)
    db.add(req)
    db.commit()
    RequestService.approve_request(db, {"user_id": sup.id, "role": "superadmin"}, req.id)
    notes = db.query(Notification).filter(Notification.title == "Member fee changed").all()
    assert {n.user_id for n in notes} == {sup.id, db.query(User).filter(User.username == "adm").one().id}
    assert "₹800 from Jan 2027" in notes[0].message and f"request #{req.id}" in notes[0].message
