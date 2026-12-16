from pathlib import Path
import hashlib
import re
import secrets
import os
import time
from uuid import uuid4
import io

import cloudinary
import cloudinary.uploader

from app.config import settings
from app.utils import storage_paths


def _safe_extension(filename: str) -> str:
    """Extract a safe lowercase extension from filename (e.g. '.pdf', '.jpg')."""
    ext = Path(str(filename or "")).suffix.lower()
    # Only allow known safe extensions to prevent extension spoofing
    return ext if ext in {".jpg", ".jpeg", ".png", ".pdf"} else ".bin"


def _cloudinary_resource_type(ext: str) -> str:
    """Map file extension to Cloudinary resource_type."""
    if ext in {".jpg", ".jpeg", ".png"}:
        return "image"
    # PDFs and other binaries use 'raw'
    return "raw"


def _configure_cloudinary() -> bool:
    """
    Configure Cloudinary from app settings.
    Returns True if all required vars are present, False otherwise.
    """
    if not settings.cloudinary_configured:
        return False
    cloudinary.config(
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        secure=True,
    )
    return True


PENDING_AVATAR_SUBFOLDER = "avatars_pending"
PERMANENT_AVATAR_SUBFOLDER = "avatars"
PENDING_AVATAR_TAG = "pending_avatar"


def safe_name(hint: str | None) -> str:
    """A file-name-safe version of a payment number / member ID (e.g. PG-2627-0042)."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(hint or "")).strip("-")
    return cleaned[:60]


def file_sha256(file_content: bytes) -> str:
    """Fingerprint of a file's bytes: the same screenshot always gives the same value."""
    return hashlib.sha256(file_content or b"").hexdigest()


def save_file(file_content: bytes, subfolder: str, filename: str, tags: list[str] | None = None,
              name_hint: str | None = None, private: bool = False) -> str:
    """
    Save uploaded file and return a public URL.

    Storage priority:
      1. Cloudinary  (if CLOUDINARY_CLOUD_NAME / API_KEY / API_SECRET are set)
      2. Local disk  (fallback for development)

    The original filename is intentionally discarded — only its extension is
    reused so the file remains openable by standard tools.  Ownership is
    tracked via the database FK, not via the filename.

    Args:
        file_content: File bytes
        subfolder:    Logical category, e.g. 'proofs', 'avatars'
        filename:     Original filename (used only for extension extraction)

    Returns:
        Public URL string (Cloudinary secure_url) or relative local path.

    ``name_hint`` names the file after what it belongs to (payment number, member ID), with a
    short random part so two uploads never clash. ``private`` stores it privately on
    Cloudinary: it can then only be opened through a short-lived link (see ``signed_url``).
    """
    ext = _safe_extension(filename)
    folder_root = settings.CLOUDINARY_FOLDER
    hint = safe_name(name_hint)
    base_name = f"{hint}-{uuid4().hex[:8]}" if hint else uuid4().hex

    if _configure_cloudinary():
        resource_type = _cloudinary_resource_type(ext)
        public_id = f"{folder_root}/{subfolder}/{base_name}"
        if resource_type == "raw":
            public_id += ext  # raw files keep their extension in the id
        result = cloudinary.uploader.upload(
            io.BytesIO(file_content),
            public_id=public_id,
            resource_type=resource_type,
            overwrite=False,
            unique_filename=False,
            **({"type": "private"} if private else {}),
            **({"tags": tags} if tags else {}),
        )
        url = result["secure_url"]
        if private:
            # Cloudinary's link for a private file carries a permanent signature (s--...--/).
            # Keep it without, so the file only opens through a short-lived link (signed_url).
            url = re.sub(r"/private/s--[^/]+--/", "/private/", url)
        return url

    # --- Local disk fallback (development only) ---
    upload_dir = Path(__file__).parent.parent / "uploads" / subfolder
    upload_dir.mkdir(parents=True, exist_ok=True)
    opaque_name = (f"{hint}-{secrets.token_urlsafe(6)}" if hint else secrets.token_urlsafe(16)) + ext
    file_path = upload_dir / opaque_name
    with open(file_path, "wb") as f:
        f.write(file_content)
    return f"uploads/{subfolder}/{opaque_name}"


def _cloudinary_public_id(public_url: str) -> str | None:
    """Extract the public_id from a Cloudinary URL: .../upload/v12345/{public_id}.{ext}"""
    parts = public_url.split("/upload/")
    if len(parts) != 2:
        return None
    # Strip version segment (v12345/) if present, then remove extension
    after_upload = parts[1]
    if after_upload.startswith("v") and "/" in after_upload:
        after_upload = after_upload.split("/", 1)[1]
    return after_upload.rsplit(".", 1)[0]


_CLOUDINARY_RE = re.compile(
    r"^https://res\.cloudinary\.com/[^/]+/(?P<rtype>image|raw|video)/(?P<dtype>upload|private|authenticated)/"
    r"(?:s--[^/]+--/)?(?:v\d+/)?(?P<rest>.+)$"
)
SIGNED_LINK_SECONDS = 30 * 60


