"""Fingerprint / face sign-in (passkeys), checked end to end with a simulated phone."""
import hashlib
import json
import os

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

import app.services  # noqa: F401  (load order)
from app.models.models import AuditLog, PasskeyCredential, UserRole
from app.routes import auth_routes
from app.services import passkey_service
from app.utils.auth import verify_token
from tests.test_separation_of_duties import _ctx, _user, db, stub_dispatch, world  # noqa: F401

ORIGIN = "http://localhost:5173"


class Req:
    def __init__(self, origin=ORIGIN, ua="Mozilla/5.0 (Linux; Android 14)"):
        self.headers = {"origin": origin, "user-agent": ua}


class Phone:
    """A minimal platform authenticator: one P-256 key, user verification always done."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.count = 0

    def _client(self, kind, challenge, origin):
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False}).encode()

    def create(self, options, origin=ORIGIN):
        rp = options["rp"]["id"]
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(rp.encode()).digest() + bytes([0x45]) + self.count.to_bytes(4, "big")
                + bytes(16) + len(self.cred_id).to_bytes(2, "big") + self.cred_id + cose)
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        cid = bytes_to_base64url(self.cred_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "authenticatorAttachment": "platform",
                "clientExtensionResults": {},
                "response": {"clientDataJSON": bytes_to_base64url(self._client("webauthn.create", options["challenge"], origin)),
                             "attestationObject": bytes_to_base64url(att), "transports": ["internal"]}}

    def get(self, options, user_id, origin=ORIGIN):
        self.count += 1
        rp = options["rpId"]
        auth = hashlib.sha256(rp.encode()).digest() + bytes([0x05]) + self.count.to_bytes(4, "big")
        client = self._client("webauthn.get", options["challenge"], origin)
        sig = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        cid = bytes_to_base64url(self.cred_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "authenticatorAttachment": "platform",
                "clientExtensionResults": {},
                "response": {"clientDataJSON": bytes_to_base64url(client), "authenticatorData": bytes_to_base64url(auth),
                             "signature": bytes_to_base64url(sig), "userHandle": bytes_to_base64url(str(user_id).encode())}}


def _add(db, user, phone):
    opts = auth_routes.passkey_register_options(Req(), _ctx(user), db)
    cred = phone.create(opts["options"])
    return auth_routes.passkey_register(
        auth_routes.PasskeyRegisterIn(credential=cred, challenge_token=opts["challenge_token"]), Req(), _ctx(user), db)


def _sign_in(db, user, phone, origin=ORIGIN):
    opts = auth_routes.passkey_login_options(Req(origin))
    cred = phone.get(opts["options"], user.id, origin)
    return auth_routes.passkey_login(
        auth_routes.PasskeyLoginIn(credential=cred, challenge_token=opts["challenge_token"]), Req(origin), db)


def test_add_and_sign_in_with_fingerprint(db, world):
    member = world["regular"]
    phone = Phone()
    added = _add(db, member, phone)
    assert added["label"] == "Android phone"
    row = db.query(PasskeyCredential).one()
    assert row.user_id == member.id and row.public_key and row.sign_count == 0

    session = _sign_in(db, member, phone)
    payload = verify_token(session["access_token"])
    assert payload["sub"] == str(member.id) and payload["rm"] is True  # stays signed in on that phone
    assert session["remember_me"] is True
    db.refresh(row)
    assert row.sign_count == 1 and row.last_used_at is not None
    assert db.query(AuditLog).filter_by(action="passkey_added").count() == 1


def test_another_site_cannot_ask(db, world):
    with pytest.raises(HTTPException) as e:
        auth_routes.passkey_login_options(Req("https://evil.example"))
    assert e.value.status_code == 400


def test_a_challenge_is_never_a_sign_in_token(db, world):
    opts = auth_routes.passkey_login_options(Req())
    with pytest.raises(HTTPException):
        verify_token(opts["challenge_token"])


def test_inactive_account_cannot_sign_in(db, world):
    member = world["regular"]
    phone = Phone()
    _add(db, member, phone)
    member.is_active = False
    db.commit()
    with pytest.raises(HTTPException) as e:
        _sign_in(db, member, phone)
    assert e.value.status_code == 403


def test_removed_passkey_no_longer_works_and_only_own_can_be_removed(db, world):
    member, other = world["regular"], world["admin1"]
    phone = Phone()
    added = _add(db, member, phone)
    with pytest.raises(HTTPException) as e:
        auth_routes.passkey_remove(added["id"], _ctx(other), db)
    assert e.value.status_code == 404
    auth_routes.passkey_remove(added["id"], _ctx(member), db)
    with pytest.raises(HTTPException) as e:
        _sign_in(db, member, phone)
    assert e.value.status_code == 401


def test_wrong_key_is_refused(db, world):
    member = world["regular"]
    phone = Phone()
    _add(db, member, phone)
    phone.key = ec.generate_private_key(ec.SECP256R1())  # a copy of the id with a different key
    with pytest.raises(HTTPException) as e:
        _sign_in(db, member, phone)
    assert e.value.status_code == 401


def test_registration_challenge_is_for_that_person_only(db, world):
    member, other = world["regular"], world["admin1"]
    opts = auth_routes.passkey_register_options(Req(), _ctx(member), db)
    cred = Phone().create(opts["options"])
    with pytest.raises(HTTPException) as e:
        auth_routes.passkey_register(
            auth_routes.PasskeyRegisterIn(credential=cred, challenge_token=opts["challenge_token"]), Req(), _ctx(other), db)
    assert e.value.status_code == 400
