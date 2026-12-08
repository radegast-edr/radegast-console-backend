from datetime import datetime

from pydantic import BaseModel

from app.schemas.team import DeviceGroupResponse


class DeviceCreate(BaseModel):
    name: str
    group_id: int


class DeviceResponse(BaseModel):
    id: int
    name: str
    signature_public_key: str | None
    encryption_public_key: str | None = None
    last_seen: datetime | None = None
    healthy: bool | None = None
    agent_version: str | None = None
    rustinel_version: str | None = None
    os: str | None = None
    total_space_used: int = 0
    effective_quota_bytes: int | None = None
    group_ids: list[int] = []

    model_config = {"from_attributes": True}


class DeviceDetailResponse(BaseModel):
    id: int
    name: str
    signature_public_key: str | None
    encryption_public_key: str | None = None
    last_seen: datetime | None = None
    healthy: bool | None = None
    agent_version: str | None = None
    rustinel_version: str | None = None
    os: str | None = None
    total_space_used: int = 0
    effective_quota_bytes: int | None = None
    group_ids: list[int] = []
    groups: list[DeviceGroupResponse]

    model_config = {"from_attributes": True}


class DeviceCreateResponse(BaseModel):
    id: int
    name: str
    token: str


class DeviceLogin(BaseModel):
    token: str


class DeviceRename(BaseModel):
    name: str


class DeviceSetSigningKey(BaseModel):
    signature_public_key: str


class DeviceSetEncryptionKey(BaseModel):
    encryption_public_key: str


class DeviceHealthReport(BaseModel):
    healthy: bool | None = None
