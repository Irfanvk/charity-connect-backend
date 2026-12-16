"""Where each kind of uploaded file is kept, so every file's name says what it belongs to.

Folders (inside CLOUDINARY_FOLDER, e.g. charity-connect/):

  members/MEM-0012/MEM-0012-photo-1a2b3c4d.jpg              member photo
  members/MEM-0012/MEM-0012-photo-waiting-1a2b3c4d.jpg      photo waiting for an admin's approval
  payments/2026/PG-2026-0042-1a2b3c4d.jpg                   payment proof (year of the payment number)
  payments/2025-26/PG-2526-0007-1a2b3c4d.jpg                older numbers used the Aug-Jul year
  payments/2026/MEM-0012-20261120-1a2b3c4d.jpg              chosen before the payment had a number;
                                                            renamed to the number once it has one
  relief/RC-0007/RC-0007-MEM-0012-death_certificate-1a2b3c4d.pdf
  campaigns/CMP-0003-eid-kit/CMP-0003-eid-kit-1a2b3c4d.jpg
  banners/banner-20261216-1a2b3c4d.jpg
  app-branding/branding-20261216-1a2b3c4d.png      logo / front-page picture

Every name starts with what the file belongs to (member ID, payment number, claim number), so a
file still makes sense when it is downloaded or copied out of its folder (the weekly Google Drive
copy keeps the same folders). The short random part at the end stops two uploads clashing and
stops anyone guessing a file's link from a member ID.

The server's clean-up and rename tools (vps-tools) use the same rules for files uploaded before.
"""
from __future__ import annotations

import re
from datetime import date

MEMBERS = "members"
PAYMENTS = "payments"
RELIEF = "relief"
CAMPAIGNS = "campaigns"
BANNERS = "banners"
BRANDING = "app-branding"  # logo and front-page picture
PHOTO = "photo"
WAITING_PHOTO = "photo-waiting"

_SAFE = re.compile(r"[^A-Za-z0-9_-]+")
# PG-2026-0042 (calendar year) or PG-2526-0042 (older Aug-Jul year)
_NUMBER = re.compile(r"^[A-Za-z0-9]{1,6}-(\d{2})(\d{2})-\d+$")
# MEM-0012-20261120: a member's upload before the payment had a number
_DATED = re.compile(r"-(20\d{2})(\d{2})(\d{2})$")


def safe(text) -> str:
    return _SAFE.sub("-", str(text or "")).strip("-")[:60]


def slug(text, limit: int = 40) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return cleaned[:limit].strip("-")


def member_folder(member_code: str | None, user_id: int | None = None) -> str:
    who = safe(member_code) or (f"user{user_id}" if user_id is not None else "no-member-id")
    return f"{MEMBERS}/{who}"


def member_label(member_code: str | None, user_id: int | None = None) -> str:
    return safe(member_code) or (f"user{user_id}" if user_id is not None else "no-member-id")


def payment_year(number_or_hint: str | None, day: date | None = None) -> str:
    """'2026' for PG-2026-0042, '2025-26' for PG-2526-0042, else the year of the date in the
    name (MEM-0012-20261120) or of ``day`` (today when not given)."""
    text = str(number_or_hint or "")
    m = _DATED.search(text)  # checked first: MEM-0012-20261120 is not a payment number
    if m:
        return m.group(1)
    m = _NUMBER.match(text)
    if m:
        first, second = m.groups()
        if first == "20":
            return f"20{second}"
        if int(first) >= 24 and int(second) == int(first) + 1:
            return f"20{first}-{second}"
    return str((day or date.today()).year)


def payment_folder(number_or_hint: str | None, day: date | None = None) -> str:
    return f"{PAYMENTS}/{payment_year(number_or_hint, day)}"


def relief_ref(claim_id: int) -> str:
    return f"RC-{int(claim_id):04d}"


def relief_folder(claim_id: int) -> str:
    return f"{RELIEF}/{relief_ref(claim_id)}"


def campaign_label(campaign_id: int, title: str | None = None) -> str:
    base = f"CMP-{int(campaign_id):04d}"
    tail = slug(title, 30)
    return f"{base}-{tail}" if tail else base


def campaign_folder(campaign_id: int, title: str | None = None) -> str:
    return f"{CAMPAIGNS}/{campaign_label(campaign_id, title)}"


def dated(prefix: str, day: date | None = None) -> str:
    return f"{prefix}-{(day or date.today()).strftime('%Y%m%d')}"