def cloudinary_parts(url: str | None) -> dict | None:
    """{resource_type, delivery_type, public_id, format} of a Cloudinary file URL, or None."""
    match = _CLOUDINARY_RE.match(str(url or ""))
    if not match:
        return None
    rtype, dtype, rest = match.group("rtype"), match.group("dtype"), match.group("rest")
    if rtype == "raw":
        return {"resource_type": rtype, "delivery_type": dtype, "public_id": rest, "format": ""}
    public_id, _, fmt = rest.rpartition(".")
    if not public_id:
        public_id, fmt = rest, ""
    return {"resource_type": rtype, "delivery_type": dtype, "public_id": public_id, "format": fmt}


def is_private_file(url: str | None) -> bool:
    parts = cloudinary_parts(url)
    return bool(parts and parts["delivery_type"] == "private")


def signed_url(url: str | None, seconds: int = SIGNED_LINK_SECONDS) -> str | None:
    """A link that works for a short time, for a privately stored file. Others are returned as is."""
    parts = cloudinary_parts(url)
    if not parts or parts["delivery_type"] != "private" or not _configure_cloudinary():
        return url
    try:
        from cloudinary.utils import private_download_url

        return private_download_url(
            parts["public_id"], parts["format"],
            resource_type=parts["resource_type"], type="private",
            expires_at=int(time.time()) + seconds, attachment=False,
        )
    except Exception:
        return None


def rename_file(url: str | None, name_hint: str | None, folder: str | None = None) -> str | None:
    """Best effort: give an uploaded Cloudinary file a name after what it belongs to
    (e.g. the payment number once it is known), and move it to ``folder`` (a folder from
    app.utils.storage_paths, inside CLOUDINARY_FOLDER) when given. Returns the new URL, or the old one."""
    parts = cloudinary_parts(url)
    hint = safe_name(name_hint)
    if not parts or not hint or not _configure_cloudinary():
        return url
    current_folder, _, current = parts["public_id"].rpartition("/")
    target_folder = f"{settings.CLOUDINARY_FOLDER}/{folder.strip('/')}" if folder else current_folder
    if current.startswith(f"{hint}-") and current_folder == target_folder:
        return url
    folder = target_folder
    suffix = ".pdf" if parts["resource_type"] == "raw" and current.lower().endswith(".pdf") else ""
    to_id = f"{folder}/{hint}-{uuid4().hex[:8]}{suffix}"
    try:
        result = cloudinary.uploader.rename(
            parts["public_id"], to_id, resource_type=parts["resource_type"],
            type=parts["delivery_type"], overwrite=False, invalidate=True,
        )
        return result.get("secure_url") or url
    except Exception:
        return url


def _local_upload_path(public_url: str) -> Path | None:
    """Resolve a local-disk fallback URL ('/uploads/<sub>/<name>') to its file path."""
    rel = str(public_url or "").lstrip("/")
    if not rel.startswith("uploads/"):
        return None
    base = (Path(__file__).parent.parent / "uploads").resolve()
    candidate = (Path(__file__).parent.parent / rel).resolve()
    # Refuse anything that escapes the uploads directory
    if base not in candidate.parents:
        return None
    return candidate


def delete_file(public_url: str) -> bool:
    """
    Delete a file from Cloudinary by its secure_url.
    Returns True on success, False if not a Cloudinary URL or deletion fails.
    """
    if "cloudinary.com" not in public_url:
        return False
    if not _configure_cloudinary():
        return False
    try:
        parts = cloudinary_parts(public_url)
        if parts:
            cloudinary.uploader.destroy(parts["public_id"], resource_type=parts["resource_type"],
                                        type=parts["delivery_type"], invalidate=True)  # also clears the CDN copy
            return True
        public_id = _cloudinary_public_id(public_url)
        if not public_id:
            return False
        cloudinary.uploader.destroy(public_id, invalidate=True)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Pending (temporary) avatars
#
# A member's new photo waits for an admin to approve the profile-update request:
#   members/MEM-0012/MEM-0012-photo-waiting-<random>.jpg
# Approval renames it to members/MEM-0012/MEM-0012-photo-<random>.jpg; rejection,
# cancellation or replacement by a newer upload deletes it. Photos uploaded before
# 2026-12 waited in `avatars_pending/` and moved to `avatars/`; both are still understood.
# ---------------------------------------------------------------------------

_WAITING_MARK = f"-{storage_paths.WAITING_PHOTO}-"


