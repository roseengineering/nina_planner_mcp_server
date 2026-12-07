"""Equipment and profile MCP tools: status, site, filters, safety and weather."""

import asyncio
import json
from collections.abc import Set as AbstractSet
from datetime import datetime
from typing import Any, cast

from .. import client
from ..app import mcp
from ..horizon import fetch_horizon
from ..models.observatory import ObservatoryEquipment
from ..models.profile import (
    EquipmentConfig,
    FilterInfo,
    ObservatoryProfile,
    OpticalTrainInfo,
    SiteLocationInfo,
)
from ..nina_utils import ascom_float, ascom_int, to_local_display, to_snake

#: Device connects are slow — a Seestar mount can take ~60 s — so they get their
#: own budget instead of the default per-request timeout.
CONNECT_TIMEOUT_S = 90.0


async def _connect_device(name: str, path: str) -> tuple[str, str | None]:
    """Connect one device; return its name and the failure text, if any."""
    try:
        await client.api_get(path + "/connect", timeout=CONNECT_TIMEOUT_S)
    except RuntimeError as exc:
        return name, str(exc)
    return name, None


def _convert_keys(d: Any) -> Any:
    if isinstance(d, dict):
        return {to_snake(k): _convert_keys(v) for k, v in d.items()}
    if isinstance(d, list):
        return [_convert_keys(v) for v in d]
    return d


def _convert_to_met(
    data: list[dict[str, Any]],
    since: int,
    name: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    timestamp = "timestamp"
    now = now or datetime.now().astimezone()
    # A naive `now` cannot take part in `ts - now` arithmetic against
    # offset-aware event timestamps (e.g. Z-suffix events), so tag it
    # host-local.
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.now().astimezone().tzinfo)
    tzinfo = now.tzinfo
    res = []
    dropped = 0
    for d in data:
        # A record without a usable timestamp cannot be sorted or placed in
        # the `since` window; drop it rather than crash the whole listing.
        value = d.get(name)
        if not isinstance(value, str) or not value:
            dropped += 1
            continue
        try:
            ts = datetime.fromisoformat(value)
        except ValueError:
            dropped += 1
            continue
        d = {k: v for k, v in d.items() if k != name}
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=tzinfo)
        d = _convert_keys(d)
        d[timestamp] = ts
        res.append(d)
    if dropped:
        client.log_payload(
            "_convert_to_met:",
            f"dropped {dropped} record(s) without a usable {name!r} timestamp",
        )
    data = sorted(res, key=lambda d: d[timestamp])
    res = []
    for d in data:
        ts = d[timestamp]
        # `now` is the host clock, so `since` is measured against local time;
        # the stamp is only re-rendered for display, never re-based.
        elapsed = (ts - now).total_seconds()
        if since + elapsed > 0:
            d[timestamp] = to_local_display(ts)
            res.append(d)
    return res


