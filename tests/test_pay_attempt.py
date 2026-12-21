"""A member back from the UPI app says the payment did not go through (and why) or is pending:
only logged in the payment's history, nothing is marked paid or changed."""
import json
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.models import AuditLog, Challan, ChallanStatus, ChallanType, Member, User, UserRole
from app.routes import challan_routes
from app.utils.auth import create_access_token


@pytest.fixture()
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(challan_routes.router)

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
    other = User(username="oth", password_hash="x", role=UserRole.MEMBER, full_name="Oth Er", is_active=True)
    db.add_all([admin, mem, other])
    db.flush()
    member = Member(user_id=mem.id, member_code="MEM-0050", full_name="Mem Ber", monthly_amount=500,
                    status="active", join_date=date(2024, 8, 1))
    member2 = Member(user_id=other.id, member_code="MEM-0051", full_name="Oth Er", monthly_amount=500,
                     status="active", join_date=date(2024, 8, 1))
    db.add_all([member, member2])
    db.flush()

    def challan(month, **kw):
        c = Challan(member_id=kw.pop("member_id", member.id), type=ChallanType.MONTHLY, month=month, amount=500,
                    status=kw.pop("status", ChallanStatus.GENERATED), entry_source="self",
                    created_by_user_id=mem.id, challan_no=kw.pop("no", "PG-2026-0010"), **kw)
        db.add(c)
        return c

    nov, dec = challan("2026-11"), challan("2026-12")
    sent = challan("2026-10", status=ChallanStatus.PENDING, no="PG-2026-0008",
                   proof_path="https://res.cloudinary.com/demo/x.png")
    theirs = challan("2026-11", member_id=member2.id, no="PG-2026-0011")
    db.commit()

    def token(u, role):
        return {"Authorization": "Bearer " + create_access_token({"sub": str(u.id), "role": role})}

    yield {"c": TestClient(app), "db": db, "mem": token(mem, "member"), "other": token(other, "member"),
           "admin": token(admin, "admin"), "nov": nov, "dec": dec, "sent": sent, "theirs": theirs}
    db.close()


def _post(env, who="mem", **body):
    return env["c"].post("/challans/pay-attempt", json=body, headers=env[who])


def test_not_paid_is_logged_on_every_month_and_changes_nothing(env):
    ids = [env["nov"].id, env["dec"].id]
    r = _post(env, challan_ids=ids, outcome="not_paid", reason="balance", app="GPay")
    assert r.status_code == 200, r.text
    assert r.json()["reason"] == "Not enough balance"
    db = env["db"]
    db.expire_all()
    for i in ids:
        c = db.get(Challan, i)
        assert c.status == ChallanStatus.GENERATED and not c.proof_path
    logs = db.query(AuditLog).filter(AuditLog.action == "challan_pay_attempt").all()
    assert sorted(l.entity_id for l in logs) == sorted(ids)
    v = json.loads(logs[0].new_values)
    assert v["outcome"] == "not_paid" and v["reason"] == "balance" and v["app"] == "GPay"


def test_shown_in_history_to_member_and_admin(env):
    _post(env, challan_ids=[env["nov"].id], outcome="not_paid", reason="other", note="Bank server down")
    _post(env, challan_ids=[env["nov"].id], outcome="pending")
    for who in ("mem", "admin"):
        steps = env["c"].get(f"/challans/{env['nov'].id}/history", headers=env[who]).json()["steps"]
        tries = [s for s in steps if s["action"] == "challan_pay_attempt"]
        assert [s["label"] for s in tries] == ["Tried to pay: not paid", "Tried to pay: still pending in the UPI app"]
        assert tries[0]["reason"] == "Other: Bank server down"
        assert tries[1]["reason"] is None


def test_reason_rules(env):
    ids = [env["nov"].id]
    assert _post(env, challan_ids=ids, outcome="not_paid").status_code == 400
    assert _post(env, challan_ids=ids, outcome="not_paid", reason="other").status_code == 400
    assert _post(env, challan_ids=ids, outcome="paid").status_code == 400
    assert _post(env, challan_ids=[], outcome="pending").status_code == 400


def test_only_own_unpaid_payments(env):
    assert _post(env, challan_ids=[env["theirs"].id], outcome="pending").status_code == 404
    assert _post(env, who="other", challan_ids=[env["nov"].id], outcome="pending").status_code == 404
    assert _post(env, challan_ids=[env["sent"].id], outcome="pending").status_code == 409


def test_daily_limit(env, monkeypatch):
    monkeypatch.setattr(challan_routes, "PAY_ATTEMPTS_PER_DAY", 2)
    ids = [env["nov"].id]
    assert _post(env, challan_ids=ids, outcome="pending").status_code == 200
    assert _post(env, challan_ids=ids, outcome="pending").status_code == 200
    assert _post(env, challan_ids=ids, outcome="pending").status_code == 429
