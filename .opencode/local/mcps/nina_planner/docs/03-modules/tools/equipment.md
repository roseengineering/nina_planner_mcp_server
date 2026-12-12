# Equipment, Profile & Telemetry Tools (`nina_planner/tools/equipment.py`)

[⬆️ Up to Atlas Index](../../README.md) · [⬆️ Tools Package](./README.md) · [⬅️ Lifecycle Tools (`lifecycle.py`)](./lifecycle.md) · [➡️ Sequence Tools (`sequence.py`)](./sequence.md) · [➡️ Sky Tools (`sky.py`)](./sky.md) · [➡️ Plan Tools (`plans.py`)](./plans.md)

---

## 1. Module Overview

> **Source line references:** Equipment implementation offsets below are approximate during concurrent source updates; symbols and contracts are authoritative.

- **File Path:** `.opencode/local/mcps/nina_planner/nina_planner/tools/equipment.py`
- **Line Count:** Approximate during concurrent source updates
- **Module Docstring (`line 1`):** `"""Equipment and profile MCP tools: status, site, filters, safety and weather."""`
- **Architectural Layer:** MCP Tool Layer & Shared Internal Equipment/Profile Service
- **Purpose:** Provides five `@mcp.tool()` endpoints (`get_site_equipment_status`, `connect_equipment`, `get_site_profile`, `get_events`, `get_logs`) and shared helpers that inspect live observatory hardware state, explicitly connect reported devices, read static N.I.N.A. profile and custom horizon configuration, and retrieve time-filtered event history and application logs.
- **Dual Role (MCP Tools + Internal Service):** Beyond serving direct MCP tool calls, `equipment.py` is imported as `equipment_tools` by `nina_planner/tools/sequence.py`, `nina_planner/tools/sky.py`, `nina_planner/tools/plans.py`, and `nina_planner/metadata.py` whenever those modules need the active `ObservatoryProfile` (`get_site_profile()`) or the pure live `ObservatoryEquipment` snapshot (`_get_site_equipment_status()`).
- **Inbound Callers:**
  - `nina_planner/server.py` imports `connect_equipment`, `get_events`, `get_logs`, `get_site_equipment_status`, and `get_site_profile` (source offsets approximate)
  - `nina_planner/metadata.py:9, 18` (`from .tools import equipment as equipment_tools` -> `await equipment_tools.get_site_profile()`)
  - `nina_planner/tools/sequence.py` (`from . import equipment as equipment_tools` -> `get_site_profile()`, `_get_site_equipment_status()`)
  - `nina_planner/tools/sky.py:25, 180, 797, 828` (`from . import equipment as equipment_tools` -> `get_site_profile()`)
  - `nina_planner/tools/plans.py:31, 170` (`from . import equipment as equipment_tools` -> `get_site_profile()`)
  - Test suites (`tests/test_server.py`, `tests/test_horizon.py`, `tests/test_live.py`, etc.)
- **Outbound Imports:**
  - **Top-Level Stdlib (`lines 3-6`):**
    - `import json` (`line 3`)
    - `from collections.abc import Set as AbstractSet` (`line 4`)
    - `from datetime import datetime` (`line 5`)
    - `from typing import Any, cast` (`line 6`)
  - **Top-Level Internal (`lines 8-19`):**
    - `from .. import client` (`line 8`)
    - `from ..app import mcp` (`line 9`)
    - `from ..horizon import fetch_horizon` (`line 10`)
    - `from ..models.observatory import ObservatoryEquipment` (`line 11`)
    - `from ..models.profile import EquipmentConfig, FilterInfo, ObservatoryProfile, OpticalTrainInfo, SiteLocationInfo` (`lines 12-18`)
    - `from ..nina_utils import ascom_float, ascom_int, to_local_display, to_snake` (`line 19`)
  - **Function-Scoped Internal Imports (`lines 85-95` inside `_get_site_equipment_status`):**
    - `from ..models.camera import CameraDevice` (`line 85`)
    - `from ..models.dome import DomeDevice` (`line 86`)
    - `from ..models.filter_wheel import FilterWheelDevice` (`line 87`)
    - `from ..models.flat_device import FlatDevice` (`line 88`)
    - `from ..models.focuser import FocuserDevice` (`line 89`)
    - `from ..models.guider import GuiderDevice` (`line 90`)
    - `from ..models.mount import MountDevice` (`line 91`)
    - `from ..models.rotator import RotatorDevice` (`line 92`)
    - `from ..models.safety_monitor import SafetyMonitorDevice` (`line 93`)
    - `from ..models.switch import Switch` (`line 94`)
    - `from ..models.weather import Weather` (`line 95`)
