import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

import app.database
from app.config import settings
from app.models.associations import device_group_devices, team_device_groups, team_users
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.exclusion import Exclusion
from app.models.log import Log, LogSeen
from app.models.team import PermissionAdmin, Team
from app.models.user import User
from app.schemas.device import DeviceResponse
from app.schemas.team import DeviceGroupResponse
from app.services.space_usage import compute_all_space_usage, get_descendant_team_ids
from app.utils import ensure_utc, get_worker_logger, run_worker_step

logger = get_worker_logger("quotas")

BATCH_SIZE = 50
MAX_BATCH_BYTES = 5 * 1024 * 1024  # 5 MB per transaction to keep undo/binlogs small
BATCH_PAUSE_SECONDS = 0.05


@asynccontextmanager
async def _use_session(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """Yield an injected AsyncSession or a fresh short-lived session that closes after the step."""
    if session is not None:
        yield session
    else:
        async with app.database.async_session() as s:
            yield s


BYTES_PER_MB = 1024 * 1024


def mb_to_bytes(mb: int | None) -> int | None:
    """Convert megabytes to bytes, returning None when unlimited (None or negative)."""
    if mb is None or mb < 0:
        return None
    return mb * BYTES_PER_MB


def _resolve_override_or_default(override_bytes: int | None, default_mb: int | None) -> int | None:
    """Resolve an effective byte quota from a nullable DB override and an env-var MB default.

    - override_bytes == -1 -> explicitly unlimited (None)
    - override_bytes is not None -> explicit byte limit
    - override_bytes is None -> inherit env-var default
    """
    if override_bytes == -1:
        return None
    if override_bytes is not None:
        return override_bytes
    return mb_to_bytes(default_mb)


def resolve_default_user_quota_bytes() -> int | None:
    """Return the server-wide default user quota in bytes, or None if unlimited."""
    return mb_to_bytes(settings.default_user_quota_mb)


def resolve_default_group_quota_bytes() -> int | None:
    """Return the server-wide default group overall quota in bytes, or None if unlimited."""
    return mb_to_bytes(settings.default_group_quota_mb)


def resolve_default_device_quota_bytes() -> int | None:
    """Return the server-wide default per-device quota in bytes, or None if unlimited."""
    return mb_to_bytes(settings.default_device_quota_mb)


def resolve_user_quota_bytes(user: User) -> int | None:
    """Return the effective storage quota in bytes for a user, or None if unlimited."""
    return _resolve_override_or_default(user.quota_bytes, settings.default_user_quota_mb)


def resolve_group_quota_bytes(group: DeviceGroup) -> int | None:
    """Return the effective overall storage quota in bytes for a device group, or None if unlimited."""
    return _resolve_override_or_default(group.quota_bytes, settings.default_group_quota_mb)


def resolve_group_device_quota_bytes(group: DeviceGroup) -> int | None:
    """Return the per-device storage quota in bytes configured on a device group, or None if unlimited."""
    return _resolve_override_or_default(group.device_quota_bytes, settings.default_device_quota_mb)


def resolve_device_quota_bytes(device: Device) -> int | None:
    """Return the effective storage quota in bytes for a device.

    When a device belongs to multiple groups, the smallest finite per-device quota wins.
    If the device has no groups, falls back to settings.default_device_quota_mb.
    Returns None if unlimited.
    """
    groups = getattr(device, "groups", None) or []
    if not groups:
        return mb_to_bytes(settings.default_device_quota_mb)

    finite_quotas = [q for q in (resolve_group_device_quota_bytes(g) for g in groups) if q is not None]
    if not finite_quotas:
        return None
    return min(finite_quotas)


def build_group_response(
    group: DeviceGroup,
    *,
    user_has_pack_write: bool = False,
    user_has_admin: bool = False,
) -> DeviceGroupResponse:
    """Build a DeviceGroupResponse populated with stored and effective quota fields."""
    resp = DeviceGroupResponse.model_validate(group)
    resp.user_has_pack_write = user_has_pack_write
    resp.user_has_admin = user_has_admin
    resp.quota_bytes = group.quota_bytes
    resp.effective_quota_bytes = resolve_group_quota_bytes(group)
    resp.default_quota_bytes = resolve_default_group_quota_bytes()
    resp.device_quota_bytes = group.device_quota_bytes
    resp.effective_device_quota_bytes = resolve_group_device_quota_bytes(group)
    resp.default_device_quota_bytes = resolve_default_device_quota_bytes()
    return resp


def build_device_response(device: Device, group_ids: list[int] | None = None) -> DeviceResponse:
    """Build a DeviceResponse populated with effective_quota_bytes (requires device.groups loaded)."""
    return DeviceResponse(
        id=device.id,
        name=device.name,
        signature_public_key=device.signature_public_key,
        encryption_public_key=device.encryption_public_key,
        last_seen=device.last_seen,
        healthy=device.healthy,
        agent_version=device.agent_version,
        rustinel_version=device.rustinel_version,
        os=device.os,
        total_space_used=device.total_space_used or 0,
        effective_quota_bytes=resolve_device_quota_bytes(device),
        group_ids=group_ids if group_ids is not None else [],
    )


async def _fetch_oldest_logs_batch(
    device_ids: list[int],
    session: AsyncSession | None = None,
) -> list[tuple[int, int, int]]:
    """Fetch up to BATCH_SIZE oldest (id, device_id, bytes_used) rows without cross-device filesort."""
    if not device_ids:
        return []

    if len(device_ids) == 1:
        async with _use_session(session) as s:
            res = await s.execute(
                select(Log.id, Log.device_id, Log.bytes_used)
                .where(Log.device_id == device_ids[0])
                .order_by(Log.time.asc(), Log.id.asc())
                .limit(BATCH_SIZE)
            )
            return [(row[0], row[1], row[2]) for row in res.all()]

    async with _use_session(session) as s:
        min_res = await s.execute(select(Log.device_id, func.min(Log.time)).where(Log.device_id.in_(device_ids)).group_by(Log.device_id))
        device_min_times = sorted(
            [(dev_id, ensure_utc(min_t)) for dev_id, min_t in min_res.all() if min_t is not None],
            key=lambda item: item[1],
        )

    if not device_min_times:
        return []

    pool: list[tuple[object, int, int, int]] = []
    for idx, (dev_id, _) in enumerate(device_min_times):
        async with _use_session(session) as s:
            res = await s.execute(
                select(Log.time, Log.id, Log.device_id, Log.bytes_used)
                .where(Log.device_id == dev_id)
                .order_by(Log.time.asc(), Log.id.asc())
                .limit(BATCH_SIZE)
            )
            for row_time, log_id, d_id, raw_bytes in res.all():
                pool.append((ensure_utc(row_time), log_id, d_id, raw_bytes))

        pool.sort(key=lambda item: (item[0], item[1]))
        if idx + 1 >= len(device_min_times):
            break
        next_min_time = device_min_times[idx + 1][1]
        strictly_older_count = sum(1 for item in pool if item[0] < next_min_time)
        if strictly_older_count >= BATCH_SIZE:
            break

    return [(log_id, d_id, raw_bytes) for _, log_id, d_id, raw_bytes in pool[:BATCH_SIZE]]


async def _delete_oldest_logs_to_free_bytes(
    device_ids: list[int],
    bytes_to_free: int,
    session: AsyncSession | None = None,
) -> tuple[int, int]:
    """Delete oldest logs across device_ids in small batches (<=BATCH_SIZE rows and <=MAX_BATCH_BYTES)."""
    if not device_ids or bytes_to_free <= 0:
        return 0, 0

    total_freed = 0
    total_deleted = 0
    remaining = bytes_to_free

    while remaining > 0:
        rows = await _fetch_oldest_logs_batch(device_ids, session)
        if not rows:
            break

        ids_to_delete: list[int] = []
        per_device_freed: dict[int, int] = {}
        batch_freed = 0

        for log_id, dev_id, raw_bytes in rows:
            row_bytes = max(0, int(raw_bytes or 0))
            if ids_to_delete and (batch_freed + row_bytes > MAX_BATCH_BYTES):
                break
            ids_to_delete.append(log_id)
            per_device_freed[dev_id] = per_device_freed.get(dev_id, 0) + row_bytes
            batch_freed += row_bytes
            if batch_freed >= remaining:
                break

        async with _use_session(session) as s:
            await s.execute(update(Exclusion).where(Exclusion.alert_id.in_(ids_to_delete)).values(alert_id=None))
            await s.execute(delete(LogSeen).where(LogSeen.log_id.in_(ids_to_delete)))
            await s.execute(delete(Log).where(Log.id.in_(ids_to_delete)))

            for dev_id, delta in per_device_freed.items():
                if delta > 0:
                    await s.execute(
                        update(Device)
                        .where(Device.id == dev_id)
                        .values(
                            total_space_used=case(
                                (Device.total_space_used > delta, Device.total_space_used - delta),
                                else_=0,
                            )
                        )
                    )

            await s.commit()

        total_freed += batch_freed
        total_deleted += len(ids_to_delete)
        remaining -= batch_freed
        logger.info(
            "[QUOTA_ENFORCEMENT] Deleted batch of %d log(s) (batch_freed=%d bytes, total_freed=%d/%d bytes)",
            len(ids_to_delete),
            batch_freed,
            total_freed,
            bytes_to_free,
        )

        if remaining > 0:
            await asyncio.sleep(BATCH_PAUSE_SECONDS if session is None else 0)

    return total_freed, total_deleted


async def _enforce_device_quotas(session: AsyncSession | None = None) -> tuple[int, int]:
    """Delete oldest logs for any active device exceeding its effective per-device quota."""
    async with _use_session(session) as s:
        res = await s.execute(select(Device).options(selectinload(Device.groups)).where(Device.deleted_at.is_(None)))
        devices = res.scalars().all()
        candidates = [(d.id, d.name, int(d.total_space_used or 0), resolve_device_quota_bytes(d)) for d in devices]

    total_freed = 0
    total_deleted = 0
    for dev_id, dev_name, used, quota in candidates:
        if quota is not None and used > quota:
            freed, deleted = await _delete_oldest_logs_to_free_bytes([dev_id], used - quota, session)
            total_freed += freed
            total_deleted += deleted
            if deleted > 0 or freed > 0:
                logger.info(
                    "[QUOTA_ENFORCEMENT] Device %d (%s) exceeded quota (%d > %d bytes); freed %d bytes (%d logs deleted)",
                    dev_id,
                    dev_name,
                    used,
                    quota,
                    freed,
                    deleted,
                )
    return total_freed, total_deleted


async def _enforce_group_quotas(session: AsyncSession | None = None) -> tuple[int, int]:
    """Delete oldest logs across devices in any group exceeding its overall quota."""
    async with _use_session(session) as s:
        res = await s.execute(select(DeviceGroup))
        groups = res.scalars().all()
        group_candidates = [(g.id, g.name, resolve_group_quota_bytes(g)) for g in groups]

    total_freed = 0
    total_deleted = 0
    for group_id, group_name, quota in group_candidates:
        if quota is None:
            continue

        async with _use_session(session) as s:
            dev_res = await s.execute(
                select(Device.id, Device.total_space_used)
                .join(device_group_devices, Device.id == device_group_devices.c.device_id)
                .where(
                    device_group_devices.c.device_group_id == group_id,
                    Device.deleted_at.is_(None),
                )
            )
            dev_rows = dev_res.all()

        if not dev_rows:
            continue

        device_ids = [row[0] for row in dev_rows]
        group_usage = sum(int(row[1] or 0) for row in dev_rows)
        if group_usage > quota:
            freed, deleted = await _delete_oldest_logs_to_free_bytes(device_ids, group_usage - quota, session)
            total_freed += freed
            total_deleted += deleted
            if deleted > 0 or freed > 0:
                logger.info(
                    "[QUOTA_ENFORCEMENT] Group %d (%s) exceeded quota (%d > %d bytes); freed %d bytes (%d logs deleted)",
                    group_id,
                    group_name,
                    group_usage,
                    quota,
                    freed,
                    deleted,
                )
    return total_freed, total_deleted


async def _enforce_user_quotas(session: AsyncSession | None = None) -> tuple[int, int]:
    """Delete oldest logs across devices under qualifying root teams for any user exceeding quota."""
    async with _use_session(session) as s:
        res_teams = await s.execute(select(Team))
        all_teams = res_teams.scalars().all()

        parent_to_children: dict[int, list[int]] = {}
        qualifying_root_team_ids: set[int] = set()
        for t in all_teams:
            if t.managing_team_id is not None:
                parent_to_children.setdefault(t.managing_team_id, []).append(t.id)
            elif t.permission_admin in (PermissionAdmin.write, "write"):
                qualifying_root_team_ids.add(t.id)

        if not qualifying_root_team_ids:
            return 0, 0

        res_users = await s.execute(select(User))
        user_candidates = [(u.id, u.email, resolve_user_quota_bytes(u)) for u in res_users.scalars().all()]

    total_freed = 0
    total_deleted = 0
    for user_id, user_email, quota in user_candidates:
        if quota is None:
            continue

        async with _use_session(session) as s:
            res_user_teams = await s.execute(
                select(team_users.c.team_id).where(
                    team_users.c.user_id == user_id,
                    team_users.c.team_id.in_(qualifying_root_team_ids),
                )
            )
            user_root_team_ids = res_user_teams.scalars().all()
            if not user_root_team_ids:
                continue

            user_family_team_ids: set[int] = set()
            for rt_id in user_root_team_ids:
                user_family_team_ids.update(get_descendant_team_ids(rt_id, parent_to_children))

            dev_res = await s.execute(
                select(Device.id, Device.total_space_used).where(
                    Device.deleted_at.is_(None),
                    Device.id.in_(
                        select(device_group_devices.c.device_id)
                        .join(
                            team_device_groups,
                            team_device_groups.c.device_group_id == device_group_devices.c.device_group_id,
                        )
                        .where(team_device_groups.c.team_id.in_(user_family_team_ids))
                    ),
                )
            )
            dev_rows = dev_res.all()

        if not dev_rows:
            continue

        device_ids = [row[0] for row in dev_rows]
        user_usage = sum(int(row[1] or 0) for row in dev_rows)
        if user_usage > quota:
            freed, deleted = await _delete_oldest_logs_to_free_bytes(device_ids, user_usage - quota, session)
            total_freed += freed
            total_deleted += deleted
            if deleted > 0 or freed > 0:
                logger.info(
                    "[QUOTA_ENFORCEMENT] User %d (%s) exceeded quota (%d > %d bytes); freed %d bytes (%d logs deleted)",
                    user_id,
                    user_email,
                    user_usage,
                    quota,
                    freed,
                    deleted,
                )
    return total_freed, total_deleted


async def enforce_all_quotas(session: AsyncSession | None = None) -> None:
    """Enforce per-device, device group, and user storage quotas and refresh aggregated space usages."""
    started = time.monotonic()
    logger.info("[QUOTA_ENFORCEMENT] Starting quota enforcement check")
    d_freed, d_deleted = await _enforce_device_quotas(session)
    g_freed, g_deleted = await _enforce_group_quotas(session)
    u_freed, u_deleted = await _enforce_user_quotas(session)
    await compute_all_space_usage(session)

    total_freed = d_freed + g_freed + u_freed
    total_deleted = d_deleted + g_deleted + u_deleted
    elapsed = time.monotonic() - started
    logger.info(
        "[QUOTA_ENFORCEMENT] Completed quota enforcement in %.3fs (freed_bytes=%d, logs_deleted=%d)",
        elapsed,
        total_freed,
        total_deleted,
    )


async def process_quota_enforcement_loop() -> None:
    """Background worker loop periodically enforcing storage quotas."""
    interval_minutes = max(1, settings.quota_enforcement_interval_minutes)
    logger.info("[QUOTA_ENFORCEMENT] Worker started (interval=%dm)", interval_minutes)
    while True:
        await run_worker_step("QUOTA_ENFORCEMENT", logger, enforce_all_quotas)
        await asyncio.sleep(max(1, settings.quota_enforcement_interval_minutes) * 60)
