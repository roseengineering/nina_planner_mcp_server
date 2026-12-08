"""Resolve the live imaging root and read its frame-attribution metadata."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import anyio

from .imaging import read_imaging_csv
from .models.profile import ObservatoryProfile
from .tools import equipment as equipment_tools

_CALIBRATION_TYPES = ("dark", "bias", "flat")
# N.I.N.A. 3.2+ supports per-image-type patterns; a blank one falls back to
# the generic FilePattern (ImageFileSettings.GetFilePattern). This mirrors
# audit_plans' orphan exemption (tools/plans.py `_CALIBRATION_POOL_RE`).
_CALIBRATION_POOL_RE = re.compile(
    r"^(DARK|FLAT|BIAS|CAL|CALIBRATION)(?:[_-].*)?\Z",
    re.IGNORECASE,
)
_TARGET_TOKEN = "$$TARGETNAME$$"
_IMAGE_TYPE_TOKEN = "$$IMAGETYPE$$"
_SESSION_TOKENS = ("$$DATEMINUS12$$", "$$APPLICATIONSTARTDATE$$")

# One top-level folder per type and night. The plan token stays in the
# filename so ownership diagnostics and archive junk diversion still work.
RECOMMENDED_CALIBRATION_PATTERN = (
    r"$$IMAGETYPE$$_$$DATEMINUS12$$\$$DATETIME$$_$$TARGETNAME$$_"
    r"$$FILTER$$_$$EXPOSURETIME$$s_$$FRAMENR$$"
)

_LAYOUT_SEVERITY = {
    "inside_plan": 3,
    "mixed_with_lights": 2,
    "single_calibration_root": 1,
    "pool": 0,
    "unknown": -1,
}
_LAYOUT_CONSEQUENCE = {
    "inside_plan": (
        "that plan's top-level folder (and, for a single-pointing plan, its lights)"
    ),
    "mixed_with_lights": "that night's top-level folder (and its lights)",
    "single_calibration_root": "the whole calibration library",
}


async def resolve_imaging_root_and_profile() -> tuple[Path, ObservatoryProfile]:
    """The site profile and its image save path, mapped for this host.

    Raises:
        Exception: N.I.N.A. could not be reached to read the profile.
    """
    profile = await equipment_tools.get_site_profile()
    return Path(profile.local_image_save_path), profile


async def resolve_imaging_root() -> Path:
    """The site profile's image save path, mapped for this host.

    Raises:
        Exception: N.I.N.A. could not be reached to read the profile.
    """
    root, _profile = await resolve_imaging_root_and_profile()
    return root


def _override_root(imaging_root: str | None, error: type[Exception]) -> Path | None:
    """Validate ``--imaging-root``; ``None`` when the profile must be queried."""
    if not imaging_root:
        return None
    root = Path(imaging_root).expanduser()
    if not root.is_dir():
        raise error(f"--imaging-root does not exist or is not a directory: {root}")
    return root


def _root_error(exc: Exception, error: type[Exception], command: str) -> Exception:
    """Wrap any profile-resolution failure in the caller's CLI error type."""
    return error(
        "cannot resolve the imaging root from the N.I.N.A. site profile "
        f"({exc}). Is NINA running? Pass --imaging-root to {command} "
        "without NINA."
    )


async def resolve_cli_root_and_profile(
    imaging_root: str | None, error: type[Exception], command: str
) -> tuple[Path, ObservatoryProfile | None]:
    """The imaging root and site profile for a CLI run.

    ``--imaging-root`` bypasses N.I.N.A. and returns ``(root, None)``: callers
    that want profile-derived advice must treat the profile as best-effort.

    Args:
        imaging_root: The ``--imaging-root`` value, or ``None``.
        error: Exception class raised for every resolution failure.
        command: CLI name used in the hint (``archive``, ``purge``).

    Raises:
        error: The override is not a directory, or NINA's profile is unreachable.
    """
    root = _override_root(imaging_root, error)
    if root is not None:
        return root, None
    try:
        return await resolve_imaging_root_and_profile()
    except Exception as exc:  # noqa: BLE001 - surface any NINA/profile failure
        raise _root_error(exc, error, command) from exc


async def resolve_cli_root(
    imaging_root: str | None, error: type[Exception], command: str
) -> Path:
    """The imaging root for a CLI run: ``--imaging-root`` if given, else NINA's.

    Unlike :func:`resolve_cli_root_and_profile`, this leaves the profile fetch
    on :func:`resolve_imaging_root` — the seam purge and its tests patch.

    Args:
        imaging_root: The ``--imaging-root`` value, or ``None``.
        error: Exception class raised for every resolution failure.
        command: CLI name used in the hint (``archive``, ``purge``).

    Raises:
        error: The override is not a directory, or NINA's profile is unreachable.
    """
    root = _override_root(imaging_root, error)
    if root is not None:
        return root
    try:
        return await resolve_imaging_root()
    except Exception as exc:  # noqa: BLE001 - surface any NINA/profile failure
        raise _root_error(exc, error, command) from exc


def _effective_calibration_pattern(
    profile: ObservatoryProfile, image_type: str
) -> tuple[str, bool]:
    """``(pattern, explicit)`` for one calibration type, NINA's fallback applied."""
    specific = getattr(profile, f"file_pattern_{image_type}", None)
    if specific is not None and specific.strip():
        return specific.strip(), True
    return (profile.file_pattern or "").strip(), False


