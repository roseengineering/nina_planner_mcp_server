"""Equipment and profile MCP tools: status, site, filters, safety and weather."""

import asyncio
import json
from collections.abc import Set as AbstractSet
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from .. import client
from ..app import mcp
from ..horizon import fetch_horizon
from ..models.connect import ConnectEquipmentResult, DeviceConnectResult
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


def _is_connected(value: Any) -> bool:
    """Interpret a reported flag; numbers other than 0/1 are unknown and disconnected."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return False


async def _connect_device(name: str, path: str) -> tuple[str, str | None]:
    """Connect one device; return its name and the failure text, if any."""
    try:
        await client.api_get(path + "/connect", timeout=CONNECT_TIMEOUT_S)
    except Exception as exc:
        return name, str(exc)
    return name, None


def _device_map() -> dict[str, tuple[type[BaseModel], str, str]]:
    """Return the ordered device map, importing models only when needed."""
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

    return {
        "Mount": (MountDevice, "/equipment/mount", "mount"),
        "Camera": (CameraDevice, "/equipment/camera", "camera"),
        "Focuser": (FocuserDevice, "/equipment/focuser", "focuser"),
        "Guider": (GuiderDevice, "/equipment/guider", "guider"),
        "SafetyMonitor": (
            SafetyMonitorDevice,
            "/equipment/safetymonitor",
            "safety_monitor",
        ),
        "WeatherData": (Weather, "/equipment/weather", "weather"),
        "Dome": (DomeDevice, "/equipment/dome", "dome"),
        "FilterWheel": (FilterWheelDevice, "/equipment/filterwheel", "filter_wheel"),
        "FlatDevice": (FlatDevice, "/equipment/flatdevice", "flat_device"),
        "Rotator": (RotatorDevice, "/equipment/rotator", "rotator"),
        "Switch": (Switch, "/equipment/switch", "switch"),
    }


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


async def _get_site_equipment_status() -> ObservatoryEquipment:
    """Read the reported equipment without connecting devices."""
    try:
        raw = await client.api_get("/equipment/info")
    except Exception as exc:
        return ObservatoryEquipment(error=f"cannot read /equipment/info: {exc}")

    if not isinstance(raw, dict):
        return ObservatoryEquipment(
            error="cannot read /equipment/info: response was not an object"
        )

    devices: dict[str, Any] = {}
    warnings: list[str] = []
    for key, (model_cls, _, slot) in _device_map().items():
        data = raw.get(key)
        if not data:
            devices[slot] = None
            continue
        try:
            converted = _convert_keys(data)
            converted["connected"] = _is_connected(
                data.get("Connected", data.get("connected", False))
            )
            converted["name"] = (
                data.get("Name") or data.get("name") or data.get("DisplayName") or ""
            )
            converted.setdefault("description", "")
            devices[slot] = model_cls(**converted)
        except Exception as exc:
            devices[slot] = None
            warnings.append(f"{key}: {exc}")

    return ObservatoryEquipment(**devices, warnings=warnings)


@mcp.tool()
async def get_site_equipment_status() -> ObservatoryEquipment:
    """Read current N.I.N.A. equipment state without mutating hardware.

    This read-only tool never connects devices and never raises. Every reported
    device has a real ``connected`` boolean; a ``None`` slot normally means
    N.I.N.A. did not report that device. When a ``warnings`` entry names it,
    the reported section could not be modelled and its state is unknown; do not
    read ``None`` as absent. Unknown ``Connected`` values are treated as
    disconnected. If ``error`` is set, all slots are ``None`` and the state is
    unknown and unsafe to assume. Use ``connect_equipment`` for the explicit
    connection step. This reports N.I.N.A. API state only;
    ``nina_notify_check`` is the separate notifier probe.
    """
    equipment = await _get_site_equipment_status()
    client.log_payload("Equipment:", equipment.model_dump_json(indent=2))
    return equipment


@mcp.tool()
async def connect_equipment() -> ConnectEquipmentResult:
    """Connect reported but disconnected equipment concurrently.

    This mutating tool gives each device a 90 s connect budget and returns
    per-device failures instead of raising them. It does not unpark, open the
    enclosure, expose, or start imaging, so it is safe with the enclosure
    closed. Call ``get_site_equipment_status`` afterwards to read device state
    and safety.
    """
    device_map = _device_map()
    try:
        raw = await client.api_get("/equipment/info")
    except Exception as exc:
        return ConnectEquipmentResult(
            results=[],
            attempted=[],
            succeeded=[],
            failed=[],
            already_connected=[],
            not_reported=[],
            all_connected=False,
            error=f"cannot read /equipment/info: {exc}",
        )

    if not isinstance(raw, dict):
        return ConnectEquipmentResult(
            results=[],
            attempted=[],
            succeeded=[],
            failed=[],
            already_connected=[],
            not_reported=[],
            all_connected=False,
            error="cannot read /equipment/info: response was not an object",
        )

    not_reported: list[str] = []
    already_connected: list[str] = []
    candidates: list[tuple[str, str]] = []
    for key, (_, path, _) in device_map.items():
        data = raw.get(key)
        if not data:
            not_reported.append(key)
        elif isinstance(data, dict) and _is_connected(
            data.get("Connected", data.get("connected", False))
        ):
            already_connected.append(key)
        else:
            candidates.append((key, path))

    call_errors: dict[str, str | None] = {}
    if candidates:
        gathered = await asyncio.gather(
            *(_connect_device(key, path) for key, path in candidates),
            return_exceptions=True,
        )
        for (key, _), outcome in zip(candidates, gathered, strict=True):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                call_errors[key] = str(outcome)
            else:
                _, call_errors[key] = outcome

    refreshed: dict[str, Any] | None = None
    warnings: list[str] = []
    refresh_error: str | None = None
    if candidates:
        try:
            refresh_payload = await client.api_get("/equipment/info")
            if not isinstance(refresh_payload, dict):
                raise ValueError("response was not an object")
            refreshed = refresh_payload
        except Exception as exc:
            refresh_error = str(exc)
            warnings.append(
                f"cannot refresh /equipment/info after connect attempts: {exc}"
            )

    results: list[DeviceConnectResult] = []
    attempted = [key for key, _ in candidates]
    for key, (_model_cls, path, _slot) in device_map.items():
        data = raw.get(key)
        if not data:
            continue
        if key in already_connected:
            results.append(
                DeviceConnectResult(
                    device=key,
                    path=path,
                    attempted=False,
                    success=True,
                    connected=True,
                    note="already connected",
                )
            )
            continue

        connect_error = call_errors.get(key)
        call_succeeded = connect_error is None
        if refreshed is None:
            results.append(
                DeviceConnectResult(
                    device=key,
                    path=path,
                    attempted=True,
                    success=call_succeeded,
                    connected=None,
                    error=(f"{key}: {connect_error}" if connect_error else None),
                    note=(
                        "connection state unverified because the "
                        f"/equipment/info refresh failed: {refresh_error}"
                    ),
                )
            )
            continue

        refreshed_data = refreshed.get(key)
        connected = (
            isinstance(refreshed_data, dict)
            and bool(refreshed_data)
            and _is_connected(
                refreshed_data.get("Connected", refreshed_data.get("connected", False))
            )
        )
        if connected:
            results.append(
                DeviceConnectResult(
                    device=key,
                    path=path,
                    attempted=True,
                    success=True,
                    connected=True,
                    error=f"{key}: {connect_error}" if connect_error else None,
                )
            )
        elif call_succeeded:
            results.append(
                DeviceConnectResult(
                    device=key,
                    path=path,
                    attempted=True,
                    success=False,
                    connected=False,
                    error=(
                        f"{key} is still disconnected after the "
                        f"{CONNECT_TIMEOUT_S:g} s connect budget."
                    ),
                )
            )
        else:
            results.append(
                DeviceConnectResult(
                    device=key,
                    path=path,
                    attempted=True,
                    success=False,
                    connected=False,
                    error=f"{key}: {connect_error}",
                )
            )

    succeeded = [result.device for result in results if result.success]
    failed = [result.device for result in results if not result.success]
    result = ConnectEquipmentResult(
        results=results,
        attempted=attempted,
        succeeded=succeeded,
        failed=failed,
        already_connected=already_connected,
        not_reported=not_reported,
        all_connected=all(item.connected is True for item in results),
        warnings=warnings,
    )
    client.log_payload("Connect:", result.model_dump_json(indent=2))
    return result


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
