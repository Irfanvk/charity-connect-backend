"""Member ID card: own card or staff, signed public check link, inactive members show as not
valid, and nothing private (phone, email, address, fee) on the card or the check page."""
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.models import Member, User, UserRole
from app.routes import member_routes
from app.services import member_card
from app.utils.auth import create_access_token

PRIVATE = ("phone", "email", "address", "monthly_amount", "notes", "username")


@pytest.fixture()
def env():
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
    exe = User(username="exe", password_hash="x", role=UserRole.EXECUTIVE, full_name="Exe Cutive", is_active=True)
    mem = User(username="mem", password_hash="x", role=UserRole.MEMBER, full_name="Amina Kutty", is_active=True,
               phone="+971500000001", email="a@example.com", avatar_url="https://res.cloudinary.com/x/a.jpg")
    oth = User(username="oth", password_hash="x", role=UserRole.MEMBER, full_name="Oth Er", is_active=True)
    db.add_all([exe, mem, oth])
    db.flush()
    member = Member(user_id=mem.id, member_code="MEM-0050", full_name="Amina Kutty", monthly_amount=500,
                    status="active", join_date=date(2021, 3, 5), city="Dubai", country="AE", address="Flat 4",
                    date_of_birth=date(1987, 6, 14))
    other = Member(user_id=oth.id, member_code="MEM-0051", full_name="Oth Er", monthly_amount=500, status="active")
    db.add_all([member, other])
    db.commit()

    def tok(u, role):
        return {"Authorization": "Bearer " + create_access_token({"sub": str(u.id), "role": role})}

    yield {"c": TestClient(app), "db": db, "member": member, "other": other,
           "exe": tok(exe, "executive"), "mem": tok(mem, "member"), "oth": tok(oth, "member")}
    db.close()


def test_member_gets_own_card(env):
    r = env["c"].get(f"/members/{env['member'].id}/card", headers=env["mem"])
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["member_code"] == "MEM-0050" and card["full_name"] == "Amina Kutty"
    assert card["member_since"] == "2021-03" and card["city"] == "Dubai"
    assert card["country_name"] == "United Arab Emirates" and card["active"] is True
    assert card["avatar_url"].endswith("a.jpg")
    assert card["card_id"] == "971-1987-0050" and card["missing"] == []
    assert card["check_url"].endswith("/c/" + card["token"])
    assert not set(PRIVATE) & set(card)


def test_only_own_card_or_staff(env):
    assert env["c"].get(f"/members/{env['member'].id}/card", headers=env["oth"]).status_code == 403
    assert env["c"].get(f"/members/{env['member'].id}/card", headers=env["exe"]).status_code == 200
    assert env["c"].get(f"/members/{env['member'].id}/card").status_code in (401, 403)


def test_public_check_shows_only_card_details(env):
    token = member_card.token_for(env["member"].id)
    r = env["c"].get(f"/members/card-check/{token}")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["active"] is True and data["member_code"] == "MEM-0050"
    assert not set(PRIVATE + ("city", "country", "token", "member_id")) & set(data)


def test_made_up_links_are_refused(env):
    real = member_card.token_for(env["member"].id)
    other_id = env["other"].id
    for bad in ("nope", f"m{other_id}-{real.split('-', 1)[1]}", "m99999-" + "0" * 20, f"c{env['member'].id}-x"):
        assert env["c"].get(f"/members/card-check/{bad}").status_code == 404, bad


def test_card_of_inactive_member_shows_not_valid(env):
    env["member"].status = "inactive"
    env["db"].commit()
    token = member_card.token_for(env["member"].id)
    assert env["c"].get(f"/members/card-check/{token}").json()["active"] is False
    assert env["c"].get(f"/members/{env['member'].id}/card", headers=env["mem"]).json()["active"] is False


def test_card_id_waits_for_birth_date_and_country(env):
    r = env["c"].get(f"/members/{env['other'].id}/card", headers=env["oth"]).json()
    assert r["card_id"] is None and r["missing"] == ["date_of_birth", "country"]


def test_member_sets_own_birth_date_once(env):
    c, oth = env["c"], env["oth"]
    assert c.put("/members/me/date-of-birth", json={"date_of_birth": "2030-01-01"}, headers=oth).status_code == 400
    assert c.put("/members/me/date-of-birth", json={"date_of_birth": "1899-01-01"}, headers=oth).status_code == 400
    r = c.put("/members/me/date-of-birth", json={"date_of_birth": "1990-02-03"}, headers=oth)
    assert r.status_code == 200 and r.json()["date_of_birth"] == "1990-02-03"
    again = c.put("/members/me/date-of-birth", json={"date_of_birth": "1991-02-03"}, headers=oth)
    assert again.status_code == 409
    from app.models.models import AuditLog
    assert env["db"].query(AuditLog).filter(AuditLog.action == "member_dob_set").count() == 1


def test_admin_changes_birth_date_with_reason_and_log(env):
    from app.models.models import AuditLog
    adm = User(username="adm", password_hash="x", role=UserRole.ADMIN, full_name="Ad Min", is_active=True)
    env["db"].add(adm)
    env["db"].commit()
    h = {"Authorization": "Bearer " + create_access_token({"sub": str(adm.id), "role": "admin"})}
    url = f"/members/{env['member'].id}/date-of-birth"
    assert env["c"].put(url, json={"date_of_birth": "1988-06-14"}, headers=env["exe"]).status_code == 403
    assert env["c"].put(url, json={"date_of_birth": "1988-06-14"}, headers=h).status_code == 400  # no reason
    r = env["c"].put(url, json={"date_of_birth": "1988-06-14", "reason": "Typed wrongly at sign-up"}, headers=h)
    assert r.status_code == 200 and r.json()["date_of_birth"] == "1988-06-14"
    log = env["db"].query(AuditLog).filter(AuditLog.action == "member_dob_change").one()
    assert "1987-06-14" in str(log.old_values) and "Typed wrongly" in str(log.new_values)
