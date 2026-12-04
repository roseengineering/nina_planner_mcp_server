"""Read and attribute the imaging tree's ``ImageMetaData.csv`` records.

Frames are discovered by walking the profile's image save path for visible
directories only (hidden/tool/snapshot trees are pruned), and a row whose
recorded file is no longer on disk is dropped so no frame is credited that
nobody can open. Windows drive paths are mapped onto this host through
``NINA_DRIVE_MOUNT``.
"""

from __future__ import annotations

import csv
import logging
import os
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, overload

from .nina_utils import to_snake

_LOG = logging.getLogger(__name__)

# Tool/cache trees that must never be searched for frame or plan data:
# dependency dirs (npm/uv) and byte-code caches hold hundreds of unrelated
# files. Hidden dirs (.git, .opencode, .venv — and on SMB mounts .snapshot
# and .Trashes) are excluded by _walk_visible itself, so their copied trees
# can never duplicate CSV rows (double attribution) or inflate frame counts.
_PRUNED_DIR_NAMES = frozenset({"node_modules", "__pycache__"})

# The frame types ImageMetaData.csv rows are attributed under. A read that
# does not ask for one specific type matches exactly these, in one pass.
FRAME_TYPES = ("light", "dark", "bias", "flat")
_FRAME_TYPES_UPPER = tuple(t.upper() for t in FRAME_TYPES)

# A detected-star count is a real per-frame star count, so its magnitude is
# bounded. ``Decimal.adjusted()`` is the exponent of the most significant
# digit: requiring it to stay below this many decimal digits admits every
# plausible count (including adjacent large integers beyond float precision,
# such as 9007199254740993) while rejecting absurd exponents and
# thousands-of-digits literals BEFORE ``to_integral_value``/``int`` would
# materialize an enormous integer or digit string.
_MAX_DETECTED_STARS_DIGITS = 19

# Fingerprint-only plan-token parser for duplicate-attribution comparison. It is
# deliberately broader than progress._PLAN_TOKEN_RE, which stays conservative
# for attribution and audit ownership: this parser accepts the whole plan-ID
# schema alphabet (``[A-Za-z0-9.\-]+``), so an ID whose first character is
# ``.`` or ``-`` is a real token, and its wrapper characters are zero-width
# lookarounds that are never consumed, so two tokens sharing one delimiter
# (``_M31.center_2026plan_``) both surface. Its output only feeds duplicate
# comparison in this module and never decides ownership or progress credit.
_FINGERPRINT_PLAN_TOKEN_RE = re.compile(
    r"(?<=_)([A-Za-z0-9.\-]+)(?=_)"
    r"|(?<=\[)([A-Za-z0-9.\-]+)(?=\])"
    r"|(?<=\()([A-Za-z0-9.\-]+)(?=\))"
)


def _prunable_dir(name: str) -> bool:
    """True when a directory must be skipped by every tree walk."""
    return name.startswith(".") or name in _PRUNED_DIR_NAMES


