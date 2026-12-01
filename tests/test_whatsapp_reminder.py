"""WhatsApp reminder: off by default, needs an approved template, sends the 4 values in order."""
import json

import app.services  # noqa: F401  (load order)
from app.config import settings
from app.services import payment_reminder_service as prs
from app.services import whatsapp_service
from app.services.settings_service import invalidate_cache, update_settings
from tests.test_separation_of_duties import db, stub_dispatch, world  # noqa: F401

CTX = {"member_name": "Some One", "month": "November 2026", "amount": "₹500"}


def _user(world):
    u = world["regular"]
    u.phone = "+971501234567"
    return u


def test_off_by_default(db, world):
    invalidate_cache()
    assert prs.send_whatsapp_reminder(db, _user(world), CTX)["status"] == "off"


def test_on_without_template_sends_nothing(db, world):
    invalidate_cache()
    update_settings(db, {"whatsapp_payment_reminders": True}, None)
    assert prs.send_whatsapp_reminder(db, _user(world), CTX) == {"status": "skipped", "reason": "missing_template"}


def test_template_payload(db, world, monkeypatch):
    invalidate_cache()
    update_settings(db, {"whatsapp_payment_reminders": True, "whatsapp_reminder_template": "monthly_reminder",
                         "whatsapp_template_language": "en"}, None)
    monkeypatch.setattr(settings, "WHATSAPP_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "t")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "123")
    sent = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"messages":[{"id":"x"}]}'

    def fake_open(req, timeout=15):
        sent["url"] = req.full_url
        sent["body"] = json.loads(req.data)
        return Resp()

    monkeypatch.setattr(whatsapp_service.request, "urlopen", fake_open)
    out = prs.send_whatsapp_reminder(db, _user(world), CTX)
    assert out["status"] == "sent"
    tpl = sent["body"]["template"]
    assert sent["body"]["to"] == "971501234567" and tpl["name"] == "monthly_reminder"
    values = [p["text"] for p in tpl["components"][0]["parameters"]]
    assert values[:3] == ["Some One", "November 2026", "₹500"] and values[3].endswith("/Challans?pay=1")
    invalidate_cache()
