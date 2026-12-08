from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.dependencies import get_current_user
from app.models.associations import team_device_groups
from app.models.device import Device
from app.models.device_group import DeviceGroup
from app.models.team import Team
from app.models.team_invitation import TeamInvitation
from app.models.user import User
from app.schemas.device import DeviceResponse
from app.schemas.exclusion import ExclusionResponse
from app.schemas.prevention_allowlist import PreventionAllowlistResponse
from app.schemas.team import (
    DeviceAddPayload,
    DeviceGroupResponse,
    DeviceRemovePayload,
    GroupKeysSetup,
    GroupQuotaUpdate,
    GroupUnlinkPayload,
    TeamResponse,
)
from app.services.email import send_group_response_changed_notification
from app.services.permissions import (
    get_group_recipient_public_keys,
    get_team_members_transitive,
    get_user_team_ids_transitive,
    has_group_admin_permission,
    has_group_pack_write_permission,
    has_team_admin_permission,
    is_user_member_of_team_transitive,
)
from app.services.quotas import (
    build_group_response,
    resolve_default_device_quota_bytes,
    resolve_default_group_quota_bytes,
    resolve_device_quota_bytes,
    resolve_group_device_quota_bytes,
    resolve_group_quota_bytes,
)

router = APIRouter(prefix="/groups", tags=["groups"])


class GroupRename(BaseModel):
    name: str


class MessageResponse(BaseModel):
    message: str


class DeviceGroupDetail(BaseModel):
    id: int
    name: str
    teams: list[TeamResponse]
    devices: list[DeviceResponse]
    exclusions: list[ExclusionResponse]
    prevention_allowlists: list[PreventionAllowlistResponse]
    public_key: str | None = None
    private_key: str | None = None
    invitations: list[dict] = []
    private_key_needs_refresh: bool = False
    user_has_pack_write: bool = False
    user_has_admin: bool = False
    response_enabled: bool = False
    response_min_severity: str = "critical"
    total_space_used: int = 0
    quota_bytes: int | None = None
    effective_quota_bytes: int | None = None
    default_quota_bytes: int | None = None
    device_quota_bytes: int | None = None
    effective_device_quota_bytes: int | None = None
    default_device_quota_bytes: int | None = None


async def _user_has_admin(group: DeviceGroup, user: User, db: AsyncSession) -> bool:
    for team in group.teams:
        if await has_team_admin_permission(team.id, user.id, db):
            return True
    return False


class GroupResponseUpdate(BaseModel):
    response_enabled: bool
    response_min_severity: str


def _group_detail(group: DeviceGroup, invitations: list[TeamInvitation] | None = None) -> dict:
    invs = invitations or []
    return {
        "id": group.id,
        "name": group.name,
        "public_key": group.public_key,
        "private_key": group.private_key,
        "private_key_needs_refresh": group.private_key_needs_refresh,
        "response_enabled": group.response_enabled,
        "response_min_severity": group.response_min_severity,
        "total_space_used": group.total_space_used or 0,
        "quota_bytes": group.quota_bytes,
        "effective_quota_bytes": resolve_group_quota_bytes(group),
        "default_quota_bytes": resolve_default_group_quota_bytes(),
        "device_quota_bytes": group.device_quota_bytes,
        "effective_device_quota_bytes": resolve_group_device_quota_bytes(group),
        "default_device_quota_bytes": resolve_default_device_quota_bytes(),
        "teams": [
            {
                "id": t.id,
                "name": t.name,
                "permission_pack": t.permission_pack,
                "permission_invite": t.permission_invite,
                "permission_admin": t.permission_admin,
                "permission_logs": t.permission_logs,
                "managing_team_id": t.managing_team_id,
                "total_space_used": t.total_space_used or 0,
            }
            for t in group.teams
        ],
        "devices": [
            {
                "id": d.id,
                "name": d.name,
                "signature_public_key": d.signature_public_key,
                "encryption_public_key": d.encryption_public_key,
                "last_seen": d.last_seen,
                "healthy": d.healthy,
                "agent_version": d.agent_version,
                "rustinel_version": d.rustinel_version,
                "os": d.os,
                "total_space_used": d.total_space_used or 0,
                "effective_quota_bytes": resolve_device_quota_bytes(d),
            }
            for d in group.devices
            if d.deleted_at is None
        ],
        "exclusions": [
            {
                "id": e.id,
                "device_group_id": e.device_group_id,
                "name": e.name,
                "description": e.description,
                "jsonata_query": e.jsonata_query,
                "created_at": e.created_at,
                "alert_id": e.alert_id,
                "exclusion_type": e.exclusion_type,
                "encrypted": e.encrypted,
            }
            for e in group.exclusions
        ],
        "prevention_allowlists": [
            {
                "id": p.id,
                "device_group_id": p.device_group_id,
                "entry_type": p.entry_type,
                "value": p.value,
                "description": p.description,
                "created_at": p.created_at,
            }
            for p in group.prevention_allowlists
        ],
        "invitations": [
            {
                "id": inv.id,
                "team_id": inv.team_id,
                "user_id": inv.user_id,
                "email": inv.email,
                "created_at": inv.created_at,
            }
            for inv in invs
        ],
    }


