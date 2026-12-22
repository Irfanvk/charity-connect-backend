"""Read the UTR (UPI / bank reference number), the date paid and the amount from a payment screenshot.

The same receipt can come back as a different file (screenshotted again, cropped, sent through
WhatsApp), so the exact-file check misses it; its UTR stays the same. The server reads the text
with Tesseract (free, runs on our own server, `apt install tesseract-ocr`) and looks for the
reference number:
  * a 12-digit number next to a label (UTR, UPI Ref No, UPI transaction ID, RRN, Bank reference ...),
  * else the only 12-digit number on the receipt that stands on its own.
Bank transfers (NEFT/RTGS) use letters and digits (HDFCH01422878140, FDRLM8328894467): read only
next to a label (UTR, RRN, Reference ID ...), also when a date stands on the same line.

The date paid (15 Nov 2026, 15/11/2026, Nov 15, 2026, or 15 Nov with the year left out) and the
amount (Rs 500, INR 22,500.00, the big amount line; the rupee sign reads as ~ = % X or nothing) are
read too, so the approve window can be filled in for the admin.

Best effort: no Tesseract, a PDF, a blurry photo or no clear number gives None, and everything
works as before. What is read is a hint for admins (they can correct it); members never type it.
"""
from __future__ import annotations

import io
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import date, timedelta

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20
_LABEL = re.compile(
    r"(UTR|U\.?T\.?R|UPI\s*Ref(?:erence)?\.?\s*(?:No|Number|ID)?|UPI\s*transaction\s*ID|UPI\s*Txn\.?\s*ID|"
    r"RRN|Ref(?:erence)?\.?\s*(?:No|ID|Number)|Transaction\s*Reference|Bank\s*Ref(?:erence)?\.?\s*(?:No|Number)?|"
    r"IMPS\s*Ref\.?\s*(?:No)?)",
    re.IGNORECASE)
_DIGITISH = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1", "i": "1",
                           "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2", "G": "6", "g": "9"})
_TWELVE = re.compile(r"(?<![A-Za-z0-9])(\d{12})(?![A-Za-z0-9])")
_BANK = re.compile(r"^[A-Z]{4}[A-Z0-9]{8,18}$")  # NEFT/RTGS: HDFCH01422878140, FDRLM8328894467, SBIN526123456789


def tesseract_path() -> str | None:
    return os.getenv("TESSERACT_CMD") or shutil.which("tesseract") or (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        if os.path.isfile(r"C:\Program Files\Tesseract-OCR\tesseract.exe") else None)


