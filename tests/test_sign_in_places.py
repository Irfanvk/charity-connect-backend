"""Sign-in locations: the approximate place each login signs in from, one row per place (no
address kept), shown only to admins and superadmins, members in another country first."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.models import AuditLog, Member, SignInPlace, User, UserRole
import importlib

from app.routes import member_routes
admin_router = importlib.import_module("app.routes.admin_router")
from app.services import sign_in_places
from app.utils import geoip
from app.utils.auth import create_access_token

PLACES = {
    "5.1.1.1": {"city": "Riyadh", "region": "Riyadh Region", "country_code": "SA"},
    "5.2.2.2": {"city": "Sharjah", "region": "Sharjah", "country_code": "AE"},
    "5.3.3.3": {"city": "Bengaluru", "region": "Karnataka", "country_code": "IN"},
}


def req(peer, **headers):
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers={k.replace("_", "-"): v for k, v in headers.items()})


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setattr(geoip, "lookup", lambda ip: PLACES.get(ip))
    monkeypatch.setattr(geoip, "database_info", lambda: {"ready": True, "updated": "2026-12-01"})
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(admin_router.router)
    app.include_router(member_routes.router)

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    db = Session()
    adm = User(username="adm", password_hash="x", role=UserRole.ADMIN, full_name="Ad Min", is_active=True)
    exe = User(username="exe", password_hash="x", role=UserRole.EXECUTIVE, full_name="Exe", is_active=True)
    u1 = User(username="u1", password_hash="x", role=UserRole.MEMBER, full_name="Razak One", is_active=True)
    u2 = User(username="u2", password_hash="x", role=UserRole.MEMBER, full_name="Sara Two", is_active=True)
    u3 = User(username="u3", password_hash="x", role=UserRole.MEMBER, full_name="Never Seen", is_active=True)
    db.add_all([adm, exe, u1, u2, u3])
    db.flush()
    m1 = Member(user_id=u1.id, member_code="MEM-0059", full_name="Razak One", city="Sharjah", country="AE",
                monthly_amount=500, status="active", join_date=date(2024, 8, 1))
    m2 = Member(user_id=u2.id, member_code="MEM-0060", full_name="Sara Two", city="Riyadh", country="SA",
                monthly_amount=500, status="active", join_date=date(2024, 8, 1))
    m3 = Member(user_id=u3.id, member_code="MEM-0061", full_name="Never Seen", city="Doha", country="QA",
                monthly_amount=500, status="active", join_date=date(2024, 8, 1))
    db.add_all([m1, m2, m3])
    db.commit()

    def tok(u, role):
        return {"Authorization": "Bearer " + create_access_token({"sub": str(u.id), "role": role})}

    yield {"c": TestClient(app), "db": db, "u1": u1, "u2": u2, "m1": m1, "m2": m2,
           "adm": tok(adm, "admin"), "exe": tok(exe, "executive"), "mem": tok(u1, "member")}
    db.close()


def test_real_address_behind_our_proxy():
    assert geoip.client_ip(req("127.0.0.1", x_real_ip="5.1.1.1")) == "5.1.1.1"
    # a made-up first entry is ignored: the proxy adds the real address last
    assert geoip.client_ip(req("127.0.0.1", x_forwarded_for="8.8.8.8, 5.2.2.2")) == "5.2.2.2"
    # straight from the internet: headers could be faked, the connection itself counts
    assert geoip.client_ip(req("5.3.3.3", x_real_ip="5.1.1.1")) == "5.3.3.3"
    assert geoip.client_ip(req("127.0.0.1")) is None


def test_one_row_per_place_and_counts(env):
    db, u1 = env["db"], env["u1"]
    for _ in range(3):
        sign_in_places.record(db, u1.id, req("127.0.0.1", x_real_ip="5.2.2.2"), "app_open")
    sign_in_places.record(db, u1.id, req("127.0.0.1", x_real_ip="5.3.3.3"), "sign_in")
    sign_in_places.record(db, u1.id, req("127.0.0.1", x_real_ip="10.0.0.5"), "sign_in")  # private: nothing
    rows = db.query(SignInPlace).filter(SignInPlace.user_id == u1.id).order_by(SignInPlace.id).all()
    assert [(r.city, r.times) for r in rows] == [("Sharjah", 3), ("Bengaluru", 1)]
    assert not hasattr(rows[0], "ip_address")


def test_old_places_are_removed_after_a_year(env):
    db, u1 = env["db"], env["u1"]
    db.add(SignInPlace(user_id=u1.id, city="Old", country_code="OM",
                       first_seen=datetime.utcnow() - timedelta(days=500), last_seen=datetime.utcnow() - timedelta(days=400)))
    db.commit()
    sign_in_places.record(db, u1.id, req("127.0.0.1", x_real_ip="5.2.2.2"), "app_open")
    assert [r.city for r in db.query(SignInPlace).all()] == ["Sharjah"]


def test_overview_other_country_first_and_only_admins(env):
    db, c = env["db"], env["c"]
    sign_in_places.record(db, env["u2"].id, req("127.0.0.1", x_real_ip="5.1.1.1"), "app_open")  # Riyadh, lives Riyadh
    sign_in_places.record(db, env["u1"].id, req("127.0.0.1", x_real_ip="5.3.3.3"), "app_open")  # India, lives Sharjah
    assert c.get("/admin/sign-in-locations", headers=env["exe"]).status_code == 403
    assert c.get("/admin/sign-in-locations", headers=env["mem"]).status_code == 403
    r = c.get("/admin/sign-in-locations", headers=env["adm"]).json()
    assert [i["member_code"] for i in r["items"]] == ["MEM-0059", "MEM-0060", "MEM-0061"]
    first = r["items"][0]
    assert first["different_country"] and first["last_place"]["label"] == "Bengaluru, Karnataka, India"
    assert first["lives_in"]["label"] == "Sharjah, United Arab Emirates"
    assert r["different_country"] == 1 and r["never_seen"] == 1
    only = c.get("/admin/sign-in-locations?only_different=true", headers=env["adm"]).json()
    assert [i["member_code"] for i in only["items"]] == ["MEM-0059"]
    india = c.get("/admin/sign-in-locations?country=IN", headers=env["adm"]).json()
    assert [i["member_code"] for i in india["items"]] == ["MEM-0059"]


def test_member_places_logged_and_admin_only(env):
    db, c = env["db"], env["c"]
    sign_in_places.record(db, env["u1"].id, req("127.0.0.1", x_real_ip="5.2.2.2"), "app_open")
    sign_in_places.record(db, env["u1"].id, req("127.0.0.1", x_real_ip="5.1.1.1"), "app_open")
    url = f"/members/{env['m1'].id}/sign-in-locations"
    assert c.get(url, headers=env["exe"]).status_code == 403
    assert c.get(url, headers=env["mem"]).status_code == 403
    r = c.get(url, headers=env["adm"]).json()
    assert [p["city"] for p in r["places"]] == ["Riyadh", "Sharjah"]
    assert [p["different_country"] for p in r["places"]] == [True, False]
    assert db.query(AuditLog).filter(AuditLog.action == "sign_in_locations_viewed").count() == 1


def test_no_location_file_means_nothing_recorded(env, monkeypatch):
    monkeypatch.setattr(geoip, "lookup", lambda ip: None)
    assert sign_in_places.record(env["db"], env["u1"].id, req("127.0.0.1", x_real_ip="5.2.2.2"), "sign_in") is None
    assert env["db"].query(SignInPlace).count() == 0