def _top_level_segment(pattern: str) -> str:
    """The first nonempty path segment of a N.I.N.A. file pattern."""
    return next((part for part in re.split(r"[\\/]+", pattern) if part), "")


def _has_session_token(segment: str) -> bool:
    upper = segment.upper()
    return any(token in upper for token in _SESSION_TOKENS)


def _calibration_area(
    profile: ObservatoryProfile, image_type: str, generic_top: str
) -> dict[str, Any]:
    """Classify one calibration type's effective pattern by its top-level dir."""
    pattern, explicit = _effective_calibration_pattern(profile, image_type)
    top = _top_level_segment(pattern)
    if not pattern:
        status = "unknown"
    elif _TARGET_TOKEN in top.upper():
        status = "inside_plan"
    elif _IMAGE_TYPE_TOKEN in top.upper():
        status = "pool" if _has_session_token(top) else "single_calibration_root"
    elif _CALIBRATION_POOL_RE.match(top):
        status = "pool" if _has_session_token(top) else "single_calibration_root"
    elif top.upper() == generic_top.upper():
        # The calibration pattern is the generic light pattern, so they share
        # the top-level folder (e.g. the default $$DATEMINUS12$$ root).
        status = "mixed_with_lights"
    elif _has_session_token(top):
        status = "pool"
    else:
        status = "single_calibration_root"
    return {
        "explicit": explicit,
        "pattern": pattern,
        "top_level": top,
        "status": status,
    }


def _join_names(names: list[str]) -> str:
    """``["A"]`` → ``A``; ``["A", "B", "C"]`` → ``A, B and C``."""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _calibration_layout_message(areas: dict[str, dict[str, Any]], status: str) -> str:
    """The user-facing advisory for a layout that couples calibration to purge."""
    grouped: dict[tuple[str, str], list[str]] = {}
    for image_type in _CALIBRATION_TYPES:
        area = areas[image_type]
        grouped.setdefault((area["status"], area["top_level"]), []).append(
            image_type.upper()
        )
    parts = []
    for (area_status, top), names in grouped.items():
        label = _join_names(names)
        if area_status == "inside_plan":
            parts.append(f"{label} → {top} (plan-owned folder)")
        elif area_status == "mixed_with_lights":
            parts.append(f"{label} → {top} (shared with lights)")
        elif area_status == "single_calibration_root":
            parts.append(f"{label} → {top} (single root, no date token)")
        elif area_status == "pool":
            parts.append(f"{label} → {top or '(none)'} (pooled)")
        else:
            parts.append(f"{label} (pattern unknown)")
    consequence = _LAYOUT_CONSEQUENCE[status]
    return "\n".join(
        [
            "Calibration layout: " + "; ".join(parts) + ".",
            "nina-purge treats a top-level folder as one unit, so one retained "
            f"calibration frame can hold {consequence} until the calibration "
            "retention age (365 days by default) expires.",
            "Recommended for FilePatternDARK / FilePatternBIAS / FilePatternFLAT "
            "(N.I.N.A. 3.2+):",
            RECOMMENDED_CALIBRATION_PATTERN,
            "This puts calibration in DARK_2026-12-07/, FLAT_2026-12-07/ and "
            "BIAS_2026-12-07/ — outside $$TARGETNAME$$, while the plan token "
            "in the filename still lets nina-archive preserve uncredited "
            "own-token frames to junk/.",
            "Existing frames keep their recorded paths; this affects future "
            "acquisitions only.",
        ]
    )


def calibration_layout(profile: ObservatoryProfile) -> dict[str, Any]:
    """Assess whether calibration frames land outside plan folders.

    Mirrors N.I.N.A.'s per-type fallback: a blank ``FilePatternDARK``,
    ``FilePatternBIAS`` or ``FilePatternFLAT`` uses the generic ``FilePattern``.
    Only the first path segment matters — that is the top-level directory
    ``nina-purge`` treats as one quarantine unit.

    Returns ``assessed``, the worst ``status``, ``recommended``, the suggested
    ``recommended_pattern``, per-type details and a user-facing ``message``.
    """
    generic_top = _top_level_segment((profile.file_pattern or "").strip())
    areas = {
        image_type: _calibration_area(profile, image_type, generic_top)
        for image_type in _CALIBRATION_TYPES
    }
    statuses = [area["status"] for area in areas.values()]
    known = [status for status in statuses if status != "unknown"]
    status = max(known, key=lambda item: _LAYOUT_SEVERITY[item]) if known else "unknown"
    recommended = status in (
        "inside_plan",
        "mixed_with_lights",
        "single_calibration_root",
    )
    return {
        "assessed": all(status != "unknown" for status in statuses),
        "status": status,
        "recommended": recommended,
        "recommended_pattern": RECOMMENDED_CALIBRATION_PATTERN,
        "types": areas,
        "message": _calibration_layout_message(areas, status) if recommended else "",
    }


async def read_metadata(image_type: str | None = None) -> list[dict[str, Any]]:
    """Attributed frame rows from every visible ``ImageMetaData.csv``.

    The CSV walk is blocking I/O, so it runs in a worker thread.

    Args:
        image_type: Restrict to one frame type (``light``/``dark``/``bias``/``flat``);
            ``None`` matches all four in a single tree walk.

    Raises:
        FileNotFoundError: The imaging root does not exist on this host.
        Exception: N.I.N.A. could not be reached to read the profile.
    """
    root = await resolve_imaging_root()
    return await anyio.to_thread.run_sync(
        lambda: read_imaging_csv(root=root, image_type=image_type)
    )