def _walk_visible(root: Path) -> Iterator[tuple[Path, list[str]]]:
    """``os.walk`` over ``root`` that never enters hidden or tool directories.

    Yields ``(directory, sorted file names)`` for every *visible* directory,
    depth-first. Directories are pruned in place, so a share's snapshot or
    trash copies (``.snapshot``, ``.Trashes``) can never be mistaken for
    fresh frames (see ``_PRUNED_DIR_NAMES`` above). Directory symlinks are
    not followed (``os.walk`` default), so a symlink cycle cannot hang an
    unattended audit. Hidden *files* are yielded as-is; only directory
    descent is restricted.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _prunable_dir(d))
        yield Path(dirpath), sorted(filenames)


def visible_rglob(root: Path, name: str) -> list[Path]:
    """Files named ``name`` anywhere under ``root``, hidden/tool dirs skipped.

    ``root.rglob(name)`` equivalent with the ``_walk_visible`` prune rule.
    """
    return [
        directory / name for directory, names in _walk_visible(root) if name in names
    ]


def windows_to_local(windows_path: str, drive_mount: str | None = None) -> Path:
    r"""Map a Windows path onto this host's filesystem.

    On Windows the path is returned unchanged; elsewhere a drive-rooted path
    (``Z:\\landing\\...``) is rebased under ``drive_mount`` (defaulting to
    ``NINA_DRIVE_MOUNT``, else ``/mnt/<drive>``). Drive-less paths pass
    through verbatim. No I/O is performed — the mount need not exist yet.
    """
    if sys.platform == "win32":
        return Path(windows_path)
    win = PureWindowsPath(windows_path)
    if not win.drive:
        return Path(windows_path)
    if drive_mount is None:
        drive_mount = os.environ.get("NINA_DRIVE_MOUNT")
    mount = drive_mount or f"/mnt/{win.drive[0].lower()}"
    return Path(mount).joinpath(*win.parts[1:])


def read_weather_rows(type_dir: Path) -> dict[str, dict[str, Any]]:
    """Read per-exposure weather samples from a directory's ``WeatherData.csv``.

    Returns a dict mapping ``exposure_number`` (as a string) to the snake_cased
    weather row. If ``WeatherData.csv`` is absent, empty, or unreadable, returns
    an empty dict so callers degrade cleanly rather than failing an archive.
    """
    path = type_dir / "WeatherData.csv"
    if not path.is_file():
        return {}
    try:
        rows = _read_csv(path)
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        exp_nr = str(r.get("exposure_number", "")).strip()
        if exp_nr:
            out[exp_nr] = r
    return out


def _read_csv(path: Path) -> list[dict[str, Any]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return [{to_snake(k): v for k, v in row.items()} for row in csv.DictReader(f)]


def _resolve_image_path(
    file_path: str | None,
    bases: tuple[Path, ...] = (),
) -> str | None:
    if not file_path:
        return None
    p = Path(windows_to_local(file_path))
    if p.is_absolute():
        return str(p)
    for base in bases:
        candidate = Path(base) / p
        if candidate.is_file():
            return str(candidate)
    return str(p)


def _resolve_existing_file(
    file_path: str | None,
    bases: tuple[Path, ...] = (),
) -> str | None:
    if not file_path:
        return None
    resolved = _resolve_image_path(file_path, bases)
    if resolved and Path(resolved).is_file():
        return resolved
    return None


def canonical_file_identity(
    path: str | Path | None,
    bases: tuple[Path, ...] = (),
) -> str | None:
    """Return the host-canonical identity of a usable metadata file path.

    Windows drive mapping and the reader's relative-path conventions are
    applied before resolving the path. ``strict=False`` keeps the identity
    stable for callers that inspect rows after a file disappears, while
    resolving existing symlinks so aliases of one source collapse together.
    Hard links remain distinct because identity is path-based, not inode-based.
    """
    raw = str(path).strip() if path is not None else ""
    if not raw:
        return None
    resolved = _resolve_image_path(raw, bases=bases)
    if not resolved:
        return None
    absolute = Path(resolved).resolve(strict=False)
    return os.path.normcase(str(absolute))


def _normalized_timestamp(value: Any) -> str:
    if value is None or value == "":
        return ""
    raw = str(value).strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC)
    else:
        # Progress treats naive ExposureStartUTC values as already-UTC.
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.isoformat()


def _normalized_number(value: Any) -> str:
    if value is None or value == "":
        return ""
    try:
        return str(float(value))
    except (TypeError, ValueError):
        return str(value).strip()


def _normalized_binning(value: Any) -> str:
    """Canonical fingerprint for binning metadata, preserving invalid values."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if text == "1":
        return "1x1"
    match = re.fullmatch(r"([0-9]+)\s*[xX]\s*([0-9]+)", text)
    if match is None:
        return f"invalid:{text}"
    try:
        x, y = int(match.group(1)), int(match.group(2))
    except ValueError:
        return f"invalid:{text}"
    if x < 1 or y < 1:
        return f"invalid:{text}"
    return f"{x}x{y}"


def _detected_stars_count(value: Any) -> int | None:
    """Parse an exact detected-star count, or ``None`` when not a valid count.

    Only finite, non-negative integers are counts. ``Decimal`` (not ``float``)
    keeps adjacent large integers distinct, while equivalent integral decimal
    and exponent spellings (``"100"``, ``"100.0"``, ``"1e2"``) denote the same
    count. Fractional, non-finite, negative, blank, and malformed values are
    rejected rather than truncated or rounded. A count is also bounded in
    magnitude (``_MAX_DETECTED_STARS_DIGITS``), so an absurd exponent or a
    thousands-of-digits literal is rejected instead of being materialized as
    an enormous integer.
    """
    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:
        return None
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    # Exact zero is one count however the exponent is spelled: "0", "0.0",
    # "0e19" and "-0" all compare equal, and a huge zero exponent must not hit
    # the magnitude bound below ("0e19".adjusted() is 19).
    if parsed == 0:
        return 0
    # Bound the magnitude before integral conversion: a finite exponent can
    # still be astronomically large ("1e5000") or a literal can carry
    # thousands of digits, and both must be rejected without allocating a
    # huge int/str (or raising) further down.
    if parsed.adjusted() >= _MAX_DETECTED_STARS_DIGITS:
        return None
    integral = parsed.to_integral_value()
    if parsed != integral:
        return None
    return int(integral)


