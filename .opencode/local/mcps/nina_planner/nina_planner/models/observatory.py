"""Aggregate model of every device N.I.N.A. reports for the rig."""

from __future__ import annotations

from pydantic import BaseModel, Field

from .camera import CameraDevice
from .dome import DomeDevice
from .filter_wheel import FilterWheelDevice
from .flat_device import FlatDevice
from .focuser import FocuserDevice
from .guider import GuiderDevice
from .mount import MountDevice
from .rotator import RotatorDevice
from .safety_monitor import SafetyMonitorDevice
from .switch import Switch
from .weather import Weather


class ObservatoryEquipment(BaseModel):
    """The rig's devices as returned by ``GET /equipment/info``.

    A missing or empty section is ``None``; a reported device is modelled even
    when disconnected, with ``connected=False``. A ``None`` slot normally means
    N.I.N.A. did not report that device. When a ``warnings`` entry names the
    device, its reported section could not be modelled and its state is unknown;
    do not read that ``None`` as absent. If ``error`` is set, every device slot
    is ``None`` and connectivity is unknown and unsafe to assume.
    """

    mount: MountDevice | None = None
    camera: CameraDevice | None = None
    focuser: FocuserDevice | None = None
    guider: GuiderDevice | None = None
    filter_wheel: FilterWheelDevice | None = None
    flat_device: FlatDevice | None = None
    rotator: RotatorDevice | None = None
    dome: DomeDevice | None = None
    weather: Weather | None = None
    safety_monitor: SafetyMonitorDevice | None = None
    switch: Switch | None = None
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)
