"""Count a plan's acquired frames from imaging metadata and judge completion.

The counting rules live here so ``load_sequence`` (remaining mode),
``get_plan_progress`` and ``audit_plans`` all agree on what "acquired"
means: rows are allocated by unique canonical source path, lights use exact
delimited plan/pointing tokens, and calibration remains eligible from a shared
pool. A group's verdict distinguishes complete from a window that expired
with frames still missing.
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from .imaging import (
    _detected_stars_count,
    canonical_file_identity,
    deduplicate_imaging_rows,
)
from .models.plan import ObservationPlan
from .nina_utils import to_local_display

__all__ = [
    "allocate_group_rows",
    "classify_plan_token",
    "filter_metadata_rows",
    "group_verdict",
    "is_junk_row",
    "light_calibration_reference",
    "path_has_id",
    "plan_progress",
    "plan_token_inventory",
    "plan_with_remaining",
    "progress_verdict",
]

# The three answers to "is this exposure group / pointing satisfied?", see
# group_verdict.
Verdict = Literal["complete", "incomplete", "expired_with_deficit"]
CalibrationSource = Literal["own_token", "shared_pool", "unknown_source"]
_PLAN_TOKEN_RE = re.compile(
    r"_([A-Za-z0-9][A-Za-z0-9.\-]*)_"
    r"|\[([A-Za-z0-9][A-Za-z0-9.\-]*)\]"
    r"|\(([A-Za-z0-9][A-Za-z0-9.\-]*)\)"
)
PlanTokenInventory = Mapping[str, int]
_LOG = logging.getLogger(__name__)

# Gain/offset are small ASCOM integer settings. Bound their magnitude before
# int() so a malformed huge Decimal can never allocate an enormous integer.
_MAX_METADATA_INT = 2**31 - 1

_DARK_TEMP_TOLERANCE_ENV = "NINA_DARK_TEMP_TOLERANCE_C"
_DEFAULT_DARK_TEMP_TOLERANCE_C = 1.0


def _dark_temperature_tolerance_c() -> float:
    """Dark-matching temperature tolerance, overridable from the environment.

    ``NINA_DARK_TEMP_TOLERANCE_C`` sets how far a dark frame's sensor
    temperature may sit from the plan's light reference. An unset variable
    keeps the 1.0 °C default silently; a present but blank, unparseable or
    negative value warns and falls back to that default instead of crashing
    the server at import time.
    """
    if _DARK_TEMP_TOLERANCE_ENV not in os.environ:
        return _DEFAULT_DARK_TEMP_TOLERANCE_C
    raw = os.environ[_DARK_TEMP_TOLERANCE_ENV].strip()
    if not raw:
        _LOG.warning(
            "%s=%r is blank; using %.1f °C",
            _DARK_TEMP_TOLERANCE_ENV,
            os.environ[_DARK_TEMP_TOLERANCE_ENV],
            _DEFAULT_DARK_TEMP_TOLERANCE_C,
        )
        return _DEFAULT_DARK_TEMP_TOLERANCE_C
    try:
        value = float(raw)
    except ValueError:
        _LOG.warning(
            "%s=%r is not a number; using %.1f °C",
            _DARK_TEMP_TOLERANCE_ENV,
            raw,
            _DEFAULT_DARK_TEMP_TOLERANCE_C,
        )
        return _DEFAULT_DARK_TEMP_TOLERANCE_C
    if not math.isfinite(value) or value < 0:
        _LOG.warning(
            "%s=%r must be a finite, non-negative number; using %.1f °C",
            _DARK_TEMP_TOLERANCE_ENV,
            raw,
            _DEFAULT_DARK_TEMP_TOLERANCE_C,
        )
        return _DEFAULT_DARK_TEMP_TOLERANCE_C
    return value


DARK_TEMPERATURE_TOLERANCE_C = _dark_temperature_tolerance_c()


@dataclass(frozen=True)
class LightCalibrationReference:
    """Measured calibration settings in this plan's attributed light frames.

    ``temperatures`` contains measured ``CameraTemp`` values only;
    ``CameraTargetTemp`` is never used for matching or acquisition warnings.
    """

    gains: frozenset[int] = frozenset()
    offsets: frozenset[int] = frozenset()
    binnings: frozenset[tuple[int, int]] = frozenset()
    temperatures: frozenset[float] = frozenset()
    temperature_tolerance_c: float = DARK_TEMPERATURE_TOLERANCE_C

    # Preferred acquisition values, taken from the earliest attributed
    # light row that carries each value.
    preferred_gain: int | None = None
    preferred_offset: int | None = None
    preferred_binning: tuple[int, int] | None = None
    preferred_temperature: float | None = None

    def is_empty(self) -> bool:
        """Whether no usable calibration setting was found in the lights."""
        return not (self.gains or self.offsets or self.binnings or self.temperatures)


def _unique_metadata_rows(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    unique, diagnostics = deduplicate_imaging_rows(rows)
    for diagnostic in diagnostics:
        _LOG.warning("%s", diagnostic["message"])
    return unique


def _path_components(path: str) -> list[str]:
    """Split a metadata path independent of its Windows/POSIX separators."""
    return [part for part in path.replace("\\", "/").split("/") if part]


def path_has_id(path: str, plan_id: str) -> bool:
    """True when any path segment carries ``plan_id`` in a delimited form.

    Covers the bare and pointing-suffixed shapes (``_{id}_`` / ``[{id}]`` /
    ``({id})`` and ``_{id}-N_``); the trailing "-" keeps ``plan-x`` out of
    ``plan-xy`` exactly as ``_light_target_matches`` requires.
    """
    for component in _path_components(path):
        for form in (
            f"_{plan_id}_",
            f"[{plan_id}]",
            f"({plan_id})",
            f"_{plan_id}-",
            f"[{plan_id}-",
            f"({plan_id}-",
        ):
            if form in component:
                return True
    return False


def _path_plan_ids(path: str) -> list[str]:
    """Conservatively extract complete, delimited plan-like path tokens."""
    out: list[str] = []
    for match in _PLAN_TOKEN_RE.finditer(path):
        token = next(value for value in match.groups() if value is not None)
        if token[0].isalpha() and "-" in token and len(token) >= 5 and token not in out:
            out.append(token)
    return out


def _delimited_plan_tokens(path: str) -> list[str]:
    """Extract complete wrapper-delimited token values in path order."""
    return [
        next(value for value in match.groups() if value is not None)
        for match in _PLAN_TOKEN_RE.finditer(path)
    ]


def plan_token_inventory(
    plans: Iterable[ObservationPlan],
) -> dict[str, int]:
    """Build a stable base-plan-ID to pointing-count inventory.

    The first occurrence wins, so callers should provide plans in their
    deterministic discovery order (the project loader is shallowest-first).
    """
    inventory: dict[str, int] = {}
    for plan in plans:
        inventory.setdefault(plan._base_plan_id(), len(plan.pointings))
    return inventory


def _owners_for_token(
    token: str, inventory: PlanTokenInventory
) -> tuple[set[str], bool]:
    """Return loaded owners and whether token resembles an invalid pane."""
    owners: set[str] = set()
    malformed_pane = False
    for base_id, pointing_count in inventory.items():
        if token == base_id:
            owners.add(base_id)
            continue
        prefix = f"{base_id}-"
        if not token.startswith(prefix):
            continue
        suffix = token[len(prefix) :]
        if not suffix.isascii() or not suffix.isdigit():
            continue
        # Canonical mosaic panes use positive, no-leading-zero indices.
        if not re.fullmatch(r"[1-9][0-9]*", suffix):
            malformed_pane = True
            continue
        index = int(suffix)
        if index <= pointing_count or (pointing_count == 1 and index == 1):
            owners.add(base_id)
        else:
            malformed_pane = True
    return owners, malformed_pane


def classify_plan_token(
    path: str,
    plan_id: str,
    pointing_count: int = 1,
    *,
    inventory: PlanTokenInventory | None = None,
    pointing_index: int | None = None,
) -> CalibrationSource:
    """Classify a delimited path token as own, shared-pool, or unknown.

    ``inventory`` maps loaded base plan IDs to pointing counts. Exact base IDs
    and in-range canonical pane IDs are recognized against that inventory;
    a pane/base collision or multiple owners in one path is deliberately
    ``unknown_source``. ``pointing_index`` narrows an ownership match to one
    light pointing; omitted for plan-level calibration attribution.
    """
    known = dict(inventory or {})
    known.setdefault(plan_id, pointing_count)
    tokens = _delimited_plan_tokens(path)
    if not tokens:
        return "unknown_source"

    possible_owners: set[str] = set()
    unresolved_malformed = False
    recognized = False
    for token in tokens:
        owners, malformed_pane = _owners_for_token(token, known)
        if owners:
            recognized = True
            possible_owners.update(owners)
            continue
        unresolved_malformed = unresolved_malformed or malformed_pane
        # A conventional delimited ID that is not in the loaded inventory is
        # still a valid shared-pool source. Do not reinterpret an invalid
        # numeric suffix of a known base as a separate plan ID.
        if (
            token[0].isalpha()
            and "-" in token
            and len(token) >= 5
            and not malformed_pane
        ):
            recognized = True
            possible_owners.add(token)

    if unresolved_malformed:
        return "unknown_source"
    if len(possible_owners) > 1:
        return "unknown_source"
    if not possible_owners:
        return "unknown_source"
    owner = next(iter(possible_owners))
    if owner != plan_id:
        return "shared_pool"
    if pointing_index is None:
        return "own_token" if recognized else "unknown_source"

    if pointing_index < 1 or pointing_index > pointing_count:
        return "unknown_source"
    if pointing_count == 1:
        expected_tokens = {plan_id, f"{plan_id}-1"}
    else:
        expected_tokens = {f"{plan_id}-{pointing_index}"}
    if any(token in expected_tokens for token in tokens):
        return "own_token"
    return "unknown_source"


def _usable_file_path(row: dict[str, Any]) -> str | None:
    """Return a nonempty recorded path, or ``None`` when it cannot be copied."""
    raw = row.get("file_path")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _row_int(row: dict[str, Any], key: str) -> int | None:
    """Parse a finite integral metadata value, or return ``None``."""
    raw = row.get(key)
    if raw is None:
        return None
    try:
        text = str(raw).strip()
        if not text:
            return None
        value = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not value.is_finite() or value != value.to_integral_value():
        return None
    if value.copy_abs() > _MAX_METADATA_INT:
        return None
    try:
        return int(value)
    except (OverflowError, ValueError):
        return None


def _row_binning(row: dict[str, Any]) -> tuple[int, int] | None:
    """Parse supported square ``NxN`` binning or the plain ``1`` spelling."""
    raw = row.get("binning")
    if raw is None:
        return None
    text = str(raw).strip()
    if text == "1":
        return (1, 1)
    match = re.fullmatch(r"([0-9]+)\s*[xX]\s*([0-9]+)", text)
    if match is None:
        return None
    try:
        x, y = int(match.group(1)), int(match.group(2))
    except ValueError:
        return None
    if x < 1 or x != y:
        return None
    return (x, y)


def _finite_row_float(row: dict[str, Any], key: str) -> float | None:
    """Parse one finite numeric metadata field, ignoring blanks and sentinels."""
    raw = row.get(key)
    if raw is None:
        return None
    try:
        text = str(raw).strip()
        if not text:
            return None
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _row_sensor_temperature(row: dict[str, Any]) -> float | None:
    """The measured camera sensor temperature, when recorded and finite."""
    return _finite_row_float(row, "camera_temp")


def _exposure_matches(row: dict[str, Any], exposure: float | None) -> bool:
    if exposure is None:
        return True
    raw = row.get("duration")
    if raw is None or raw == "":
        return False
    try:
        return abs(float(raw) - exposure) < 0.05
    except (TypeError, ValueError):
        return False


def is_junk_row(plan: ObservationPlan, row: dict[str, Any], image_type: str) -> bool:
    """True when ``row`` is a DEGENERATE capture of ``image_type`` for ``plan``.

    Two different questions get asked about a frame's duration, and they are
    deliberately not the same test:

    - ``_exposure_matches`` — *"is this the exposure this plan asked for?"*
      Failing it is normal and harmless: a 60.5s dark against a 60s group,
      or a dark outside the calibration window, is real data that merely
      cannot be credited here.
    - this function — *"is there any data in this frame at all?"*  Junk is
      a duration under ``max(0.01s, half the plan's shortest exposure for
      this type)``: the 0.00003s DARK an aborted N.I.N.A. default Smart
      Exposure leaves behind holds no signal for ANY consumer, this plan or
      the next.  The floor scales with what the plan asks for, while the
      absolute 0.01s catches the abort case whatever the plan asked.

    Bias is exempt (0s is *correct* for bias) and flat is exempt (SkyFlat
    legitimately adapts from 0.01s) — only light and dark can be junk.

    A duration that will not parse is NOT junk: the CSV contract can change
    under us, and a parse quirk must never invent junk — the cost of a
    false positive is a real frame shipped to ``junk/`` and deleted with
    the archive's blessing.
    """
    if str(image_type).lower() not in ("light", "dark"):
        return False

    # Frame groups are pydantic models on the audit path but can surface as
    # plain dicts (see frame_group_constraints), so resolve both ways.
    def _exposure_of(group: Any) -> Any:
        if isinstance(group, dict):
            return group.get("exposure_time_seconds")
        return getattr(group, "exposure_time_seconds", None)

    frame_groups = getattr(plan, f"{str(image_type).lower()}_frames", None) or []
    exposures = [
        float(value) for value in map(_exposure_of, frame_groups) if value is not None
    ]
    floor = max(0.01, 0.5 * min(exposures)) if exposures else 0.01
    try:
        # str() first: an absent duration arrives as None, and float(None)
        # is a TypeError the ValueError handler would miss.
        duration = float(str(row.get("duration")))
    except ValueError:
        return False
    return duration < floor


def _light_target_matches(
    plan: ObservationPlan,
    row: dict[str, Any],
    *,
    pointing_index: int = 1,
    inventory: PlanTokenInventory | None = None,
) -> bool:
    """True when the row's recorded path carries this pointing's plan-id token.

    The token is unique to a plan pointing, so any single path segment may
    carry it: N.I.N.A. puts `$$TARGETNAME$$` wherever the profile's
    `FilePattern` places it — in the filename, in the directory under LIGHT,
    or in an ancestor directory above the date folder.
    """
    path = (row.get("file_path") or "").strip()
    if not path:
        return False

    return (
        classify_plan_token(
            path,
            plan._base_plan_id(),
            len(plan.pointings),
            inventory=inventory,
            pointing_index=pointing_index,
        )
        == "own_token"
    )


def _quality_accepted(
    row: dict[str, Any],
    max_hfr: float | None,
    min_detected_stars: int | None,
    max_guiding_rms_arcsec: float | None = None,
    max_hfr_st_dev: float | None = None,
) -> bool:
    # Sentinel contract: NINA serializes unmeasured ASCOM values as 0 in
    # ImageMetaData.csv, so under an *active* filter a 0 means "not
    # measured" and cannot pass it (a frame whose HFR or guiding RMS was
    # never taken must not count toward acquisition, or a plan would be
    # marked complete on unmeasured frames). With no filter active the
    # question does not arise and the frame counts as before.
    #
    # The three float metrics share one rule: a readable, finite, non-zero
    # value at or below the limit. max_hfr_st_dev is the per-star HFR
    # spread — mean HFR can pass while sigma is bad (a guiding spike
    # mid-exposure, tilt, back-focus error, flexure), which max_hfr alone
    # waves through.
    for field, limit in (
        ("hfr", max_hfr),
        ("guiding_rms_arc_sec", max_guiding_rms_arcsec),
        ("hfr_st_dev", max_hfr_st_dev),
    ):
        if limit is None:
            continue
        raw = row.get(field)
        if raw is None or raw == "":
            return False
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(value) or value == 0 or value > limit:
            return False
    if min_detected_stars is not None:
        # The same exact parser imaging uses to fingerprint duplicate rows:
        # Decimal-based, so every equivalent integral spelling ("100",
        # "100.0", "1e2") is the same count, while fractional, non-finite,
        # negative, blank, and malformed values are never truncated into a
        # passing reading. This gate is fail-closed: an unparseable count
        # cannot satisfy it.
        stars = _detected_stars_count(row.get("detected_stars"))
        if stars is None or stars == 0 or stars < min_detected_stars:
            return False
    return True


def _exposure_instant(row: dict[str, Any]) -> datetime | None:
    """The row's exposure start as a naive UTC instant, or ``None``.

    Reads the CSV's ``ExposureStartUTC`` column — the only timestamp this
    module trusts. The naive local ``ExposureStart`` column is deliberately
    ignored: mixing the two in one window comparison would shift frames by
    the UTC offset, so a row without a usable UTC stamp simply does not
    count. Any offset that is present is converted to UTC, then dropped, so
    every instant this module compares is naive UTC.
    """
    raw = row.get("exposure_start_utc")
    if raw is None or raw == "":
        return None
    try:
        stamp = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(UTC).replace(tzinfo=None)
    return stamp


def light_calibration_reference(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    *,
    inventory: PlanTokenInventory | None = None,
) -> LightCalibrationReference:
    """Derive dark-matching and acquisition settings from attributed lights.

    Every plan pointing is considered, regardless of light quality. Rows are
    deduplicated by canonical file identity before attribution, and preferred
    settings come from the earliest parseable value in timestamp order (with
    input order retained for rows without a usable exposure timestamp).
    Temperatures come only from measured ``CameraTemp``; target temperatures
    are never used.
    """
    unique_rows = _unique_metadata_rows(rows)
    attributed: list[tuple[int, dict[str, Any], datetime | None]] = []
    for input_index, row in enumerate(unique_rows):
        if (row.get("image_type") or row.get("frame_type") or "").upper() != "LIGHT":
            continue
        if not any(
            _light_target_matches(plan, row, pointing_index=index, inventory=inventory)
            for index in range(1, len(plan.pointings) + 1)
        ):
            continue
        attributed.append((input_index, row, _exposure_instant(row)))

    attributed.sort(
        key=lambda item: (
            item[2] is None,
            item[2] or datetime.max,
            item[0],
        )
    )
    ordered_rows = [row for _index, row, _stamp in attributed]
    if not ordered_rows:
        return LightCalibrationReference()

    gains = frozenset(
        value for row in ordered_rows if (value := _row_int(row, "gain")) is not None
    )
    offsets = frozenset(
        value for row in ordered_rows if (value := _row_int(row, "offset")) is not None
    )
    binnings = frozenset(
        binning_value
        for row in ordered_rows
        if (binning_value := _row_binning(row)) is not None
    )

    sensor_temperatures = [
        sensor_temperature
        for row in ordered_rows
        if (sensor_temperature := _row_sensor_temperature(row)) is not None
    ]

    preferred_gain = next(
        (value for row in ordered_rows if (value := _row_int(row, "gain")) is not None),
        None,
    )
    preferred_offset = next(
        (
            value
            for row in ordered_rows
            if (value := _row_int(row, "offset")) is not None
        ),
        None,
    )
    preferred_binning = next(
        (
            binning_value
            for row in ordered_rows
            if (binning_value := _row_binning(row)) is not None
        ),
        None,
    )
    preferred_temperature = sensor_temperatures[0] if sensor_temperatures else None

    return LightCalibrationReference(
        gains=gains,
        offsets=offsets,
        binnings=binnings,
        temperatures=frozenset(sensor_temperatures),
        preferred_gain=preferred_gain,
        preferred_offset=preferred_offset,
        preferred_binning=preferred_binning,
        preferred_temperature=preferred_temperature,
    )


def _session_start(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    pointing_index: int,
    inventory: PlanTokenInventory | None = None,
) -> datetime | None:
    """Earliest light exposure attributed to the pointing, or ``None``.

    This is the anchor for the calibration window: a calibration frame counts
    only when shot within ``calibration_window_days`` of this instant, on
    either side. Anchoring to the plan's own (fixed) light session rather
    than a moving "now" means calibration acquired for the session stays
    valid, instead of expiring and being re-acquired on every later run.
    The instant is naive UTC, matching :func:`_within_age`.
    """
    rows = _unique_metadata_rows(rows)
    stamps: list[datetime] = []
    for row in rows:
        if (row.get("image_type") or row.get("frame_type") or "").upper() != "LIGHT":
            continue
        if not _light_target_matches(
            plan, row, pointing_index=pointing_index, inventory=inventory
        ):
            continue
        stamp = _exposure_instant(row)
        if stamp is not None:
            stamps.append(stamp)
    return min(stamps) if stamps else None


def _within_age(
    row: dict[str, Any],
    max_age_days: int | None,
    session_start: datetime | None,
) -> bool:
    """True when a calibration frame was shot inside the plan's window.

    The frame counts when it was shot within ``max_age_days`` of the plan's
    session anchor (the earliest attributed light), on either side:

    ``session_start - max_age_days <= shot_at <= session_start + max_age_days``

    Both bounds are inclusive. There is deliberately no asymmetry here: a dark
    shot a week before the first light counts, one shot a week after it
    counts, and one shot a month after it does not.

    Both instants are naive UTC (see :func:`_exposure_instant`), so the
    comparison is independent of both N.I.N.A.'s timezone and the host's.
    """
    if max_age_days is None:
        return True
    if session_start is None:
        return True
    shot_at = _exposure_instant(row)
    if shot_at is None:
        return False
    if session_start.tzinfo is not None:
        session_start = session_start.astimezone(UTC).replace(tzinfo=None)
    window = timedelta(days=max_age_days)
    return session_start - window <= shot_at <= session_start + window


def _row_matches(
    row: dict[str, Any],
    image_type: str,
    *,
    filter_name: str | None = None,
    exposure: float | None = None,
    plan: ObservationPlan | None = None,
    pointing_index: int = 1,
    max_hfr: float | None = None,
    min_detected_stars: int | None = None,
    max_guiding_rms_arcsec: float | None = None,
    max_hfr_st_dev: float | None = None,
    max_age_days: int | None = None,
    session_start: datetime | None = None,
    inventory: PlanTokenInventory | None = None,
    reference: LightCalibrationReference | None = None,
) -> bool:
    """Whether a row matches its plan group and calibration reference.

    Darks use measured ``CameraTemp`` only; ``CameraTargetTemp`` is never a
    matching input.
    """
    if (row.get("image_type") or row.get("frame_type") or "").upper() != image_type:
        return False
    # Calibration progress is an acquisition count for files that can be
    # selected later. A pathless CSV row cannot be copied, so it must not
    # satisfy any flat/dark/bias group.
    if image_type != "LIGHT" and _usable_file_path(row) is None:
        return False
    if filter_name is not None and row.get("filter_name") != filter_name:
        return False
    if not _exposure_matches(row, exposure):
        return False
    if image_type == "LIGHT":
        if plan is not None and not _light_target_matches(
            plan, row, pointing_index=pointing_index, inventory=inventory
        ):
            return False
        return _quality_accepted(
            row, max_hfr, min_detected_stars, max_guiding_rms_arcsec, max_hfr_st_dev
        )
    if not _within_age(row, max_age_days, session_start):
        return False
    if image_type == "DARK" and reference is not None:
        if reference.gains:
            gain = _row_int(row, "gain")
            if gain is None or gain not in reference.gains:
                return False
        if reference.offsets:
            offset = _row_int(row, "offset")
            if offset is None or offset not in reference.offsets:
                return False
        if reference.binnings:
            binning = _row_binning(row)
            if binning is None or binning not in reference.binnings:
                return False
        if reference.temperatures:
            temperature = _row_sensor_temperature(row)
            if temperature is None or not any(
                abs(temperature - value) <= reference.temperature_tolerance_c
                for value in reference.temperatures
            ):
                return False
    return True


def frame_group_constraints(
    image_type: str, group: Any
) -> tuple[str | None, float | None]:
    """The ``(filter_name, exposure)`` one frame group asks ``_row_matches`` for.

    The single place the per-type matching rule is stated:

    - ``LIGHT`` — **both**: a light must match its group's filter *and*
      exposure, alongside the attribution token.
    - ``FLAT`` — ``filter_name`` only in this tuple. N.I.N.A.'s SkyFlat picks
      the exposure itself to hit a target signal level, so duration is ignored.
      The shared matcher also requires a usable path and calibration-window
      match.
    - ``DARK`` — ``exposure_time_seconds`` only: dark current scales with
      exposure time, so duration is part of what makes a dark usable.
    - ``BIAS`` — neither: every bias frame is equivalent.

    Branching on ``image_type`` (rather than reading which fields the
    pydantic group models happen to carry) also covers the plain-dict groups
    ``_junk_count`` surfaces, where a stray key would widen a match.
    """

    # Groups are pydantic models on both call paths but can surface as
    # plain dicts too — attribute access on a dict would raise.
    def field(name: str) -> Any:
        return group.get(name) if isinstance(group, dict) else getattr(group, name)

    if image_type == "FLAT":
        return (field("filter_name"), None)
    if image_type == "DARK":
        return (None, field("exposure_time_seconds"))
    if image_type == "BIAS":
        return (None, None)
    return (field("filter_name"), field("exposure_time_seconds"))


def _select_matching(
    rows: list[dict[str, Any]],
    image_type: str,
    *,
    filter_name: str | None = None,
    exposure: float | None = None,
    plan: ObservationPlan | None = None,
    pointing_index: int = 1,
    max_hfr: float | None = None,
    min_detected_stars: int | None = None,
    max_guiding_rms_arcsec: float | None = None,
    max_hfr_st_dev: float | None = None,
    max_age_days: int | None = None,
    session_start: datetime | None = None,
    inventory: PlanTokenInventory | None = None,
    reference: LightCalibrationReference | None = None,
) -> list[dict[str, Any]]:
    """The rows ``_row_matches`` accepts, in input order — ONE row pass.

    The shared selector behind every row-returning caller
    (``filter_metadata_rows``) and behind ``plan_progress``'s per-group
    counting (which credits ``len()`` of this, first-fit across a type's
    groups), so a predicate change can never land on one side only.
    """
    unique_rows, _diagnostics = deduplicate_imaging_rows(rows)
    return [
        row
        for row in unique_rows
        if _row_matches(
            row,
            image_type,
            filter_name=filter_name,
            exposure=exposure,
            plan=plan,
            pointing_index=pointing_index,
            max_hfr=max_hfr,
            min_detected_stars=min_detected_stars,
            max_guiding_rms_arcsec=max_guiding_rms_arcsec,
            max_hfr_st_dev=max_hfr_st_dev,
            max_age_days=max_age_days,
            session_start=session_start,
            inventory=inventory,
            reference=reference,
        )
    ]


def allocate_group_rows(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    image_type: str,
    *,
    pointing_index: int = 1,
    max_age_days: int | None = None,
    session_start: datetime | None = None,
    inventory: PlanTokenInventory | None = None,
    prefer: Callable[[dict[str, Any]], bool] | None = None,
    max_hfr: float | None = None,
    min_detected_stars: int | None = None,
    max_guiding_rms_arcsec: float | None = None,
    max_hfr_st_dev: float | None = None,
    reference_rows: list[dict[str, Any]] | None = None,
) -> list[list[dict[str, Any]]]:
    """Return each group's matches using first-fit claims over unique sources.

    One implementation backs both ``plan_progress`` (window-aware counting) and
    ``completion.plan_done`` (age-independent archive-done allocation), so a
    group can never mean different frames to the two policies.

    ``matched`` is every unclaimed row the group's constraints accept, in input
    order. Each group then claims ``matched[:total]`` by canonical source path,
    removing those identities from the pool the later groups see. When
    ``prefer`` is supplied, a stable sort moves rows it accepts ahead of the
    rest before claiming, so a required frame is taken from the preferred set
    first while any surplus stays available to later groups. Passing
    ``prefer=None`` leaves order, claims and results byte-for-byte unchanged.
    ``reference_rows`` can provide the full metadata set for dark matching
    when ``rows`` is a narrower candidate set (for example, timestamp-valid
    calibration rows in archive completion). Darks derive temperatures from
    measured ``CameraTemp`` only; ``CameraTargetTemp`` is never used.
    """
    groups = getattr(plan, f"{image_type.lower()}_frames")
    unclaimed, _diagnostics = deduplicate_imaging_rows(rows)
    reference = (
        light_calibration_reference(
            plan,
            rows if reference_rows is None else reference_rows,
            inventory=inventory,
        )
        if image_type.upper() == "DARK"
        else None
    )
    matched_groups: list[list[dict[str, Any]]] = []
    for group in groups:
        filter_name, exposure = frame_group_constraints(image_type, group)
        matched = _select_matching(
            unclaimed,
            image_type,
            filter_name=filter_name,
            exposure=exposure,
            plan=plan if image_type == "LIGHT" else None,
            pointing_index=pointing_index,
            max_hfr=max_hfr,
            min_detected_stars=min_detected_stars,
            max_guiding_rms_arcsec=max_guiding_rms_arcsec,
            max_hfr_st_dev=max_hfr_st_dev,
            max_age_days=max_age_days,
            session_start=session_start,
            inventory=inventory,
            reference=reference,
        )
        if prefer is not None and matched:
            # Stable: rows the predicate accepts keep their relative order
            # ahead of the ones it does not.
            matched = sorted(matched, key=lambda row: not prefer(row))
        matched_groups.append(matched)
        total = group.total_count
        if matched:
            # Claims are by canonical source path, never metadata-row
            # occurrence or Python object identity.
            claim: set[str] = set()
            for row in matched[:total]:
                key = canonical_file_identity(row.get("file_path"))
                if key is not None:
                    claim.add(key)
            keep: list[dict[str, Any]] = []
            for row in unclaimed:
                key = canonical_file_identity(row.get("file_path"))
                if key not in claim:
                    keep.append(row)
            unclaimed = keep
    return matched_groups


def _matched_group_rows(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    image_type: str,
    *,
    pointing_index: int,
    session_start: datetime,
    max_hfr: float | None = None,
    min_detected_stars: int | None = None,
    max_guiding_rms_arcsec: float | None = None,
    max_hfr_st_dev: float | None = None,
    inventory: PlanTokenInventory | None = None,
) -> list[list[dict[str, Any]]]:
    """Return each group's exact matches using plan_progress' first-fit claims."""
    return allocate_group_rows(
        plan,
        rows,
        image_type,
        pointing_index=pointing_index,
        max_age_days=plan.calibration_window_days,
        session_start=session_start,
        inventory=inventory,
        max_hfr=max_hfr,
        min_detected_stars=min_detected_stars,
        max_guiding_rms_arcsec=max_guiding_rms_arcsec,
        max_hfr_st_dev=max_hfr_st_dev,
    )


def _calibration_row_source(
    plan: ObservationPlan,
    row: dict[str, Any],
    *,
    inventory: PlanTokenInventory | None = None,
) -> CalibrationSource:
    """Classify a calibration row's recorded token without matching its group."""
    path = _usable_file_path(row)
    if path is None:
        return "unknown_source"

    return classify_plan_token(
        path,
        plan._base_plan_id(),
        len(plan.pointings),
        inventory=inventory,
    )


