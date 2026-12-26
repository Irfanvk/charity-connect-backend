import asyncio
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app.database import engine, Base, ensure_runtime_schema
from app.config import settings
from app.routes import (
    auth_router,
    invite_router,
    member_router,
    challan_router,
    bulk_challan_router,
    admin_router,
    campaign_router,
    notification_router,
    request_router,
    file_router,
    user_router,
    audit_log_router,
    fund_utilization_router,
    password_reset_router,
    activation_router,
    application_router,
)
import logging
from app.services.realtime_notification_service import redis_bridge_url, run_redis_subscriber
from app.routes.settings_routes import router as settings_router
from app.routes.report_routes import router as report_router
from app.routes.relief_routes import router as relief_router
from app.routes.banner_routes import router as banner_router
from app.routes.receipt_routes import router as receipt_router
from app.routes.seasonal_routes import router as seasonal_router
from app.routes.fee_confirm_routes import router as fee_confirm_router
import app.models as _models

try:
    import redis.asyncio as redis
    from fastapi_limiter import FastAPILimiter
except Exception:
    redis = None
    FastAPILimiter = None

# Configure logging
logging.basicConfig(
    level=settings.LOG_LEVEL,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="Backend API for PMB GCC PORTAL - PMB GCC Official Charity App",
    openapi_url="/openapi/v1.json" if settings.DEBUG else None,  # Disable OpenAPI in production
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
)

# Create all tables
try:
    Base.metadata.create_all(bind=engine)
except Exception as e:
    # If init_db.sql was already run by superadmin, the schema exists.
    # Charity_user may lack CREATE TYPE permissions for ENUMs, so log warning instead of crashing.
    error_msg = str(e).lower()
    if "permission denied" in error_msg or "insufficient privilege" in error_msg:
        logger.warning(
            "Schema create_all encountered permission error (expected if init_db.sql was run as superadmin). "
            "Schema should already exist. Error: %s", str(e)
        )
    else:
        logger.error("Unexpected error during schema creation: %s", str(e))
        raise

ensure_runtime_schema()

# Maintenance mode: refuses saves while it is on. Added before CORS so CORS stays outside it
# and the app can read the 503 message.
from app.database import SessionLocal  # noqa: E402
from app.services.maintenance_service import MaintenanceMiddleware  # noqa: E402

app.add_middleware(MaintenanceMiddleware, session_factory=SessionLocal)

# Add CORS middleware FIRST (so it executes LAST, before TrustedHost)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    max_age=0 if settings.DEBUG else 600,
)

# Add security middleware: TrustedHost AFTER CORS (so it executes first)
if not settings.DEBUG:
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=settings.ALLOWED_HOSTS,
    )

# Include routers
app.include_router(auth_router)
app.include_router(invite_router)
app.include_router(seasonal_router)  # before members: /members/me/... must not hit /members/{id}
app.include_router(fee_confirm_router)  # before members: /members/fees-to-confirm
app.include_router(member_router)
app.include_router(challan_router)
app.include_router(bulk_challan_router)
app.include_router(admin_router)
app.include_router(campaign_router)
app.include_router(notification_router)
app.include_router(request_router)
app.include_router(file_router)
app.include_router(user_router)
app.include_router(audit_log_router)
app.include_router(fund_utilization_router)
app.include_router(password_reset_router)
app.include_router(activation_router)
app.include_router(application_router)
app.include_router(settings_router)
app.include_router(report_router)
app.include_router(relief_router)
app.include_router(banner_router)
app.include_router(receipt_router)

# Serve locally uploaded files (avatars, challan proofs, campaign images).
# Cloud storage (R2) bypasses this path entirely via full URLs.
_uploads_dir = Path(__file__).parent / "uploads"
_uploads_dir.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(_uploads_dir)), name="uploads")


