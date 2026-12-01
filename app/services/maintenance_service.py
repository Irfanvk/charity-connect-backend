"""Maintenance mode: while it is on, nothing can be saved except by a superadmin.

Two ways to turn it on:
  * the superadmin switch in Platform settings (maintenance_enabled + message + "back at"), and
  * a flag file the deploy writes on the server before updating and removes after a good restart.

Reading, signing in and small personal things (language, marking notifications read, push
subscriptions) keep working, so members can still look at their statement during an update.
The check runs on the server, so it protects every version of the app.
"""
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.services import settings_service

# The deploy writes this file; an old one (deploy crashed half-way) stops counting after 30 minutes,
# so the app can never stay locked by accident. System health shows a left-over flag.
FLAG_FILE = Path(os.getenv("MAINTENANCE_FLAG_FILE", str(Path(__file__).resolve().parents[2] / "MAINTENANCE")))
FLAG_MAX_AGE = timedelta(minutes=30)

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Still allowed for everyone while maintenance is on: nothing here touches money or member records.
ALLOWED_EXACT = {
    "/auth/login", "/auth/logout", "/auth/passkeys/login/options", "/auth/passkeys/login",
    "/auth/me/language", "/auth/me/welcome/seen", "/auth/me/onboarding",
    "/notifications/mark-all-read", "/notifications/read", "/notifications/preferences",
    "/notifications/push/subscribe", "/notifications/push/unsubscribe",
    "/notifications/whatsapp/webhook",  # Meta's delivery reports must not be lost
}
ALLOWED_SUFFIX = ("/read",)  # PUT /notifications/{id}/read

DEFAULT_MESSAGE = "The app is being updated. You can look around, but saving is paused for a few minutes."


def deploy_flag(now: Optional[datetime] = None) -> Optional[datetime]:
    """When the deploy flag was written, or None if there is none (or it is too old to count)."""
    try:
        started = datetime.fromtimestamp(os.path.getmtime(FLAG_FILE))
    except OSError:
        return None
    if (now or datetime.now()) - started > FLAG_MAX_AGE:
        return None
    return started


def stale_deploy_flag() -> bool:
    """A flag file is there but too old to count: a deploy stopped half-way."""
    return _exists(FLAG_FILE) and deploy_flag() is None


def _exists(path: Path) -> bool:
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def status(db) -> dict:
    """{on, source, message, until} for the app's banner and System health."""
    switch_on = bool(settings_service.get_setting(db, "maintenance_enabled"))
    message = (settings_service.get_setting(db, "maintenance_message") or "").strip()
    until = (settings_service.get_setting(db, "maintenance_until") or "").strip()
    deploy_at = deploy_flag()
    if switch_on:
        source = "switch"
    elif deploy_at is not None:
        source = "deploy"
        message, until = "", ""  # the switch's wording belongs to the switch
    else:
        return {"on": False, "source": None, "message": None, "until": None}
    return {"on": True, "source": source, "message": message or DEFAULT_MESSAGE, "until": until or None}


def is_allowed_path(method: str, path: str) -> bool:
    if method not in WRITE_METHODS:
        return True
    path = path.rstrip("/") or "/"
    return path in ALLOWED_EXACT or (path.startswith("/notifications/") and path.endswith(ALLOWED_SUFFIX))


def is_superadmin(db, authorization: Optional[str]) -> bool:
    """Checked against the account itself, not just the token, so an old token can't slip through."""
    from jose import JWTError, jwt

    from app.models.models import User
    from app.utils.auth import ALGORITHM, SECRET_KEY

    if not authorization or not authorization.lower().startswith("bearer "):
        return False
    try:
        payload = jwt.decode(authorization[7:].strip(), SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload.get("sub"))
    except (JWTError, TypeError, ValueError):
        return False
    user = db.query(User).filter(User.id == user_id).first()
    if not user or not user.is_active:
        return False
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    return str(role).lower() == "superadmin"


def blocked_response(state: dict) -> JSONResponse:
    text = state["message"] + (f" Please try again after {state['until']}." if state.get("until") else " Please try again shortly.")
    return JSONResponse(
        status_code=503,
        content={"detail": [{"loc": [], "msg": text, "type": "maintenance"}], "maintenance": state},
        headers={"Retry-After": "120"},
    )


class MaintenanceMiddleware:
    """Refuses saves while maintenance is on (pure ASGI, so uploads stream through untouched)."""

    def __init__(self, app: ASGIApp, session_factory: Callable):
        self.app = app
        self.session_factory = session_factory

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_allowed_path(scope["method"], scope["path"]):
            await self.app(scope, receive, send)
            return
        db = self.session_factory()
        try:
            state = status(db)
            if state["on"]:
                auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
                if not is_superadmin(db, auth):
                    db.close()
                    await blocked_response(state)(scope, receive, send)
                    return
        except Exception:  # never let the check itself take the app down
            pass
        finally:
            db.close()
        await self.app(scope, receive, send)
