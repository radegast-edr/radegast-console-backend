from sqlalchemy import BigInteger, Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.associations import device_group_devices, team_device_groups


class DeviceGroup(Base):
    __tablename__ = "device_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    private_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    public_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    private_key_needs_refresh: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    response_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    response_min_severity: Mapped[str] = mapped_column(String(50), default="critical", server_default="critical")
    total_space_used: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    quota_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    device_quota_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)

    devices = relationship("Device", secondary=device_group_devices, back_populates="groups")
    teams = relationship("Team", secondary=team_device_groups, back_populates="groups")
    packs = relationship("PackEnabled", back_populates="device_group", cascade="all, delete-orphan")
    exclusions = relationship("Exclusion", back_populates="device_group", cascade="all, delete-orphan")
    prevention_allowlists = relationship("PreventionAllowlist", back_populates="device_group", cascade="all, delete-orphan")