- **Module-Level Constants:** `CONNECT_TIMEOUT_S = 90.0` for each explicit device connection.

---

## 2. Function & Method Reference

### 2.1 `_convert_keys` (`nina_planner/tools/equipment.py:22-27`)

#### 1. Purpose & Architectural Role
Recursively converts all dictionary keys in a nested JSON-like data structure (`dict`, `list`, or primitive) from N.I.N.A.'s PascalCase / camelCase convention into `snake_case` using `nina_utils.to_snake`. Used by `_convert_to_met` (`line 61`) and `_get_site_equipment_status._build` (`line 150`) before instantiating Pydantic device models or returning event/log records.

#### 2. Signature, Decorators & Inputs
```python
def _convert_keys(d: Any) -> Any:
```
- **Decorators:** None (private synchronous helper).
- **Inputs:**
  - `d: Any` — Arbitrary JSON-deserialized value (`dict`, `list`, `str`, `int`, `float`, `bool`, or `None`).

#### 3. Outputs & Return Semantics
- **Returns:** `Any` — A new `dict` (with `to_snake(k)` keys and recursively converted values) if `d` is a `dict`, a new `list` (with recursively converted elements) if `d` is a `list`, or `d` unchanged for any other type.

#### 4. Step-by-Step Internal Logic
1. **Lines 23–24:** If `isinstance(d, dict)`, returns `{to_snake(k): _convert_keys(v) for k, v in d.items()}`.
2. **Lines 25–26:** If `isinstance(d, list)`, returns `[_convert_keys(v) for v in d]`.
3. **Line 27:** Otherwise returns `d` verbatim.

#### 5. Side Effects & I/O
- Pure function; does not mutate the input `d`.

#### 6. Error Handling & Edge Cases
- Assumes dictionary keys `k` are `str` (standard for JSON payloads from `client.api_get`).
- If two distinct keys in the same `dict` normalize to the same `snake_case` string, the later key in iteration order overwrites the earlier one.

#### 7. Complexity & Risk Notes
- **Time & Space Complexity:** $O(N)$ where $N$ is the total number of nodes and keys in the nested data structure; recursion depth equals JSON nesting depth.

---

### 2.2 `_convert_to_met` (`nina_planner/tools/equipment.py:30-79`)

#### 1. Purpose & Architectural Role
Normalizes, filters, and sorts raw event-history or application-log lists returned by N.I.N.A. (`get_events` at `line 296`, `get_logs` at `line 305`). Extracts each record's ISO-8601 timestamp field (`name="Time"` for events, `name="Timestamp"` for logs), drops malformed records with a diagnostic log, converts all keys to `snake_case`, sorts records chronologically ascending, filters to records within the last `since` seconds relative to `now` (`since + (ts - now).total_seconds() > 0`), and formats each surviving `"timestamp"` in host-local ISO-8601 with UTC offset via `to_local_display(ts)`.

#### 2. Signature, Decorators & Inputs
```python
def _convert_to_met(
    data: list[dict[str, Any]],
    since: int,
    name: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
```
- **Decorators:** None (private synchronous helper).
- **Inputs:**
  - `data: list[dict[str, Any]]` — Raw list of event or log dictionaries from N.I.N.A.
  - `since: int` — Lookback window in seconds prior to `now` (records with `ts > now - since` are kept, as well as any record with `ts >= now`).
  - `name: str` — Source dictionary key holding the ISO-8601 timestamp string (`"Time"` for `/event-history`, `"Timestamp"` for `/application/logs`).
  - `now: datetime | None = None` — Optional reference timestamp (used by unit tests); defaults to `datetime.now().astimezone()` (`line 37`).

