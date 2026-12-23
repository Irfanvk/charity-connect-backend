"""Date of birth: checked the same way everywhere (sign-up, the member's own entry, admins).

Only the year is ever shown outside the member's own profile and staff screens - on the
member ID card (country code - birth year - member number, e.g. 974-1987-0010).
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import HTTPException

from app.utils.timezone import today_business

OLDEST_YEAR = 1920
YOUNGEST_AGE = 10


def check_dob(value) -> Optional[date]:
    """None stays None; anything else must be a real date of birth (400 otherwise)."""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value.strip()[:10])
        except ValueError:
            raise HTTPException(status_code=400, detail="Please enter your date of birth as day, month and year.")
    today = today_business()
    latest = date(today.year - YOUNGEST_AGE, today.month, min(today.day, 28))
    if value.year < OLDEST_YEAR or value > latest:
        raise HTTPException(status_code=400, detail="Please check the date of birth: the year looks wrong.")
    return value
