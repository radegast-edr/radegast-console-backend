import secrets
import string
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user, user_has_required_mfa_setup
from app.models.device import Device
from app.models.log import Log
from app.models.pack import Pack
from app.models.pack_version_rule import PackVersionRule
from app.models.user import User, UserRole
from app.schemas.device import DeviceResponse
from app.schemas.pack import PackResponse
from app.schemas.user import UserQuotaUpdate, UserResponse
from app.services.auth import hash_password
from app.services.email import send_email, send_password_reset_email
from app.services.packs import delete_pack_files
from app.services.quotas import build_device_response, resolve_default_user_quota_bytes, resolve_user_quota_bytes
from app.utils import ensure_utc, utc_now


class AdminAlertStatsResponse(BaseModel):
    severity_distribution: dict[str, int]
    resolution_distribution: dict[str, int]
    rule_distribution: dict[str, int]
    rule_type_distribution: dict[str, int]


class AdminDeviceStatsResponse(BaseModel):
    agent_distribution: dict[str, int]
    rustinel_distribution: dict[str, int]
    os_distribution: dict[str, int]
    health_distribution: dict[str, int]
    online_distribution: dict[str, int]


class AdminDeviceFilterOptionsResponse(BaseModel):
    agent_versions: list[str]
    rustinel_versions: list[str]
    os_list: list[str]


router = APIRouter(prefix="/admin", tags=["admin"])


def _require_admin(user: User):
    if user.role != UserRole.admin:
        raise HTTPException(status_code=403, detail="Admin role required")


def _build_admin_user_response(u: User) -> UserResponse:
    req_level = "none"
    if u.role.value == "admin":
        req_level = settings.mfa_required_level_admin
    elif u.role.value == "maintainer":
        req_level = settings.mfa_required_level_maintainer
    elif u.role.value == "user":
        req_level = settings.mfa_required_level_user

    conf_level = "none"
    if len(u.hardware_tokens) > 0:
        conf_level = "hardware_token"
    elif u.otp_enabled and u.otp_secret:
        conf_level = "otp"

    setup_missing = not user_has_required_mfa_setup(u, req_level)

    return UserResponse(
        id=u.id,
        email=u.email,
        role=u.role.value if hasattr(u.role, "value") else str(u.role),
        verified=u.verified,
        has_keys=len(u.public_keys) > 0,
        mfa_required_level=req_level,
        mfa_setup_missing=setup_missing,
        mfa_configured_level=conf_level,
        extended_edr_enabled=u.extended_edr_enabled,
        api_keys_enabled=u.api_keys_enabled,
        total_space_used=u.total_space_used or 0,
        quota_bytes=u.quota_bytes,
        effective_quota_bytes=resolve_user_quota_bytes(u),
        default_quota_bytes=resolve_default_user_quota_bytes(),
    )


