"""Readable file names: every uploaded file sits in a folder for its task and is named after
what it belongs to (member ID, payment number, relief claim)."""
import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base
from app.models.models import (BulkChallanGroup, Challan, ChallanStatus, ChallanType, Member, ProofFile,
                               ReliefClaim, User, UserRole)
from app.services import proof_service, relief_service
from app.utils import file_handler as fh
from app.utils import storage_paths as sp

F = settings.CLOUDINARY_FOLDER


def test_payment_years_and_folders():
    assert sp.payment_year("PG-2026-0042") == "2026"
    assert sp.payment_year("PG-2526-0007") == "2025-26"
    assert sp.payment_year("PG-2627-0001") == "2026-27"
    assert sp.payment_year("MEM-0012-20251120") == "2025"
    assert sp.payment_year("CH-17", day=date(2024, 5, 1)) == "2024"
    assert sp.payment_folder("PG-2026-0042") == "payments/2026"
    assert sp.member_folder("MEM-0012") == "members/MEM-0012"
    assert sp.member_folder(None, 7) == "members/user7"
    assert sp.relief_folder(7) == "relief/RC-0007"
    assert sp.campaign_folder(3, "Eid Kit 2026!") == "campaigns/CMP-0003-eid-kit-2026"
    assert sp.dated("banner", date(2026, 12, 16)) == "banner-20261216"


def test_waiting_photos_old_and_new_names(monkeypatch):
    new = f"https://res.cloudinary.com/x/image/upload/v1/{F}/members/MEM-0012/MEM-0012-photo-waiting-ab12cd34.jpg"
    approved = f"https://res.cloudinary.com/x/image/upload/v1/{F}/members/MEM-0012/MEM-0012-photo-ab12cd34.jpg"
    assert fh.is_pending_avatar_url(new)
    assert not fh.is_pending_avatar_url(approved)
    assert fh.is_pending_avatar_url(f"https://res.cloudinary.com/x/image/upload/v1/{F}/avatars_pending/a.jpg")
    assert fh.is_pending_avatar_url("/uploads/members/MEM-0012/MEM-0012-photo-waiting-x.jpg")
    assert not fh.is_pending_avatar_url("/uploads/members/MEM-0012/MEM-0012-photo-x.jpg")
    assert fh._approved_id(f"{F}/members/MEM-0012/MEM-0012-photo-waiting-ab12cd34") == \
        f"{F}/members/MEM-0012/MEM-0012-photo-ab12cd34"
    assert fh._approved_id(f"{F}/avatars_pending/MEM-0012-ab") == f"{F}/avatars/MEM-0012-ab"

    saved = {}
    monkeypatch.setattr(fh, "save_file", lambda content, sub, name, tags=None, name_hint=None, private=False:
                        saved.update(sub=sub, hint=name_hint) or "x")
    fh.save_pending_avatar(b"img", "a.jpg", name_hint="MEM-0012")
    assert saved == {"sub": "members/MEM-0012", "hint": "MEM-0012-photo-waiting"}


def test_rename_moves_to_folder(monkeypatch):
    calls = []
    monkeypatch.setattr(fh, "_configure_cloudinary", lambda: True)

    def rename(from_id, to_id, **kw):
        calls.append((from_id, to_id, kw["type"]))
        return {"secure_url": f"https://res.cloudinary.com/x/image/{kw['type']}/v2/{to_id}.png"}

    monkeypatch.setattr(fh.cloudinary.uploader, "rename", rename)
    url = f"https://res.cloudinary.com/x/image/private/v1/{F}/payments/2026/MEM-0001-20261120-aaaa1111.png"
    new = fh.rename_file(url, "PG-2526-0009", folder="payments/2025-26")
    from_id, to_id, dtype = calls[-1]
    assert from_id == f"{F}/payments/2026/MEM-0001-20261120-aaaa1111" and dtype == "private"
    assert to_id.startswith(f"{F}/payments/2025-26/PG-2526-0009-")
    # already named and in place: nothing to do
    assert fh.rename_file(new, "PG-2526-0009", folder="payments/2025-26") == new
    assert len(calls) == 1


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add_all([
        User(id=1, username="admin", password_hash="x", role=UserRole.ADMIN),
        User(id=2, username="amina", password_hash="x", role=UserRole.MEMBER),
        Member(id=10, user_id=2, member_code="MEM-0001", monthly_amount=500),
    ])
    session.commit()
    moves = []

    def fake_rename(url, hint, folder=None):
        moves.append((url, hint, folder))
        return f"https://res.cloudinary.com/x/image/private/v2/{F}/{folder}/{hint}-new.png"

    monkeypatch.setattr(proof_service, "rename_file", fake_rename)
    session.moves = moves
    yield session
    session.close()


def _upload(db, name):
    ref = f"https://res.cloudinary.com/x/image/private/v1/{F}/payments/2026/{name}.png"
    db.add(ProofFile(ref=ref, sha256="s" * 64, user_id=2))
    db.commit()
    return ref


def _challan(db, **over):
    data = dict(member_id=10, type=ChallanType.MONTHLY, month="2026-09", amount=500, status=ChallanStatus.PENDING,
                entry_source="self", created_by_user_id=2, created_at=datetime(2026, 11, 1))
    data.update(over)
    c = Challan(**data)
    db.add(c)
    db.commit()
    return c


def test_proof_named_after_its_payment(db):
    ref = _upload(db, "MEM-0001-20261120-aaaa")
    new = proof_service.name_after(db, ref, "PG-2026-0042")
    assert new.endswith("/payments/2026/PG-2026-0042-new.png")
    assert db.query(ProofFile).filter_by(ref=new).count() == 1


def test_proof_of_another_payment_keeps_its_link(db):
    ref = _upload(db, "MEM-0001-20261120-bbbb")
    _challan(db, challan_no="PG-2026-0001", proof_path=ref)
    assert proof_service.name_after(db, ref, "PG-2026-0002") == ref
    group = BulkChallanGroup(bulk_group_id="BCH-0001", challan_no="PG-2026-0003", member_id=10, amount_per_month=500,
                             total_amount=1000, proof_file_id=ref, status="pending_approval", months_list="[]",
                             challan_ids_list="[]", created_by_user_id=2)
    db.add(group)
    db.commit()
    assert proof_service.name_after(db, ref, "PG-2026-0001") == ref  # the bulk payment uses it too
    assert db.moves == []


def test_relief_documents_get_the_claim_folder(db):
    death = _upload(db, "MEM-0001-20261201-cccc")
    shared = _upload(db, "MEM-0001-20261201-dddd")
    other = ReliefClaim(member_id=10, reason="illness", amount=1, status="pending", created_by_user_id=1,
                        receiver_name="A", documents=json.dumps([{"kind": "medical", "url": shared}]))
    claim = ReliefClaim(member_id=10, reason="death", amount=1, status="pending", created_by_user_id=1,
                        receiver_name="B", documents=json.dumps([{"kind": "death_certificate", "url": death},
                                                                 {"kind": "id_proof", "url": shared}]))
    db.add_all([other, claim])
    db.commit()
    relief_service._file_documents(db, claim, "MEM-0001")
    docs = json.loads(db.get(ReliefClaim, claim.id).documents)
    ref = f"RC-{claim.id:04d}"
    assert docs[0]["url"].endswith(f"/relief/{ref}/{ref}-MEM-0001-death_certificate-new.png")
    assert docs[1]["url"] == shared  # another claim uses it: left alone