#### 3. Outputs & Return Semantics
- **Returns:** `list[dict[str, Any]]` — Chronologically sorted list of `snake_case` dictionaries whose timestamp falls within `since` seconds of `now`, with the original `name` key removed and replaced by `"timestamp": "<YYYY-MM-DDTHH:MM:SS±HH:MM>"`.

#### 4. Step-by-Step Internal Logic
1. **Lines 36–43:** Sets `timestamp = "timestamp"` (`line 36`) and resolves `now = now or datetime.now().astimezone()` (`line 37`). If a caller passed a naive `now` (`now.tzinfo is None`), tags it with the host's local timezone (`now = now.replace(tzinfo=datetime.now().astimezone().tzinfo)`, `lines 41-42`) so `ts - now` subtraction against offset-aware timestamps never raises `TypeError`. Captures `tzinfo = now.tzinfo` (`line 43`).
2. **Lines 44–45:** Initializes `res = []` and `dropped = 0`.
3. **Lines 46–63:** Iterates over each dictionary `d` in `data`:
   - Reads `value = d.get(name)` (`line 49`). If `not isinstance(value, str) or not value`, increments `dropped += 1` and `continue`s (`lines 50-52`).
   - Parses `ts = datetime.fromisoformat(value)` (`lines 53-54`); on `ValueError`, increments `dropped += 1` and `continue`s (`lines 55-57`).
   - Copies `d` excluding `name` (`d = {k: v for k, v in d.items() if k != name}`, `line 58`).
   - If `ts.tzinfo is None`, attaches host-local `tzinfo` (`ts = ts.replace(tzinfo=tzinfo)`, `lines 59-60`).
   - Recursively converts remaining keys to `snake_case` via `d = _convert_keys(d)` (`line 61`), sets `d[timestamp] = ts` (`line 62`), and appends `d` to `res` (`line 63`).
4. **Lines 64–68:** If `dropped` is nonzero, logs the count via `client.log_payload("_convert_to_met:", f"dropped {dropped} record(s) without a usable {name!r} timestamp")`.
5. **Line 69:** Sorts valid records chronologically ascending: `data = sorted(res, key=lambda d: d[timestamp])`.
6. **Lines 70–79:** Resets `res = []` and iterates over sorted `data`:
   - Computes `elapsed = (ts - now).total_seconds()` (`line 75`, negative for past events).
   - If `since + elapsed > 0` (`line 76`, i.e., event is newer than `now - since` seconds), formats `d[timestamp] = to_local_display(ts)` (`line 77`) and appends `d` to `res` (`line 78`).
   - Returns `res` (`line 79`).

#### 5. Side Effects & I/O
- Does not mutate the caller's input dictionaries (creates new dicts at `lines 58, 61`).
- Calls `client.log_payload` only when `dropped > 0` (`lines 64-68`).

#### 6. Error Handling & Edge Cases
- **Missing, Null, Non-String, or Unparseable Timestamps (`lines 49-57`):** Gracefully skipped and counted in `dropped` rather than crashing `get_events` or `get_logs`.
- **Mixed Timezone-Aware and Naive Timestamps (`lines 41-42, 59-60`):** Both `now` and parsed `ts` are guaranteed to have non-`None` `tzinfo` before sorting (`line 69`) and subtraction (`line 75`).
- **Boundary Condition (`line 76`):** Uses strict inequality `since + elapsed > 0`, so a record at exactly `now - since` seconds (`elapsed == -since`) is excluded.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(R \log R + R \cdot K)$ where $R = \text{len}(data)$ and $K$ is the average key count per record.
- **Space Complexity:** $O(R \cdot K)$ for the copied and converted dictionaries.

---

### 2.3 `_get_site_equipment_status` (`tools.equipment._get_site_equipment_status`; source offsets approximate)

