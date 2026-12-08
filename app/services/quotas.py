import asyncio
import time

from sqlalchemy import case, delete, select, update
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
from app.utils import get_worker_logger, run_worker_step

logger = get_worker_logger("quotas")

BATCH_SIZE = 500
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


async def _delete_oldest_logs_to_free_bytes(
    device_ids: list[int],
    bytes_to_free: int,
    session: AsyncSession,
) -> tuple[int, int]:
    """Delete oldest logs across device_ids in batches until at least bytes_to_free is restored."""
    if not device_ids or bytes_to_free <= 0:
        return 0, 0

    total_freed = 0
    total_deleted = 0
    remaining = bytes_to_free

    while remaining > 0:
        res = await session.execute(
            select(Log.id, Log.device_id, Log.bytes_used)
            .where(Log.device_id.in_(device_ids))
            .order_by(Log.time.asc(), Log.id.asc())
            .limit(BATCH_SIZE)
        )
        rows = res.all()
        if not rows:
            break

        ids_to_delete: list[int] = []
        per_device_freed: dict[int, int] = {}
        batch_freed = 0

        for log_id, dev_id, raw_bytes in rows:
            row_bytes = max(0, int(raw_bytes or 0))
            ids_to_delete.append(log_id)
            per_device_freed[dev_id] = per_device_freed.get(dev_id, 0) + row_bytes
            batch_freed += row_bytes
            if batch_freed >= remaining:
                break

        await session.execute(update(Exclusion).where(Exclusion.alert_id.in_(ids_to_delete)).values(alert_id=None))
        await session.execute(delete(LogSeen).where(LogSeen.log_id.in_(ids_to_delete)))
        await session.execute(delete(Log).where(Log.id.in_(ids_to_delete)))

        for dev_id, delta in per_device_freed.items():
            if delta > 0:
                await session.execute(
                    update(Device)
                    .where(Device.id == dev_id)
                    .values(
                        total_space_used=case(
                            (Device.total_space_used > delta, Device.total_space_used - delta),
                            else_=0,
                        )
                    )
                )

        await session.commit()
        total_freed += batch_freed
        total_deleted += len(ids_to_delete)
        remaining -= batch_freed

        if len(ids_to_delete) < len(rows):
            break

    return total_freed, total_deleted


async def _enforce_device_quotas(session: AsyncSession) -> tuple[int, int]:
    """Delete oldest logs for any active device exceeding its effective per-device quota."""
    res = await session.execute(select(Device).options(selectinload(Device.groups)).where(Device.deleted_at.is_(None)))
    devices = res.scalars().all()

    total_freed = 0
    total_deleted = 0
    for device in devices:
        quota = resolve_device_quota_bytes(device)
        used = int(device.total_space_used or 0)
        if quota is not None and used > quota:
            freed, deleted = await _delete_oldest_logs_to_free_bytes([device.id], used - quota, session)
            total_freed += freed
            total_deleted += deleted
            if deleted > 0 or freed > 0:
                logger.info(
                    "[QUOTA_ENFORCEMENT] Device %d (%s) exceeded quota (%d > %d bytes); freed %d bytes (%d logs deleted)",
                    device.id,
                    device.name,
                    used,
                    quota,
                    freed,
                    deleted,
                )
    return total_freed, total_deleted


async def _enforce_group_quotas(session: AsyncSession) -> tuple[int, int]:
    """Delete oldest logs across devices in any group exceeding its overall quota."""
    res = await session.execute(select(DeviceGroup))
    groups = res.scalars().all()

    total_freed = 0
    total_deleted = 0
    for group in groups:
        quota = resolve_group_quota_bytes(group)
        if quota is None:
            continue

        dev_res = await session.execute(
            select(Device.id, Device.total_space_used)
            .join(device_group_devices, Device.id == device_group_devices.c.device_id)
            .where(
                device_group_devices.c.device_group_id == group.id,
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
                    group.id,
                    group.name,
                    group_usage,
                    quota,
                    freed,
                    deleted,
                )
    return total_freed, total_deleted


async def _enforce_user_quotas(session: AsyncSession) -> tuple[int, int]:
    """Delete oldest logs across devices under qualifying root teams for any user exceeding quota."""
    res_teams = await session.execute(select(Team))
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

    res_users = await session.execute(select(User))
    all_users = res_users.scalars().all()

    total_freed = 0
    total_deleted = 0
    for user in all_users:
        quota = resolve_user_quota_bytes(user)
        if quota is None:
            continue

        res_user_teams = await session.execute(
            select(team_users.c.team_id).where(
                team_users.c.user_id == user.id,
                team_users.c.team_id.in_(qualifying_root_team_ids),
            )
        )
        user_root_team_ids = res_user_teams.scalars().all()
        if not user_root_team_ids:
            continue

        user_family_team_ids: set[int] = set()
        for rt_id in user_root_team_ids:
            user_family_team_ids.update(get_descendant_team_ids(rt_id, parent_to_children))

        dev_res = await session.execute(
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
                    user.id,
                    user.email,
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
    if session is not None:
        d_freed, d_deleted = await _enforce_device_quotas(session)
        g_freed, g_deleted = await _enforce_group_quotas(session)
        u_freed, u_deleted = await _enforce_user_quotas(session)
        await compute_all_space_usage(session)
    else:
        async with app.database.async_session() as s:
            d_freed, d_deleted = await _enforce_device_quotas(s)
            g_freed, g_deleted = await _enforce_group_quotas(s)
            u_freed, u_deleted = await _enforce_user_quotas(s)
            await compute_all_space_usage(s)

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