def _normalized_detected_stars(value: Any) -> str:
    """Canonical fingerprint for ``detected_stars`` across duplicate rows.

    Valid counts canonicalize to their exact integer string. Missing or blank
    values keep the existing empty-string fingerprint, and invalid non-empty
    values get an ``invalid:``-prefixed form that can never equal a valid
    count, so they compare deterministically instead of raising or becoming a
    falsified zero.
    """
    if value is None:
        return ""
    try:
        text = str(value).strip()
    except Exception:
        return "invalid:<unprintable>"
    if not text:
        return ""
    count = _detected_stars_count(text)
    if count is not None:
        return str(count)
    return f"invalid:{text}"


def _parsed_plan_tokens(path: str | None) -> tuple[str, ...]:
    """Extract complete delimited plan tokens for duplicate-attribution checks.

    Token values are normalized to a sorted, unique tuple so a token's wrapper
    form (underscore, bracket, or parenthesis) and its position in the path
    cannot make otherwise identical metadata compare unequal. This is a
    fingerprint-only parser: it accepts the full plan-ID schema alphabet, so
    schema-valid IDs such as ``.foo``, ``-foo``, ``M31.center`` and
    ``2026plan`` are fingerprinted, pane tokens (``M31.center-1``) stay
    distinct, and two tokens sharing one delimiter are both captured. It never
    decides plan ownership or progress credit — ``progress`` keeps its own
    conservative attribution parser.
    """
    if not path:
        return ()
    return tuple(
        sorted(
            {
                next(value for value in match.groups() if value is not None)
                for match in _FINGERPRINT_PLAN_TOKEN_RE.finditer(path)
            }
        )
    )


def _matching_metadata(row: dict[str, Any]) -> dict[str, str | tuple[str, ...]]:
    image_type = (row.get("image_type") or row.get("frame_type") or "").upper()
    values: dict[str, str | tuple[str, ...]] = {
        "image_type": image_type,
        "filter_name": str(row.get("filter_name") or ""),
        "duration": _normalized_number(row.get("duration")),
        "exposure_start_utc": _normalized_timestamp(row.get("exposure_start_utc")),
        "hfr": _normalized_number(row.get("hfr")),
        "hfr_st_dev": _normalized_number(row.get("hfr_st_dev")),
        "detected_stars": _normalized_detected_stars(row.get("detected_stars")),
        "guiding_rms_arc_sec": _normalized_number(row.get("guiding_rms_arc_sec")),
        "gain": _normalized_number(row.get("gain")),
        "offset": _normalized_number(row.get("offset")),
        "binning": _normalized_binning(row.get("binning")),
        "camera_temp": _normalized_number(row.get("camera_temp")),
        "camera_target_temp": _normalized_number(row.get("camera_target_temp")),
        "plan_tokens": _parsed_plan_tokens(row.get("file_path")),
    }
    return values


