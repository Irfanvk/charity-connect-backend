"""Community page: group passbook matches the balance; paid-this-month is counts only."""
from datetime import datetime

import app.services  # noqa: F401  (load order)
from app.models.models import Challan, ChallanStatus, ChallanType, FundUtilization
from app.routes import challan_routes, fund_utilization_routes
from app.utils.timezone import current_month_business, now_business
from tests.test_separation_of_duties import _ctx, db, stub_dispatch, world  # noqa: F401


def _challan(db, member, amount, status, kind=ChallanType.MONTHLY, month=None, when=None):
    c = Challan(member_id=member.id, type=kind, month=month, amount=amount, status=status, approved_at=when)
    db.add(c)
    db.commit()
    return c


def test_passbook_closing_equals_available_balance(db, world):
    m = world["members"]["regular"]
    year = now_business().year
    _challan(db, m, 500, ChallanStatus.APPROVED, when=datetime(year - 1, 6, 10))
    _challan(db, m, 300, ChallanStatus.APPROVED, when=datetime.utcnow())
    _challan(db, m, 200, ChallanStatus.APPROVED, kind=ChallanType.CAMPAIGN, when=datetime.utcnow())
    _challan(db, m, 999, ChallanStatus.PENDING, when=datetime.utcnow())
    for amount, status in ((150, "approved"), (70, "rejected"), (40, "pending")):
        db.add(FundUtilization(title="x", amount=amount, date=datetime.utcnow(), status=status,
                               registered_by_admin_id=world["admin1"].id))
    db.commit()
    book = challan_routes.get_community_passbook(None, _ctx(world["regular"]), db)
    assert book["opening_balance"] == 500
    assert book["total_in"] == 500 and book["total_spent"] == 150
    now_slot = book["months"][-1]
    assert now_slot["fees_in"] == 300 and now_slot["donations_in"] == 200 and now_slot["spent"] == 150
    summary = fund_utilization_routes.get_fund_utilization_summary(_ctx(world["regular"]), db)
    assert book["closing_balance"] == summary.available_balance == 850
    assert len(book["months"]) == now_business().month


def test_paid_this_month_counts_only(db, world):
    month = current_month_business()
    regular = world["members"]["regular"]
    regular.status, regular.monthly_member, regular.monthly_amount = "active", True, 100
    db.commit()
    before = challan_routes.get_community_paid_this_month(_ctx(world["regular"]), db)
    assert set(before) == {"month", "members", "paid", "being_checked"} and before["month"] == month
    c = _challan(db, regular, 100, ChallanStatus.PENDING, month=month)
    unpaid = challan_routes.get_community_paid_this_month(_ctx(world["regular"]), db)
    assert unpaid["being_checked"] == before["being_checked"]  # no proof yet: not paid, not being checked
    c.proof_path = "proof.jpg"
    db.commit()
    mid = challan_routes.get_community_paid_this_month(_ctx(world["regular"]), db)
    assert mid["being_checked"] == before["being_checked"] + 1 and mid["paid"] == before["paid"]
    c.status, c.approved_at = ChallanStatus.APPROVED, datetime.utcnow()
    db.commit()
    after = challan_routes.get_community_paid_this_month(_ctx(world["regular"]), db)
    assert after["paid"] == before["paid"] + 1 and after["being_checked"] == before["being_checked"]


def test_members_do_not_get_fund_recipient(db, world):
    from app.routes import fund_utilization_routes as fr
    db.add(FundUtilization(title="Medical help", amount=10, date=datetime.utcnow(), status="approved",
                           recipient="Some Person", registered_by_admin_id=world["admin1"].id))
    db.commit()
    member_rows = fr.list_fund_utilizations(0, 100, None, None, _ctx(world["regular"]), db)
    assert member_rows and all(r.recipient is None for r in member_rows)
    staff_rows = fr.list_fund_utilizations(0, 100, None, None, _ctx(world["admin1"]), db)
    assert any(r.recipient == "Some Person" for r in staff_rows)
