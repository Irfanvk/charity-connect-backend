"""Community page numbers every signed-in member may see: group totals only, never one member's payments.

The passbook uses the same money rule as the Available Balance on the fund summary
(every approved challan in, every approved fund use out), so the last closing balance
of the current year always equals the balance members see on the card.
"""
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Challan, FundUtilization, Member
from app.models.models import ChallanStatus, ChallanType
from app.services.challan_state import submitted_clause
from app.utils.timezone import BUSINESS_TZ, business_to_naive_utc, current_month_business, now_business, to_business


def _year_bounds(year: int) -> tuple[datetime, datetime]:
    start = business_to_naive_utc(datetime(year, 1, 1, tzinfo=BUSINESS_TZ))
    end = business_to_naive_utc(datetime(year + 1, 1, 1, tzinfo=BUSINESS_TZ))
    return start, end


def passbook(db: Session, year: int | None = None) -> dict:
    now = now_business()
    year = year or now.year
    start, end = _year_bounds(year)
    effective = func.coalesce(Challan.approved_at, Challan.created_at)
    approved = db.query(Challan).filter(Challan.status == ChallanStatus.APPROVED)
    spent = db.query(FundUtilization).filter(FundUtilization.status == "approved")

    opening_in = approved.filter(effective < start).with_entities(func.coalesce(func.sum(Challan.amount), 0.0)).scalar() or 0.0
    opening_out = spent.filter(FundUtilization.date < start).with_entities(
        func.coalesce(func.sum(FundUtilization.amount), 0.0)).scalar() or 0.0

    months = [{"month": f"{year}-{m:02d}", "fees_in": 0.0, "donations_in": 0.0, "spent": 0.0} for m in range(1, 13)]
    rows = approved.filter(effective >= start, effective < end).with_entities(
        Challan.amount, Challan.type, Challan.approved_at, Challan.created_at).all()
    for amount, kind, approved_at, created_at in rows:
        when = approved_at or created_at
        if when is None:
            continue
        slot = months[to_business(when).month - 1]
        key = "donations_in" if getattr(kind, "value", kind) == ChallanType.CAMPAIGN.value else "fees_in"
        slot[key] += float(amount or 0)
    for amount, when in spent.filter(FundUtilization.date >= start, FundUtilization.date < end).with_entities(
            FundUtilization.amount, FundUtilization.date).all():
        if when is not None:
            months[to_business(when).month - 1]["spent"] += float(amount or 0)

    balance = float(opening_in) - float(opening_out)
    opening = balance
    last_month = 12 if year < now.year else (now.month if year == now.year else 0)
    shown = []
    for i, m in enumerate(months):
        if i >= last_month:
            break
        m["opening"] = round(balance, 2)
        m["money_in"] = round(m["fees_in"] + m["donations_in"], 2)
        balance += m["money_in"] - m["spent"]
        m["closing"] = round(balance, 2)
        for k in ("fees_in", "donations_in", "spent"):
            m[k] = round(m[k], 2)
        shown.append(m)
    return {
        "year": year,
        "opening_balance": round(opening, 2),
        "closing_balance": round(balance, 2),
        "total_in": round(sum(m["money_in"] for m in shown), 2),
        "total_spent": round(sum(m["spent"] for m in shown), 2),
        "months": shown,
    }


def paid_this_month(db: Session) -> dict:
    """How many monthly members have paid this month, as counts only (no names)."""
    month = current_month_business()
    eligible = db.query(Member.id).filter(
        func.lower(func.coalesce(Member.status, "active")) == "active",
        Member.monthly_member.is_(True),
        func.coalesce(Member.monthly_amount, 0) > 0,
    )
    eligible_ids = {row[0] for row in eligible.all()}
    # "Being checked" = handed in (proof, admin entry, bulk) and waiting; an unpaid challan
    # is also status "pending" but nobody has paid it yet, so the shared rule decides.
    rows = db.query(Challan.member_id, Challan.status).filter(
        Challan.type == ChallanType.MONTHLY, Challan.month == month, submitted_clause(),
    ).all()
    rows = [r for r in rows if r[0] in eligible_ids]
    paid, checking = set(), set()
    for member_id, status in rows:
        value = getattr(status, "value", status)
        if value == ChallanStatus.APPROVED.value:
            paid.add(member_id)
    for member_id, status in rows:
        if member_id not in paid and getattr(status, "value", status) == ChallanStatus.PENDING.value:
            checking.add(member_id)
    return {"month": month, "members": len(eligible_ids), "paid": len(paid), "being_checked": len(checking)}
