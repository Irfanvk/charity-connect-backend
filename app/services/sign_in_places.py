"""Sign-in locations: the approximate place each login signs in from (see app/utils/geoip.py).

Recorded at sign-in (password or fingerprint) and when the app opens. One row per place with
first/last seen and a count; the internet address itself is not stored. Places not seen for a
year are removed. Only admins and superadmins can see them.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.models import Member, SignInPlace, User
from app.utils import geoip
from app.utils.countries import COUNTRIES

logger = logging.getLogger(__name__)

KEEP_DAYS = 365
PLACES_PER_MEMBER = 10


def record(db: Session, user_id: Optional[int], request, source: str) -> Optional[SignInPlace]:
    """Note where this login is connecting from. Never raises and never blocks signing in."""
    if not user_id or request is None:
        return None
    try:
        place = geoip.lookup(geoip.client_ip(request))
        if not place:
            return None
        now = datetime.utcnow()
        row = (db.query(SignInPlace)
               .filter(SignInPlace.user_id == user_id,
                       SignInPlace.country_code == place["country_code"],
                       SignInPlace.city.is_(None) if place["city"] is None else SignInPlace.city == place["city"],
                       SignInPlace.region.is_(None) if place["region"] is None else SignInPlace.region == place["region"])
               .first())
        if row is None:
            row = SignInPlace(user_id=user_id, first_seen=now, times=0, **place)
            db.add(row)
        row.last_seen = now
        row.times = int(row.times or 0) + 1
        row.last_source = source
        db.query(SignInPlace).filter(SignInPlace.user_id == user_id,
                                     SignInPlace.last_seen < now - timedelta(days=KEEP_DAYS)
                                     ).delete(synchronize_session=False)
        db.commit()
        return row
    except Exception:
        logger.exception("Could not note the sign-in place")
        try:
            db.rollback()
        except Exception:
            pass
        return None


def country_name(code: Optional[str]) -> Optional[str]:
    if not code:
        return None
    entry = COUNTRIES.get(code.upper())
    return entry[0] if entry else code.upper()


def _place(row: SignInPlace) -> dict:
    return {
        "city": row.city, "region": row.region, "country_code": row.country_code,
        "country_name": country_name(row.country_code),
        "label": ", ".join(x for x in (row.city, row.region if row.region != row.city else None,
                                       country_name(row.country_code)) if x),
        "first_seen": row.first_seen.isoformat() if row.first_seen else None,
        "last_seen": row.last_seen.isoformat() if row.last_seen else None,
        "times": int(row.times or 0),
    }


def _lives_in(member: Member) -> dict:
    code = (member.country or "").upper() or None
    return {"city": member.city, "country_code": code, "country_name": country_name(code),
            "label": ", ".join(x for x in (member.city, country_name(code)) if x)}


def member_places(db: Session, member: Member) -> dict:
    """The member's last places (newest first) next to where they say they live."""
    rows = []
    if member.user_id:
        rows = (db.query(SignInPlace).filter(SignInPlace.user_id == member.user_id)
                .order_by(SignInPlace.last_seen.desc()).limit(PLACES_PER_MEMBER).all())
    lives = _lives_in(member)
    places = [_place(r) for r in rows]
    for p in places:
        p["different_country"] = bool(lives["country_code"]) and p["country_code"] != lives["country_code"]
    return {"member_id": member.id, "member_code": member.member_code, "name": member.full_name,
            "lives_in": lives, "places": places, "database": geoip.database_info()}


def overview(db: Session, *, search: str = "", country: str = "", only_different: bool = False,
             skip: int = 0, limit: int = 100) -> dict:
    """Every member: where they say they live and where they last signed in from.
    Members signing in from another country come first, then the most recent."""
    latest_sub = (db.query(SignInPlace.user_id, func.max(SignInPlace.last_seen).label("seen"))
                  .group_by(SignInPlace.user_id).subquery())
    counts = dict(db.query(SignInPlace.user_id, func.count(SignInPlace.id)).group_by(SignInPlace.user_id).all())
    latest = {}
    for row in (db.query(SignInPlace).join(latest_sub, (SignInPlace.user_id == latest_sub.c.user_id)
                                           & (SignInPlace.last_seen == latest_sub.c.seen)).all()):
        latest.setdefault(row.user_id, row)

    query = db.query(Member, User).outerjoin(User, User.id == Member.user_id)
    s = (search or "").strip().lower()
    items = []
    for member, user in query.all():
        name = (user.full_name if user and user.full_name else member.full_name) or ""
        if s and s not in name.lower() and s not in (member.member_code or "").lower() \
                and s not in (member.city or "").lower():
            continue
        lives = _lives_in(member)
        row = latest.get(member.user_id) if member.user_id else None
        last = _place(row) if row else None
        different = bool(last and lives["country_code"] and last["country_code"] != lives["country_code"])
        if only_different and not different:
            continue
        if country and country.upper() not in {lives["country_code"], last["country_code"] if last else None}:
            continue
        items.append({
            "member_id": member.id, "member_code": member.member_code, "name": name,
            "status": getattr(member.status, "value", member.status),
            "lives_in": lives, "last_place": last,
            "places_count": int(counts.get(member.user_id, 0)) if member.user_id else 0,
            "different_country": different,
        })
    # Another country first, then the rest seen, then never seen; newest first inside each group.
    groups = {}
    for i in items:
        groups.setdefault((i["different_country"], i["last_place"] is not None), []).append(i)
    ordered = []
    for key in ((True, True), (False, True), (False, False), (True, False)):
        group = groups.get(key, [])
        group.sort(key=lambda i: i["last_place"]["last_seen"] if i["last_place"] else "", reverse=True)
        ordered.extend(group)
    countries = sorted({c for i in ordered for c in (i["lives_in"]["country_code"],
                                                       i["last_place"]["country_code"] if i["last_place"] else None) if c})
    return {
        "items": ordered[skip:skip + limit], "total": len(ordered),
        "different_country": sum(1 for i in ordered if i["different_country"]),
        "never_seen": sum(1 for i in ordered if i["last_place"] is None),
        "countries": [{"code": c, "name": country_name(c)} for c in countries],
        "database": geoip.database_info(),
    }
