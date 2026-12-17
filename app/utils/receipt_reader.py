"""Read the UTR (UPI / bank reference number) from a payment screenshot.

The same receipt can come back as a different file (screenshotted again, cropped, sent through
WhatsApp), so the exact-file check misses it; its UTR stays the same. The server reads the text
with Tesseract (free, runs on our own server, `apt install tesseract-ocr`) and looks for the
reference number:
  * a 12-digit number next to a label (UTR, UPI Ref No, UPI transaction ID, RRN, Bank reference ...),
  * else the only 12-digit number on the receipt that stands on its own.
Bank transfers (NEFT/RTGS) use letters and digits (e.g. SBIN526123456789); they are read only next
to a UTR label.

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

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20
_LABEL = re.compile(
    r"(UTR|U\.?T\.?R|UPI\s*Ref(?:erence)?\.?\s*(?:No|Number|ID)?|UPI\s*transaction\s*ID|UPI\s*Txn\.?\s*ID|"
    r"RRN|Ref(?:erence)?\.?\s*No|Bank\s*Ref(?:erence)?\.?\s*(?:No|Number)?|IMPS\s*Ref\.?\s*(?:No)?)",
    re.IGNORECASE)
_DIGITISH = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1", "i": "1",
                           "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2", "G": "6", "g": "9"})
_TWELVE = re.compile(r"(?<![A-Za-z0-9])(\d{12})(?![A-Za-z0-9])")
_BANK = re.compile(r"\b([A-Z]{4}[A-Z0-9]{8,18})\b")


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
            bank = _BANK.search(part.replace(" ", ""))
            if bank and re.search(r"\d{6,}", bank.group(1)) and m.group(1).upper().replace(".", "") == "UTR":
                return bank.group(1)
            found = _digits_after(part)
            if found:
                return found
    # 2. the only 12-digit number that stands on its own
    alone = {m.group(1) for line in lines for m in _TWELVE.finditer(line)}
    return alone.pop() if len(alone) == 1 else None


def read_utr(content: bytes) -> str | None:
    """The UTR printed on a payment screenshot, or None."""
    try:
        return find_utr(read_text(content))
    except Exception:
        logger.exception("Reading a receipt failed")
        return None