async def _build_user_group_response(
    group: DeviceGroup,
    user_id: int,
    db: AsyncSession,
    *,
    has_write: bool | None = None,
    has_admin: bool | None = None,
) -> DeviceGroupResponse:
    if has_write is None:
        has_write = await has_group_pack_write_permission(group.id, user_id, db)
    if has_admin is None:
        has_admin = await has_group_admin_permission(group.id, user_id, db)
    return build_group_response(group, user_has_pack_write=has_write, user_has_admin=has_admin)


@router.get("/", response_model=list[DeviceGroupResponse])
async def list_groups(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """List all device groups visible to the current user (via their teams)."""
    team_ids = await get_user_team_ids_transitive(user.id, db)
    if not team_ids:
        return []
    result = await db.execute(select(Team).options(selectinload(Team.groups)).where(Team.id.in_(list(team_ids))))
    teams = result.scalars().all()
    seen = {}
    for team in teams:
        for group in team.groups:
            if group.id not in seen:
                seen[group.id] = await _build_user_group_response(group, user.id, db)
    return list(seen.values())


@router.get("/needs-refresh", response_model=list[DeviceGroupResponse])
async def list_groups_needing_refresh(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """List all device groups that need a private key refresh and are visible to the current user."""
    team_ids = await get_user_team_ids_transitive(user.id, db)
    if not team_ids:
        return []
    result = await db.execute(
        select(DeviceGroup).join(DeviceGroup.teams).where(Team.id.in_(list(team_ids)), DeviceGroup.private_key_needs_refresh)
    )
    groups = result.scalars().all()
    seen = {}
    for group in groups:
        if group.id not in seen:
            seen[group.id] = await _build_user_group_response(group, user.id, db)
    return list(seen.values())


@router.get("/{group_id}", response_model=DeviceGroupDetail)
async def get_group(
    group_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup)
        .options(
            selectinload(DeviceGroup.teams).selectinload(Team.users),
            selectinload(DeviceGroup.devices).selectinload(Device.groups),
            selectinload(DeviceGroup.exclusions),
            selectinload(DeviceGroup.prevention_allowlists),
        )
        .where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    visible = False
    for team in group.teams:
        if await is_user_member_of_team_transitive(team.id, user.id, db):
            visible = True
            break
    if not visible:
        raise HTTPException(status_code=403, detail="Not authorized")

    team_ids = [t.id for t in group.teams]
    invitations = []
    if team_ids:
        inv_result = await db.execute(select(TeamInvitation).where(TeamInvitation.team_id.in_(team_ids)))
        invitations = inv_result.scalars().all()

    has_pack_write = await has_group_pack_write_permission(group.id, user.id, db)
    detail_dict = _group_detail(group, invitations)
    detail_dict["user_has_pack_write"] = has_pack_write
    detail_dict["user_has_admin"] = await has_group_admin_permission(group.id, user.id, db)
    return detail_dict


@router.patch("/{group_id}", response_model=DeviceGroupResponse)
async def rename_group(
    group_id: int,
    data: GroupRename,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    if not await _user_has_admin(group, user, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    group.name = data.name
    await db.commit()
    return await _build_user_group_response(group, user.id, db)


@router.patch("/{group_id}/quota", response_model=DeviceGroupResponse)
async def update_group_quota(
    group_id: int,
    data: GroupQuotaUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update overall and/or per-device storage quota overrides for a device group."""
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    if not await _user_has_admin(group, user, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    if "quota_bytes" in data.model_fields_set:
        group.quota_bytes = data.quota_bytes
    if "device_quota_bytes" in data.model_fields_set:
        group.device_quota_bytes = data.device_quota_bytes

    await db.commit()
    await db.refresh(group)
    return await _build_user_group_response(group, user.id, db, has_admin=True)


@router.post("/{group_id}/teams/{team_id}/unlink", response_model=MessageResponse)
async def unlink_group_from_team(
    group_id: int,
    team_id: int,
    data: GroupUnlinkPayload,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    if not await _user_has_admin(group, user, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    if len(group.teams) <= 1:
        raise HTTPException(status_code=400, detail="Cannot remove the last team from a group")

    await db.execute(
        delete(team_device_groups).where(
            team_device_groups.c.team_id == team_id,
            team_device_groups.c.device_group_id == group_id,
        )
    )
    group.private_key = data.encrypted_private_key
    group.private_key_needs_refresh = True
    await db.commit()
    return {"message": "Group unlinked from team"}


@router.post("/{group_id}/devices/{device_id}", response_model=MessageResponse)
async def add_device_to_group(
    group_id: int,
    device_id: int,
    data: DeviceAddPayload,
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

    if not await _user_has_admin(group, user, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    result = await db.execute(
        select(Device)
        .options(selectinload(Device.groups).selectinload(DeviceGroup.teams).selectinload(Team.users))
        .where(Device.id == device_id, Device.deleted_at.is_(None))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    if device.groups:
        device_admin = False
        for g in device.groups:
            for team in g.teams:
                if await has_team_admin_permission(team.id, user.id, db):
                    device_admin = True
                    break
            if device_admin:
                break
        if not device_admin:
            raise HTTPException(status_code=403, detail="No admin permission on this device")

    if device not in group.devices:
        group.devices.append(device)
        group.private_key = data.encrypted_private_key
        group.private_key_needs_refresh = True
        await db.commit()

    return {"message": "Device added to group"}


@router.post("/{group_id}/devices/{device_id}/remove", response_model=MessageResponse)
async def remove_device_from_group(
    group_id: int,
    device_id: int,
    data: DeviceRemovePayload,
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

    if not await _user_has_admin(group, user, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    result = await db.execute(
        select(Device).options(selectinload(Device.groups)).where(Device.id == device_id, Device.deleted_at.is_(None))
    )
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    if device in group.devices:
        group.devices.remove(device)
        group.private_key = data.encrypted_private_key
        group.private_key_needs_refresh = True
        await db.commit()

    return {"message": "Device removed from group"}


@router.get("/{group_id}/recipient-public-keys", response_model=list[str])
async def get_recipient_public_keys(
    group_id: int,
    exclude_user_id: int | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    visible = False
    for team in group.teams:
        if await is_user_member_of_team_transitive(team.id, user.id, db):
            visible = True
            break
    if not visible:
        raise HTTPException(status_code=403, detail="Not authorized")

    return await get_group_recipient_public_keys(group_id, db, exclude_user_id=exclude_user_id)


@router.post("/{group_id}/keys", response_model=MessageResponse)
async def setup_group_keys(
    group_id: int,
    data: GroupKeysSetup,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    if not await _user_has_admin(group, user, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    group.public_key = data.public_key
    group.private_key = data.private_key
    group.private_key_needs_refresh = False
    await db.commit()
    return {"message": "Group keys set up successfully"}


@router.delete("/{group_id}", response_model=MessageResponse)
async def delete_group(
    group_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    if not await _user_has_admin(group, user, db):
        raise HTTPException(status_code=403, detail="No admin permission")

    await db.delete(group)
    await db.commit()
    return {"message": "Group deleted successfully"}


@router.patch("/{group_id}/response", response_model=DeviceGroupResponse)
async def update_group_response(
    group_id: int,
    data: GroupResponseUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # 1. Authorize current user has packs=write permission on this group
    if not await has_group_pack_write_permission(group_id, user.id, db):
        raise HTTPException(status_code=403, detail="No pack write permission")

    # 2. Get group
    result = await db.execute(
        select(DeviceGroup).options(selectinload(DeviceGroup.teams).selectinload(Team.users)).where(DeviceGroup.id == group_id)
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    # 3. Update response config
    group.response_enabled = data.response_enabled
    group.response_min_severity = data.response_min_severity
    await db.commit()

    # 4. Find all users in teams linked to this group
    recipient_emails = set()
    for team in group.teams:
        member_ids = await get_team_members_transitive(team.id, db)
        for uid in member_ids:
            # check if they have packs=write permission on the group
            if await has_group_pack_write_permission(group_id, uid, db):
                u_res = await db.execute(select(User.email).where(User.id == uid))
                u_email = u_res.scalar()
                if u_email:
                    recipient_emails.add(u_email)

    # 5. Send notifications
    for email in recipient_emails:
        await send_group_response_changed_notification(
            email=email,
            group_name=group.name,
            enabled=data.response_enabled,
            severity=data.response_min_severity,
            changer_email=user.email,
        )

    # 6. Return group representation
    return await _build_user_group_response(group, user.id, db, has_write=True)
