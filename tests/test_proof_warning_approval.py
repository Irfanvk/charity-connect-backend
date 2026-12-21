"""A payment with a proof warning ("Same UTR ... as ...") is approved only after the approver was
shown it; what they were shown, what the screenshot said and what they entered is logged."""
import importlib
import json
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.models import AuditLog, BulkChallanGroup, Challan, ChallanStatus, ChallanType, Member, User, UserRole
from app.routes import challan_routes
from app.services import payment_history
from app.utils.auth import create_access_token

admin_router = importlib.import_module("app.routes.admin_router")
WARNING = "Same UTR 866683878153 as PG-2026-0003 (MEM-0001, Oct 2026)"


@pytest.fixture()
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(challan_routes.router)
    app.include_router(admin_router.router)

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    from app.services.notification_service import NotificationService
    monkeypatch.setattr(NotificationService, "dispatch_notification", lambda db, n: None)
    monkeypatch.setattr(NotificationService, "send_payment_receipt_whatsapp", lambda *a, **k: None, raising=False)

    db = Session()
    admin = User(username="adm", password_hash="x", role=UserRole.ADMIN, full_name="Admin One", is_active=True)
    mem = User(username="mem", password_hash="x", role=UserRole.MEMBER, full_name="Mem Ber", is_active=True)
    db.add_all([admin, mem])
    db.flush()
    member = Member(user_id=mem.id, member_code="MEM-0050", full_name="Mem Ber", monthly_amount=500,
                    status="active", join_date=date(2024, 8, 1))
    db.add(member)
    db.flush()
    pending = Challan(member_id=member.id, type=ChallanType.MONTHLY, month="2026-11", amount=500,
                      status=ChallanStatus.PENDING, entry_source="self", created_by_user_id=mem.id,
                      challan_no="PG-2026-0009", proof_path="https://res.cloudinary.com/demo/x.png",
                      proof_duplicate_of=WARNING, proof_utr="866683878153", proof_paid_on=date(2026, 11, 15),
                      proof_amount=500)
    db.add(pending)
    db.commit()
    client = TestClient(app)
    headers = {"Authorization": "Bearer " + create_access_token({"sub": str(admin.id), "role": "admin"})}
    yield {"c": client, "db": db, "h": headers, "pending": pending, "member": member, "admin": admin, "mem": mem}
    db.close()


def _approve(env, **extra):
    body = {"received_on": "2026-11-16", "payment_method": "upi", "transaction_ref": "866683878153",
            "received_amount": 500, **extra}
    return env["c"].patch(f"/challans/{env['pending'].id}/approve", json=body, headers=env["h"])


def test_not_approved_without_being_shown_the_warning(env):
    r = _approve(env)
    assert r.status_code == 409
    assert r.json()["detail"]["proof_warning"] == WARNING
    env["db"].expire_all()
    assert env["db"].get(Challan, env["pending"].id).status == ChallanStatus.PENDING


def test_approved_after_seeing_it_and_logged(env):
    r = _approve(env, seen_proof_warning=True)
    assert r.status_code == 200, r.text
    log = env["db"].query(AuditLog).filter_by(action="challan_approve").one()
    new = json.loads(log.new_values)
    assert log.user_id == env["admin"].id
    assert new["proof_warning"] == WARNING and new["proof_warning_seen"] is True
    assert new["read_from_screenshot"] == {"transaction_ref": "866683878153", "received_on": "2026-11-15",
                                           "received_amount": 500.0}
    assert new["changed_from_screenshot"] == ["received_on"]  # the admin entered the 16th (bank date)

    story = payment_history.history(env["db"], challan=env["db"].get(Challan, env["pending"].id),
                                    viewer_id=None, viewer_is_staff=True)
    step = next(s for s in story["steps"] if s["action"] == "challan_approve")
    assert step["warning"] == WARNING and step["warning_seen"] is True
    assert step["changed_from_screenshot"] == [{"field": "Date received", "from": "2026-11-15", "to": "2026-11-16"}]
    member_view = payment_history.history(env["db"], challan=env["db"].get(Challan, env["pending"].id),
                                          viewer_id=env["mem"].id, viewer_is_staff=False)
    assert "warning" not in next(s for s in member_view["steps"] if s["action"] == "challan_approve")


