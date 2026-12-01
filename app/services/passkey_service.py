"""Fingerprint / face / screen-lock sign-in (WebAuthn passkeys).

- A signed-in person adds a passkey on their phone (Profile → "Sign in with fingerprint").
  The phone keeps the secret; we store only the public key.
- Signing in: the phone shows its fingerprint / face prompt and signs a one-time challenge;
  we check the signature with the stored public key. No username or password is typed.
- The same account checks as a password sign-in apply (inactive, waiting for approval).
- Challenges are short-lived signed tokens (5 minutes), signed with a key of their own, so
  they can never be used as a sign-in token.
- Only the app's own web addresses (ALLOWED_ORIGINS) may ask; the passkey is bound to that
  address, so a look-alike site cannot use it.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlparse

from fastapi import HTTPException, Request
from jose import JWTError, jwt
from sqlalchemy.orm import Session
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.config import settings
from app.models.models import PasskeyCredential, User

CHALLENGE_MINUTES = 5
MAX_PER_USER = 10
RP_NAME = "PMB GCC Portal"


def _challenge_key() -> str:
    return f"{settings.SECRET_KEY}:passkey-challenge"


def _origin_and_rp(request: Request) -> tuple[str, str]:
    """The asking web address must be one of ours; the passkey belongs to its host name."""
    origin = (request.headers.get("origin") or "").rstrip("/")
    allowed = {o.strip().rstrip("/") for o in settings.CORS_ORIGINS if o.strip()}
    if not origin or origin not in allowed:
        raise HTTPException(status_code=400, detail="Fingerprint sign-in works only from the app itself.")
    host = urlparse(origin).hostname or ""
    rp = (os.getenv("PASSKEY_RP_ID") or "").strip().lower()
    if rp and (host == rp or host.endswith("." + rp)):
        return origin, rp
    return origin, host


def _sign(kind: str, challenge: bytes, origin: str, rp_id: str, user_id: Optional[int] = None) -> str:
    claims = {
        "typ": kind, "ch": bytes_to_base64url(challenge), "o": origin, "rp": rp_id,
        "exp": datetime.utcnow() + timedelta(minutes=CHALLENGE_MINUTES),
    }
    if user_id is not None:
        claims["uid"] = int(user_id)
    return jwt.encode(claims, _challenge_key(), algorithm=settings.ALGORITHM)


def _read(token: str, kind: str, origin: str) -> dict:
    try:
        claims = jwt.decode(token or "", _challenge_key(), algorithms=[settings.ALGORITHM])
    except JWTError as exc:
        raise HTTPException(status_code=400, detail="This fingerprint request expired. Please try again.") from exc
    if claims.get("typ") != kind or claims.get("o") != origin:
        raise HTTPException(status_code=400, detail="This fingerprint request is not valid. Please try again.")
    return claims


def _device_label(request: Request) -> str:
    ua = (request.headers.get("user-agent") or "").lower()
    if "android" in ua:
        return "Android phone"
    if "iphone" in ua:
        return "iPhone"
    if "ipad" in ua:
        return "iPad"
    if "windows" in ua:
        return "Windows computer"
    if "mac os" in ua:
        return "Mac"
    return "This device"


# ------------------------------------------------------------------ add a passkey

def registration_options(db: Session, request: Request, user: User) -> dict:
    origin, rp_id = _origin_and_rp(request)
    existing = db.query(PasskeyCredential).filter(PasskeyCredential.user_id == user.id).all()
    if len(existing) >= MAX_PER_USER:
        raise HTTPException(status_code=400, detail="You already have the most fingerprint sign-ins allowed. Remove one first.")
    options = generate_registration_options(
        rp_id=rp_id,
        rp_name=RP_NAME,
        user_id=str(user.id).encode(),
        user_name=user.username or f"user{user.id}",
        user_display_name=(user.full_name or user.username or "Member"),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id)) for c in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(
            authenticator_attachment=AuthenticatorAttachment.PLATFORM,   # the phone's own lock
            resident_key=ResidentKeyRequirement.REQUIRED,                # sign in without typing a name
            user_verification=UserVerificationRequirement.REQUIRED,      # fingerprint / face / PIN every time
        ),
        timeout=120000,
    )
    return {
        "options": json.loads(options_to_json(options)),
        "challenge_token": _sign("pk-reg", options.challenge, origin, rp_id, user.id),
    }


def register(db: Session, request: Request, user: User, credential: dict, challenge_token: str,
             label: Optional[str] = None) -> PasskeyCredential:
    origin, _ = _origin_and_rp(request)
    claims = _read(challenge_token, "pk-reg", origin)
    if int(claims.get("uid") or 0) != int(user.id):
        raise HTTPException(status_code=400, detail="This fingerprint request is not valid. Please try again.")
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(claims["ch"]),
            expected_rp_id=claims["rp"],
            expected_origin=origin,
            require_user_verification=True,
        )
    except InvalidRegistrationResponse as exc:
        raise HTTPException(status_code=400, detail="The phone could not confirm the fingerprint. Please try again.") from exc
    cred_id = bytes_to_base64url(verified.credential_id)
    if db.query(PasskeyCredential).filter(PasskeyCredential.credential_id == cred_id).first():
        raise HTTPException(status_code=409, detail="This phone's fingerprint sign-in is already added.")
    transports = (credential.get("response") or {}).get("transports") or credential.get("transports") or []
    row = PasskeyCredential(
        user_id=user.id,
        credential_id=cred_id,
        public_key=bytes_to_base64url(verified.credential_public_key),
        sign_count=int(verified.sign_count or 0),
        transports=",".join(str(t) for t in transports)[:200] or None,
        label=(label or _device_label(request))[:80],
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ------------------------------------------------------------------ sign in

def authentication_options(request: Request) -> dict:
    origin, rp_id = _origin_and_rp(request)
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=[],                                   # the phone offers its own passkey
        user_verification=UserVerificationRequirement.REQUIRED,
        timeout=120000,
    )
    return {
        "options": json.loads(options_to_json(options)),
        "challenge_token": _sign("pk-auth", options.challenge, origin, rp_id),
    }


def authenticate(db: Session, request: Request, credential: dict, challenge_token: str) -> User:
    origin, _ = _origin_and_rp(request)
    claims = _read(challenge_token, "pk-auth", origin)
    cred_id = str(credential.get("rawId") or credential.get("id") or "")
    row = db.query(PasskeyCredential).filter(PasskeyCredential.credential_id == cred_id).first()
    if row is None:
        raise HTTPException(status_code=401, detail="This fingerprint sign-in was removed. Please sign in with your password.")
    handle = (credential.get("response") or {}).get("userHandle")
    if handle:
        try:
            if base64url_to_bytes(handle).decode() != str(row.user_id):
                raise HTTPException(status_code=401, detail="This fingerprint sign-in does not match. Please sign in with your password.")
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=401, detail="This fingerprint sign-in does not match.") from exc
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(claims["ch"]),
            expected_rp_id=claims["rp"],
            expected_origin=origin,
            credential_public_key=base64url_to_bytes(row.public_key),
            credential_current_sign_count=int(row.sign_count or 0),
            require_user_verification=True,
        )
    except InvalidAuthenticationResponse as exc:
        raise HTTPException(status_code=401, detail="The fingerprint could not be confirmed. Please try again.") from exc

    user = db.query(User).filter(User.id == row.user_id).first()
    if user is None or not user.is_active:
        raise HTTPException(status_code=403, detail="User account is inactive")
    from app.services import fee_confirm

    if str(getattr(user.role, "value", user.role)).lower() == "member" and fee_confirm.awaiting_approval(db, user.id):
        raise HTTPException(status_code=403, detail=fee_confirm.WAITING_MESSAGE)

    row.sign_count = int(verified.new_sign_count or 0)
    row.last_used_at = datetime.utcnow()
    db.commit()
    return user


def serialize(row: PasskeyCredential) -> dict:
    return {
        "id": row.id,
        "label": row.label or "This device",
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
    }