def deduplicate_imaging_rows(
    rows: list[dict[str, Any]],
    *,
    image_type: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collapse identical canonical-path rows and exclude conflicting files.

    The optional type filter is deliberately applied after duplicate groups
    are compared, so a LIGHT/DARK disagreement cannot be hidden by requesting
    only LIGHT. Diagnostics are dictionaries with ``source_path``,
    ``identity``, ``conflicting_fields`` and a human-readable ``message``.
    Pathless rows have no shared identity and are preserved individually;
    calibration matching separately rejects them.
    """
    first_rows: dict[str, dict[str, Any]] = {}
    first_values: dict[str, dict[str, str | tuple[str, ...]]] = {}
    conflicts: dict[str, set[str]] = {}
    order: list[tuple[str, dict[str, Any]]] = []

    for row in rows:
        identity = canonical_file_identity(row.get("file_path"))
        if identity is None:
            order.append(("", row))
            continue
        values = _matching_metadata(row)
        if identity not in first_rows:
            first_rows[identity] = row
            first_values[identity] = values
            order.append((identity, row))
            continue
        previous = first_values[identity]
        conflicts.setdefault(identity, set()).update(
            field for field in values if values[field] != previous[field]
        )

    diagnostic_rows: list[dict[str, Any]] = []
    conflicted = {identity for identity, fields in conflicts.items() if fields}
    for identity in first_rows:
        fields = conflicts.get(identity)
        if not fields:
            continue
        source_path = str(first_rows[identity].get("file_path") or "")
        field_names = sorted(fields)
        diagnostic_rows.append(
            {
                "source_path": source_path,
                "identity": identity,
                "conflicting_fields": field_names,
                "message": (
                    f"conflicting metadata for source path {source_path!r}: "
                    f"{', '.join(field_names)}"
                ),
            }
        )

    requested = image_type.upper() if image_type is not None else None
    unique: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for identity, row in order:
        if identity:
            if identity in conflicted or identity in emitted:
                continue
            emitted.add(identity)
        row_type = (row.get("image_type") or row.get("frame_type") or "").upper()
        if requested is None:
            if row_type not in _FRAME_TYPES_UPPER:
                continue
        elif row_type != requested:
            continue
        unique.append(row)
    return unique, diagnostic_rows


def _require_root(root: Path) -> None:
    """Raise when ``root`` is missing, rather than rglob silently matching nothing.

    A missing root (unmounted drive, wrong NINA_DRIVE_MOUNT, stale profile
    path) must not masquerade as "no frames yet": callers would report an
    empty plan and re-acquire everything.
    """
    if root.is_dir():
        return
    raise FileNotFoundError(
        f"imaging root does not exist or is not a directory: {root} "
        "(check the site profile's image save path and, on non-Windows "
        "hosts, NINA_DRIVE_MOUNT)"
    )


@overload
def read_imaging_csv(
    root: Path, image_type: str | None, *, report_dropped: Literal[False] = False
) -> list[dict[str, Any]]: ...


@overload
def read_imaging_csv(
    root: Path, image_type: str | None, *, report_dropped: Literal[True]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]: ...


def read_imaging_csv(
    root: Path,
    image_type: str | None = None,
    *,
    report_dropped: bool = False,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rows of ``image_type`` from every visible ImageMetaData.csv under root.

    ``image_type=None`` matches every frame type (``FRAME_TYPES``) in ONE
    directory walk — callers that want all four used to loop and re-walk the
    tree once per type. Rows are deduplicated across all recognized types by
    canonical source path before the optional type filter is applied.

    Rows whose recorded ``file_path`` no longer exists on disk are DROPPED:
    the view must never credit a frame nobody can open. That includes N.I.N.A.
    rejects — it renames the file to ``BAD_<name>`` while the CSV keeps the
    pre-rename name, so a rejected frame disappears from this view entirely
    (the rejection itself is only visible on disk; ``audit_plans`` reports it
    as ``bad``).

    ``report_dropped=True`` returns ``(rows, dropped)`` instead: each dropped
    row keeps its raw fields plus a best-effort ``file_path`` (Windows→local
    mapping applied, existence NOT required), so the caller can classify the
    loss — probe for a ``BAD_`` twin, or report the record as gone. Default
    is the plain list every existing caller expects; only opted-in callers
    see the tuple. Conflicting duplicate metadata is excluded and logged with
    its path and conflicting fields; archive callers can obtain structured
    diagnostics from ``_read_imaging_csv_detailed``.
    """
    rows, dropped, diagnostics = _read_imaging_csv_detailed(
        root, image_type, report_dropped=report_dropped
    )
    for diagnostic in diagnostics:
        _LOG.warning("%s", diagnostic["message"])
    if report_dropped:
        return rows, dropped
    return rows


def _read_imaging_csv_detailed(
    root: Path,
    image_type: str | None = None,
    *,
    report_dropped: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read imaging metadata and return active, dropped, and conflict rows.

    This internal interface is intended for archive selection, which must
    distinguish duplicate-metadata conflicts from files missing at read time.
    The public ``read_imaging_csv`` wrapper intentionally retains its historic
    list / ``(rows, dropped)`` return shapes.
    """
    _require_root(root)
    candidates: list[dict[str, Any]] = []
    dropped_candidates: list[dict[str, Any]] = []
    for meta_path in visible_rglob(root, "ImageMetaData.csv"):
        csv_dir = meta_path.parent
        parent_dir = csv_dir.parent
        bases = (csv_dir, parent_dir, root)
        for row in _read_csv(meta_path):
            row_image_type = (row.get("image_type") or "").upper()
            if row_image_type not in _FRAME_TYPES_UPPER:
                continue
            raw_path = row.get("file_path")
            resolved = _resolve_existing_file(raw_path, bases=bases)
            if raw_path and resolved is None:
                if report_dropped:
                    row["file_path"] = _resolve_image_path(raw_path, bases)
                    dropped_candidates.append(row)
                continue
            if resolved:
                row["file_path"] = resolved
            row["frame_type"] = row_image_type
            row["source"] = "image_metadata"
            candidates.append(row)

    rows, diagnostics = deduplicate_imaging_rows(candidates)
    dropped, dropped_diagnostics = deduplicate_imaging_rows(dropped_candidates)
    # A diagnostic is path/field based, so do not report the same conflict
    # twice if an input tree contains equivalent dropped records.
    diagnostic_keys = {
        (item["identity"], tuple(item["conflicting_fields"])) for item in diagnostics
    }
    for item in dropped_diagnostics:
        key = (item["identity"], tuple(item["conflicting_fields"]))
        if key not in diagnostic_keys:
            diagnostic_keys.add(key)
            diagnostics.append(item)

    if image_type is not None:
        requested = image_type.upper()
        rows = [
            row
            for row in rows
            if (row.get("image_type") or row.get("frame_type") or "").upper()
            == requested
        ]
        dropped = [
            row for row in dropped if (row.get("image_type") or "").upper() == requested
        ]
    return rows, dropped, diagnostics
