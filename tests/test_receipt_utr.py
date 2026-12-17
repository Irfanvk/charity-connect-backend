"""The UTR is read from payment screenshots, so a receipt sent again as a new file is still spotted."""
import io
from datetime import datetime

import pytest
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.models import BulkChallanGroup, Challan, ChallanStatus, ChallanType, Member, ProofFile, User, UserRole
from app.services import proof_service
from app.utils import receipt_reader as rr


@pytest.mark.parametrize("text,want", [
    ("Transaction Successful\nUTR\n866683878153\nDebited from AMINA", "866683878153"),
    ("UPI transaction ID\n5123 4567 8901\nGoogle transaction ID\nCICAgODk3uLkPQ", "512345678901"),
    ("UPI Ref No: 63351290887G\nOrder ID: 20261115104212345678", "633512908876"),  # OCR read 6 as G
    ("UTR: SBIN526123456789\nNEFT", "SBIN526123456789"),
    ("Paid Rs 500\nRef 431245678901\nCall 9876543210", "431245678901"),  # the only 12-digit number
    ("Txn T2611151042866683 and 431245678901 and 998877665544", None),  # two loose numbers: not sure
    ("Cash received, thank you", None),
    (None, None),
])
def test_find_utr(text, want):
    assert rr.find_utr(text) == want


def _receipt(utr: str, scale: float = 1.0, quality: int = 85) -> bytes:
    img = Image.new("RGB", (1080, 1600), "white")
    d = ImageDraw.Draw(img)
    try:
        big, small = ImageFont.load_default(size=56), ImageFont.load_default(size=40)
    except TypeError:  # Pillow without FreeType
        pytest.skip("no scalable font")
    d.text((70, 200), "Transaction Successful", font=big, fill="black")
    d.text((70, 400), "Paid to POYYATHABAIL GCC", font=small, fill="black")
    d.text((70, 600), "UTR", font=small, fill="#666666")
    d.text((70, 660), utr, font=big, fill="black")
    if scale != 1.0:
        img = img.resize((int(1080 * scale), int(1600 * scale)))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


@pytest.mark.skipif(not rr.tesseract_path(), reason="Tesseract is not installed here")
def test_reads_screenshots_also_after_whatsapp():
    assert rr.read_utr(_receipt("866683878153")) == "866683878153"
    assert rr.read_utr(_receipt("866683878153", scale=0.5, quality=35)) == "866683878153"
    assert rr.read_utr(b"%PDF-1.4 not an image") is None


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add_all([
        User(id=2, username="amina", password_hash="x", role=UserRole.MEMBER),
        User(id=3, username="basil", password_hash="x", role=UserRole.MEMBER),
        Member(id=10, user_id=2, member_code="MEM-0001", monthly_amount=500),
        Member(id=11, user_id=3, member_code="MEM-0002", monthly_amount=500),
    ])
    session.commit()
    n = {"i": 0}

    def fake_save(content, subfolder, filename, tags=None, name_hint=None, private=False):
        n["i"] += 1
        return f"https://res.cloudinary.com/demo/image/private/v1/cc/{subfolder}/{name_hint}-{n['i']}.png"

    monkeypatch.setattr(proof_service, "save_file", fake_save)
    yield session
    session.close()


def _challan(db, member_id, month, **over):
    data = dict(member_id=member_id, type=ChallanType.MONTHLY, month=month, amount=500, status=ChallanStatus.PENDING,
                entry_source="self", created_by_user_id=2, created_at=datetime(2026, 11, 1))
    data.update(over)
    c = Challan(**data)
    db.add(c)
    db.commit()
    return c


def test_same_receipt_as_a_new_file_is_flagged(db, monkeypatch):
    monkeypatch.setattr(proof_service, "read_utr", lambda content: "866683878153")
    first = _challan(db, 10, "2026-10", challan_no="PG-2026-0003")
    ref1, sha1 = proof_service.store_proof(db, b"original screenshot", "a.png", user_id=2, name_hint="PG-2026-0003")
    first.proof_path = ref1
    proof_service.mark_challan(db, first, sha1, ref=ref1)
    db.commit()
    assert first.proof_utr == "866683878153" and first.proof_duplicate_of is None

    # the same receipt, screenshotted again (other bytes), for another month
    second = _challan(db, 10, "2026-11", challan_no="PG-2026-0009")
    ref2, sha2 = proof_service.store_proof(db, b"whatsapp copy", "b.jpg", user_id=2, name_hint="PG-2026-0009")
    second.proof_path = ref2
    proof_service.mark_challan(db, second, sha2, ref=ref2)
    assert sha1 != sha2
    assert second.proof_duplicate_of == "Same UTR 866683878153 as PG-2026-0003 (MEM-0001, Oct 2026)"
    assert db.query(ProofFile).filter_by(ref=ref2).one().utr == "866683878153"

    # a rejected payment does not count
    first.status = ChallanStatus.REJECTED
    db.commit()
    proof_service.mark_challan(db, second, sha2, ref=ref2)
    assert second.proof_duplicate_of is None


def test_utr_typed_by_an_admin_counts_and_bulk_payments_are_named_once(db, monkeypatch):
    monkeypatch.setattr(proof_service, "read_utr", lambda content: "431245678901")
    typed = _challan(db, 11, "2026-09", challan_no="PG-2026-0001", status=ChallanStatus.APPROVED,
                     transaction_ref="431245678901")
    group = BulkChallanGroup(bulk_group_id="BCH-0001", challan_no="PG-2026-0002", member_id=10, amount_per_month=500,
                             total_amount=1000, proof_file_id="x", status="pending_approval", months_list="[]",
                             challan_ids_list="[]", created_by_user_id=2)
    db.add(group)
    db.flush()
    rows = [_challan(db, 10, m, challan_no="PG-2026-0002", bulk_group_id="BCH-0001") for m in ("2026-08", "2026-09")]
    ref, _sha = proof_service.store_proof(db, b"bulk screenshot", "c.png", user_id=2, name_hint="MEM-0001-20261120")
    monkeypatch.setattr(proof_service, "rename_file", lambda url, hint, folder=None: url)
    proof_service.mark_group(db, group, rows, ref)
    assert group.proof_utr == "431245678901" and all(r.proof_utr == "431245678901" for r in rows)
    assert group.proof_duplicate_of == "Same UTR 431245678901 as PG-2026-0001 (MEM-0002, Sep 2026)"
    assert typed.id  # the approved payment itself is not changed