def _calibration_source_counts(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    image_type: str,
    *,
    pointing_index: int = 1,
    now: datetime | None = None,
    inventory: PlanTokenInventory | None = None,
) -> list[dict[str, int]]:
    """Count matched calibration rows by source for each first-fit group.

    The result aligns with ``plan_progress(...)[image_type.lower()]``. Counts
    include only rows accepted by the same type/filter/exposure/window rules
    and group allocation used for acquired_count.
    """
    image_type_upper = image_type.upper()
    if image_type_upper not in ("FLAT", "DARK", "BIAS"):
        raise ValueError(f"not a calibration image type: {image_type}")

    reference_now = now or datetime.now(UTC)
    if reference_now.tzinfo is not None:
        reference_now = reference_now.astimezone(UTC).replace(tzinfo=None)
    rows = _unique_metadata_rows(rows)
    session_start = (
        _session_start(plan, rows, pointing_index, inventory) or reference_now
    )
    matched_groups = _matched_group_rows(
        plan,
        rows,
        image_type_upper,
        pointing_index=pointing_index,
        session_start=session_start,
        inventory=inventory,
    )
    source_counts: list[dict[str, int]] = []
    for matched in matched_groups:
        counts = {
            "own_token_acquired": 0,
            "shared_pool_acquired": 0,
            "unknown_source_acquired": 0,
        }
        for row in matched:
            source = _calibration_row_source(plan, row, inventory=inventory)
            key = {
                "own_token": "own_token_acquired",
                "shared_pool": "shared_pool_acquired",
                "unknown_source": "unknown_source_acquired",
            }[source]
            counts[key] += 1
        source_counts.append(counts)
    return source_counts


