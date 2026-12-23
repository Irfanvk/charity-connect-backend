"""Member ID card.

The card picture is made on the member's phone; the server only gives the details printed
on it and a public check link (/c/<token>) for the QR code. Like receipt links, the token
carries a signature made with the server's secret, so card links cannot be guessed or made
up. The public page shows only what is printed on the card, plus whether the member is
still active today - so an old shared card of a member who left shows as no longer valid.

Never on the card or the check page: phone, email, address, fee or payments.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import settings
from app.models.models import Member
from app.services.settings_service import get_setting, org_name
from app.utils.countries import COUNTRIES
from app.utils.timezone import to_business, today_business


def _mac(member_id: int) -> str:
    key = (settings.SECRET_KEY or "").encode()
    return hmac.new(key, f"card:{int(member_id)}".encode(), hashlib.sha256).hexdigest()[:20]


def token_for(member_id: int) -> str:
    return f"m{int(member_id)}-{_mac(member_id)}"


def parse_token(token: str) -> Optional[int]:
    try:
        head, mac = str(token).split("-", 1)
        if head[0] != "m":
            return None
        member_id = int(head[1:])
    except (ValueError, IndexError):
        return None
    return member_id if hmac.compare_digest(mac, _mac(member_id)) else None


def check_url(token: str) -> str:
    from app.utils.invite_share import _normalize_base_url

    return f"{_normalize_base_url()}/c/{token}"


def is_active(member: Member) -> bool:
    user_ok = member.user is None or bool(member.user.is_active)
    return (member.status or "active") == "active" and user_ok


def _name(member: Member) -> str:
    return member.full_name or (member.user.full_name if member.user is not None else None) or member.member_code


def member_since(member: Member) -> Optional[str]:
    """The real join month (YYYY-MM), not clamped to when the app started."""
    d = member.join_date
    if d is None:
        return None
    return (to_business(d) if hasattr(d, "hour") else d).strftime("%Y-%m")


def card_id(member: Member) -> Optional[str]:
    """The ID printed on the card: country calling code - birth year - member number,
    e.g. 974-1987-0010. None until the member's country and date of birth are known."""
    country = (member.country or "").upper()
    if country not in COUNTRIES or member.date_of_birth is None:
        return None
    digits = re.findall(r"\d+", member.member_code or "")
    if not digits:
        return None
    return f"{COUNTRIES[country][1]}-{member.date_of_birth.year}-{digits[-1].zfill(4)}"


def missing_for_card(member: Member) -> list[str]:
    out = []
    if member.date_of_birth is None:
        out.append("date_of_birth")
    if (member.country or "").upper() not in COUNTRIES:
        out.append("country")
    return out


def _public(db: Session, member: Member) -> dict:
    return {
        "card_id": card_id(member),
        "organisation": org_name(db),
        "logo_url": get_setting(db, "org_logo_url") or None,
        "member_code": member.member_code,
        "full_name": _name(member),
        "avatar_url": member.user.avatar_url if member.user is not None else None,
        "member_since": member_since(member),
        "active": is_active(member),
    }


def card_for(db: Session, member: Member) -> dict:
    """Everything printed on the card (for the member or staff)."""
    country = (member.country or "").upper() or None
    token = token_for(member.id)
    return {
        **_public(db, member),
        "member_id": member.id,
        "city": member.city or None,
        "country": country,
        "country_name": COUNTRIES[country][0] if country in COUNTRIES else None,
        "valid_on": today_business().isoformat(),
        "missing": missing_for_card(member),
        "token": token,
        "check_url": check_url(token),
    }


def public_view(db: Session, token: str) -> dict:
    member_id = parse_token(token)
    member = db.query(Member).filter(Member.id == member_id).first() if member_id else None
    if member is None:
        raise HTTPException(status_code=404, detail="This card link is not valid.")
    return _public(db, member)