#### 1. Purpose & Architectural Role
Pure internal equipment-status reader shared by `get_site_equipment_status`, `connect_equipment`, and sequence preflight. It reads `/equipment/info` only and constructs `ObservatoryEquipment`; it never calls `/equipment/<device>/connect` and does not consult the profile.

#### 2. Signature, Decorators & Inputs
```python
async def _get_site_equipment_status() -> ObservatoryEquipment:
```
- **Decorators:** None (private async function shared across `tools/`).
- **Inputs:** None.

#### 3. Outputs & Return Semantics
- **Returns:** `ObservatoryEquipment` with optional models for all 11 slots: `mount`, `camera`, `focuser`, `guider`, `safety_monitor`, `weather`, `dome`, `filter_wheel`, `flat_device`, `rotator`, and `switch`, followed by `error` and `warnings`.
- On a successful read, a missing or empty `/equipment/info` section produces `None` for that slot; this means N.I.N.A. did not report the device (not configured / absent), unless `warnings` names it—in that case the section was reported but could not be modelled and its state is unknown, never absent or safe.
- Every MODELABLE non-empty reported section becomes a device model with `connected` set to a real `true|false` value, including unnamed disconnected devices. A malformed section yields `None` plus a device-specific warning; a warning-named `None` is reported-but-unknown, not absent.
- **Fail-closed `Connected` parsing:** `connected` is true only for boolean `true`, numeric `1`/`1.0`, or a trimmed, case-insensitive string `true`, `1`, `yes`, or `on`; every other value (including `false`, `0`, other numbers, `null`, and junk) is false.
- A non-null `error` means the `/equipment/info` read failed. Every device slot is `None`, and connectivity/safety are unknown and must be treated as unsafe. A malformed individual section is dropped with a device-specific warning while other sections remain available.

#### 4. Read Flow

```mermaid
flowchart TD
    A["_get_site_equipment_status()"] --> B["Read /equipment/info"]
    B -->|Read failure| C["Return ObservatoryEquipment(error=...)\nall device slots None"]
    B -->|Read succeeds| D["For each key in the shared ordered device map"]
    D --> E{"Section missing, None, or empty?"}
    E -->|Yes| F["Set slot None\nN.I.N.A. did not report device"]
    E -->|No| G["Normalize fields\nparse connected fail-closed\nbool true, numeric 1/1.0, or trimmed strings\ntrue/1/yes/on (case-insensitive)\nsupply name/description defaults"]
    G --> H{"Model construction succeeds?"}
    H -->|No| I["Set slot None\nappend per-device warning"]
    H -->|Yes| J["Return device model,\nincluding connected=False when disconnected"]
    F --> D
    I --> D
    J --> D
```

1. Reads `/equipment/info` once. The shared ordered device-map provider keeps model imports lazy for this module.
2. For each of the 11 N.I.N.A. keys, missing or empty data yields `None`; non-empty data is normalized and built as a model.
3. Construction failures for a single model become warnings and do not discard other reported devices or raise.
4. Any read failure is converted to the aggregate `error` field with every slot unset.

#### 5. Side Effects & I/O
- One `GET /equipment/info`.
- No profile request and no `/connect` request.

#### 6. Error Handling & Edge Cases
- **Absent vs. Unknown:** A `None` slot on a successful read means the device was not reported unless `warnings` names it, in which case its reported section could not be modelled and its state is unknown, never absent or safe. A non-null aggregate `error` means the entire read failed, so all device slots and all safety/connectivity conclusions are unknown/unsafe.
- **Unnamed Disconnected Devices:** A non-empty section remains a model even when `name == ""` and `connected == False`.
- **Malformed Section:** Only the affected slot is `None`; `warnings` identifies the reported but unmodelled device, whose state is unknown rather than absent or safe, while other sections survive.

#### 7. Complexity & Risk Notes
- Fixed work over 11 device slots plus one `/equipment/info` request; no hardware connection side effects.

---

### 2.4 `get_site_equipment_status` (`tools.equipment.get_site_equipment_status`)