async def _get_site_equipment_status(
    profile: ObservatoryProfile,
) -> ObservatoryEquipment:
    from ..models.camera import CameraDevice
    from ..models.dome import DomeDevice
    from ..models.filter_wheel import FilterWheelDevice
    from ..models.flat_device import FlatDevice
    from ..models.focuser import FocuserDevice
    from ..models.guider import GuiderDevice
    from ..models.mount import MountDevice
    from ..models.rotator import RotatorDevice
    from ..models.safety_monitor import SafetyMonitorDevice
    from ..models.switch import Switch
    from ..models.weather import Weather

    raw = await client.api_get("/equipment/info")

    DEVICE_MAP = {
        "Mount": (MountDevice, "/equipment/mount"),
        "Camera": (CameraDevice, "/equipment/camera"),
        "Focuser": (FocuserDevice, "/equipment/focuser"),
        "Guider": (GuiderDevice, "/equipment/guider"),
        "SafetyMonitor": (SafetyMonitorDevice, "/equipment/safetymonitor"),
        "WeatherData": (Weather, "/equipment/weather"),
        "Dome": (DomeDevice, "/equipment/dome"),
        "FilterWheel": (FilterWheelDevice, "/equipment/filterwheel"),
        "FlatDevice": (FlatDevice, "/equipment/flatdevice"),
        "Rotator": (RotatorDevice, "/equipment/rotator"),
        "Switch": (Switch, "/equipment/switch"),
    }

    EXISTS = {
        "Mount": profile.equipment.has_mount,
        "Camera": profile.equipment.has_camera,
        "Focuser": profile.equipment.has_focuser,
        "FilterWheel": profile.equipment.has_filter_wheel,
        "FlatDevice": profile.equipment.has_flat_device,
        "Guider": profile.equipment.has_guider,
        "Rotator": profile.equipment.has_rotator,
        "Dome": profile.equipment.has_dome,
        "WeatherData": profile.equipment.has_weather,
        "SafetyMonitor": profile.equipment.has_safety_monitor,
        "Switch": profile.equipment.has_switch,
    }

    devices_connecting: list[str] = []

    # A Seestar can take ~60 s to bring a device up, so connects get their own
    # budget and run concurrently: in sequence, six devices would multiply the
    # one slow connect by the size of the rig.
    pending = [
        (key, path)
        for key, (_, path) in DEVICE_MAP.items()
        if EXISTS[key] and raw.get(key) and not raw.get(key, {}).get("Connected")
    ]
    if pending:
        connect_results = await asyncio.gather(
            *(_connect_device(key, path) for key, path in pending)
        )
        failures = {key: error for key, error in connect_results if error}
        # ``raw`` predates the connects; re-read so the returned data reflects
        # what is actually connected now, not the pre-connect snapshot.
        refreshed = await client.api_get("/equipment/info")
        if refreshed:
            raw = refreshed
        devices_connecting = [
            key for key, _ in pending if not raw.get(key, {}).get("Connected")
        ]
    else:
        failures = {}

    if devices_connecting:
        details = "; ".join(
            f"{key}: {failures[key]}" if key in failures else key
            for key in devices_connecting
        )
        raise RuntimeError(
            f"Equipment still disconnected after a {CONNECT_TIMEOUT_S:g}s "
            f"connect attempt: {details}. N.I.N.A. may still be bringing the "
            "device up; retry shortly."
        )

    def _build(data: dict, model_cls: type) -> Any:
        if not data:
            return None
        connected = data.get("Connected", data.get("connected", False))
        name = data.get("Name") or data.get("name") or data.get("DisplayName")
        if not connected and not name:
            return None
        converted = _convert_keys(data)
        converted.setdefault("name", "")
        converted.setdefault("description", "")
        return model_cls(**converted)  # type: ignore[return-value]

    return ObservatoryEquipment(
        mount=_build(raw.get("Mount", {}), MountDevice),
        camera=_build(raw.get("Camera", {}), CameraDevice),
        focuser=_build(raw.get("Focuser", {}), FocuserDevice),
        guider=_build(raw.get("Guider", {}), GuiderDevice),
        safety_monitor=_build(raw.get("SafetyMonitor", {}), SafetyMonitorDevice),
        weather=_build(raw.get("WeatherData", {}), Weather),
        dome=_build(raw.get("Dome", {}), DomeDevice),
        filter_wheel=_build(raw.get("FilterWheel", {}), FilterWheelDevice),
        flat_device=_build(raw.get("FlatDevice", {}), FlatDevice),
        rotator=_build(raw.get("Rotator", {}), RotatorDevice),
        switch=_build(raw.get("Switch", {}), Switch),
    )


@mcp.tool()
async def get_site_equipment_status() -> ObservatoryEquipment:
    """Returns the current connection, operating state, measurements, and capabilities of active observatory equipment, including weather and safety-monitor status (whether the enclosure is open and it is safe to unpark) and the mount's `can_park` / `can_find_home` capabilities. Use it for live operational and safety checks. Auto-connects any device that is present but disconnected — all pending devices at once, waiting up to 90 s each — and returns the refreshed state; it errors only if a device is still disconnected afterwards, naming it and the reason. This is N.I.N.A. API state only — the nina-notify wake pipeline (pin target, event-socket health) is `nina_notify_check`, a different tool."""
    profile = await get_site_profile()
    equipment = await _get_site_equipment_status(profile)
    client.log_payload("Equipment:", equipment.model_dump_json(indent=2))
    return cast(ObservatoryEquipment, equipment)