@router.get("/users", response_model=list[UserResponse])
async def list_all_users(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    result = await db.execute(select(User).options(selectinload(User.hardware_tokens), selectinload(User.public_keys)))
    users = result.scalars().all()
    return [_build_admin_user_response(u) for u in users]


@router.patch("/users/{user_id}/quota", response_model=UserResponse)
async def update_user_quota(
    user_id: int,
    data: UserQuotaUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    result = await db.execute(
        select(User).options(selectinload(User.hardware_tokens), selectinload(User.public_keys)).where(User.id == user_id)
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    target.quota_bytes = data.quota_bytes
    await db.commit()
    await db.refresh(target)
    return _build_admin_user_response(target)


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    if user.id == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    await db.delete(target)
    await db.commit()
    return {"message": "User deleted"}


@router.get("/devices", response_model=list[DeviceResponse])
async def list_all_devices(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    result = await db.execute(select(Device).options(selectinload(Device.groups)).where(Device.deleted_at.is_(None)))
    devices = result.scalars().all()
    return [build_device_response(d, group_ids=[g.id for g in d.groups]) for d in devices]


@router.delete("/devices/{device_id}")
async def admin_delete_device(
    device_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    result = await db.execute(select(Device).where(Device.id == device_id, Device.deleted_at.is_(None)))
    device = result.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    device.deleted_at = utc_now()
    await db.commit()
    return {"message": "Device deleted"}


@router.get("/packs", response_model=list[PackResponse])
async def list_all_packs(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    result = await db.execute(select(Pack).options(selectinload(Pack.teams)))
    return result.scalars().all()


@router.delete("/packs/{pack_id}")
async def admin_delete_pack(
    pack_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    result = await db.execute(select(Pack).where(Pack.id == pack_id))
    pack = result.scalar_one_or_none()
    if not pack:
        raise HTTPException(status_code=404, detail="Pack not found")

    delete_pack_files(pack_id)
    await db.delete(pack)
    await db.commit()
    return {"message": "Pack deleted"}


@router.post("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)

    result = await db.execute(select(User).options(selectinload(User.hardware_tokens)).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    alphabet = string.ascii_letters + string.digits
    new_password = "".join(secrets.choice(alphabet) for _ in range(12))

    target.password = hash_password(new_password)
    target.password_change = utc_now()

    target.otp_enabled = False
    target.otp_secret = None
    target.hardware_tokens = []

    await db.commit()

    background_tasks.add_task(send_password_reset_email, target.email, new_password)

    return {"message": "User password reset successfully and MFA cleared"}


def _build_alert_stat_clauses(
    from_time: datetime | None,
    to_time: datetime | None,
    severity: list[str] | None,
    rule_type: list[str] | None,
    rule_id: list[str] | None,
    alert_resolution: list[str] | None,
) -> list:
    """Return a list of SQLAlchemy WHERE clauses shared by all alert-stat queries."""
    clauses: list = [Log.device_id.in_(select(Device.id).where(Device.deleted_at.is_(None)))]
    if from_time:
        clauses.append(Log.time >= ensure_utc(from_time).replace(tzinfo=None))
    if to_time:
        clauses.append(Log.time <= ensure_utc(to_time).replace(tzinfo=None))
    if severity:
        clauses.append(Log.severity.in_(severity))
    if rule_type:
        clauses.append(Log.rule_type.in_(rule_type))
    if rule_id:
        clauses.append(Log.rule_id.in_(rule_id))
    if alert_resolution:
        res_values = [r for r in alert_resolution if r != "none"]
        none_included = "none" in alert_resolution
        if res_values and none_included:
            clauses.append(
                or_(
                    Log.alert_resolution.in_(res_values),
                    Log.alert_resolution.is_(None),
                )
            )
        elif res_values:
            clauses.append(Log.alert_resolution.in_(res_values))
        elif none_included:
            clauses.append(Log.alert_resolution.is_(None))
    return clauses


@router.get("/stats/alerts", response_model=AdminAlertStatsResponse)
async def get_admin_alert_stats(
    from_time: datetime | None = None,
    to_time: datetime | None = None,
    severity: list[str] | None = Query(None),
    rule_type: list[str] | None = Query(None),
    rule_id: list[str] | None = Query(None),
    alert_resolution: list[str] | None = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)

    clauses = _build_alert_stat_clauses(from_time, to_time, severity, rule_type, rule_id, alert_resolution)

    # Severity distribution query
    query_sev = select(Log.severity, func.count(Log.id)).group_by(Log.severity)
    for clause in clauses:
        query_sev = query_sev.where(clause)
    res_sev = await db.execute(query_sev)
    severity_distribution = {
        row[0].value if hasattr(row[0], "value") else str(row[0]): row[1] for row in res_sev.all() if row[0] is not None
    }

    # Also handle None severity if any — skip when a severity filter is active
    # and does not include "unknown"
    include_unknown = not severity
    if severity and any(s.lower() == "unknown" for s in severity):
        include_unknown = True

    if include_unknown:
        none_clauses = [Log.severity.is_(None)]
        # Re-use all clauses except the severity-in filter
        for clause in clauses:
            col = getattr(clause, "left", None)
            if col is not None and hasattr(col, "key") and col.key == "severity":
                continue
            none_clauses.append(clause)

        res_sev_none = await db.execute(select(func.count(Log.id)).where(and_(*none_clauses)))
        none_count = res_sev_none.scalar() or 0
        if none_count > 0:
            severity_distribution["unknown"] = none_count

    # Rule distribution query
    query_rule = select(Log.rule_type, Log.rule_id, func.count(Log.id)).group_by(Log.rule_type, Log.rule_id)
    for clause in clauses:
        query_rule = query_rule.where(clause)
    res_rule = await db.execute(query_rule)
    rule_distribution = {}
    for r_type, r_id, count in res_rule.all():
        if r_id:
            key = f"{r_type or 'unknown'}::{r_id}"
        else:
            key = "unknown"
        rule_distribution[key] = rule_distribution.get(key, 0) + count

    # Resolution distribution query
    query_res = select(Log.alert_resolution, func.count(Log.id)).group_by(Log.alert_resolution)
    for clause in clauses:
        query_res = query_res.where(clause)
    res_res = await db.execute(query_res)
    resolution_distribution = {}
    for r, count in res_res.all():
        key = r or "none"
        resolution_distribution[key] = count

    # Rule type distribution query
    query_rt = select(Log.rule_type, func.count(Log.id)).group_by(Log.rule_type)
    for clause in clauses:
        query_rt = query_rt.where(clause)
    res_rt = await db.execute(query_rt)
    rule_type_distribution = {}
    for rt, count in res_rt.all():
        key = rt or "unknown"
        rule_type_distribution[key] = count

    return AdminAlertStatsResponse(
        severity_distribution=severity_distribution,
        resolution_distribution=resolution_distribution,
        rule_distribution=rule_distribution,
        rule_type_distribution=rule_type_distribution,
    )


@router.get("/stats/alerts/rule-ids", response_model=list[str])
async def get_admin_alert_rule_ids(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)
    result = await db.execute(
        select(Log.rule_id)
        .where(
            Log.rule_id.isnot(None),
            Log.device_id.in_(select(Device.id).where(Device.deleted_at.is_(None))),
        )
        .distinct()
        .order_by(Log.rule_id)
    )
    return [row[0] for row in result.all()]


class AdminRuleContentResponse(BaseModel):
    content: str


@router.get("/stats/alerts/rule-content", response_model=AdminRuleContentResponse)
async def get_admin_alert_rule_content(
    rule_type: str,
    rule_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)

    result = await db.execute(
        select(PackVersionRule.rule_content)
        .where(
            PackVersionRule.rule_type == rule_type,
            PackVersionRule.rule_id == rule_id,
        )
        .limit(1)
    )
    content = result.scalar_one_or_none()
    if not content:
        raise HTTPException(status_code=404, detail="Rule content not found")
    return AdminRuleContentResponse(content=content)


def _sort_filter_options(opts: set[str]) -> list[str]:
    known = sorted([o for o in opts if o != "unknown"])
    if "unknown" in opts:
        known.append("unknown")
    return known


@router.get("/stats/devices/options", response_model=AdminDeviceFilterOptionsResponse)
async def get_admin_device_filter_options(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)

    result = await db.execute(select(Device).where(Device.deleted_at.is_(None)))
    devices = result.scalars().all()

    agent_versions: set[str] = set()
    rustinel_versions: set[str] = set()
    os_list: set[str] = set()

    for d in devices:
        agent_ver = d.agent_version.strip() if d.agent_version and d.agent_version.strip() else "unknown"
        rustinel_ver = d.rustinel_version.strip() if d.rustinel_version and d.rustinel_version.strip() else "unknown"
        os_val = d.os.strip() if d.os and d.os.strip() else "unknown"

        agent_versions.add(agent_ver)
        rustinel_versions.add(rustinel_ver)
        os_list.add(os_val)

    return AdminDeviceFilterOptionsResponse(
        agent_versions=_sort_filter_options(agent_versions),
        rustinel_versions=_sort_filter_options(rustinel_versions),
        os_list=_sort_filter_options(os_list),
    )


@router.get("/stats/devices", response_model=AdminDeviceStatsResponse)
async def get_admin_device_stats(
    online_status: list[str] | None = Query(None),
    health_status: list[str] | None = Query(None),
    agent_version: list[str] | None = Query(None),
    rustinel_version: list[str] | None = Query(None),
    os: list[str] | None = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)

    result = await db.execute(select(Device).where(Device.deleted_at.is_(None)))
    devices = result.scalars().all()

    agent_distribution = {}
    rustinel_distribution = {}
    os_distribution = {}
    health_distribution = {}
    online_distribution = {}

    now_utc = datetime.now(UTC)
    ten_minutes_ago = now_utc - timedelta(minutes=10)

    for d in devices:
        is_online = False
        if d.last_seen:
            last_seen_val = d.last_seen
            if last_seen_val.tzinfo is None:
                last_seen_val = last_seen_val.replace(tzinfo=UTC)
            if last_seen_val >= ten_minutes_ago:
                is_online = True
        dev_online = "online" if is_online else "offline"

        if d.healthy is True:
            dev_health = "healthy"
        elif d.healthy is False:
            dev_health = "unhealthy"
        else:
            dev_health = "unknown"

        dev_agent = d.agent_version.strip() if (d.agent_version and d.agent_version.strip()) else "unknown"
        dev_rustinel = d.rustinel_version.strip() if (d.rustinel_version and d.rustinel_version.strip()) else "unknown"
        dev_os = d.os.strip() if (d.os and d.os.strip()) else "unknown"

        if online_status and dev_online not in online_status:
            continue
        if health_status and dev_health not in health_status:
            continue
        if agent_version and dev_agent not in agent_version:
            continue
        if rustinel_version and dev_rustinel not in rustinel_version:
            continue
        if os and dev_os not in os:
            continue

        agent_distribution[dev_agent] = agent_distribution.get(dev_agent, 0) + 1
        rustinel_distribution[dev_rustinel] = rustinel_distribution.get(dev_rustinel, 0) + 1
        os_distribution[dev_os] = os_distribution.get(dev_os, 0) + 1
        health_distribution[dev_health] = health_distribution.get(dev_health, 0) + 1
        online_distribution[dev_online] = online_distribution.get(dev_online, 0) + 1

    return AdminDeviceStatsResponse(
        agent_distribution=agent_distribution,
        rustinel_distribution=rustinel_distribution,
        os_distribution=os_distribution,
        health_distribution=health_distribution,
        online_distribution=online_distribution,
    )


class AdminBroadcastRequest(BaseModel):
    subject: str
    html_body: str
    email_type: Literal["downtime_maintenance", "news_updates"]


@router.post("/broadcast")
async def send_admin_broadcast(
    data: AdminBroadcastRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _require_admin(user)

    # Find the matching users based on subscription preference
    if data.email_type == "downtime_maintenance":
        query = select(User).where(User.notify_downtime_maintenance)
    elif data.email_type == "news_updates":
        query = select(User).where(User.notify_news_updates)
    else:
        raise HTTPException(status_code=400, detail="Invalid email type")

    result = await db.execute(query)
    recipient_users = result.scalars().all()

    now = utc_now()
    for i, u in enumerate(recipient_users):
        wave_index = i // 20
        scheduled_at = now + timedelta(minutes=wave_index)
        await send_email(
            to=u.email,
            subject=data.subject,
            html_body=data.html_body,
            email_type=data.email_type,
            scheduled_at=scheduled_at,
        )

    return {"message": f"Successfully queued broadcast to {len(recipient_users)} users."}
