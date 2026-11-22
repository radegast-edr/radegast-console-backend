from datetime import datetime
from types import MappingProxyType
from typing import TypeVar

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import DeviceGroup, Team, User
from app.models.associations import device_group_devices
from app.models.log import Log, LogSeen, LogSeverity
from app.utils import ensure_utc

SEVERITY_TO_INT: MappingProxyType[LogSeverity, int] = MappingProxyType(
    {
        LogSeverity.informational: 1,
        LogSeverity.low: 2,
        LogSeverity.medium: 3,
        LogSeverity.high: 4,
        LogSeverity.critical: 5,
    }
)

T = TypeVar("T")


def is_sufficient_severity(alert_severity: LogSeverity | None, user_level: LogSeverity) -> bool:
    if alert_severity is None:
        return True  # Always include logs that are missing severity
    alert_val = SEVERITY_TO_INT[alert_severity]
    user_val = SEVERITY_TO_INT[user_level]
    return alert_val >= user_val


async def get_visible_device_ids(user: User, db: AsyncSession) -> set[int]:
    result = await db.execute(
        select(Team)
        .options(selectinload(Team.groups).selectinload(DeviceGroup.devices))
        .where(Team.users.any(User.id == user.id), Team.permission_logs == "read")
    )
    teams = result.scalars().all()

    visible_device_ids = set()
    for team in teams:
        for group in team.groups:
            for device in group.devices:
                if device.deleted_at is None:
                    visible_device_ids.add(device.id)
    return visible_device_ids


def filter_logs(
    query: Select[T],
    from_time: datetime | None,
    to_time: datetime | None,
    min_level: LogSeverity | None,
    user: User,
    device_ids: list[int] | None = None,
    group_ids: list[int] | None = None,
    severities: list[LogSeverity] | None = None,
    rule_ids: list[str] | None = None,
    states: list[str] | None = None,
) -> Select[T]:
    if from_time:
        query = query.where(Log.time >= ensure_utc(from_time).replace(tzinfo=None))
    if to_time:
        query = query.where(Log.time <= ensure_utc(to_time).replace(tzinfo=None))

    if severities:
        query = query.where(Log.severity.in_(severities))
    else:
        if not min_level:
            min_level = user.notification_level
        sufficient_severities: list[LogSeverity | None] = [None]  # Always include alerts that are missing severity
        sufficient_severities.extend(severity for severity in LogSeverity if is_sufficient_severity(severity, min_level))
        query = query.where(or_(Log.severity.is_(None), Log.severity.in_(sufficient_severities)))

    if device_ids:
        query = query.where(Log.device_id.in_(device_ids))

    if group_ids:
        group_subq = select(device_group_devices.c.device_id).where(device_group_devices.c.device_group_id.in_(group_ids))
        query = query.where(Log.device_id.in_(group_subq))

    if rule_ids:
        query = query.where(Log.rule_id.in_(rule_ids))

    if states:
        clauses = []
        for state in states:
            s = state.lower()
            if s == "excluded":
                clauses.append(Log.excluded_by.is_not(None))
            elif s == "tp":
                clauses.append(Log.alert_resolution == "true_positive")
            elif s == "fp":
                clauses.append(Log.alert_resolution == "false_positive")
            elif s == "read":
                if user.extended_edr_enabled:
                    clauses.append(Log.alert_resolution == "read")
                else:
                    seen_subq = select(LogSeen.log_id).where(LogSeen.user_id == user.id, LogSeen.log_id == Log.id).exists()
                    clauses.append(or_(Log.alert_resolution == "read", seen_subq))
            elif s == "new":
                if user.extended_edr_enabled:
                    clauses.append(or_(Log.alert_resolution.is_(None), Log.alert_resolution == "none"))
                else:
                    seen_subq = select(LogSeen.log_id).where(LogSeen.user_id == user.id, LogSeen.log_id == Log.id).exists()
                    clauses.append(and_(or_(Log.alert_resolution.is_(None), Log.alert_resolution == "none"), ~seen_subq))
        if clauses:
            query = query.where(or_(*clauses))

    return query