@mcp.tool()
async def get_site_profile() -> ObservatoryProfile:
    """Returns the active NINA observatory profile and static configuration, including site location, optics, camera geometry, filters, plate solvers, image-save path, the raw N.I.N.A. dark/bias/flat file-pattern strings, and the profile's custom horizon (`horizon`: `file_path`, `is_custom`, and `points` as sorted [azimuth, altitude] degree pairs — `is_custom: false` means the flat 0° default). `image_save_path` is the raw Windows path from the profile; `local_image_save_path` is the derived path usable on this host (drive letter mapped through NINA_DRIVE_MOUNT, default `/mnt/<drive>`, on Linux/WSL; unchanged on Windows) and is the one to use for local file access. Use `get_site_equipment_status` for live equipment state. This tool is read-only and takes no action."""
    raw = await client.api_get("/profile/show?active=true")

    astrometry = raw.get("AstrometrySettings", {})
    telescope = raw.get("TelescopeSettings", {})
    camera = raw.get("CameraSettings", {})
    filter_wheel = raw.get("FilterWheelSettings", {})
    image_file = raw.get("ImageFileSettings", {})
    plate_solve = raw.get("PlateSolveSettings", {})
    framing = raw.get("FramingAssistantSettings", {})
    guider = raw.get("GuiderSettings", {})
    rotator = raw.get("RotatorSettings", {})
    dome = raw.get("DomeSettings", {})
    weather = raw.get("WeatherDataSettings", {})
    safety = raw.get("SafetyMonitorSettings", {})
    focuser = raw.get("FocuserSettings", {})
    switch = raw.get("SwitchSettings", {})
    # The flat panel / motorized cover lives in its own profile section
    # (Id is "No_Device" when none is configured — _exists skips that), so
    # the profile can say a cover exists even though only /equipment/info
    # reports whether it can actually open and close.
    flat_device = raw.get("FlatDeviceSettings", {})
    pixel_size = ascom_float(camera.get("PixelSize")) or 0
    gain = ascom_int(camera.get("Gain")) or 0
    camera_xsize = framing.get("CameraWidth", 0)
    camera_ysize = framing.get("CameraHeight", 0)

    site = SiteLocationInfo(
        latitude_deg=float(astrometry.get("Latitude", 0)),
        longitude_deg=float(astrometry.get("Longitude", 0)),
        elevation_m=float(astrometry.get("Elevation", 0)),
    )

    optics = OpticalTrainInfo(
        telescope_name=telescope.get("Name", ""),
        focal_length_mm=telescope.get("FocalLength"),
        focal_ratio=float(telescope.get("FocalRatio", 0)),
        pixel_size_microns=pixel_size,
        default_gain=gain,
        camera_xsize_px=camera_xsize,
        camera_ysize_px=camera_ysize,
    )

    filters: list[FilterInfo] = []
    for f in filter_wheel.get("FilterWheelFilters", []):
        if not isinstance(f, dict) or not f.get("Name"):
            continue
        name = f["Name"]
        try:
            position = ascom_int(f.get("Position"))
        except (TypeError, ValueError):
            position = None
        if position is None:
            # No safe default for a physical wheel slot: drop the filter so a
            # plan referencing it fails validate_filters by name, instead of
            # driving the wheel to a bogus slot mid-sequence.
            client.log_payload(
                "get_site_profile: skipping filter",
                f"{name!r}: Position missing or not a number: {f.get('Position')!r}",
            )
            continue
        try:
            focus_offset = ascom_int(f.get("FocusOffset"))
        except (TypeError, ValueError):
            # Metadata, not an instruction: keep the filter with no offset.
            focus_offset = None
        filters.append(
            FilterInfo(name=name, position=position, focus_offset=focus_offset)
        )

    def _exists(
        section: dict, field: str, skip: AbstractSet[str] = frozenset({"No_Device"})
    ) -> bool:
        value = section.get(field)
        return value is not None and value not in skip and value != ""

    equipment = EquipmentConfig(
        has_mount=_exists(telescope, "MountName") or _exists(telescope, "Name"),
        has_guider=_exists(guider, "GuiderName", {"No_Guider", "No_Device"}),
        has_camera=_exists(camera, "Id"),
        has_focuser=_exists(focuser, "Id"),
        has_filter_wheel=_exists(filter_wheel, "Id"),
        has_flat_device=_exists(flat_device, "Id"),
        has_rotator=_exists(rotator, "Id"),
        has_dome=_exists(dome, "Id"),
        has_weather=_exists(weather, "Id"),
        has_safety_monitor=_exists(safety, "Id"),
        has_switch=_exists(switch, "Id"),
    )

    profile = ObservatoryProfile(
        profile_name=raw.get("Name", ""),
        profile_id=raw.get("Id", ""),
        description=raw.get("Description") or None,
        site=site,
        optics=optics,
        filters=filters,
        plate_solver=plate_solve.get("PlateSolverType"),
        blind_plate_solver=plate_solve.get("BlindSolverType"),
        guider_name=guider.get("GuiderName"),
        image_save_path=image_file.get("FilePath", ""),
        file_pattern=image_file.get("FilePattern"),
        file_pattern_dark=image_file.get("FilePatternDARK"),
        file_pattern_bias=image_file.get("FilePatternBIAS"),
        file_pattern_flat=image_file.get("FilePatternFLAT"),
        equipment=equipment,
        # Second API call, best effort: fetch_horizon degrades to the flat
        # default when the endpoint is absent.
        horizon=await fetch_horizon(str(astrometry.get("HorizonFilePath") or "")),
    )
    client.log_payload("Profile:", profile.model_dump_json(indent=2))
    return profile


@mcp.tool()
async def get_events(since: int = 300) -> Any:
    """Returns recent timestamped NINA observatory events and their event-specific details from the last `since` seconds. Use it to reconstruct sequence, equipment, safety, imaging, and error activity. This tool is read-only; use get_site_equipment_status and get_sequence_state for current status."""
    res = await client.api_get("/event-history")
    res = _convert_to_met(res, since=since, name="Time")
    client.log_payload("Events:", json.dumps(res, indent=2))
    return res


@mcp.tool()
async def get_logs(since: int = 300) -> Any:
    """Returns recent NINA application log entries, including informational messages, warnings, and errors with source and timestamp details from the last `since` seconds. Use it to diagnose sequence failures, equipment communication problems, and unexpected behavior. This tool is read-only and takes no action."""
    res = await client.api_get("/application/logs?lineCount=1000")
    res = _convert_to_met(res, since=since, name="Timestamp")
    for d in res:
        for key in ("line", "member", "source"):
            d.pop(key, None)
    client.log_payload("Logs:", json.dumps(res, indent=2))
    return res