#### 1. Purpose & Architectural Role
Non-raising MCP tool that returns the live connection state, telemetry, safety-monitor state (`is_safe`), weather readings, and mount capabilities (`can_park`, `can_find_home`) from `/equipment/info`. This is a hardware-pure read: it never calls `/equipment/<device>/connect`, does not fetch the active profile, and returns failures in `error` rather than raising.

#### 2. Signature, Decorators & Inputs
```python
@mcp.tool()
async def get_site_equipment_status() -> ObservatoryEquipment:
```
- **Decorators:** `@mcp.tool()` (source offset approximate).
- **Inputs:** None.

#### 3. Outputs & Return Semantics
- **Returns:** `ObservatoryEquipment` — Validated Pydantic model containing live state for `mount`, `camera`, `focuser`, `guider`, `safety_monitor`, `weather`, `dome`, `filter_wheel`, `flat_device`, `rotator`, and `switch`, followed by `error` and `warnings`. Every reported device carries a real `connected: true|false`.
- **Successful-read presence semantics:** A `None` slot means N.I.N.A. did not report that device (not configured / absent), unless `warnings` names it—in that case its reported section could not be modelled and its state is unknown, never absent or safe. Non-empty unnamed disconnected sections remain device models with `connected=False`.
- **Read failure semantics:** If `error` is non-null, `/equipment/info` failed, every device slot is `None`, and connectivity/safety are unknown and must not be assumed safe. A per-device model warning does not mean the whole read failed.

#### 4. Step-by-Step Internal Logic
1. Awaits `_get_site_equipment_status()` with no profile argument.
2. Logs the serialized equipment model via `client.log_payload("Equipment:", ...)`.
3. Returns the aggregate; status read failures and per-device model failures are represented by `error` and `warnings`.

#### 5. Side Effects & I/O
- Performs one HTTP GET to `/equipment/info`; it makes no profile request and no `/connect` request.
- Writes the `"Equipment:"` JSON snapshot to `NINA_PLANNER_LOG` via `client.log_payload`.

#### 6. Error Handling & Edge Cases
- Never raises for an `/equipment/info` read failure: returns `error` with all device slots `None`.
- A malformed device section only drops that slot and appends a warning naming the device.

#### 7. Complexity & Risk Notes
- Equipment status is not a liveness poll. Use `get_nina_status()` for REST API liveness; use this tool only for equipment and safety state.

---

### 2.5 `connect_equipment` (`tools.equipment.connect_equipment`)

#### 1. Purpose & Architectural Role
Explicit mutating counterpart to `get_site_equipment_status`. It connects reported, present-but-disconnected devices from `/equipment/info` concurrently, returns structured per-device results rather than raising for individual failures, and does not unpark, open the enclosure, expose, or start imaging. It is safe with the enclosure closed.

#### 2. Signature, Decorators & Inputs
```python
@mcp.tool()
async def connect_equipment() -> ConnectEquipmentResult:
```
- **Inputs:** None.

#### 3. Outputs & Return Semantics
- **Results:** `results` contains one per-device record for each reported, non-empty section. Per-device fields are exactly `device`, `path`, `attempted`, `success`, `connected`, `error`, `note`.
- **Aggregate summary fields (exact):** `attempted`, `succeeded`, `failed`, `already_connected`, `not_reported`, `all_connected`, `error`, `warnings`.
- Already-connected devices are not attempted; missing/empty sections are listed in `not_reported`. Candidate selection and post-refresh verification use the same fail-closed `Connected` parsing: true only for boolean `true`, numeric `1`/`1.0`, or trimmed case-insensitive strings `true`/`1`/`yes`/`on`; all else is false. Candidate connect requests run concurrently with a 90 s per-device budget, so wall-clock duration is approximately the slowest candidate rather than the sum.
- `all_connected` is true iff every reported device ends with `connected is True` (vacuously true if none are reported). A successful connect call is verified with one post-batch `/equipment/info` refresh. A failed refresh yields `connected=None`, with success following the connect call result and the outcome marked unverified; an OK connect whose refreshed state is still disconnected is a failure result.
- Initial `/equipment/info` failure is represented by top-level `error`, no results or attempts, and `all_connected=False`.

