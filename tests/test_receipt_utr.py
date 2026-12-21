"""The UTR is read from payment screenshots, so a receipt sent again as a new file is still spotted."""
import io
from datetime import date, datetime

import pytest
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.models import BulkChallanGroup, Challan, ChallanStatus, ChallanType, Member, ProofFile, User, UserRole
from app.services import proof_service
from app.utils import receipt_reader as rr

TODAY = date(2026, 12, 18)


@pytest.mark.parametrize("text,want", [
    ("Transaction Successful\nUTR\n866683878153\nDebited from AMINA", "866683878153"),
    ("UPI transaction ID\n5123 4567 8901\nGoogle transaction ID\nCICAgODk3uLkPQ", "512345678901"),
    ("UPI Ref No: 63351290887G\nOrder ID: 20261115104212345678", "633512908876"),  # OCR read 6 as G
    ("UTR: SBIN526123456789\nNEFT", "SBIN526123456789"),
    ("Amount Transfer Mode\n22,500.00 NEFT\nTransfer Date Reference ID\n23 Nov 2026 HDFCH01422878140\nNote", "HDFCH01422878140"),
    ("Transaction ID 26328894467\nRRN FDRLM8328894467\nSent To", "FDRLM8328894467"),
    ("To: GCC\nGoogle transaction ID\nCICAgODk3uLkPQ", None),  # not a bank or UPI reference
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
    monkeypatch.setattr(proof_service, "read_receipt",
                        lambda content: rr.Receipt("866683878153", TODAY.replace(day=15, month=11), 500.0))
    first = _challan(db, 10, "2026-10", challan_no="PG-2026-0003")
    ref1, sha1 = proof_service.store_proof(db, b"original screenshot", "a.png", user_id=2, name_hint="PG-2026-0003")
    first.proof_path = ref1
    proof_service.mark_challan(db, first, sha1, ref=ref1)
    db.commit()
    assert first.proof_utr == "866683878153" and first.proof_duplicate_of is None
    assert first.proof_paid_on.isoformat() == "2026-11-15" and first.proof_amount == 500.0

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
    monkeypatch.setattr(proof_service, "read_receipt", lambda content: rr.Receipt("431245678901", None, 1000.0))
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
    assert group.proof_amount == 1000.0 and group.proof_paid_on is None and rows[0].proof_amount == 1000.0
    assert group.proof_duplicate_of == "Same UTR 431245678901 as PG-2026-0001 (MEM-0002, Sep 2026)"
    assert typed.id  # the approved payment itself is not changed



@pytest.mark.parametrize("text,want", [
    ("Transaction Successful\n15 Nov 2026, 10:42 am\nPaid to GCC", "2026-11-15"),
    ("Paid Successfully\nRs 500\n15 Nov, 10:42 AM", "2026-11-15"),  # no year: this year
    ("Paid\n20 Dec, 9:15 PM", "2025-12-20"),  # no year and would be in the future: last year
    ("Transfer Date Reference ID\n23 Nov 2026 HDFCH01422878140", "2026-11-23"),
    ("Date: 05/11/2026\nAmount", "2026-11-05"),
    ("Nov 3, 2026 at 8:01 PM", "2026-11-03"),
    ("Txn date 2026-10-31 10:00", "2026-10-31"),
    ("on 1st Oct 26", "2026-10-01"),
    ("Order ID: 20261115104212345678\nUTR 866683878153", None),  # long numbers are not dates
    ("12 Jan 2031", None),  # in the future
    ("Cash", None),
    (None, None),
])
def test_find_paid_on(text, want):
    got = rr.find_paid_on(text, today=TODAY)
    assert (got.isoformat() if got else None) == want


@pytest.mark.parametrize("text,want", [
    ("Paid to GCC\nAmount\nRs 500\nUTR 866683878153", 500),
    ("~1,000\nCompleted\n15 Nov 2026", 1000),  # the rupee sign read as ~
    ("Amount Transfer Mode\n22,500.00 NEFT", None),  # not on its own line, no currency
    ("Amount\nX 22,500.00", 22500),
    ("To: POYYATHABAIL GCC\n500\nCompleted\n15 Nov 2026", 500),  # the big line, no sign read
    ("Paid INR 2,000.00 to GCC", 2000),
    ("9:41\n2026\nRs. 750", 750),
    ("UPI transaction ID\n512345678901\nCall 9876543210", None),
    (None, None),
])
def test_find_amount(text, want):
    assert rr.find_amount(text) == want
