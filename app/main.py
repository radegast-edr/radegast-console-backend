import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.middleware.request_logging import RequestLoggingMiddleware
from app.routers import (
    admin,
    apikeys,
    auth,
    dashboard,
    devices,
    exclusions,
    groups,
    install,
    logs,
    packs,
    prevention_allowlist,
    public_releases,
    releases,
    teams,
    ui,
    user,
)
from app.schemas.health import HealthResponse
from app.services.account_deletion import process_account_deletions_loop
from app.services.device_deletion import process_deleted_devices_loop
from app.services.email import process_email_queue_loop
from app.services.quotas import process_quota_enforcement_loop
from app.services.space_usage import process_space_usage_loop

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Create upload directory
    Path(settings.upload_dir).mkdir(parents=True, exist_ok=True)

    Path(settings.releases_dir).mkdir(parents=True, exist_ok=True)

    email_task = None
    deletion_task = None
    space_task = None
    device_deletion_task = None
    quota_task = None
    if settings.enable_email_worker:
        email_task = asyncio.create_task(process_email_queue_loop())
        deletion_task = asyncio.create_task(process_account_deletions_loop())
    if settings.enable_space_usage_worker:
        space_task = asyncio.create_task(process_space_usage_loop())
    if settings.enable_device_deletion_worker:
        device_deletion_task = asyncio.create_task(process_deleted_devices_loop())
    if settings.enable_quota_enforcement_worker:
        quota_task = asyncio.create_task(process_quota_enforcement_loop())

    try:
        yield
    finally:
        if email_task:
            email_task.cancel()
            try:
                await email_task
            except asyncio.CancelledError:
                pass
        if deletion_task:
            deletion_task.cancel()
            try:
                await deletion_task
            except asyncio.CancelledError:
                pass
        if space_task:
            space_task.cancel()
            try:
                await space_task
            except asyncio.CancelledError:
                pass
        if device_deletion_task:
            device_deletion_task.cancel()
            try:
                await device_deletion_task
            except asyncio.CancelledError:
                pass
        if quota_task:
            quota_task.cancel()
            try:
                await quota_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Radegast EDR",
    description="EDR management platform backend",
    version="0.1.0",
    lifespan=lifespan,
)
app.state.rate_limits = defaultdict(list)

# CORS
origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
api_version = "1"

# Routers
api_prefix = f"/api/v{api_version}"
app.include_router(prefix=api_prefix, router=auth.router)
app.include_router(prefix=api_prefix, router=user.router)
app.include_router(prefix=api_prefix, router=teams.router)
app.include_router(prefix=api_prefix, router=devices.router)
app.include_router(prefix=api_prefix, router=install.install_router)
app.include_router(prefix=api_prefix, router=groups.router)
app.include_router(prefix=api_prefix, router=exclusions.router)
app.include_router(prefix=api_prefix, router=prevention_allowlist.router)
app.include_router(prefix=api_prefix, router=packs.router)
app.include_router(prefix=api_prefix, router=apikeys.router)
app.include_router(prefix=api_prefix, router=logs.router)
app.include_router(prefix=api_prefix, router=admin.router)
app.include_router(prefix=api_prefix, router=releases.router)
app.include_router(prefix=api_prefix, router=public_releases.router)
app.include_router(prefix=api_prefix, router=dashboard.router)
app.include_router(prefix="/ui", router=ui.router)
app.add_middleware(RequestLoggingMiddleware)


@app.get(
    f"/api/v{api_version}/health",
    response_model=HealthResponse,
    responses={
        200: {"description": "Service is healthy and database is connected"},
        503: {
            "model": HealthResponse,
            "description": "Service is unhealthy (database connection failed)",
        },
    },
)
async def health(db: AsyncSession = Depends(get_db)):
    try:
        await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=5.0)
        return HealthResponse(status="ok", database="ok")
    except Exception as exc:
        logger.error("Health check failed: database unavailable: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=HealthResponse(status="error", database="unavailable").model_dump(),
        )


@app.get("/favicon.ico")
async def favicon() -> FileResponse:
    file_favicon = Path("web") / "static" / "favicon.ico"
    if not file_favicon.exists():
        file_favicon = ui.dir_web / "favicon.ico"
    if not file_favicon.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(file_favicon, media_type="image/x-icon")


@app.get("/agewasm/{path:path}")
async def agewasm_static(path: str) -> FileResponse:
    file_path = ui.dir_web / "agewasm" / path
    if not file_path.exists():
        file_path = Path("web") / "static" / "agewasm" / path
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(file_path)


@app.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse(url="/ui/", status_code=302)


@app.get("/.well-known/security.txt")
async def security_txt() -> FileResponse:
    file_security = Path(__file__).parent.parent / "security.txt"
    if not file_security.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(file_security, media_type="text/plain")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)