def filter_metadata_rows(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    image_type: str,
    *,
    pointing_index: int = 1,
    max_age_days: int | None = None,
    now: datetime | None = None,
    inventory: PlanTokenInventory | None = None,
) -> list[dict[str, Any]]:
    """Rows attributed to `plan` for `image_type`.

    Lights match by the plan_id embedded in their file path (with the
    pointing_index suffix appended at load time); dark frames match the
    plan's exposure specs and any gain, offset, binning, or measured
    ``CameraTemp`` settings supplied by its attributed lights. Bias frames
    match by type alone (the bias spec has no exposure), and flat frames match
    by filter alone. Calibration is anchored
    to the plan's light session: a frame counts when it was shot within
    ``max_age_days`` of ``session_start`` on either side, where
    ``session_start`` is the earliest attributed light exposure (falling back
    to ``now`` when the plan has no lights yet). This selects the frames that
    are *attributable*; whether the plan still *demands* more of them is a
    separate question answered by :func:`plan_progress` (a window that has
    closed around ``now`` reports zero remaining).
    """
    rows = _unique_metadata_rows(rows)
    image_type_upper = image_type.upper()
    if image_type_upper == "LIGHT":
        # Deliberately NO filter/exposure constraints, unlike plan_progress
        # (which passes frame_group_constraints' LIGHT result, so each light
        # *group* counts only its own filter+exposure). This function answers
        # a different question — every frame attributable to this pointing,
        # across all its groups — so narrowing here would drop frames the
        # caller came to see. frame_group_constraints is therefore not
        # consulted for lights; that asymmetry is intentional, not drift.
        # The row pass itself is still the shared selector.
        return _select_matching(
            rows,
            "LIGHT",
            plan=plan,
            pointing_index=pointing_index,
            inventory=inventory,
        )
    groups: list[Any]
    if image_type_upper == "FLAT":
        groups = plan.flat_frames
    elif image_type_upper == "DARK":
        groups = plan.dark_frames
    elif image_type_upper == "BIAS":
        groups = plan.bias_frames
    else:
        return []
    reference = (
        light_calibration_reference(plan, rows, inventory=inventory)
        if image_type_upper == "DARK"
        else None
    )
    # Which constraints apply is NOT decided here: see frame_group_constraints.
    specs = [frame_group_constraints(image_type_upper, g) for g in groups]
    session_start = (
        _session_start(plan, rows, pointing_index, inventory)
        or now
        or datetime.now(UTC)
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        # Any spec matches ⇒ the row is in, appended ONCE (the break is the
        # dedup) — a multi-spec union, which is why this is one _row_matches
        # loop and not one _select_matching pass per spec (that would append
        # a row once per matching spec).
        for filter_name, exposure in specs:
            if _row_matches(
                row,
                image_type_upper,
                filter_name=filter_name,
                exposure=exposure,
                max_age_days=max_age_days,
                session_start=session_start,
                inventory=inventory,
                reference=reference,
            ):
                out.append(row)
                break
    return out


def plan_progress(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    *,
    pointing_index: int = 1,
    max_hfr: float | None = None,
    min_detected_stars: int | None = None,
    max_guiding_rms_arcsec: float | None = None,
    max_hfr_st_dev: float | None = None,
    now: datetime | None = None,
    inventory: PlanTokenInventory | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Acquired/remaining counts per exposure group for one pointing.

    Lights count by attribution (plan id in the file path) plus the optional
    quality thresholds. The thresholds are always PASSED IN by the caller:
    this function never reads the plan's ``quality`` section itself, which is
    what keeps ``audit_plans`` and the archive free of it — they call this
    with no thresholds and get a pure "what is on disk" count. Calibration
    (flat/dark/bias) is anchored to the earliest attributed light, and is
    reported in two parts. Darks use measured ``CameraTemp`` only;
    ``CameraTargetTemp`` is never used.

    * ``acquired_count`` — every matching row this group sees before its
      quota is claimed (first-fit, plan order). It can exceed ``total_count``
      when a later group could still use the same rows; the field is a match
      count, not a unique credited count. Always truthful, whether or not the
      window is still open.

    Each frame is credited toward at most ONE group of its type: each group
    claims up to ``total_count`` of its matches by canonical source identity
    and removes them from the pool later groups see. Overlapping groups —
    duplicate light groups sharing filter+exposure, or two flat groups on one
    filter, where flat matching deliberately ignores exposure — must not
    report a plan complete at half its ask; the sum of a type's remaining
    counts always equals ``total − unique matching frames``.
    * ``remaining_count`` — what the plan still demands. While ``now`` sits
      inside the window this is ``total - acquired``; once ``now`` falls
      outside it, no frame shot now could ever be credited, so remaining is
      reported as ``0`` rather than an unsatisfiable deficit (which would
      otherwise re-trigger acquisition on every later run).
    * ``deficit_count`` — the raw ``total - acquired`` (floored at 0), on
      lights and calibration alike, *never* adjusted for the window. This is
      the field completion checks must read: a window that closed with
      frames still missing leaves ``remaining_count`` 0 but ``deficit_count``
      positive, and only the latter separates "finished" from "window
      expired with deficits".

    Calibration group items therefore also carry ``window_open`` (bool) and
    ``window_end`` (the window's upper bound, ``anchor + window``, rendered in
    the host's local time with its UTC offset — the arithmetic behind it runs
    on naive UTC), so a zero remaining can be told apart from a finished plan.
    They also carry ``paths`` — the sorted, deduplicated recorded
    ``file_path`` values of the frames behind ``acquired_count``, so a caller
    can read or verify the exact calibration sources (archive/purge
    decisions) without re-deriving the matching rules. Light items carry none
    of those three, but do carry ``surplus_count`` — unique
    matching light frames beyond the SUM of the plan's light group totals,
    assigned to the earliest groups that have unclaimed extras. Overlapping
    groups therefore cannot manufacture surplus: a row a later group can
    still claim is not surplus. It cannot exceed zero for calibration, so it
    is lights-only.

    ``surplus_count`` exists because ``acquired_count`` is cumulative across
    every run of the plan while ``total_count`` is a per-plan constant. A
    ``mode=full`` re-shoot asks N.I.N.A. for ``total_count`` *more* frames,
    but older frames keep satisfying the plan, so ``remaining_count`` stays 0
    and ``complete`` stays true whether the re-shoot delivered all of them or
    a handful. Surplus is the one signal here that a re-shoot happened at all;
    it is a flag to investigate, not a verdict — a target legitimately shot on
    several nights accumulates the same surplus. ``audit_plans`` and the
    per-date frame folders are what separate those two cases.
    """
    # `now` defaults to the host clock in UTC; an aware caller value is
    # converted to UTC, and a naive one is taken as already-UTC — the same
    # convention `_exposure_instant` applies to the CSV stamps, so the two
    # sides of the window comparison always share one clock.
    reference_now = now or datetime.now(UTC)
    if reference_now.tzinfo is not None:
        reference_now = reference_now.astimezone(UTC).replace(tzinfo=None)
    rows = _unique_metadata_rows(rows)
    session_start = (
        _session_start(plan, rows, pointing_index, inventory) or reference_now
    )
    window = timedelta(days=plan.calibration_window_days)
    window_open = session_start - window <= reference_now <= session_start + window
    window_end = session_start + window
    dark_reference = (
        light_calibration_reference(plan, rows, inventory=inventory)
        if plan.dark_frames
        else LightCalibrationReference()
    )

    def group(image_type: str, groups: list[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        matched_groups = _matched_group_rows(
            plan,
            rows,
            image_type,
            pointing_index=pointing_index,
            session_start=session_start,
            max_hfr=max_hfr,
            min_detected_stars=min_detected_stars,
            max_guiding_rms_arcsec=max_guiding_rms_arcsec,
            max_hfr_st_dev=max_hfr_st_dev,
            inventory=inventory,
        )
        # Surplus is a plan-wide fact: unique light frames beyond the sum of
        # all light group totals. Computing it per group from ``len(matched)``
        # would count rows that a later overlapping group can still claim.
        light_surplus = 0
        if image_type == "LIGHT":
            light_total = sum(int(g.total_count) for g in groups)
            seen: set[Any] = set()
            for matched in matched_groups:
                for row in matched:
                    identity = canonical_file_identity(row.get("file_path"))
                    if identity is not None:
                        seen.add(identity)
            light_surplus = max(len(seen) - light_total, 0)
        for g, matched in zip(groups, matched_groups, strict=True):
            data = g.model_dump()
            total = data["total_count"]
            acquired = len(matched)
            item: dict[str, Any] = {
                **data,
                "acquired_count": acquired,
                "remaining_count": max(total - acquired, 0),
                # Raw shortfall, never window-adjusted — the field any
                # completion check must read (see deficit_count in the
                # docstring; `remaining_count` above is the acquisition
                # answer and reads 0 once the window closes).
                "deficit_count": max(total - acquired, 0),
            }
            if image_type == "LIGHT":
                # Lights-only: calibration is pool-credited by type+filter
                # across plans, so a surplus there would be permanent noise
                # on every plan. This is also the one field that catches a
                # truncated mode=full re-shoot (acquired is cumulative, so
                # `remaining_count` stays 0 either way — see the docstring).
                extra = max(acquired - total, 0)
                surplus = min(extra, light_surplus)
                light_surplus -= surplus
                item["surplus_count"] = surplus
            if image_type != "LIGHT":
                item["window_open"] = window_open
                # window_end is a naive-UTC instant; attach UTC so it renders
                # in the host's local zone with the offset kept.
                item["window_end"] = to_local_display(window_end.replace(tzinfo=UTC))
                # The exact sources behind acquired_count, so a caller can
                # read/verify the frames themselves (archive, purge, manual
                # inspection) without re-deriving the matching rules. Lights
                # are deliberately excluded: their per-pointing lists are
                # large and the plan token already locates them.
                item["paths"] = sorted(
                    path
                    for row in matched
                    if (path := _usable_file_path(row)) is not None
                )
                if not window_open:
                    item["remaining_count"] = 0
                if image_type == "DARK" and not dark_reference.is_empty():
                    item["reference"] = {
                        "gains": sorted(dark_reference.gains),
                        "offsets": sorted(dark_reference.offsets),
                        "binnings": [
                            f"{x}x{y}" for x, y in sorted(dark_reference.binnings)
                        ],
                        "temperatures": sorted(dark_reference.temperatures),
                        "temperature_tolerance_c": (
                            dark_reference.temperature_tolerance_c
                        ),
                        "preferred_gain": dark_reference.preferred_gain,
                        "preferred_offset": dark_reference.preferred_offset,
                        "preferred_binning": (
                            f"{dark_reference.preferred_binning[0]}x"
                            f"{dark_reference.preferred_binning[1]}"
                            if dark_reference.preferred_binning
                            else None
                        ),
                        "preferred_temperature": (dark_reference.preferred_temperature),
                    }
            out.append(item)
        return out

    return {
        "light": group("LIGHT", plan.light_frames),
        "flat": group("FLAT", plan.flat_frames),
        "dark": group("DARK", plan.dark_frames),
        "bias": group("BIAS", plan.bias_frames),
    }


def group_verdict(item: dict[str, Any]) -> Verdict:
    """The one answer to "is this exposure group satisfied?".

    Every consumer that must separate *finished* from *expired with frames
    still missing* reads this rule instead of re-deriving it:

    - ``acquired_count >= total_count`` → ``complete``. Satisfied means the
      frames EXIST, cumulative across runs.
    - Otherwise a closed calibration window (``window_open is False``) →
      ``expired_with_deficit``: no frame shot now could ever be credited, so
      the deficit is permanent until ``calibration_window_days`` is raised
      or a new plan is written — a sequence run cannot fix it.
    - Otherwise → ``incomplete``: shoot more.

    ``remaining_count`` is deliberately NOT consulted: ``plan_progress``
    zeroes it once a calibration window closes precisely so no later run
    wastes twilight on uncreditable frames, which makes it an acquisition
    answer, never a completion answer. A light item carries no
    ``window_open`` at all, so lights can only be complete or incomplete.
    """
    acquired = int(item.get("acquired_count", 0))
    total = int(item.get("total_count", 0))
    if acquired >= total:
        return "complete"
    if item.get("window_open") is False:
        return "expired_with_deficit"
    return "incomplete"


def progress_verdict(progress: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Roll one pointing's ``plan_progress`` groups into a pane verdict.

    ``status`` is the worst group verdict with precedence
    ``expired_with_deficit`` > ``incomplete`` > ``complete`` — a pointing is
    done only when *every* group of *every* type is satisfied, and an
    expired deficit outranks ordinary incompleteness because the two need
    opposite fixes (write a new plan / raise the window vs. shoot more).

    Returns ``status``, plus the derived booleans ``complete`` and
    ``expired_with_deficit`` (the fields ``get_plan_progress`` reports per
    pointing). A progress dict with no groups at all is vacuously complete.
    """
    statuses = [group_verdict(item) for items in progress.values() for item in items]
    if "expired_with_deficit" in statuses:
        status: Verdict = "expired_with_deficit"
    elif "incomplete" in statuses:
        status = "incomplete"
    else:
        status = "complete"
    return {
        "status": status,
        "complete": status == "complete",
        "expired_with_deficit": status == "expired_with_deficit",
    }


def plan_with_remaining(
    plan: ObservationPlan, progress: dict[str, list[dict[str, Any]]]
) -> ObservationPlan:
    """Drop finished groups and shrink the rest to what still remains.

    The rewrite MUST NOT change the plan's identity. An unpinned plan
    (empty ``plan_id``) derives its id by hashing its own JSON
    (``_base_plan_id``), so reducing a group's ``total_count`` here would
    mint a DIFFERENT id than the file on disk derives — the emitted
    ``_{plan-…}_`` token would then differ from what ``get_plan_progress``
    and ``audit_plans`` count against (they read the file as written), and
    it would shift again every night as ``remaining`` shrinks: frames
    re-attribute forever and the plan never completes. The base id is
    therefore taken from the plan AS WRITTEN — before any frame count
    changes — and stamped onto the copy when ``plan_id`` is empty, so
    ``_base_plan_id()`` returns that literal instead of re-hashing (this
    is exactly what ``nina-pin-id`` does to the file, done in memory for
    the lifetime of the rewrite). An explicit ``plan_id`` already wins
    over the hash and is left untouched.
    """

    def rebuild(groups: list[Any], key: str) -> list[Any]:
        out: list[Any] = []
        for g, item in zip(groups, progress[key], strict=True):
            remaining = item["remaining_count"]
            if remaining <= 0:
                continue
            out.append(type(g)(**{**g.model_dump(), "total_count": remaining}))
        return out

    update: dict[str, Any] = {
        "light_frames": rebuild(plan.light_frames, "light"),
        "flat_frames": rebuild(plan.flat_frames, "flat"),
        "dark_frames": rebuild(plan.dark_frames, "dark"),
        "bias_frames": rebuild(plan.bias_frames, "bias"),
    }
    if not plan.plan_id:
        update["plan_id"] = plan._base_plan_id()
    return plan.model_copy(update=update)
