from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.dependencies import get_current_device, get_current_user
from app.models.associations import device_group_devices
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.team import Team
from app.models.user import User
from app.schemas.device import (
    DeviceCreate,
    DeviceCreateResponse,
    DeviceDetailResponse,
    DeviceHealthReport,
    DeviceRename,
    DeviceResponse,
    DeviceSetEncryptionKey,
    DeviceSetSigningKey,
)
from app.services.auth import generate_token, hash_token
from app.services.permissions import (
    get_user_team_ids_transitive,
    has_device_admin_permission,
    has_team_admin_permission,
    is_user_member_of_team_transitive,
)
from app.utils import utc_now

router = APIRouter(prefix="/devices", tags=["devices"])


@router.post("/", response_model=DeviceCreateResponse)
async def create_device(
    data: DeviceCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == data.group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    has_access = False
    for team in group.teams:
        if await has_team_admin_permission(team.id, user.id, db):
            has_access = True
            break
    if not has_access:
        raise HTTPException(status_code=403, detail="No admin permission on any team for this group")

    raw_token = generate_token()
    device = Device(
        name=data.name,
        token=hash_token(raw_token),
    )
    db.add(device)
    await db.flush()
    await db.execute(insert(device_group_devices).values(device_group_id=group.id, device_id=device.id))
    await db.commit()
    await db.refresh(device)

    return DeviceCreateResponse(
        id=device.id,
        name=device.name,
        token=raw_token,
    )


@router.get("/", response_model=list[DeviceResponse])
async def list_devices(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Return devices visible to user through their teams' groups
    team_ids = await get_user_team_ids_transitive(user.id, db)
    if not team_ids:
        return []
    result = await db.execute(
        select(Team).options(selectinload(Team.groups).selectinload(DeviceGroup.devices)).where(Team.id.in_(list(team_ids)))
    )
    teams = result.scalars().all()
    devices = set()
    device_groups: dict[int, list[int]] = {}
    for team in teams:
        for group in team.groups:
            for device in group.devices:
                if device.deleted_at is None:
                    device_groups.setdefault(device.id, []).append(group.id)
                    devices.add(device)

    return [
        DeviceResponse(
            id=d.id,
            name=d.name,
            signature_public_key=d.signature_public_key,
            encryption_public_key=d.encryption_public_key,
            last_seen=d.last_seen,
            healthy=d.healthy,
            agent_version=d.agent_version,
            rustinel_version=d.rustinel_version,
            os=d.os,
            total_space_used=d.total_space_used or 0,
            group_ids=device_groups.get(d.id, []),
        )
        for d in devices
    ]


@router.get("/config")
async def get_device_config(
    device: Device = Depends(get_current_device),
    db: AsyncSession = Depends(get_db),
):
    """Get active response settings for the device based on its groups."""
    result = await db.execute(select(DeviceGroup).where(DeviceGroup.devices.any(Device.id == device.id)))
    groups = result.scalars().all()

    enabled_groups = [g for g in groups if g.response_enabled]

    if not enabled_groups:
        return {
            "response_enabled": False,
            "response_min_severity": "critical",
        }

    SEVERITY_RANKS = {
        "low": 1,
        "medium": 2,
        "high": 3,
        "critical": 4,
    }

    min_rank = 4
    for g in enabled_groups:
        rank = SEVERITY_RANKS.get(g.response_min_severity.lower(), 4)
        if rank < min_rank:
            min_rank = rank

    selected_severity = "critical"
    for sev, r in SEVERITY_RANKS.items():
        if r == min_rank:
            selected_severity = sev
            break

    return {
        "response_enabled": True,
        "response_min_severity": selected_severity,
    }


@router.get("/{device_id}", response_model=DeviceDetailResponse)
async def get_device(
    device_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Device)
        .options(selectinload(Device.groups).selectinload(DeviceGroup.teams).selectinload(Team.users))
        .where(Device.id == device_id, Device.deleted_at.is_(None))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    # Verify user can see this device (member of at least one team owning any of its groups)
    visible = False
    for group in device.groups:
        for team in group.teams:
            if await is_user_member_of_team_transitive(team.id, user.id, db):
                visible = True
                break
        if visible:
            break
    if not visible:
        raise HTTPException(status_code=403, detail="Not authorized")

    return DeviceDetailResponse(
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
        groups=[{"id": g.id, "name": g.name} for g in device.groups],
    )


@router.delete("/{device_id}/groups/{group_id}")
async def remove_device_from_group(
    device_id: int,
    group_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup)
        .options(
            selectinload(DeviceGroup.teams).selectinload(Team.users),
            selectinload(DeviceGroup.devices),
        )
        .where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    has_access = False
    for team in group.teams:
        if await has_team_admin_permission(team.id, user.id, db):
            has_access = True
            break
    if not has_access:
        raise HTTPException(status_code=403, detail="No admin permission on any team for this group")

    result = await db.execute(
        select(Device).options(selectinload(Device.groups)).where(Device.id == device_id, Device.deleted_at.is_(None))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    if device in group.devices:
        group.devices.remove(device)
        await db.commit()

    return {"message": "Device removed from group"}


@router.post("/{device_id}/groups/{group_id}")
async def add_device_to_group(
    device_id: int,
    group_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Verify user has admin access to a team owning this group
    result = await db.execute(
        select(DeviceGroup)
        .options(
            selectinload(DeviceGroup.teams).selectinload(Team.users),
            selectinload(DeviceGroup.devices),
        )
        .where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    has_access = False
    for team in group.teams:
        if await has_team_admin_permission(team.id, user.id, db):
            has_access = True
            break
    if not has_access:
        raise HTTPException(status_code=403, detail="No admin permission on any team for this group")

    result = await db.execute(
        select(Device)
        .options(selectinload(Device.groups).selectinload(DeviceGroup.teams).selectinload(Team.users))
        .where(Device.id == device_id, Device.deleted_at.is_(None))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    if device.groups:
        if not await has_device_admin_permission(device_id, user.id, db):
            raise HTTPException(status_code=403, detail="No admin permission on this device")

    if device not in group.devices:
        group.devices.append(device)
        await db.commit()

    return {"message": "Device added to group"}


@router.patch("/{device_id}", response_model=DeviceResponse)
async def rename_device(
    device_id: int,
    data: DeviceRename,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Device)
        .options(selectinload(Device.groups).selectinload(DeviceGroup.teams).selectinload(Team.users))
        .where(Device.id == device_id, Device.deleted_at.is_(None))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    if not await has_device_admin_permission(device_id, user.id, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    device.name = data.name
    await db.commit()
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
    )


@router.post("/signing-key")
async def set_signing_key(
    data: DeviceSetSigningKey,
    device: Device = Depends(get_current_device),
    db: AsyncSession = Depends(get_db),
):
    if device.signature_public_key is not None:
        raise HTTPException(status_code=400, detail="Signing key already set")
    device.signature_public_key = data.signature_public_key
    await db.commit()
    return {"message": "Signing key set"}


@router.post("/encryption-key")
async def set_encryption_key(
    data: DeviceSetEncryptionKey,
    device: Device = Depends(get_current_device),
    db: AsyncSession = Depends(get_db),
):
    if device.encryption_public_key is not None:
        raise HTTPException(status_code=400, detail="Encryption key already set")
    device.encryption_public_key = data.encryption_public_key

    # Mark all groups this device belongs to as needing key refresh
    group_ids_subquery = select(device_group_devices.c.device_group_id).where(device_group_devices.c.device_id == device.id)
    await db.execute(update(DeviceGroup).where(DeviceGroup.id.in_(group_ids_subquery)).values(private_key_needs_refresh=True))

    await db.commit()
    return {"message": "Encryption key set"}


@router.post("/health")
async def report_device_health(
    data: DeviceHealthReport,
    device: Device = Depends(get_current_device),
    db: AsyncSession = Depends(get_db),
):
    device.last_seen = utc_now()
    device.healthy = data.healthy
    await db.commit()
    return {"message": "Health status updated"}


@router.post("/{device_id}/reinstall", response_model=DeviceCreateResponse)
async def reinstall_device(
    device_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Device)
        .options(selectinload(Device.groups).selectinload(DeviceGroup.teams).selectinload(Team.users))
        .where(Device.id == device_id, Device.deleted_at.is_(None))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    if not await has_device_admin_permission(device_id, user.id, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    raw_token = generate_token()
    device.token = hash_token(raw_token)
    device.token_change = utc_now()
    await db.commit()
    await db.refresh(device)

    return DeviceCreateResponse(
        id=device.id,
        name=device.name,
        token=raw_token,
    )


@router.delete("/{device_id}")
async def delete_device(
    device_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Device).where(Device.id == device_id, Device.deleted_at.is_(None)))
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    if not await has_device_admin_permission(device_id, user.id, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    device.deleted_at = utc_now()
    await db.commit()
    return {"message": "Device deleted"}
