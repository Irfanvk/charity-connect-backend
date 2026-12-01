import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.models import User, UserRole
from app.services import maintenance_service, settings_service
from app.utils.auth import create_access_token


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    settings_service.invalidate_cache()
    monkeypatch.setattr(maintenance_service, "FLAG_FILE", tmp_path / "MAINTENANCE")

    users = {}
    for name, role in (("super", UserRole.SUPERADMIN), ("admin", UserRole.ADMIN), ("member", UserRole.MEMBER)):
        u = User(username=name, password_hash="x", role=role, full_name=name, phone=f"+9665000000{len(users)}", is_active=True)
        db.add(u)
        db.flush()
        users[name] = u
    db.commit()

    app = FastAPI()
    app.add_middleware(maintenance_service.MaintenanceMiddleware, session_factory=Session)

    @app.get("/members/me")
    def read():
        return {"ok": True}

    @app.post("/challans/")
    def save():
        return {"saved": True}

    @app.post("/auth/login")
    def login():
        return {"token": "t"}

    @app.put("/notifications/{nid}/read")
    def mark(nid: int):
        return {"read": nid}

    def headers(name):
        u = users[name]
        return {"Authorization": "Bearer " + create_access_token({"sub": str(u.id), "role": u.role.value})}

    yield {"db": db, "client": TestClient(app), "headers": headers, "flag": tmp_path / "MAINTENANCE", "users": users}
    db.close()
    settings_service.invalidate_cache()


def _switch(db, on, **extra):
    settings_service.update_settings(db, {"maintenance_enabled": on, **extra}, None)


def test_off_by_default_everything_works(env):
    c = env["client"]
    assert maintenance_service.status(env["db"])["on"] is False
    assert c.post("/challans/", headers=env["headers"]("member")).status_code == 200


def test_switch_blocks_saves_but_not_reading_or_sign_in(env):
    c, h = env["client"], env["headers"]
    _switch(env["db"], True, maintenance_message="Updating the app", maintenance_until="10:30 PM")

    r = c.post("/challans/", headers=h("member"))
    assert r.status_code == 503
    body = r.json()
    assert body["detail"][0]["type"] == "maintenance"
    assert "Updating the app" in body["detail"][0]["msg"] and "10:30 PM" in body["detail"][0]["msg"]
    assert body["maintenance"]["source"] == "switch"
    assert c.post("/challans/", headers=h("admin")).status_code == 503  # admins too
    assert c.post("/challans/").status_code == 503  # and no token at all

    assert c.get("/members/me", headers=h("member")).status_code == 200
    assert c.post("/auth/login").status_code == 200
    assert c.put("/notifications/5/read", headers=h("member")).status_code == 200


def test_superadmin_can_still_save(env):
    _switch(env["db"], True)
    assert env["client"].post("/challans/", headers=env["headers"]("super")).status_code == 200


def test_superadmin_token_stops_working_once_demoted(env):
    _switch(env["db"], True)
    h = env["headers"]("super")
    env["users"]["super"].role = UserRole.ADMIN
    env["db"].commit()
    assert env["client"].post("/challans/", headers=h).status_code == 503


def test_forged_token_is_refused(env):
    _switch(env["db"], True)
    r = env["client"].post("/challans/", headers={"Authorization": "Bearer not-a-token"})
    assert r.status_code == 503


def test_deploy_flag_turns_it_on_and_expires(env):
    c, flag = env["client"], env["flag"]
    flag.write_text("deploy")
    s = maintenance_service.status(env["db"])
    assert s["on"] and s["source"] == "deploy"
    assert c.post("/challans/", headers=env["headers"]("member")).status_code == 503

    old = time.time() - 31 * 60  # a deploy that died half-way: stops counting after 30 minutes
    os.utime(flag, (old, old))
    assert maintenance_service.status(env["db"])["on"] is False
    assert maintenance_service.stale_deploy_flag() is True
    assert c.post("/challans/", headers=env["headers"]("member")).status_code == 200


def test_turning_switch_off_reopens(env):
    _switch(env["db"], True)
    _switch(env["db"], False)
    assert env["client"].post("/challans/", headers=env["headers"]("member")).status_code == 200


def test_status_route_needs_no_sign_in(env):
    import importlib

    routes = importlib.import_module("app.routes.settings_routes")
    _switch(env["db"], True, maintenance_until="Sunday 9 AM")
    s = routes.get_maintenance(db=env["db"])
    assert s == {"on": True, "source": "switch", "message": maintenance_service.DEFAULT_MESSAGE, "until": "Sunday 9 AM"}