#### 4. Side Effects & I/O
- Reads `/equipment/info`, issues concurrent `/equipment/<device>/connect` requests for eligible candidates, and makes one best-effort `/equipment/info` refresh when at least one device was attempted.
- Connection is the only hardware side effect. No unpark, enclosure opening, exposure, or imaging start is performed.

#### 5. Operational Contract
After `connect_equipment()`, call `get_site_equipment_status()` for the current equipment and safety state. Sky-dependent work still requires `is_safe == true` and acceptable live weather.

---

### 2.6 `get_site_profile` (`tools.equipment.get_site_profile`)

#### 1. Purpose & Architectural Role
Read-only MCP tool (and internal helper) that fetches N.I.N.A.'s active profile (`/profile/show?active=true`) and custom horizon (`fetch_horizon`), normalizes ASCOM numeric sentinels (`ascom_float`, `ascom_int`), validates filter-wheel slot positions, determines which equipment categories are configured (`_exists`), and returns a structured `ObservatoryProfile` Pydantic model, including the raw dark/bias/flat file-pattern strings.

#### 2. Signature, Decorators & Inputs
```python
@mcp.tool()
async def get_site_profile() -> ObservatoryProfile:
```
- **Decorators:** `@mcp.tool()` (`line 179`).
- **Inputs:** None.

#### 3. Outputs & Return Semantics
- **Returns:** `ObservatoryProfile` containing:
  - `profile_name: str`, `profile_id: str`, `description: str | None`
  - `site: SiteLocationInfo` (`latitude_deg`, `longitude_deg`, `elevation_m`)
  - `optics: OpticalTrainInfo` (`telescope_name`, `focal_length_mm`, `focal_ratio`, `pixel_size_microns`, `default_gain`, `camera_xsize_px`, `camera_ysize_px`, plus computed `field_of_view_deg` / `fov_deg`)
  - `filters: list[FilterInfo]` (`name`, `position`, `focus_offset`)
  - `plate_solver: str | None`, `blind_plate_solver: str | None`, `guider_name: str | None`
  - `image_save_path: str`, `local_image_save_path: str` (computed property on `ObservatoryProfile`), `file_pattern: str | None`
  - `file_pattern_dark: str | None` (`ImageFileSettings.FilePatternDARK`), `file_pattern_bias: str | None` (`FilePatternBIAS`), and `file_pattern_flat: str | None` (`FilePatternFLAT`); optional raw N.I.N.A. strings returned verbatim
  - `equipment: EquipmentConfig` (`has_mount`, `has_guider`, `has_camera`, `has_focuser`, `has_filter_wheel`, `has_flat_device`, `has_rotator`, `has_dome`, `has_weather`, `has_safety_monitor`, `has_switch`)
  - `horizon: Horizon` (`file_path`, `is_custom`, `points`)

#### 4. Step-by-Step Internal Logic
1. **Line 182:** Fetches the active profile via `raw = await client.api_get("/profile/show?active=true")`.
2. **Lines 184–202:** Extracts the 15 settings sub-dictionaries from `raw` (defaulting each to `{}`), including `ImageFileSettings`.
3. **Lines 203–206:** Coerces camera/framing parameters:
   - `pixel_size = ascom_float(camera.get("PixelSize")) or 0` (`line 203`)
   - `gain = ascom_int(camera.get("Gain")) or 0` (`line 204`)
   - `camera_xsize = framing.get("CameraWidth", 0)` (`line 205`)
   - `camera_ysize = framing.get("CameraHeight", 0)` (`line 206`)
