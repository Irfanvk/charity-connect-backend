"""Membership applications: someone new applies from a member's card page (or the login page);
an admin approves (member record + login made) or rejects with a reason."""
import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.models import (
    AuditLog, Member, MemberActivation, MembershipApplication, Notification, User, UserRole,
)
from app.routes import application_routes
from app.routes.activation_routes import MemberActivationCreate
from app.routes.application_routes import ApplicationCreate
from app.schemas.schemas import UserLogin
from app.services import member_activation_service as mas
from app.services import member_card
from app.services import membership_application_service as svc
from app.services.auth_service import AuthService
from app.services.member_activation_service import MemberActivationService
from app.services.notification_service import NotificationService
from app.utils.auth import create_access_token, hash_password


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(NotificationService, "dispatch_notification", lambda db, n: None)
    for name in ("_assert_not_rate_limited", "_register_failed_attempt", "_reset_failed_attempts"):
        monkeypatch.setattr(AuthService, name, staticmethod(lambda *a, **k: None))
    svc.reset_rate_limit()
    mas.reset_rate_limit()
    yield
    svc.reset_rate_limit()


@pytest.fixture()
def world(db):
    admin = User(username="admin1", password_hash=hash_password("x"), role=UserRole.ADMIN, is_active=True)
    exe = User(username="exe1", password_hash=hash_password("x"), role=UserRole.EXECUTIVE, is_active=True)
    friend_user = User(username="abdul", password_hash=hash_password("x"), role=UserRole.MEMBER, is_active=True,
                       full_name="Abdul Rahman", phone="+966511111111")
    gone_user = User(username="gone", password_hash=hash_password("x"), role=UserRole.MEMBER, is_active=True)
    imported = User(username="imp_0003", password_hash=hash_password("x"), role=UserRole.MEMBER, is_active=False,
                    full_name="Old Member")
    db.add_all([admin, exe, friend_user, gone_user, imported])
    db.flush()
    friend = Member(user_id=friend_user.id, member_code="MEM-0012", full_name="Abdul Rahman", monthly_amount=500)
    gone = Member(user_id=gone_user.id, member_code="MEM-0013", full_name="Gone Member", status="inactive")
    old = Member(user_id=imported.id, member_code="MEM-0003", full_name="Old Member", monthly_amount=100)
    db.add_all([friend, gone, old])
    db.commit()
    return {"admin": admin, "exe": exe, "friend": friend, "gone": gone, "old": old}


def _payload(**kw):
    data = dict(full_name="Sameer Khan", phone="+966 522 222 222", whatsapp_phone=None, email="sameer@example.org",
                country="SA", city="Riyadh", date_of_birth="1990-05-04", username="sameer", password="Secret@123",
                note="Friend of Abdul from work", photo_url=None, ref=None)
    data.update(kw)
    return ApplicationCreate(**data)


def _admin(world):
    return {"user_id": world["admin"].id, "role": "admin"}


def _login(db, username, password):
    return AuthService.login(db, UserLogin(username=username, password=password))


def test_apply_from_card_notes_referrer_and_tells_admins(db, world):
    token = member_card.token_for(world["friend"].id)
    r = svc.submit(db, _payload(ref=token), source_ip="1.1.1.1")
    app = db.get(MembershipApplication, r["id"])
    assert app.status == "pending" and app.referred_by_member_id == world["friend"].id and app.came_from == "card"
    assert app.password_hash != "Secret@123" and app.phone == "+966522222222"
    note = db.query(Notification).filter(Notification.user_id == world["admin"].id).one()
    assert note.title == "New membership application" and "MEM-0012" in note.message
    assert note.link_url == f"/admin/requests?tab=applications&request={app.id}"
    # Executives are not told (admins approve).
    assert db.query(Notification).filter(Notification.user_id == world["exe"].id).count() == 0


def test_inactive_or_fake_card_is_not_a_referrer(db, world):
    r1 = svc.submit(db, _payload(ref=member_card.token_for(world["gone"].id)))
    assert db.get(MembershipApplication, r1["id"]).referred_by_member_id is None
    r2 = svc.submit(db, _payload(phone="+966533333333", username="other", email=None, ref="m12-forged"))
    item = db.get(MembershipApplication, r2["id"])
    assert item.referred_by_member_id is None and item.came_from == "login"


def test_sign_in_shows_where_the_application_stands(db, world):
    svc.submit(db, _payload())
    with pytest.raises(HTTPException) as exc:
        _login(db, "sameer", "Secret@123")
    assert exc.value.status_code == 403 and exc.value.detail["type"] == "application_pending"
    with pytest.raises(HTTPException) as exc:
        _login(db, "sameer", "wrong-pass")
    assert exc.value.status_code == 401


def test_sending_again_updates_the_same_application(db, world):
    first = svc.submit(db, _payload())
    again = svc.submit(db, _payload(city="Jeddah"))
    assert again["id"] == first["id"] and again["updated"] is True
    assert db.query(MembershipApplication).count() == 1
    assert db.query(Notification).filter(Notification.user_id == world["admin"].id).count() == 1


def test_mobile_with_an_account_and_taken_usernames(db, world):
    with pytest.raises(HTTPException) as exc:
        svc.submit(db, _payload(phone="+966511111111"))
    assert exc.value.status_code == 409 and "already has an account" in exc.value.detail
    with pytest.raises(HTTPException) as exc:
        svc.submit(db, _payload(username="abdul"))
    assert exc.value.status_code == 409
    # A username waiting in an application is taken for activations too, and the other way round.
    svc.submit(db, _payload())
    with pytest.raises(HTTPException) as exc:
        MemberActivationService.submit(db, MemberActivationCreate(
            member_code="0003", full_name="Old Member", phone="+966544444444", email="old@example.org",
            username="sameer", password="Secret@123"))
    assert exc.value.status_code == 409