def test_no_warning_needs_nothing_extra(env):
    env["pending"].proof_duplicate_of = None
    env["db"].commit()
    assert _approve(env).status_code == 200
    new = json.loads(env["db"].query(AuditLog).filter_by(action="challan_approve").one().new_values)
    assert new["proof_warning"] is None and new["proof_warning_seen"] is False


def test_bulk_payment_too(env):
    db, member = env["db"], env["member"]
    rows = [Challan(member_id=member.id, type=ChallanType.MONTHLY, month=m, amount=500, status=ChallanStatus.PENDING,
                    entry_source="self", created_by_user_id=env["mem"].id, bulk_group_id="BCH-0001",
                    proof_duplicate_of=WARNING) for m in ("2026-08", "2026-09")]
    db.add_all(rows)
    db.flush()
    group = BulkChallanGroup(bulk_group_id="BCH-0001", challan_no="PG-2026-0010", member_id=member.id,
                             amount_per_month=500, total_amount=1000, proof_file_id="https://res.cloudinary.com/demo/y.png",
                             status="pending_approval", months_list='["2026-08", "2026-09"]',
                             challan_ids_list=json.dumps([r.id for r in rows]), created_by_user_id=env["mem"].id,
                             proof_duplicate_of=WARNING, proof_amount=1000)
    db.add(group)
    db.commit()
    body = {"approved": True, "received_on": "2026-11-16", "payment_method": "upi", "transaction_ref": "555566667777",
            "received_amount": 1000}
    r = env["c"].patch("/admin/bulk/BCH-0001/approve", json=body, headers=env["h"])
    assert r.status_code == 409 and r.json()["detail"]["proof_warning"] == WARNING
    r = env["c"].patch("/admin/bulk/BCH-0001/approve", json={**body, "seen_proof_warning": True}, headers=env["h"])
    assert r.status_code == 200, r.text
    new = json.loads(db.query(AuditLog).filter_by(action="bulk_approve").one().new_values)
    assert new["proof_warning"] == WARNING and new["proof_warning_seen"] is True
    assert new["changed_from_screenshot"] == []  # only the amount was read, and it matched


def test_proof_link_brings_the_warning_for_staff_only(env):
    from app.routes.file_routes import proof_link
    env["pending"].proof_path = "uploads/proofs/x.png"
    env["db"].commit()
    pid = env["pending"].id
    staff = proof_link(challan_id=pid, current_user={"user_id": env["admin"].id, "role": "admin"}, db=env["db"])
    assert staff["proof_warning"] == WARNING
    own = proof_link(challan_id=pid, current_user={"user_id": env["mem"].id, "role": "member"}, db=env["db"])
    assert own["proof_warning"] is None


def test_reference_check_before_approving(env):
    db, c, h = env["db"], env["c"], env["h"]
    db.add(Challan(member_id=env["member"].id, type=ChallanType.MONTHLY, month="2026-10", amount=500,
                   status=ChallanStatus.APPROVED, entry_source="self", created_by_user_id=env["mem"].id,
                   challan_no="PG-2026-0003", transaction_ref="866683878153"))
    db.commit()
    pid = env["pending"].id
    r = c.get("/challans/reference-check", params={"ref": "866683878153", "challan_id": pid}, headers=h)
    assert r.status_code == 200 and r.json()["duplicate_of"] == "PG-2026-0003 (MEM-0050)"
    r = c.get("/challans/reference-check", params={"ref": "111122223333", "challan_id": pid}, headers=h)
    assert r.json()["duplicate_of"] is None
    member = {"Authorization": "Bearer " + create_access_token({"sub": str(env["mem"].id), "role": "member"})}
    assert c.get("/challans/reference-check", params={"ref": "866683878153"}, headers=member).status_code == 403