4. **Lines 208–212:** Builds `site = SiteLocationInfo(latitude_deg=float(astrometry.get("Latitude", 0)), longitude_deg=float(astrometry.get("Longitude", 0)), elevation_m=float(astrometry.get("Elevation", 0)))`.
5. **Lines 214–222:** Builds `optics = OpticalTrainInfo(...)` from `telescope`, `pixel_size`, `gain`, `camera_xsize`, and `camera_ysize`.
6. **Lines 224–249:** Iterates over `filter_wheel.get("FilterWheelFilters", [])` to build `filters: list[FilterInfo]`:
   - Skips any entry that is not a `dict` or lacks a truthy `"Name"` (`lines 226-227`).
   - Parses `position = ascom_int(f.get("Position"))` (`lines 229-232`). If `position is None` (missing, ASCOM sentinel, or non-integer), logs a warning via `client.log_payload("get_site_profile: skipping filter", ...)` and skips the filter (`lines 233-241`) so a plan referencing it will fail `validate_filters` by name rather than driving the filter wheel to a bogus slot.
   - Parses `focus_offset = ascom_int(f.get("FocusOffset"))` (`lines 242-246`), defaulting to `None` on `TypeError`/`ValueError` because focus offset is metadata rather than a slot address.
   - Appends `FilterInfo(name=name, position=position, focus_offset=focus_offset)` (`lines 247-249`).
7. **Lines 251–255:** Defines inner helper `def _exists(section: dict, field: str, skip: AbstractSet[str] = frozenset({"No_Device"})) -> bool:` which returns `True` iff `section.get(field)` is not `None`, not in `skip`, and `!= ""`.
8. **Lines 257–269:** Builds `equipment = EquipmentConfig(...)`:
   - `has_mount=_exists(telescope, "MountName") or _exists(telescope, "Name")` (`line 258`)
   - `has_guider=_exists(guider, "GuiderName", {"No_Guider", "No_Device"})` (`line 259`)
   - `has_camera`, `has_focuser`, `has_filter_wheel`, `has_flat_device`, `has_rotator`, `has_dome`, `has_weather`, `has_safety_monitor`, `has_switch` checked via `_exists(<section>, "Id")` (`lines 260-268`).
9. **Lines 271–287:** Constructs `profile = ObservatoryProfile(...)`: `file_pattern` maps from `ImageFileSettings.FilePattern`, while `file_pattern_dark`, `file_pattern_bias`, and `file_pattern_flat` map respectively from `FilePatternDARK`, `FilePatternBIAS`, and `FilePatternFLAT`. The calibration patterns are returned verbatim (missing keys become `None`); they are not path-mapped or derived from the generic pattern. The constructor also awaits `fetch_horizon(str(astrometry.get("HorizonFilePath") or ""))` at `line 286`.
10. **Lines 288–289:** Logs `profile.model_dump_json(indent=2)` via `client.log_payload("Profile:", ...)` and returns `profile`.

#### 5. Side Effects & I/O
- 1 HTTP GET to `/profile/show?active=true` (`line 182`).
- 1 best-effort HTTP GET to `/profile/horizon` inside `fetch_horizon` (`line 286`, which degrades gracefully to a flat `0°` `Horizon()` if the endpoint is unavailable).
- Logs skipped filters (`line 237`) and the serialized profile (`line 288`) via `client.log_payload`.

#### 6. Error Handling & Edge Cases
- **Invalid Filter Position (`lines 229-241`):** Dropped with a log entry rather than defaulting to slot `0`, preventing physical filter misattribution.
- **Invalid Focus Offset (`lines 242-246`):** Coerced to `None` without dropping the filter.
- **ASCOM Sentinel Values (`lines 203-204`):** `ascom_float` and `ascom_int` convert `"NaN"` or `-2147483648` to `None`, which `or 0` then normalizes to `0`.

#### 7. Complexity & Risk Notes
- $O(F + H)$ time and space where $F$ is the number of configured filters and $H$ is the number of custom horizon azimuth/altitude points.

---

### 2.7 `get_events` (`tools.equipment.get_events`)

#### 1. Purpose & Architectural Role
Read-only MCP tool that retrieves recent timestamped observatory events (`SEQUENCE-*`, `IMAGE-SAVE`, `AUTOFOCUS-*`, `ERROR-*`, safety/equipment events) from N.I.N.A.'s `/event-history` endpoint over the last `since` seconds. Used by the controller agent on wake notifications (`[get_events(since=N) · M routine events waiting]`) to reconstruct activity across quiet windows.