def _prepare(content: bytes) -> bytes | None:
    """Greyscale, contrast, and enlarged when small (WhatsApp shrinks pictures), as PNG."""
    try:
        with Image.open(io.BytesIO(content)) as img:
            img = ImageOps.exif_transpose(img)
            gray = ImageOps.autocontrast(img.convert("L"), cutoff=1)
    except Exception:
        return None
    w, h = gray.size
    if w < 50 or h < 50:
        return None
    if w < 1000:
        factor = 1000 / w
        gray = gray.resize((1000, int(h * factor)), Image.Resampling.LANCZOS)
    if gray.size[1] > 6000:  # very long screenshots
        gray = gray.resize((int(gray.size[0] * 6000 / gray.size[1]), 6000), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    gray.save(buf, format="PNG")
    return buf.getvalue()


def read_text(content: bytes) -> str | None:
    exe = tesseract_path()
    if not exe:
        return None
    png = _prepare(content)
    if png is None:
        return None
    try:
        done = subprocess.run([exe, "stdin", "stdout", "--psm", "6", "-l", "eng"], input=png,
                              capture_output=True, timeout=TIMEOUT_SECONDS)
    except Exception as exc:  # not installed properly, too slow
        logger.warning("Could not read a receipt: %s", exc)
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", errors="replace")


def _digits_after(text: str) -> str | None:
    """The 12-digit number in ``text`` (letters that OCR confuses with digits are fixed; spaces between
    groups of digits are allowed), or None."""
    pattern = r"(?<![A-Za-z0-9])[0-9OoDQIl|iSsBZzGg][0-9OoDQIl|iSsBZzGg \-]{10,20}[0-9OoDQIl|iSsBZzGg](?![A-Za-z0-9])"
    for token in re.findall(pattern, text):
        digits = re.sub(r"[ \-]", "", token.translate(_DIGITISH))
        if digits.isdigit() and len(digits) == 12:
            return digits
    return None


def find_utr(text: str | None) -> str | None:
    if not text:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # 1. next to a label (same line, or the line below)
    for i, line in enumerate(lines):
        m = _LABEL.search(line)
        if not m:
            continue
        for part in (line[m.end():], lines[i + 1] if i + 1 < len(lines) else ""):
            for token in re.split(r"[\s:|,]+", part):
                token = token.strip(".")
                if _BANK.match(token) and len(re.findall(r"\d", token)) >= 6:
                    return token
            found = _digits_after(part)
            if found:
                return found
    # 2. the only 12-digit number that stands on its own
    alone = {m.group(1) for line in lines for m in _TWELVE.finditer(line)}
    return alone.pop() if len(alone) == 1 else None


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATE_FORMS = [  # (pattern, order of the groups)
    (re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?[\s\-]*{_MON}[\s,\-']*(\d{{4}}|\d{{2}})(?![\d:])", re.I), "dmy"),
    (re.compile(rf"\b{_MON}\s*(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(\d{{4}})(?!\d)", re.I), "mdy"),
    (re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)"), "ymd#"),
    (re.compile(r"(?<![\d/.\-])(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})(?![\d/.\-])"), "dmy#"),
    (re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON}(?![\s,\-']*\d{{2,4}}(?![\d:]))", re.I), "dm"),  # 15 Nov, 10:42 AM
]


def _make_date(parts: dict, today: date) -> date | None:
    try:
        month = parts["m"] if isinstance(parts["m"], int) else (
            int(parts["m"]) if parts["m"].isdigit() else _MONTHS[parts["m"][:3].lower()])
        day = int(parts["d"])
        if "y" in parts:
            year = int(parts["y"])
            year = year + 2000 if year < 100 else year
            found = date(year, month, day)
        else:  # no year on the receipt: this year, or last year when that would be in the future
            found = date(today.year, month, day)
            if found > today + timedelta(days=1):
                found = date(today.year - 1, month, day)
    except (ValueError, KeyError):
        return None
    if found > today + timedelta(days=1) or found < today - timedelta(days=3 * 366):
        return None
    return found


def find_paid_on(text: str | None, today: date | None = None) -> date | None:
    """The first believable date on the receipt (not in the future, not older than 3 years)."""
    if not text:
        return None
    today = today or date.today()
    for line in (ln.strip() for ln in text.splitlines() if ln.strip()):
        for pattern, order in _DATE_FORMS:
            for m in pattern.finditer(line):
                parts = dict(zip(order.rstrip("#"), m.groups()))
                found = _make_date(parts, today)
                if found:
                    return found
    return None


_NUMBER = r"(\d{1,3}(?:,\d{2,3})+|\d{1,7})(\.\d{1,2})?"
_CURRENCY = re.compile(rf"(?:\bRs\.?|\bINR|₹)\s*{_NUMBER}(?![\d,])", re.I)
_AMOUNT_LABEL = re.compile(r"\b(amount|paid|debited|total|sent|received)\b", re.I)
_AMOUNT_LINE = re.compile(rf"^[₹~=%X¥*+\-]?\s*{_NUMBER}$")  # the big amount line; the rupee sign reads as ~ = % X


def _money(whole: str, cents: str | None) -> float | None:
    try:
        value = float(whole.replace(",", "") + (cents or ""))
    except ValueError:
        return None
    return value if 10 <= value <= 1_000_000 else None


def find_amount(text: str | None) -> float | None:
    """The amount paid: after Rs / INR / the rupee sign, else on a line of its own (in the top
    half, or right after an Amount / Paid label)."""
    if not text:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for line in lines:
        for m in _CURRENCY.finditer(line):
            value = _money(m.group(1), m.group(2))
            if value:
                return value
    for i, line in enumerate(lines):
        m = _AMOUNT_LINE.match(line)
        if not m:
            continue
        whole, cents = m.group(1), m.group(2)
        if len(whole.replace(",", "")) == 4 and whole.startswith("20") and not cents and "," not in whole:
            continue  # a year on its own
        marked = line[0] in "₹~=%X¥" or "," in whole or cents
        after_label = i > 0 and _AMOUNT_LABEL.search(lines[i - 1]) and len(lines[i - 1]) < 30
        if marked or after_label or i < max(3, len(lines) // 2):
            value = _money(whole, cents)
            if value:
                return value
    return None


@dataclass
class Receipt:
    utr: str | None = None
    paid_on: date | None = None
    amount: float | None = None


def read_receipt(content: bytes) -> Receipt:
    """What a payment screenshot shows (each part None when it could not be read)."""
    try:
        text = read_text(content)
        return Receipt(find_utr(text), find_paid_on(text), find_amount(text))
    except Exception:
        logger.exception("Reading a receipt failed")
        return Receipt()


def read_utr(content: bytes) -> str | None:
    """The UTR printed on a payment screenshot, or None."""
    return read_receipt(content).utr
