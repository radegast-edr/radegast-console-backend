import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.database
from app.config import settings
from app.models.associations import device_group_devices
from app.models.device import Device
from app.models.exclusion import Exclusion
from app.models.log import Log, LogSeen
from app.utils import get_worker_logger, run_worker_step

logger = get_worker_logger("device_deletion")

BATCH_SIZE = 50
BATCH_PAUSE_SECONDS = 0.05


@asynccontextmanager
async def _use_session(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """Yield an injected AsyncSession or a fresh short-lived session that closes after the step."""
    if session is not None:
        yield session
    else:
        async with app.database.async_session() as s:
            yield s


async def delete_device_logs_and_device(device_id: int, session: AsyncSession | None = None) -> None:
    """
    Delete logs for a deleted device in batches of BATCH_SIZE to avoid database locking/timeouts,
    clearing Exclusion.alert_id and LogSeen references first. Once all logs are gone, delete
    the device group associations and the device itself.
    """
    logger.info("[DEVICE_DELETION] Starting cleanup for deleted device ID %d", device_id)
    total_logs_deleted = 0

    # Batch delete logs in short-lived transactions
    while True:
        async with _use_session(session) as s:
            log_ids_res = await s.execute(select(Log.id).where(Log.device_id == device_id).limit(BATCH_SIZE))
            log_ids = log_ids_res.scalars().all()
            if not log_ids:
                break

            # Nullify alert_id on Exclusion
            await s.execute(update(Exclusion).where(Exclusion.alert_id.in_(log_ids)).values(alert_id=None))

            # Delete LogSeen entries
            await s.execute(delete(LogSeen).where(LogSeen.log_id.in_(log_ids)))

            # Delete Logs
            await s.execute(delete(Log).where(Log.id.in_(log_ids)))
            await s.commit()

        total_logs_deleted += len(log_ids)
        logger.info("[DEVICE_DELETION] Device %d: deleted batch of %d log(s) (total=%d)", device_id, len(log_ids), total_logs_deleted)
        await asyncio.sleep(BATCH_PAUSE_SECONDS if session is None else 0)

    async with _use_session(session) as s:
        # Remove device group associations
        await s.execute(delete(device_group_devices).where(device_group_devices.c.device_id == device_id))

        # Delete device
        await s.execute(delete(Device).where(Device.id == device_id))
        await s.commit()
    logger.info("[DEVICE_DELETION] Finished cleanup for deleted device ID %d (logs_deleted=%d)", device_id, total_logs_deleted)


async def _cleanup_deleted_devices(session: AsyncSession | None = None) -> int:
    async with _use_session(session) as s:
        result = await s.execute(select(Device.id).where(Device.deleted_at.isnot(None)))
        deleted_device_ids = result.scalars().all()

    if deleted_device_ids:
        logger.info("[DEVICE_DELETION] Found %d soft-deleted device(s) to clean up", len(deleted_device_ids))

    cleaned = 0
    for dev_id in deleted_device_ids:
        try:
            await delete_device_logs_and_device(dev_id, session)
            cleaned += 1
        except Exception as e:
            logger.error("[DEVICE_DELETION] Failed to clean up deleted device %d: %s", dev_id, e)
            if session is not None:
                await session.rollback()
    return cleaned


async def process_deleted_devices(session: AsyncSession | None = None) -> None:
    """Find all devices marked with deleted_at and delete their logs and device records."""
    started = time.monotonic()
    logger.info("[DEVICE_DELETION] Checking for soft-deleted devices")
    cleaned = await _cleanup_deleted_devices(session)
    elapsed = time.monotonic() - started
    logger.info("[DEVICE_DELETION] Completed device deletion check in %.3fs (devices_cleaned=%d)", elapsed, cleaned)


async def process_deleted_devices_loop() -> None:
    """Background worker loop running every configured minutes to clean up deleted devices."""
    interval_minutes = max(1, settings.device_deletion_interval_minutes)
    logger.info("[DEVICE_DELETION] Worker started (interval=%dm)", interval_minutes)
    while True:
        await run_worker_step("DEVICE_DELETION", logger, process_deleted_devices)
        await asyncio.sleep(max(1, settings.device_deletion_interval_minutes) * 60)
