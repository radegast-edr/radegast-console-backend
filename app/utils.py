import logging
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from filelock import AsyncFileLock, Timeout
from starlette.requests import Request

from app.config import settings

LOG_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def configure_stream_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    """Configure a logger with the standard Radegast stderr stream format if not already configured."""
    target = logging.getLogger(name)
    target.setLevel(level)
    if not target.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
        target.addHandler(handler)
    return target


def get_worker_logger(job_name: str) -> logging.Logger:
    """Return a background worker logger inheriting the shared radegast.worker stderr formatter."""
    configure_stream_logger("radegast.worker")
    return logging.getLogger(f"radegast.worker.{job_name}")


async def run_worker_step(
    job_tag: str,
    worker_logger: logging.Logger,
    fn: Callable[[], Awaitable[None]],
) -> None:
    """Execute one locked background worker iteration with consistent error and skip logging."""
    lock = get_worker_lock()
    try:
        async with lock:
            await fn()
    except Timeout:
        worker_logger.debug("[%s] Skipping run; worker lock held by another process", job_tag)
    except Exception:
        worker_logger.exception("[%s] Worker error", job_tag)


def get_client_ip(request: Request) -> str:
    """Return the real client IP, checking CF-Connecting-IP, X-Real-IP, and X-Forwarded-For first."""
    for header in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
        val = request.headers.get(header)
        if val:
            return val.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def utc_now() -> datetime:
    return datetime.now(UTC)


def ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def get_worker_lock() -> AsyncFileLock:
    lock_path = Path(settings.worker_lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    return AsyncFileLock(lock_path, timeout=0)
