"""Result models for explicit N.I.N.A. equipment connection attempts."""

from pydantic import BaseModel, Field


class DeviceConnectResult(BaseModel):
    """Connection outcome and verification state for one reported device."""

    device: str
    path: str
    attempted: bool
    success: bool
    connected: bool | None
    error: str | None = None
    note: str | None = None


class ConnectEquipmentResult(BaseModel):
    """Per-device outcomes and aggregate status for an equipment connect batch."""

    results: list[DeviceConnectResult]
    attempted: list[str]
    succeeded: list[str]
    failed: list[str]
    already_connected: list[str]
    not_reported: list[str]
    all_connected: bool
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)
