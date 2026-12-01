"""Read-only views: health checks, data health, members not using the app, settings history."""
from datetime import datetime

import app.services  # noqa: F401  (load order)
from app.models.models import Member, PasskeyCredential, UserRole
from app.services import health_service
from app.services.settings_service import invalidate_cache, update_settings
from tests.test_separation_of_duties import _ctx, _user, admin_router, db, stub_dispatch, world  # noqa: F401


def test_health_checks_flag_superadmin_without_passkey(db, world):
    out = admin_router.get_health_checks(_ctx(world["super"]), db)
    by = {c["key"]: c for c in out["checks"]}
    assert by["duplicates"]["state"] == "ok"
    assert by["superadmin_passkeys"]["state"] == "bad" and "Super" in by["superadmin_passkeys"]["detail"]
    db.add(PasskeyCredential(user_id=world["super"].id, credential_id="abc", public_key="k", sign_count=0))
    db.commit()
    by = {c["key"]: c for c in admin_router.get_health_checks(_ctx(world["super"]), db)["checks"]}
    assert by["superadmin_passkeys"]["state"] == "ok"
    assert "server" in out


def test_backup_status_reads_the_marker(tmp_path, monkeypatch):
    marker = tmp_path / "last_ok"
    marker.write_text("2026-11-28 01:30:05 OK db_x.sql.gz.enc 2.1M")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "daily_1.log").write_text("OK\nCopied to Google Drive\n")
    monkeypatch.setenv("WIPE_BACKUP_MARKER", str(marker))
    monkeypatch.setattr(health_service, "BACKUP_ROOT", str(tmp_path))
    b = health_service.backup_status()
    assert b["installed"] and b["ok"] and b["drive"] == "ok" and "OK db_x" in b["detail"]


def test_data_health_groups(db, world):
    regular = world["members"]["regular"]
    regular.monthly_amount = 0
    regular.status = "active"
    world["regular"].phone = None
    db.commit()
    out = admin_router.get_data_health(_ctx(world["admin1"]), db)
    groups = {g["key"]: {i["member_code"] for i in g["items"]} for g in out["groups"]}
    assert "M-regular" in groups["no_phone"] and "M-regular" in groups["no_fee"]


def test_not_using_app_lists_no_login_and_never_signed_in(db, world):
    regular = world["members"]["regular"]
    regular.status = "active"
    world["regular"].is_active = True
    world["regular"].last_seen_at = None
    world["regular"].phone = "+971501112222"
    db.commit()
    out = admin_router.get_members_not_using_app(_ctx(world["admin1"]), db)
    row = next(r for r in out["never_signed_in"] if r["member_code"] == "M-regular")
    assert row["whatsapp_link"].startswith("https://wa.me/971501112222?text=")
    world["regular"].last_seen_at = datetime.utcnow()
    db.commit()
    out = admin_router.get_members_not_using_app(_ctx(world["admin1"]), db)
    assert all(r["member_code"] != "M-regular" for r in out["never_signed_in"] + out["no_login"])


def test_settings_history(db, world):
    invalidate_cache()
    admin_router.update_app_settings({"proof_max_upload_mb": 7}, _ctx(world["super"]), db)
    out = admin_router.get_settings_history("proof_max_upload_mb", _ctx(world["admin1"]), db)
    assert out["items"][0]["to"] == 7 and out["items"][0]["key"] == "proof_max_upload_mb"
    invalidate_cache()
