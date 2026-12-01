"""Admin time savers: review queue, search, remind everyone who owes, monthly summary."""
from datetime import date, datetime

import app.services  # noqa: F401  (load order)
from app.models.models import (
    Challan, ChallanStatus, ChallanType, Member, Notification, NudgeLog, UserRole,
)
from app.services import admin_tools
from tests.test_separation_of_duties import _ctx, _user, admin_router, db, stub_dispatch, world  # noqa: F401


def _sent(db, member, month="2026-10", **kw):
    c = Challan(member_id=member.id, type=ChallanType.MONTHLY, month=month, amount=500,
                status=ChallanStatus.PENDING, proof_path="/p.jpg", proof_uploaded_at=datetime(2026, 10, 5), **kw)
    db.add(c)
    db.commit()
    return c


def test_review_queue_marks_what_this_admin_may_not_approve(db, world):
    regular = world["members"]["regular"]
    mine = world["members"]["admin1"]
    a = _sent(db, regular, "2026-09")
    b = _sent(db, mine, "2026-10")
    c = _sent(db, regular, "2026-11", entry_source="admin", created_by_user_id=world["admin1"].id)
    db.add(Challan(member_id=regular.id, type=ChallanType.MONTHLY, month="2026-12", amount=500,
                   status=ChallanStatus.PENDING))  # not handed in: not in the queue
    db.commit()
    out = admin_router.get_review_queue(_ctx(world["admin1"]), db)
    by_id = {i["id"]: i for i in out["items"]}
    assert set(by_id) == {a.id, b.id, c.id}
    assert by_id[a.id]["blocked_reason"] is None
    assert "Your own payment" in by_id[b.id]["blocked_reason"]
    assert "You entered it" in by_id[c.id]["blocked_reason"]
    assert out["can_check"] == 1
    other = admin_router.get_review_queue(_ctx(world["admin2"]), db)
    assert other["can_check"] == 3


def test_executive_sees_queue_but_cannot_check(db, world):
    regular = world["members"]["regular"]
    _sent(db, regular)
    ex = _user(db, "exec1", UserRole.EXECUTIVE)
    out = admin_router.get_review_queue(_ctx(ex), db)
    assert out["count"] == 1 and out["can_check"] == 0


def test_search_finds_members_and_payments(db, world):
    regular = world["members"]["regular"]
    c = _sent(db, regular, challan_no="PG-2026-0042", transaction_ref="UTR431245")
    by_name = admin_router.admin_search("regu", _ctx(world["admin1"]), db)
    assert [m["member_code"] for m in by_name["members"]] == ["M-regular"]
    assert admin_router.admin_search("PG-2026-0042", _ctx(world["admin1"]), db)["payments"][0]["id"] == c.id
    assert admin_router.admin_search("utr431", _ctx(world["admin1"]), db)["payments"][0]["id"] == c.id
    assert admin_router.admin_search(f"CH-{c.id}", _ctx(world["admin1"]), db)["payments"][0]["id"] == c.id
    assert admin_router.admin_search("x", _ctx(world["admin1"]), db) == {"members": [], "payments": [], "q": "x"}


def test_remind_dues_once_a_day(db, world, monkeypatch):
    regular = world["members"]["regular"]
    regular.monthly_amount = 500
    regular.status = "active"
    regular.join_date = datetime(2026, 6, 1)
    world["regular"].is_active = True
    world["regular"].phone = "+971501112222"
    db.commit()
    monkeypatch.setattr("app.services.report_service.today_business", lambda: date(2026, 11, 20))
    preview = admin_router.preview_remind_dues(2, _ctx(world["admin1"]), db)
    row = next(m for m in preview["members"] if m["member_code"] == "M-regular")
    assert row["status"] == "will_send" and row["months_due"] >= 2
    assert row["whatsapp_link"].startswith("https://wa.me/971501112222?text=")
    assert db.query(Notification).count() == 0  # preview sends nothing

    sent = admin_router.send_remind_dues(admin_router.RemindDuesIn(min_months=2), _ctx(world["admin1"]), db)
    assert sent["sent"] >= 1
    n = db.query(Notification).filter_by(user_id=world["regular"].id).one()
    assert n.link_url == "/Challans?pay=1" and "is due for" in n.message
    again = admin_router.send_remind_dues(admin_router.RemindDuesIn(min_months=2), _ctx(world["admin1"]), db)
    assert again["sent"] == 0 and again["already_today"] >= 1
    assert db.query(Notification).filter_by(user_id=world["regular"].id).count() == 1


def test_monthly_summary_only_on_the_first_and_once(db, world, monkeypatch):
    regular = world["members"]["regular"]
    db.add(Challan(member_id=regular.id, type=ChallanType.MONTHLY, month="2026-10", amount=500,
                   status=ChallanStatus.APPROVED, received_on=date(2026, 10, 7), approved_at=datetime(2026, 10, 8)))
    db.commit()

    class Now:
        def __init__(self, d, h):
            self.day, self.hour, self._d = d.day, h, d

        def date(self):
            return self._d

    monkeypatch.setattr(admin_tools, "now_business", lambda: Now(date(2026, 11, 2), 10))
    assert admin_tools.run_monthly_summary(db)["status"] == "not_today"
    monkeypatch.setattr(admin_tools, "now_business", lambda: Now(date(2026, 11, 1), 10))
    out = admin_tools.run_monthly_summary(db)
    assert out["status"] == "sent" and out["collected"] == 500 and out["paying_members"] == 1
    assert db.query(Notification).filter(Notification.title == "Monthly summary · Oct 2026").count() == out["admins"]
    assert admin_tools.run_monthly_summary(db)["status"] == "already_sent"
    assert db.query(NudgeLog).filter_by(key="monthly-summary:2026-10").count() == 1