#### 2. Signature, Decorators & Inputs
```python
@mcp.tool()
async def get_events(since: int = 300) -> Any:
```
- **Decorators:** `@mcp.tool()` (`line 292`).
- **Inputs:**
  - `since: int = 300` — Lookback window in seconds (default 5 minutes).

#### 3. Outputs & Return Semantics
- **Returns:** `list[dict[str, Any]]` (typed as `Any`) — Chronologically sorted list of `snake_case` event dictionaries within the last `since` seconds, each carrying `"timestamp"` formatted as host-local ISO-8601 (`±HH:MM`) and `"event"` (plus any event-specific fields such as `"attachment"`).

#### 4. Step-by-Step Internal Logic
1. **Line 295:** Fetches raw event history via `res = await client.api_get("/event-history")`.
2. **Line 296:** Normalizes, sorts, and filters records via `res = _convert_to_met(res, since=since, name="Time")`.
3. **Line 297:** Logs the filtered event list via `client.log_payload("Events:", json.dumps(res, indent=2))`.
4. **Line 298:** Returns `res`.

#### 5. Side Effects & I/O
- 1 HTTP GET to `/event-history` (`line 295`).
- Writes filtered events JSON to `NINA_PLANNER_LOG` via `client.log_payload` (`line 297`).

#### 6. Error Handling & Edge Cases
- Records lacking a valid `"Time"` ISO timestamp are dropped inside `_convert_to_met`.
- Propagates `RuntimeError` / `httpx.HTTPError` if N.I.N.A.'s REST API is unreachable.

#### 7. Complexity & Risk Notes
- $O(E \log E)$ where $E$ is the number of events returned by `/event-history`.

---

### 2.8 `get_logs` (`tools.equipment.get_logs`)

#### 1. Purpose & Architectural Role
Read-only MCP tool that retrieves up to 1,000 recent N.I.N.A. application log entries from `/application/logs?lineCount=1000`, filters them to the last `since` seconds in host-local ISO-8601 time via `_convert_to_met`, and strips noisy C# source-location keys (`"line"`, `"member"`, `"source"`) before returning.

#### 2. Signature, Decorators & Inputs
```python
@mcp.tool()
async def get_logs(since: int = 300) -> Any:
```
- **Decorators:** `@mcp.tool()` (`line 301`).
- **Inputs:**
  - `since: int = 300` — Lookback window in seconds (default 5 minutes).

#### 3. Outputs & Return Semantics
- **Returns:** `list[dict[str, Any]]` (typed as `Any`) — Chronologically sorted list of `snake_case` log entry dictionaries from the last `since` seconds (typically containing `"timestamp"`, `"level"`, and `"message"`), with `"line"`, `"member"`, and `"source"` removed.

#### 4. Step-by-Step Internal Logic
1. **Line 304:** Fetches the last 1,000 log lines via `res = await client.api_get("/application/logs?lineCount=1000")`.
2. **Line 305:** Normalizes keys to `snake_case`, sorts chronologically, and filters to `since` seconds via `res = _convert_to_met(res, since=since, name="Timestamp")`.
3. **Lines 306–308:** Iterates over each dictionary `d` in `res` and removes internal C# call-site keys (`"line"`, `"member"`, `"source"`) via `d.pop(key, None)`.
4. **Line 309:** Logs the filtered log entries via `client.log_payload("Logs:", json.dumps(res, indent=2))`.
5. **Line 310:** Returns `res`.

#### 5. Side Effects & I/O
- 1 HTTP GET to `/application/logs?lineCount=1000` (`line 304`).
- Writes filtered logs JSON to `NINA_PLANNER_LOG` via `client.log_payload` (`line 309`).

#### 6. Error Handling & Edge Cases
- Records lacking a valid `"Timestamp"` field are dropped inside `_convert_to_met`.
- `d.pop(key, None)` (`line 308`) safely ignores any record where `"line"`, `"member"`, or `"source"` is already absent.

#### 7. Complexity & Risk Notes
- Bounded at $N \le 1000$ log lines per call (`lineCount=1000`); sorting and filtering take $O(N \log N)$ time.