def is_pending_avatar_url(public_url: str | None) -> bool:
    """True when the URL points at a temporary (not yet approved) avatar upload."""
    if not public_url:
        return False
    url = str(public_url)
    if "cloudinary.com" in url:
        public_id = _cloudinary_public_id(url) or ""
        if public_id.startswith(f"{settings.CLOUDINARY_FOLDER}/{PENDING_AVATAR_SUBFOLDER}/"):
            return True
        return (public_id.startswith(f"{settings.CLOUDINARY_FOLDER}/{storage_paths.MEMBERS}/")
                and _WAITING_MARK in public_id.rsplit("/", 1)[-1])
    rel = url.lstrip("/")
    if rel.startswith(f"uploads/{PENDING_AVATAR_SUBFOLDER}/"):
        return True
    return rel.startswith(f"uploads/{storage_paths.MEMBERS}/") and _WAITING_MARK in rel.rsplit("/", 1)[-1]


def save_pending_avatar(file_content: bytes, filename: str, name_hint: str | None = None) -> str:
    """Store a photo waiting for approval in the member's folder and return its URL.
    ``name_hint`` is the member ID (or userN for accounts without one)."""
    label = safe_name(name_hint) or "no-member-id"
    return save_file(file_content, f"{storage_paths.MEMBERS}/{label}", filename, tags=[PENDING_AVATAR_TAG],
                     name_hint=f"{label}-{storage_paths.WAITING_PHOTO}")


def _approved_id(from_id: str) -> str:
    """The name a waiting photo gets once approved."""
    pending_prefix = f"{settings.CLOUDINARY_FOLDER}/{PENDING_AVATAR_SUBFOLDER}/"
    if from_id.startswith(pending_prefix):  # uploaded before 2026-12
        return f"{settings.CLOUDINARY_FOLDER}/{PERMANENT_AVATAR_SUBFOLDER}/{from_id[len(pending_prefix):]}"
    folder, _, name = from_id.rpartition("/")
    return f"{folder}/{name.replace(_WAITING_MARK, f'-{storage_paths.PHOTO}-', 1)}"


def promote_pending_avatar(public_url: str) -> str:
    """
    Move an approved pending avatar to permanent storage and return the new URL.

    URLs that are not pending uploads are returned unchanged (e.g. requests
    created before temporary storage existed). Raises RuntimeError on failure.
    """
    if not is_pending_avatar_url(public_url):
        return public_url

    if "cloudinary.com" in public_url:
        if not _configure_cloudinary():
            raise RuntimeError("Cloudinary is not configured")
        from_id = _cloudinary_public_id(public_url)
        to_id = _approved_id(from_id)
        try:
            result = cloudinary.uploader.rename(
                from_id, to_id, resource_type="image", overwrite=False, invalidate=True
            )
        except Exception as exc:
            raise RuntimeError(f"Could not move avatar to permanent storage: {exc}") from exc
        try:
            cloudinary.uploader.remove_tag(PENDING_AVATAR_TAG, [to_id])
        except Exception:
            pass  # tag cleanup is cosmetic
        return result["secure_url"]

    source = _local_upload_path(public_url)
    if not source or not source.exists():
        raise RuntimeError("Pending avatar file not found")
    if _WAITING_MARK in source.name:
        target = source.with_name(source.name.replace(_WAITING_MARK, f"-{storage_paths.PHOTO}-", 1))
        source.replace(target)
        rel = target.relative_to((Path(__file__).parent.parent).resolve()).as_posix()
        return f"/{rel}"
    target_dir = Path(__file__).parent.parent / "uploads" / PERMANENT_AVATAR_SUBFOLDER
    target_dir.mkdir(parents=True, exist_ok=True)
    source.replace(target_dir / source.name)
    return f"/uploads/{PERMANENT_AVATAR_SUBFOLDER}/{source.name}"


def discard_pending_avatar(public_url: str | None) -> bool:
    """Best-effort delete of a temporary avatar. Never touches permanent files."""
    if not is_pending_avatar_url(public_url):
        return False
    if "cloudinary.com" in str(public_url):
        return delete_file(public_url)
    path = _local_upload_path(public_url)
    try:
        if path and path.exists():
            path.unlink()
            return True
    except OSError:
        pass
    return False


def validate_file(file_content: bytes, filename: str, max_size_mb: int = 3) -> bool:
    """
    Validate file size and type.
    
    Args:
        file_content: File bytes
        filename: Filename to check extension
        max_size_mb: Maximum file size in MB
    
    Returns:
        True if valid, raises exception otherwise
    """
    # Check file size
    file_size_mb = len(file_content) / (1024 * 1024)
    if file_size_mb > max_size_mb:
        raise ValueError(f"File size exceeds {max_size_mb}MB limit")

    # Check file extension using the safe extractor
    ext = _safe_extension(filename)
    allowed_extensions = {".jpg", ".jpeg", ".png", ".pdf"}
    if ext not in allowed_extensions:
        raise ValueError(f"File type not allowed. Allowed types: {', '.join(allowed_extensions)}")
    
    return True


def get_client_ip(request) -> str:
    """Extract client IP from request."""
    if request.client:
        return request.client.host
    return "0.0.0.0"