@app.on_event("startup")
async def startup_event() -> None:
    # Warn if FRONTEND_BASE_URL still points to localhost — shared links would
    # contain the wrong domain and break for real members.
    _local_patterns = ("localhost", "127.0.0.1", "0.0.0.0")
    if any(p in settings.FRONTEND_BASE_URL for p in _local_patterns):
        logger.warning(
            "FRONTEND_BASE_URL is set to '%s' which contains a local address. "
            "Invite and reset links sent via WhatsApp will not work for external users. "
            "Set FRONTEND_BASE_URL to your production domain in .env.",
            settings.FRONTEND_BASE_URL,
        )

    if not settings.web_push_configured:
        logger.warning("VAPID keys are not configured; web push is disabled (in-app notifications still work).")

    if redis_bridge_url():
        # Forward events published by Celery workers to this process's SSE hub.
        app.state.realtime_bridge_task = asyncio.create_task(run_redis_subscriber())

    if settings.PAYMENT_REMINDER_SCHEDULER:
        from app.services.payment_reminder_service import reminder_scheduler_loop
        app.state.payment_reminder_task = asyncio.create_task(reminder_scheduler_loop())

    if not settings.ENABLE_FASTAPI_LIMITER:
        return

    if redis is None or FastAPILimiter is None:
        logger.warning("fastapi-limiter is enabled but Redis/FastAPILimiter import failed")
        return

    redis_client = redis.from_url(settings.REDIS_URL, encoding="utf-8", decode_responses=True)
    try:
        await FastAPILimiter.init(redis_client)
        logger.info("FastAPI limiter initialized")
    except Exception as exc:
        logger.warning("FastAPI limiter initialization failed: %s", exc)


@app.on_event("shutdown")
async def shutdown_event() -> None:
    for task_name in ("realtime_bridge_task", "payment_reminder_task"):
        task = getattr(app.state, task_name, None)
        if task:
            task.cancel()
    if FastAPILimiter and getattr(FastAPILimiter, "redis", None):
        await FastAPILimiter.close()


def _readable_msg(item: dict) -> str:
    """A sentence for people, e.g. {"message": ..., "duplicate_months": [...]} -> "message: 2026-08, 2026-09"."""
    msg = item.get("msg") or item.get("detail") or item.get("message")
    if not isinstance(msg, str) or not msg:
        return str(item)
    months = item.get("duplicate_months") or item.get("invalid_months")
    if isinstance(months, list) and months:
        msg = f"{msg}: {', '.join(str(m) for m in months)}"
    return msg


def _ensure_detail_list(detail, default_loc=None, default_type="error"):
    loc = default_loc or ["request"]

    if isinstance(detail, list):
        normalized = []
        for item in detail:
            if isinstance(item, dict):
                normalized.append(
                    {
                        "type": item.get("type", default_type),
                        "loc": list(item.get("loc", loc)),
                        "msg": _readable_msg(item),
                        "input": item.get("input"),
                    }
                )
            else:
                normalized.append({"type": default_type, "loc": loc, "msg": str(item), "input": None})
        return normalized

    if isinstance(detail, dict):
        return [
            {
                "type": detail.get("type", default_type),
                "loc": list(detail.get("loc", loc)),
                "msg": _readable_msg(detail),
                # keep the structured data (e.g. duplicate_months) for apps that use it
                "input": detail.get("input", {k: v for k, v in detail.items() if k not in ("msg", "message", "type", "loc")} or None),
            }
        ]

    return [{"type": default_type, "loc": loc, "msg": str(detail), "input": None}]


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    detail = _ensure_detail_list(exc.errors(), default_loc=["body"], default_type="validation_error")
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException):
    detail = _ensure_detail_list(exc.detail, default_type="http_error")
    return JSONResponse(status_code=exc.status_code, content={"detail": detail}, headers=exc.headers)


@app.exception_handler(IntegrityError)
async def integrity_error_handler(_request: Request, exc: IntegrityError):
    # Two submissions for the same member and month at once: the database rule refuses the second.
    if "uq_challans_member_month_live" in str(getattr(exc, "orig", exc)):
        detail = _ensure_detail_list("A payment for this month already exists. Please refresh and check.",
                                     default_type="duplicate_month")
        return JSONResponse(status_code=409, content={"detail": detail})
    logger.exception("Database integrity error", exc_info=exc)
    detail = _ensure_detail_list("Internal server error", default_type="server_error")
    return JSONResponse(status_code=500, content={"detail": detail})


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    logger.exception("Unhandled exception", exc_info=exc)
    detail = _ensure_detail_list("Internal server error", default_type="server_error")
    return JSONResponse(status_code=500, content={"detail": detail})

# Health check endpoints
@app.get("/")
def root():
    return {
        "message": "PMB GCC PORTAL Backend",
        "version": settings.APP_VERSION,
        "status": "running",
    }

@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "app": settings.APP_NAME,
    }

@app.get("/test-db")
def test_db():
    """Test database connection."""
    try:
        with engine.connect() as connection:
            result = connection.execute(text("SELECT 1"))
            return {"database_status": "connected", "result": result.scalar()}
    except SQLAlchemyError:
        logger.exception("Database connection test failed")
        return {"database_status": "error", "message": "Database connection failed"}