def test_date_of_birth_country_and_photo_checked(db, world):
    with pytest.raises(HTTPException):
        svc.submit(db, _payload(date_of_birth="2030-01-01"))
    with pytest.raises(HTTPException) as exc:
        svc.submit(db, _payload(photo_url="https://evil.example.com/x.jpg"))
    assert "photo" in exc.value.detail


def test_turned_off(db, world, monkeypatch):
    monkeypatch.setattr(svc, "get_setting", lambda db, key: False if key == "membership_applications_enabled" else 10)
    with pytest.raises(HTTPException) as exc:
        svc.submit(db, _payload())
    assert exc.value.status_code == 403


def test_approve_makes_member_and_login(db, world):
    r = svc.submit(db, _payload(ref=member_card.token_for(world["friend"].id)))
    out = svc.approve(db, _admin(world), r["id"], monthly_amount=500, monthly_member=True, start_month="2027-01",
                      notes="Known to Abdul")
    assert out["status"] == "approved" and out["created_member_code"] == "MEM-0014"
    member = db.query(Member).filter(Member.member_code == "MEM-0014").one()
    user = member.user
    assert user.is_active and user.username == "sameer" and user.phone == "+966522222222"
    assert member.monthly_amount == 500 and member.monthly_member is True
    assert member.join_date.strftime("%Y-%m") == "2027-01" and member.country == "SA"
    assert str(member.date_of_birth) == "1990-05-04"
    assert _login(db, "sameer", "Secret@123").id == user.id
    log = db.query(AuditLog).filter(AuditLog.action == "membership_application_approved").one()
    vals = json.loads(log.new_values)
    assert vals["member_code"] == "MEM-0014" and vals["referred_by"] == "MEM-0012" and vals["start_month"] == "2027-01"
    welcome = db.query(Notification).filter(Notification.user_id == user.id).one()
    assert "MEM-0014" in welcome.message and "₹500" in welcome.message
    with pytest.raises(HTTPException) as exc:
        svc.approve(db, _admin(world), r["id"], monthly_amount=500, monthly_member=True, start_month="2027-01")
    assert exc.value.status_code == 409


def test_approve_checks_fee_and_month(db, world):
    r = svc.submit(db, _payload())
    with pytest.raises(HTTPException):
        svc.approve(db, _admin(world), r["id"], monthly_amount=0, monthly_member=True, start_month="2027-01")
    with pytest.raises(HTTPException):
        svc.approve(db, _admin(world), r["id"], monthly_amount=500, monthly_member=True, start_month="2020-01")
    out = svc.approve(db, _admin(world), r["id"], monthly_amount=999, monthly_member=False, start_month="2026-12")
    member = db.query(Member).filter(Member.member_code == out["created_member_code"]).one()
    assert member.monthly_member is False and member.monthly_amount == 0


def test_reject_needs_reason_and_person_sees_it(db, world):
    r = svc.submit(db, _payload())
    with pytest.raises(HTTPException):
        svc.reject(db, _admin(world), r["id"], "no")
    svc.reject(db, _admin(world), r["id"], "Please meet the committee first, then apply again.")
    assert db.query(User).filter(User.username == "sameer").first() is None
    with pytest.raises(HTTPException) as exc:
        _login(db, "sameer", "Secret@123")
    assert exc.value.detail["type"] == "application_rejected"
    assert "meet the committee" in exc.value.detail["input"]["reason"]
    assert db.query(AuditLog).filter(AuditLog.action == "membership_application_rejected").count() == 1
    # After a rejection they may apply again.
    assert svc.submit(db, _payload())["updated"] is False


def test_admin_sees_possible_same_person(db, world):
    r = svc.submit(db, _payload(full_name="Abdul Rahman", phone="+966555555555", username="abdul2", email=None,
                                whatsapp_phone="+966511111111"))
    checks = svc.get(db, r["id"])["checks"]
    assert any(p["member_code"] == "MEM-0012" for p in checks["possible_members"])


def test_activation_from_card_notes_referrer(db, world):
    MemberActivationService.submit(db, MemberActivationCreate(
        member_code="0003", full_name="Old Member", phone="+966544444444", email="old@example.org",
        username="oldone", password="Secret@123", ref=member_card.token_for(world["friend"].id)))
    item = db.query(MemberActivation).one()
    assert item.referred_by_member_id == world["friend"].id
    assert MemberActivationService.get(db, item.id)["referred_by"]["member_code"] == "MEM-0012"


def test_routes_public_submit_and_admin_only_review(db, world):
    app = FastAPI()
    app.include_router(application_routes.router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    token = member_card.token_for(world["friend"].id)
    avail = client.get(f"/membership-applications/availability?ref={token}").json()
    assert avail == {"enabled": True, "referrer_first_name": "Abdul"}
    body = _payload().model_dump()
    assert client.post("/membership-applications", json=body).status_code == 201

    def auth(u):
        return {"Authorization": "Bearer " + create_access_token({"sub": str(u.id), "role": u.role.value})}

    assert client.get("/membership-applications").status_code == 401
    assert client.get("/membership-applications", headers=auth(world["exe"])).status_code == 403
    listed = client.get("/membership-applications", headers=auth(world["admin"])).json()
    assert listed["pending_total"] == 1 and listed["items"][0]["full_name"] == "Sameer Khan"
