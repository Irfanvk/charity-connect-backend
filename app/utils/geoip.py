"""Approximate place of a connection (city, region, country) from its internet address.

Uses the free "DB-IP IP to City Lite" file (CC BY 4.0, https://db-ip.com) kept ON OUR SERVER
(GEOIP_DB_PATH, default /root/geoip/dbip-city-lite.mmdb, refreshed monthly by a cron job), so no
member data is sent to any outside service. Without the file this quietly returns None.

The place is approximate: the country is usually right, the city often (mobile networks may show
a nearby big city; a VPN shows the VPN's country).
"""
from __future__ import annotations

import ipaddress
import logging
import os
import threading
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_PATHS = ("/root/geoip/dbip-city-lite.mmdb", "data/dbip-city-lite.mmdb")
_lock = threading.Lock()
_reader = None
_reader_key = None  # (path, mtime): reopened when the monthly refresh replaces the file


def db_path() -> Optional[str]:
    configured = os.getenv("GEOIP_DB_PATH")
    for path in ((configured,) if configured else DEFAULT_PATHS):
        if path and os.path.isfile(path):
            return path
    return None


def _open():
    global _reader, _reader_key
    path = db_path()
    if not path:
        return None
    key = (path, os.path.getmtime(path))
    if _reader is not None and _reader_key == key:
        return _reader
    with _lock:
        if _reader is not None and _reader_key == key:
            return _reader
        try:
            import maxminddb

            old, _reader = _reader, maxminddb.open_database(path)
            _reader_key = key
            if old is not None:
                old.close()
        except Exception:
            logger.exception("Could not open the location file %s", path)
            _reader, _reader_key = None, None
    return _reader


def database_info() -> dict:
    """Whether the location file is installed, and how old it is (for the admin page)."""
    path = db_path()
    if not path:
        return {"ready": False, "updated": None}
    from datetime import datetime, timezone

    reader = _open()
    built = None
    try:
        built = datetime.fromtimestamp(reader.metadata().build_epoch, tz=timezone.utc).date().isoformat()
    except Exception:
        pass
    return {"ready": reader is not None, "updated": built}


def _public(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_global


def client_ip(request) -> Optional[str]:
    """The member's own address. Behind our proxy (nginx on the same machine) the connection comes
    from a private address, so the proxy's X-Real-IP / the last public X-Forwarded-For entry is
    used; headers are ignored when the connection itself comes from the internet (could be faked)."""
    peer = request.client.host if getattr(request, "client", None) else None
    if peer and _public(peer):
        return peer
    real = (request.headers.get("x-real-ip") or "").strip()
    if real and _public(real):
        return real
    forwarded = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    for ip in reversed(forwarded):  # the proxy appends the real address last; earlier ones can be made up
        if _public(ip):
            return ip
    return None


def _name(node) -> Optional[str]:
    names = (node or {}).get("names") or {}
    return names.get("en") or next(iter(names.values()), None)


def lookup(ip: Optional[str]) -> Optional[dict]:
    """{"city", "region", "country_code"} for a public address, or None."""
    if not ip or not _public(ip):
        return None
    reader = _open()
    if reader is None:
        return None
    try:
        rec = reader.get(ip) or {}
    except Exception:
        return None
    country = ((rec.get("country") or {}).get("iso_code") or "").upper() or None
    if not country:
        return None
    subdivisions = rec.get("subdivisions") or []
    return {
        "city": _name(rec.get("city")),
        "region": _name(subdivisions[0]) if subdivisions else None,
        "country_code": country,
    }
