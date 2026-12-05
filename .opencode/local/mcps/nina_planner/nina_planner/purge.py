"""nina-purge — retire archived frames from the N.I.N.A. imaging root.

Where ``nina-archive`` copies completed plans out to a portable folder,
``nina-purge`` completes the lifecycle: it removes from the imaging root the
frames an archive already holds. ``--apply`` alone never deletes; passing
both ``--apply --purge`` in one run quarantines and then deletes.

The rule, per recorded frame F (deletion only ever considers frames the
Session Metadata plugin recorded):

    prunable(F)  <=>  preserved(F)              # some committed manifest.json
                                                # under --dest lists F's source
                     AND every plan P whose selection contains F is released
                     AND retention_ok(F)

``released(P)`` needs both halves of "finished AND archived": P must have an
archive folder (found by plan id across ``<dest>/*/manifest.json``), AND at
purge time P must still read archive-done (``completion.plan_done``: every
light group satisfied plus every plan-level flat/dark/bias group satisfiable
from the shared pool, independent of calibration age) or its manifest must
carry the ``--all`` waiver. A plan that is done but NOT yet archived protects
its frames: archive before you purge. The completeness half is recomputed
from live rows, so a plan whose own directory was already quarantined reads
incomplete and keeps holding its remaining directories — the console's
plan-file hint is the resolution (move the file out; the archive holds the
verbatim ``plan.json``). Frames no loaded plan's selection contains are
orphans — prunable when preserved, reported and kept otherwise.

Claims reuse ``archive._select_frames`` verbatim — the same attribution
``nina-archive`` ships — so a light is claimed only by the plan whose
``_{plan_id}_`` token it carries, while pooled calibration (flats by type,
usable path, exact filter and calibration window; darks by type+exposure and
the available gain/offset/binning/temperature settings of attributed lights;
biases by type, regardless of age) may be
claimed by EVERY plan that would credit it. Darks use measured
``CameraTemp`` only; ``CameraTargetTemp`` is never used. Those archived copies
are not reused by ``load_sequence``, which reads only the live imaging root, so
preserved, released pooled ``DARK``/``BIAS``/``FLAT`` sources older than
``--calibration-retention-days`` (365 days by default) are reclaimed by
default. ``--no-purge-calibration`` retains the ordinary calibration library.

Directories are the unit of quarantine and the verdict is an AND over every
recorded frame in them: one held frame keeps the whole landing directory.
N.I.N.A. ``BAD_`` reject twins are prunable garbage: they ride with their
directory and never block it. Own-token frames no plan ships into a type
folder (degenerate captures and real but uncredited ones) are archived
under ``junk/`` and listed in the manifest like any other file, so they
read ``preserved`` and ride along too. Only a verified archive receipt grants
JUNK rows the calibration-retention age exemption; legacy or unverified JUNK
rows remain held as ordinary pooled calibration. Files no CSV row ever
recorded stay invisible by design (the Session Metadata plugin is trusted):
they ride along, are counted in the index record, and are never classified.

Deletion is two deliberate steps. ``--apply`` MOVES each prunable directory
into ``<imaging-root>/.quarantine/<dir>`` — a dot directory every
attribution walk prunes (``imaging._prunable_dir``), so quarantined frames
and their ImageMetaData.csv behave exactly as if gone while one ``mv``
restores them — and only ``--purge`` unlinks. ``<imaging-root>/purge-index.jsonl``
appends one JSON record per action, including one per plan file under
``--purge`` carrying ``plan_file_deleted``. A run refuses to touch the root
while a sequence is RUNNING (N.I.N.A. may be appending CSV rows); an
unreachable N.I.N.A. is treated as idle, and ``--imaging-root`` bypasses
the profile lookup entirely.

This tool never deletes or modifies the archive folders under ``--dest``:
they are the preserved copy and are never re-read by ``load_sequence``.
The CLI does not verify a cloud copy or ask for confirmation. ``--apply``
quarantines and ``--purge`` deletes; both flags can be combined in one run.

Plan files are unlinked as the LAST step of ``--purge``, only after the
plan's lights and any selected frame not deliberately retained as shared
calibration are gone — the archive holds the verbatim ``plan.json``, while a
leftover plan whose rows went with its frames reads as NEVER_SHOT to
``audit_plans`` and could be re-shot. Three gates run BEFORE any frame is
deleted, so a refusal leaves everything intact: the archive folder
``<dest>/<stem>__<plan-id>/`` must exist with its ``plan.json``; that copy
must be BYTE-IDENTICAL to the plan file (a difference means the plan was
edited after archiving — the whole plan is refused with "archive is stale,
re-run nina-archive --force first", nothing is deleted for it, the run
continues with the other plans, exit 1); and the plan file must never live
inside ``--dest``. Per plan the order is fixed — gates, frames, then the
file — so a failed frame deletion (or frames still held back by another
plan's claims) KEEPS the plan file for a re-run; a file already gone is
skipped, and a ``--purge`` run with nothing left is an idempotent success.
A plan-shaped JSON that fails to load ABORTS the run: its claims are
unknown, and unknown claims make deletions unsafe — unrelated project JSON
is still ignored silently.

Exit codes: 0 — something was (or, in a dry run, would be) quarantined or
purged, and any ``--purge`` run without an error (purging is idempotent);
1 — nothing to do or an error, including a stale-archive refusal; 2 — bad
arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, cast

from . import archive, config, imaging, metadata, plan_utils
from .archive import (
    _FOLDER_NAMES,
    _MANIFEST_NAME,
    ArchiveError,
    _folder_name,
    _human_bytes,
    _inside,
    _looks_like_plan_file,
    _select_frames,
)
from .client import _sequence_is_running
from .completion import plan_done
from .imaging import _prunable_dir, canonical_file_identity, read_imaging_csv
from .models.plan import ObservationPlan
from .progress import _exposure_instant

_QUARANTINE_DIR = ".quarantine"
_INDEX_NAME = "purge-index.jsonl"
_GENERATION_MARKER = ".nina-purge-generation.json"
_FRAME_TYPES = ("light", "dark", "bias", "flat")
_CALIBRATION_TYPES = frozenset({"DARK", "BIAS", "FLAT"})
_DEFAULT_RETENTION_DAYS = 365
# Plugin-written metadata that legitimately lives beside frames: it rides
# into quarantine with the frames (which is what hides the rows from the
# next attribution pass) and is never counted as "unrecorded".
_SIDECAR_NAMES = frozenset(
    {"ImageMetaData.csv", "WeatherData.csv", "AcquisitionDetails.csv"}
)


class PurgeError(Exception):
    """An action could not proceed; the message is user-facing."""


# ---------------------------------------------------------------- helpers


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _norm(path: Any) -> str:
    """Canonical string form of a recorded path, matching the archive's."""
    return str(Path(str(path)))


def _calibration_retention(
    row: dict[str, Any],
    *,
    now: datetime,
    opt_in: bool,
    days: int,
    junk_sources: frozenset[str] | set[str],
) -> tuple[str, datetime | None]:
    """Return retention status and naive UTC instant for one calibration row.

    ``opt_in`` controls whether the age gate is active; it is enabled by
    default, while ``--no-purge-calibration`` disables it.
    """
    image_type = str(row.get("image_type") or row.get("frame_type") or "").upper()
    if image_type not in _CALIBRATION_TYPES:
        return "exempt", None

    file_path = str(row.get("file_path") or "")
    if file_path and _norm(file_path) in junk_sources:
        return "exempt", None

    instant = _exposure_instant(row)
    if instant is None:
        return "unknown", None
    if opt_in:
        cutoff = now.astimezone(UTC).replace(tzinfo=None) - timedelta(days=days)
        if instant <= cutoff:
            return "expired", instant
    return "within", instant


def _retained_calibration_sources(
    rows: list[dict[str, Any]],
    junk_sources: frozenset[str] | set[str],
    *,
    now: datetime,
    opt_in: bool,
    days: int,
) -> set[str]:
    """Normalized sources held by the calibration age gate, when enabled."""
    retained: set[str] = set()
    for row in rows:
        file_path = str(row.get("file_path") or "")
        if not file_path:
            continue
        status, _instant = _calibration_retention(
            row,
            now=now,
            opt_in=opt_in,
            days=days,
            junk_sources=junk_sources,
        )
        if status in ("within", "unknown"):
            retained.add(_norm(file_path))
    return retained


def _append_index(base: Path, record: dict[str, Any]) -> None:
    with (base / _INDEX_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _tree_size(path: Path) -> tuple[int, int]:
    """``(files, bytes)`` under ``path`` — accounting only, post-move."""
    files = 0
    total = 0
    for child in path.rglob("*"):
        if child.is_file():
            files += 1
            total += child.stat().st_size
    return files, total


def _quarantine_generation(path: Path) -> dict[str, int] | None:
    """Best-effort inode identity, used only for legacy records.

    New records carry an explicit random token in a marker file instead; an
    inode can be reused after deletion, so it is not a generation ID on its
    own. Returns ``None`` when the platform reports no usable inode.
    """
    stat = path.stat()
    inode = int(stat.st_ino)
    if inode == 0:
        return None
    return {"device": int(stat.st_dev), "inode": inode}


def _write_quarantine_generation(path: Path) -> dict[str, Any]:
    """Stamp a fresh random generation token into the quarantined tree.

    The marker lives inside the moved directory, so it is deleted with it and
    a replacement directory that reuses the basename cannot inherit it. The
    random token is the primary identity; the recorded device/inode bind the
    marker to that exact directory, so a copied marker is rejected. Where the
    platform reports no usable inode, the record is explicitly marked
    ``identity: token-only``.
    """
    token = uuid.uuid4().hex
    marker = path / _GENERATION_MARKER
    # O_EXCL fails if anything (including a symlink) already occupies the
    # path, and O_NOFOLLOW prevents a last-instant symlink swap from being
    # followed. Do not pre-check: the check would be racy.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(marker, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"generation": token}))
    generation: dict[str, Any] = {"token": token}
    # An I/O or permission failure must abort: marking it token-only would
    # silently drop the directory identity and let the tree be purged on the
    # token alone. The caller then leaves the moved tree unrecorded.
    stat = path.stat()
    if int(stat.st_ino) == 0:
        # No usable inode (some network/virtual filesystems): record the
        # degradation explicitly so the reader can tell it apart from a
        # record whose identity fields were lost.
        generation["identity"] = "token-only"
        return generation
    generation["device"] = int(stat.st_dev)
    generation["inode"] = int(stat.st_ino)
    return generation


def _read_generation_token(path: Path) -> str | None:
    """The token stored in ``path``'s marker, or ``None`` when unreadable."""
    try:
        marker = path / _GENERATION_MARKER
        if marker.is_symlink():
            return None
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    token = data.get("generation") if isinstance(data, dict) else None
    return token if isinstance(token, str) and token else None


def _generation_issue(path: Path, generation: Any) -> str | None:
    """Why a recorded generation does not describe ``path``, or ``None``.

    Records written before marker tokens existed may carry only device/inode;
    those are validated best-effort. Records with no ``generation`` at all are
    treated as indeterminate by ``_quarantine_gates`` before they reach here.
    A token-bearing record must also carry its recorded device/inode, unless
    the writer explicitly marked it ``identity: token-only`` because the
    platform reported no usable inode.
    """
    if not isinstance(generation, dict):
        return "malformed quarantine record — restore and re-classify"
    token = generation.get("token")
    if isinstance(token, str) and token:
        current = _read_generation_token(path)
        if current is None:
            return "quarantine generation marker missing — inspect before --purge"
        if current != token:
            return "quarantine generation changed — inspect before --purge"
        # Token + inode together: a copied tree carries the token but not the
        # original inode, so a replayed marker is rejected. An incomplete
        # identity record fails closed rather than silently trusting the token.
        if generation.get("identity") == "token-only":
            return None
        device = generation.get("device")
        inode = generation.get("inode")
        if (
            not isinstance(device, int)
            or isinstance(device, bool)
            or not isinstance(inode, int)
            or isinstance(inode, bool)
        ):
            return "malformed quarantine record — restore and re-classify"
        try:
            stat = path.stat()
        except OSError:
            return "quarantine directory vanished — inspect before --purge"
        if stat.st_dev != device or stat.st_ino != inode:
            return "quarantine generation changed — inspect before --purge"
        return None
    device = generation.get("device")
    inode = generation.get("inode")
    if (
        not isinstance(device, int)
        or isinstance(device, bool)
        or not isinstance(inode, int)
        or isinstance(inode, bool)
    ):
        return "malformed quarantine record — restore and re-classify"
    try:
        current_inode = _quarantine_generation(path)
    except OSError:
        return "quarantine directory vanished — inspect before --purge"
    if current_inode != {"device": device, "inode": inode}:
        return "quarantine generation changed — inspect before --purge"
    return None


def _unrecorded_count(path: Path, recorded: int) -> int:
    """Files under ``path`` that are neither frames, rejects nor sidecars.

    The honest anomaly count for an index record. Sidecars are excluded
    because EVERY frame directory carries its ``ImageMetaData.csv`` (one per
    type), so counting them would flag every healthy quarantine as anomalous.
    """
    count = 0
    for child in path.rglob("*"):
        if (
            child.is_file()
            and child.name not in _SIDECAR_NAMES
            and child.name != _GENERATION_MARKER
        ):
            count += 1
    return max(count - recorded, 0)


def _unique_join(reasons: list[str], limit: int = 3) -> str:
    seen = list(dict.fromkeys(reasons))
    if len(seen) > limit:
        return "; ".join(seen[:limit]) + f"; +{len(seen) - limit} more"
    return "; ".join(seen)


def _plan_file_gate(
    plan_file: Path, plan: ObservationPlan, dest: Path
) -> tuple[str, bool, bool, str]:
    """Archive gates for one plan file: ``(folder, archive_ok, stale, reason)``.

    Checked BEFORE any frame is deleted, so a refusal leaves everything
    intact:

    - Gate 1 — the archive folder ``dest / _folder_name(plan_file, plan)``
      must exist and hold its ``plan.json``: the durable copy is what makes
      removing the project's copy safe at all.
    - Gate 2 — that ``plan.json`` must be BYTE-IDENTICAL to the plan file. A
      difference means the plan was edited after archiving; the whole plan
      is refused with ``archive is stale, re-run nina-archive --force
      first`` (``stale=True``).
    - Gate 3 — the plan file must not live inside ``--dest`` (never delete
      the archived copy); discovery already excludes those, kept here as a
      belt-and-braces check.

    ``archive_ok`` is gate 1 alone; a stale comparison still means the
    folder exists (gate 2 only runs when gate 1 passed).
    """
    folder_path = dest / _folder_name(plan_file, plan)
    folder = str(folder_path)
    if _inside(plan_file, dest):
        return folder, False, False, "plan file is inside --dest (never deleted)"
    archived = folder_path / "plan.json"
    if not archived.is_file():
        reason = (
            f"no archive folder at {folder_path}"
            if not folder_path.is_dir()
            else f"no plan.json in archive folder {folder_path}"
        )
        return folder, False, False, reason
    try:
        identical = plan_file.read_bytes() == archived.read_bytes()
    except OSError as exc:
        return folder, False, False, f"cannot compare against the archive ({exc})"
    if not identical:
        return (
            folder,
            True,
            True,
            "archive is stale, re-run nina-archive --force first",
        )
    return folder, True, False, ""


async def _resolve_root(args: argparse.Namespace) -> Path:
    return await metadata.resolve_cli_root(args.imaging_root, PurgeError, "purge")


async def _idle_state() -> tuple[bool, str]:
    """``(may_proceed, message)`` for a mutation of the imaging root.

    A running sequence may be appending ImageMetaData.csv rows while this
    tool reads them, so mutations refuse. An unreachable N.I.N.A. is
    treated as idle — the same posture ``nina-archive`` takes — and the
    claim map already protects every unarchived plan's frames, so this
    gate only closes the read-while-writing race.
    """
    try:
        running = await _sequence_is_running()
    except Exception as exc:  # noqa: BLE001 - unreachable NINA is fine
        return True, f"N.I.N.A. unreachable ({exc}) — proceeding as if idle"
    if running:
        return False, (
            "a N.I.N.A. sequence is RUNNING — stop it before purging "
            "(it may be appending CSV rows)"
        )
    return True, ""


# ----------------------------------------------------------- collection


def _read_manifests(
    dest: Path,
) -> tuple[
    dict[str, dict[str, Any]],
    set[str],
    set[str],
    set[str],
    list[str],
]:
    """Archive knowledge from ``<dest>/*``/``manifest.json``.

    Returns ``(by_plan, preserved, junk_sources, ordinary_calibration,
    warnings)``. Only committed folders count — hidden staging siblings
    (``.<name>.partial`` from an interrupted archive) are skipped, so a
    half-built archive can never release a plan. Duplicate plan ids merge
    with the ``--all`` waiver (``complete: false``) winning. ``preserved`` is
    the union of every accepted manifest's ``files[].source``. JUNK sources
    receive the age exemption only from manifests with a verified
    ``archive_integrity`` receipt; ordinary calibration classifications are
    collected from every accepted manifest before duplicate ids are merged.
    Older manifests without the field keep the legacy read path.
    """
    by_plan: dict[str, dict[str, Any]] = {}
    preserved: set[str] = set()
    junk_sources: set[str] = set()
    ordinary_calibration: set[str] = set()
    warnings: list[str] = []
    if not dest.is_dir():
        return (
            by_plan,
            preserved,
            junk_sources,
            ordinary_calibration,
            [f"no archive at {dest} — nothing reads as preserved"],
        )
    for folder in sorted(dest.iterdir()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        manifest_path = folder / _MANIFEST_NAME
        if not manifest_path.is_file():
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            warnings.append(f"unreadable manifest {manifest_path}: {exc}")
            continue
        if not isinstance(data, dict):
            warnings.append(f"manifest {manifest_path} is not an object — ignored")
            continue
        has_integrity_receipt = "archive_integrity" in data
        integrity_issue = (
            _archive_integrity_issue(folder, data) if has_integrity_receipt else None
        )
        if has_integrity_receipt:
            if integrity_issue:
                warnings.append(
                    f"invalid archive integrity in {manifest_path}: "
                    f"{integrity_issue} — ignored"
                )
                continue
        verified = has_integrity_receipt and integrity_issue is None
        plan_id = str(data.get("plan_id") or "")
        if not plan_id:
            warnings.append(f"manifest {manifest_path} has no plan_id — ignored")
            continue
        files = data.get("files")
        if isinstance(files, list):
            for entry in files:
                if not isinstance(entry, dict):
                    continue
                source = entry.get("source")
                if source:
                    normalized = _norm(source)
                    preserved.add(normalized)
                    if not isinstance(source, str) or not source.strip():
                        continue
                    image_type = str(entry.get("type") or "").strip().upper()
                    if image_type == "JUNK" and verified:
                        junk_sources.add(normalized)
                    elif image_type in ("FLAT", "DARK", "BIAS"):
                        ordinary_calibration.add(normalized)
        existing = by_plan.get(plan_id)
        if existing is None or (
            existing.get("complete") is not False and data.get("complete") is False
        ):
            by_plan[plan_id] = data  # an explicit --all waiver wins the merge
    return by_plan, preserved, junk_sources, ordinary_calibration, warnings


def _archive_integrity_issue(folder: Path, manifest: dict[str, Any]) -> str | None:
    """Validate the additive integrity receipt before purge trusts a new archive."""
    integrity = manifest.get("archive_integrity")
    if not isinstance(integrity, dict):
        return "archive_integrity is not an object"
    if integrity.get("status") != "verified":
        return "archive_integrity status is not 'verified'"

    counts: dict[str, int] = {}
    for key in (
        "selected_source_count",
        "copied_source_count",
        "unverified_source_count",
    ):
        value = integrity.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return f"archive_integrity.{key} is not a non-negative integer"
        counts[key] = value
    if counts["selected_source_count"] != counts["copied_source_count"]:
        return "selected and copied source counts differ"
    if counts["unverified_source_count"] != 0:
        return "archive reports unverified selected sources"

    files = manifest.get("files")
    if not isinstance(files, list):
        return "files is not a list"
    identities: set[str] = set()
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            return f"files[{index}] is not an object"
        source = entry.get("source")
        relative_path = entry.get("path")
        if not isinstance(source, str) or not source.strip():
            return f"files[{index}].source is missing"
        try:
            identity = canonical_file_identity(source)
        except (OSError, RuntimeError, ValueError) as exc:
            return f"files[{index}].source cannot be normalized: {exc}"
        if identity is None:
            return f"files[{index}].source has no usable identity"
        if identity in identities:
            return f"files[] contains duplicate source identity {source!r}"
        identities.add(identity)

        if not isinstance(relative_path, str):
            return f"files[{index}].path is missing"
        posix_path = PurePosixPath(relative_path)
        path_parts = posix_path.parts
        if (
            posix_path.is_absolute()
            or Path(relative_path).is_absolute()
            or any(part in ("", ".", "..") for part in relative_path.split("/"))
            or any(part in ("", ".", "..") for part in path_parts)
        ):
            return f"files[{index}].path is not a safe relative path"

        archived_path = folder / relative_path
        raw_type = entry.get("type")
        if not isinstance(raw_type, str):
            return f"files[{index}].type is missing or unsupported"
        image_type = raw_type.strip()
        if image_type not in _FOLDER_NAMES:
            return f"files[{index}].type is missing or unsupported"
        if not path_parts or path_parts[0] != _FOLDER_NAMES[image_type]:
            return f"files[{index}].path is not under {_FOLDER_NAMES[image_type]}/"
        try:
            under_type_folder = _inside(
                archived_path, folder / _FOLDER_NAMES[image_type]
            )
        except (OSError, RuntimeError, ValueError):
            return f"files[{index}].path is not under {_FOLDER_NAMES[image_type]}/"
        if not under_type_folder:
            return f"files[{index}].path is not under {_FOLDER_NAMES[image_type]}/"

        try:
            inside_folder = _inside(archived_path, folder)
        except (OSError, RuntimeError, ValueError) as exc:
            return f"files[{index}].path cannot be resolved: {exc}"
        if not inside_folder:
            return f"files[{index}].path escapes the archive folder"

        try:
            if not archived_path.is_file():
                return f"archived file is missing: {relative_path}"
            size = entry.get("bytes")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                return f"files[{index}].bytes is not a non-negative integer"
            if archived_path.stat().st_size != size:
                return f"archived file size mismatch: {relative_path}"
        except OSError as exc:
            return f"cannot verify archived file {relative_path}: {exc}"

    copied_count = counts["copied_source_count"]
    if len(identities) != copied_count:
        return "files[] source count does not match archive_integrity"
    file_count = manifest.get("file_count")
    if (
        not isinstance(file_count, int)
        or isinstance(file_count, bool)
        or file_count != copied_count
    ):
        return "file_count does not match archive_integrity"
    return None


# --------------------------------------------------------- classification


def _directory_identity(path: Path) -> dict[str, int] | None:
    """Best-effort ``(device, inode)`` snapshot for a classified directory."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return {"device": int(stat.st_dev), "inode": int(stat.st_ino)}


def _classify(
    root: Path,
    rows: list[dict[str, Any]],
    rejects: list[Path],
    claims: dict[str, set[str]],
    released: set[str],
    preserved: set[str],
    plan_names: dict[str, str],
    notes: dict[str, str],
    *,
    now: datetime,
    purge_calibration: bool,
    retention_days: int,
    junk_sources: set[str],
    retained: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Per top-level directory verdicts, plus outside-root reports.

    The verdict is an AND over every recorded frame in the directory: one
    held frame keeps the whole directory; ``BAD_`` reject twins never
    hold (they are garbage and ride along); a directory with no recorded
    frames is held — unrecorded files are never classified, so nothing
    about them can be proven preserved. Ordinary pooled calibration is
    reclaimed by default once the enabled age gate expires; disabling
    reclamation retains it.
    """
    buckets: dict[str, dict[str, list[Any]]] = {}
    outside: list[dict[str, Any]] = []
    root_resolved = root.resolve()

    def bucket_for(path: Path) -> str | None:
        try:
            return path.resolve().relative_to(root_resolved).parts[0]
        except (ValueError, IndexError):
            return None

    for row in rows:
        file_path = str(row.get("file_path") or "")
        if not file_path:
            continue
        name = bucket_for(Path(file_path))
        if name is None:
            outside.append({"path": file_path, "type": row.get("image_type")})
            continue
        buckets.setdefault(name, {"frames": [], "rejects": []})["frames"].append(row)
    for twin in rejects:
        name = bucket_for(twin)
        if name is None:
            outside.append({"path": str(twin), "type": "BAD_"})
            continue
        buckets.setdefault(name, {"frames": [], "rejects": []})["rejects"].append(twin)

    # Enumerate the disk too, so empty or wholly-unrecorded directories
    # are reported rather than silently absent from the table.
    on_disk = {
        p.name for p in root.iterdir() if p.is_dir() and not _prunable_dir(p.name)
    }

    out: list[dict[str, Any]] = []
    cutoff_utc = (
        (
            now.astimezone(UTC).replace(tzinfo=None) - timedelta(days=retention_days)
        ).isoformat()
        if purge_calibration
        else None
    )
    plural_types = {"DARK": "darks", "BIAS": "biases", "FLAT": "flats"}
    for name in sorted(on_disk | set(buckets)):
        entries = buckets.get(name, {"frames": [], "rejects": []})
        held_reasons: list[str] = []
        retention_holds: dict[str, dict[str, int]] = {}
        prunable_frames = 0
        total_bytes = 0
        plan_ids: set[str] = set()
        image_type_counts: dict[str, int] = {}
        pooled_calibration_counts: dict[str, int] = {}
        retention_counts = {
            "pool": 0,
            "expired": 0,
            "within_retention": 0,
            "timestamp_unknown": 0,
            "junk_exempt": 0,
        }
        for row in entries["frames"]:
            path = _norm(row["file_path"])
            image_type = str(
                row.get("image_type") or row.get("frame_type") or ""
            ).upper()
            if image_type:
                image_type_counts[image_type] = image_type_counts.get(image_type, 0) + 1
            retention_status, _instant = _calibration_retention(
                row,
                now=now,
                opt_in=purge_calibration,
                days=retention_days,
                junk_sources=junk_sources,
            )
            if image_type in _CALIBRATION_TYPES:
                if retention_status == "exempt":
                    retention_counts["junk_exempt"] += 1
                else:
                    retention_counts["pool"] += 1
                    pooled_calibration_counts[image_type] = (
                        pooled_calibration_counts.get(image_type, 0) + 1
                    )
                    if retention_status == "expired":
                        retention_counts["expired"] += 1
                    elif retention_status == "unknown":
                        retention_counts["timestamp_unknown"] += 1
                    else:
                        retention_counts["within_retention"] += 1
            try:
                total_bytes += Path(path).stat().st_size
            except OSError:
                pass  # vanished after the CSV read; counts as neither
            claimants = claims.get(path, set())
            plan_ids |= claimants
            if path not in preserved:
                held_reasons.append("not preserved — run nina-archive first")
                continue
            unreleased = sorted(claimants - released)
            if unreleased:
                named = ", ".join(
                    f"{plan_names.get(pid, pid)} [{pid}: "
                    f"{notes.get(pid, 'not released')}]"
                    for pid in unreleased
                )
                held_reasons.append(f"claimed by {named}")
                continue
            if path in retained:
                if purge_calibration:
                    hold_kind = "unknown" if retention_status == "unknown" else "within"
                else:
                    hold_kind = "default"
                counts = retention_holds.setdefault(hold_kind, {})
                counts[image_type] = counts.get(image_type, 0) + 1
                continue
            prunable_frames += 1

        for hold_kind, type_counts in retention_holds.items():
            types = ", ".join(
                plural_types.get(image_type, image_type.lower())
                for image_type in ("DARK", "BIAS", "FLAT")
                if type_counts.get(image_type)
            )
            frame_count = sum(type_counts.values())
            if hold_kind == "default":
                held_reasons.append(
                    f"pooled {types} retained — reclamation disabled with "
                    f"--no-purge-calibration ({frame_count} frame(s))"
                )
            elif hold_kind == "within":
                held_reasons.append(
                    f"pooled {types} within {retention_days}-day retention "
                    f"({frame_count} frame(s))"
                )
            else:
                held_reasons.append(
                    f"pooled {types} have no usable ExposureStartUTC "
                    f"({frame_count} frame(s)) — never expire"
                )
        reject_count = len(entries["rejects"])
        for twin in entries["rejects"]:
            try:
                total_bytes += twin.stat().st_size
            except OSError:
                pass
        if held_reasons:
            verdict, reason = "hold", _unique_join(held_reasons)
        elif prunable_frames or reject_count:
            verdict = "prune"
            reason = (
                "preserved; all claims released"
                if prunable_frames
                else "BAD_ rejects only"
            )
        else:
            verdict = "hold"
            reason = "no recorded frames (unrecorded files are never classified)"
        out.append(
            {
                "dir": name,
                "verdict": verdict,
                "reason": reason,
                "identity": _directory_identity(root / name),
                "frames": len(entries["frames"]),
                "rejects": reject_count,
                "bytes": total_bytes,
                "plan_ids": sorted(plan_ids),
                "image_type_counts": image_type_counts,
                "pooled_calibration_counts": pooled_calibration_counts,
                "held_reason": reason if verdict == "hold" else None,
                "calibration_retention": {
                    "opt_in": purge_calibration,
                    "days": retention_days,
                    "evaluated_at": now.isoformat(),
                    "cutoff_utc": cutoff_utc,
                    **retention_counts,
                },
            }
        )
    return out, outside


# --------------------------------------------------------------- actions


def _receipt_issue(record: dict[str, Any]) -> str | None:
    """Why this quarantine record's retention receipt is unusable, else None."""
    pooled_counts = record.get("pooled_calibration_counts")
    if not isinstance(pooled_counts, dict) or not all(
        image_type in _CALIBRATION_TYPES
        and isinstance(count, int)
        and not isinstance(count, bool)
        and count >= 0
        for image_type, count in pooled_counts.items()
    ):
        return "retention receipt is incomplete — restore and re-classify"
    if not any(count > 0 for count in pooled_counts.values()):
        return "retention receipt is incomplete — restore and re-classify"

    receipt = record.get("retention_receipt")
    if receipt is None:
        return "no retention receipt — restore and re-classify"
    if not isinstance(receipt, dict):
        return "retention receipt is incomplete — restore and re-classify"

    days = receipt.get("days")
    cutoff_utc = receipt.get("cutoff_utc")
    if (
        not isinstance(days, int)
        or isinstance(days, bool)
        or days < 1
        or not isinstance(cutoff_utc, str)
        or not cutoff_utc.strip()
    ):
        return "retention receipt is incomplete — restore and re-classify"

    counters = (
        "expired",
        "within_retention",
        "timestamp_unknown",
        "junk_exempt",
    )
    values: dict[str, int] = {}
    for key in counters:
        value = receipt.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return "retention receipt is incomplete — restore and re-classify"
        values[key] = value

    if receipt.get("opt_in") is not True:
        return "calibration retained by policy"
    if values["within_retention"] != 0 or values["timestamp_unknown"] != 0:
        return "calibration retained by policy"
    if values["expired"] + values["within_retention"] + values[
        "timestamp_unknown"
    ] != sum(pooled_counts.values()):
        return (
            "retention receipt does not match the recorded frame counts — "
            "restore and re-classify"
        )
    if values["expired"] < 1:
        return "calibration retained by policy"
    return None


def _quarantine(
    root: Path,
    entries: list[dict[str, Any]],
    *,
    retained: set[str],
) -> list[dict[str, Any]] | None:
    """Move each prunable directory into the hidden quarantine.

    Returns the entries that actually moved (a directory can vanish or
    fail between classification and the move) — the caller's plan-file
    hint is scoped to these. Returns ``None`` when the quarantine root is
    unusable (a symlink or a non-directory): nothing is moved, because a
    symlinked container would carry the frames outside the imaging root,
    where ``--purge`` can never reclaim them.
    """
    quarantine = root / _QUARANTINE_DIR
    if quarantine.is_symlink() or (quarantine.exists() and not quarantine.is_dir()):
        print(
            f"  ✗ {quarantine}: quarantine root is not a real directory — "
            "refusing to move anything",
            file=sys.stderr,
        )
        return None
    moved: list[dict[str, Any]] = []
    root_resolved = root.resolve()
    retained_dirs: set[str] = set()
    for path in retained:
        try:
            retained_dirs.add(Path(path).resolve().relative_to(root_resolved).parts[0])
        except (ValueError, IndexError):
            continue
    for entry in entries:
        name = entry["dir"]
        if name in retained_dirs:
            print(
                f"  ⚠ {name}: retained calibration source detected before the "
                "move — skipped",
                file=sys.stderr,
            )
            continue
        src = root / name
        if src.is_symlink():
            print(
                f"  ✗ {name}: source is a symlink — kept for inspection",
                file=sys.stderr,
            )
            continue
        if not src.is_dir():
            print(
                f"  ⚠ {name}: vanished before the move — skipped",
                file=sys.stderr,
            )
            continue
        try:
            src_stat = src.stat()
        except OSError:
            print(
                f"  ⚠ {name}: vanished before the move — skipped",
                file=sys.stderr,
            )
            continue
        expected_identity = entry.get("identity")
        if not isinstance(expected_identity, dict):
            # _classify records this in the same run, so a missing snapshot
            # means the directory could not be stat'ed. Without it the old
            # PRUNE verdict cannot be bound to the tree now at ``src``.
            print(
                f"  ✗ {name}: no recorded directory identity — "
                "re-classify before applying",
                file=sys.stderr,
            )
            continue
        expected_dev = expected_identity.get("device")
        expected_ino = expected_identity.get("inode")
        if expected_dev != int(src_stat.st_dev) or expected_ino != int(src_stat.st_ino):
            print(
                f"  ✗ {name}: directory changed since classification — "
                "re-classify before applying",
                file=sys.stderr,
            )
            continue
        quarantine.mkdir(parents=True, exist_ok=True)
        target: Path | None = None
        for suffix in range(1000):
            candidate = (
                quarantine / name if suffix == 0 else quarantine / f"{name}~{suffix}"
            )
            if candidate.exists() or candidate.is_symlink():
                continue
            try:
                # os.rename is atomic and never moves src *inside* an existing
                # directory (unlike shutil.move). On POSIX it may replace an
                # empty candidate; a non-empty one raises ENOTEMPTY.
                os.rename(src, candidate)
            except OSError as exc:
                if candidate.exists() or isinstance(exc, FileExistsError):
                    continue
                print(f"  ✗ {name}: {exc}", file=sys.stderr)
                break
            if candidate.is_symlink():
                # A last-instant swap could replace the checked directory with
                # a link; never record (or write a marker through) that link.
                try:
                    os.rename(candidate, src)
                except OSError:
                    pass
                print(
                    f"  ✗ {name}: source became a symlink before it could be "
                    "recorded — kept for inspection",
                    file=sys.stderr,
                )
                break
            try:
                moved_stat = candidate.stat()
            except OSError:
                print(
                    f"  ✗ {name}: moved tree vanished before it could be "
                    "recorded — kept for inspection",
                    file=sys.stderr,
                )
                break
            if not os.path.samestat(src_stat, moved_stat):
                # The path no longer names the tree we moved. Never record it.
                print(
                    f"  ✗ {name}: moved tree identity changed before it could "
                    "be recorded — kept for inspection",
                    file=sys.stderr,
                )
                break
            target = candidate
            break
        if target is None:
            continue
        _, total = _tree_size(target)
        unrecorded = _unrecorded_count(target, entry["frames"] + entry["rejects"])
        try:
            generation = _write_quarantine_generation(target)
        except OSError as exc:
            # The frames are already moved, but without a generation-bound
            # record the directory is held (no record at all), never purged.
            print(
                f"  ✗ {name}: moved but cannot record quarantine generation "
                f"({exc}) — it will be kept for inspection",
                file=sys.stderr,
            )
            continue
        record = {
            "at": _now().isoformat(timespec="seconds"),
            "action": "quarantine",
            "dir": name,
            "quarantine": str(target.relative_to(root)),
            "frames": entry["frames"],
            "rejects": entry["rejects"],
            "unrecorded": unrecorded,
            "bytes": total,
            "claimants": entry["plan_ids"],
            "image_type_counts": entry["image_type_counts"],
            "pooled_calibration_counts": entry["pooled_calibration_counts"],
            "calibration_retention": entry["calibration_retention"],
        }
        if generation is not None:
            record["generation"] = generation
        if any(entry["pooled_calibration_counts"].values()):
            retention = entry["calibration_retention"]
            record["retention_receipt"] = {
                key: retention[key]
                for key in (
                    "opt_in",
                    "days",
                    "expired",
                    "within_retention",
                    "timestamp_unknown",
                    "junk_exempt",
                    "cutoff_utc",
                )
            }
        _append_index(root, record)
        print(
            f"  📦 {name} → {record['quarantine']}/ "
            f"({entry['frames']} frames, {entry['rejects']} rejects, "
            f"{_human_bytes(total)})"
        )
        if unrecorded:
            print(
                f"  ⚠ {name}: {unrecorded} unrecorded file(s) rode along — "
                "inspect before --purge"
            )
        moved.append(entry)
    return moved


def _purge_quarantine(
    root: Path, purgeable: dict[str, dict[str, Any]], skips: dict[str, str]
) -> tuple[int, int, int]:
    """Actually delete the quarantine. Returns ``(removed, skipped, failed)``.

    Only children the plan-file gates released (``purgeable``, name → the
    generation record the gates validated) are removed. The full generation
    identity (marker token plus the recorded device/inode, when present) is
    re-read immediately before and after claiming the path as a tombstone, so
    a directory swapped in after the gate check — even one carrying a copied
    marker — is kept, and a symlinked/escaped child is refused. A kept child
    is reported with its reason, so a refusal after ``--apply`` leaves the
    frames intact.
    """
    quarantine = root / _QUARANTINE_DIR
    if quarantine.is_symlink():
        print(
            "  ✗ quarantine directory is a symlink — refusing to purge",
            file=sys.stderr,
        )
        return 0, 0, 1
    if not quarantine.is_dir():
        print(f"nothing to purge — no quarantine at {quarantine}")
        return 0, 0, 0
    removed = files = total = skipped = failed = 0
    try:
        quarantine_resolved = quarantine.resolve()
    except OSError as exc:
        print(f"  ✗ quarantine directory is unreadable: {exc}", file=sys.stderr)
        return 0, 0, 1
    for child in sorted(quarantine.iterdir()):
        if not child.is_dir() or child.name not in purgeable:
            skipped += 1
            print(
                f"  ⏭ {child.name}: kept in quarantine — "
                f"{skips.get(child.name, 'not released')}"
            )
            continue
        expected = purgeable[child.name]
        issue = _generation_issue(child, expected)
        if issue:
            print(f"  ✗ {child.name}: {issue}", file=sys.stderr)
            failed += 1
            continue
        try:
            tombstone: Path | None = None
            if child.is_symlink() or child.resolve().parent != quarantine_resolved:
                print(
                    f"  ✗ {child.name}: quarantine path escapes its parent — kept",
                    file=sys.stderr,
                )
                failed += 1
                continue
            before = child.stat()
            # Atomically claim the validated path under an unguessable name,
            # then revalidate that exact tombstone before deleting it. A swap
            # of the original name after the gate cannot redirect rmtree.
            tombstone = quarantine / f".purging-{uuid.uuid4().hex}"
            os.rename(child, tombstone)
            after = tombstone.stat()
            if not os.path.samestat(before, after):
                if not child.exists():
                    os.rename(tombstone, child)
                print(
                    f"  ✗ {child.name}: quarantine tree changed during purge "
                    "— kept for inspection",
                    file=sys.stderr,
                )
                failed += 1
                continue
            # Re-read token *and* recorded device/inode: a copied tree can
            # carry the marker token, but not the original inode.
            issue = _generation_issue(tombstone, expected)
            if issue:
                if not child.exists():
                    os.rename(tombstone, child)
                print(f"  ✗ {child.name}: {issue}", file=sys.stderr)
                failed += 1
                continue
            if tombstone.is_symlink() or not tombstone.is_dir():
                if not child.exists():
                    os.rename(tombstone, child)
                print(
                    f"  ✗ {child.name}: quarantine entry is no longer a "
                    "directory — kept for inspection",
                    file=sys.stderr,
                )
                failed += 1
                continue
            count, size = _tree_size(tombstone)
            shutil.rmtree(tombstone)
        except OSError as exc:
            if tombstone is not None and tombstone.exists() and not child.exists():
                try:
                    os.rename(tombstone, child)
                except OSError:
                    pass
            print(f"  ✗ {child.name}: {exc}", file=sys.stderr)
            failed += 1
            continue
        removed += 1
        files += count
        total += size
    if removed:
        _append_index(
            root,
            {
                "at": _now().isoformat(timespec="seconds"),
                "action": "purge",
                "removed": removed,
                "files": files,
                "bytes": total,
            },
        )
        print(
            f"  🗑 purged {removed} quarantined item(s), "
            f"{files} files, {_human_bytes(total)} freed"
        )
    try:
        quarantine.rmdir()  # tidy the (now empty) container
    except OSError:
        pass
    return removed, skipped, failed


def _quarantine_gates(
    root: Path,
    plan_records: list[dict[str, Any]],
    by_plan: dict[str, dict[str, Any]],
    plan_names: dict[str, str],
) -> tuple[
    Path | None,
    dict[str, set[str]],
    dict[str, dict[str, Any]],
    dict[str, str],
    set[str],
]:
    """Gate the quarantine against the plan-file gates before unlinking.

    Returns ``(quarantine, claimants, purgeable, skips, indeterminate)``.
    ``purgeable`` maps a child name to the validated generation record — a
    marker token plus recorded device/inode, or a tokenless legacy
    device/inode record. Records with no ``generation`` field are never
    included: they carry no identity to bind to the tree, so they stay in
    ``skips``/``indeterminate``. Deletion can therefore re-check the exact
    tree it is about to remove.
    ``indeterminate`` contains skipped child names whose claimant information
    cannot be trusted: missing or malformed index records, records without a
    generation identity, invalid retention receipts, or failed claimant gates.
    Claimants come from the ``quarantine`` records this tool itself appended
    to ``<root>/purge-index.jsonl`` (each
    carries the moved path and the claiming plan ids). A quarantined directory
    is purgable only when EVERY plan whose frames it carries still passes its
    gates — a stale archive (gate 2) or a vanished archive folder (gate 1)
    after ``--apply`` must leave those frames intact. A claimant whose plan
    file is already gone is vouched for by a surviving manifest (the old
    move-the-file-out workflow); with neither, the directory's claims are
    unverifiable and it is kept. A directory with no record at all (moved in
    by hand) is never purged automatically. A child kept only because its
    known claimants are unreleased is not indeterminate.
    """
    quarantine = root / _QUARANTINE_DIR
    if not quarantine.is_dir():
        return None, {}, {}, {}, set()
    claimants: dict[str, set[str]] = {}
    quarantine_records: dict[str, dict[str, Any]] = {}
    malformed_records: set[str] = set()
    malformed_unscoped_record = False
    index = root / _INDEX_NAME
    if index.is_file():
        for line in index.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("action") != "quarantine":
                continue
            quarantine_value = record.get("quarantine")
            if not isinstance(quarantine_value, str) or not quarantine_value:
                if not isinstance(quarantine_value, str):
                    malformed_unscoped_record = True
                candidates: set[str] = set()
                if isinstance(quarantine_value, str) and quarantine_value:
                    candidate = Path(quarantine_value).name
                    if candidate:
                        candidates.add(candidate)
                elif quarantine_value is not None:
                    candidate = Path(str(quarantine_value)).name
                    if candidate:
                        candidates.add(candidate)
                directory = record.get("dir")
                if isinstance(directory, str) and directory:
                    candidates.add(Path(directory).name)
                if candidates:
                    for name in candidates:
                        malformed_records.add(name)
                        quarantine_records[name] = record
                else:
                    malformed_unscoped_record = True
                continue
            name = Path(quarantine_value).name
            recorded_path = Path(quarantine_value)
            if not recorded_path.is_absolute():
                recorded_path = root / recorded_path
            try:
                quarantine_resolved = quarantine.resolve()
                resolved_recorded_path = recorded_path.resolve()
                valid_quarantine_path = (
                    _inside(resolved_recorded_path, quarantine)
                    and resolved_recorded_path.parent == quarantine_resolved
                )
            except (OSError, RuntimeError, ValueError):
                valid_quarantine_path = False
            if not valid_quarantine_path:
                candidates = {name} if name else set()
                directory = record.get("dir")
                if isinstance(directory, str) and directory:
                    candidates.add(Path(directory).name)
                for candidate in candidates:
                    malformed_records.add(candidate)
                    quarantine_records[candidate] = record
                if not candidates or not candidates.intersection(
                    child.name for child in quarantine.iterdir()
                ):
                    malformed_unscoped_record = True
                continue
            claimant_value = record.get("claimants")
            quarantine_records[name] = record
            if not isinstance(claimant_value, list) or not all(
                isinstance(plan_id, str) for plan_id in claimant_value
            ):
                malformed_records.add(name)
                claimants[name] = set()
                continue
            claimants[name] = set(claimant_value)
    stale_ids = {r["plan_id"] for r in plan_records if r["stale"]}
    gate1_ids = {r["plan_id"] for r in plan_records if r["archive_ok"]}
    gate1_reason = {
        r["plan_id"]: r["gate_reason"] for r in plan_records if not r["archive_ok"]
    }
    file_ids = {r["plan_id"] for r in plan_records}
    purgeable: dict[str, dict[str, Any]] = {}
    skips: dict[str, str] = {}
    indeterminate: set[str] = set()
    for child in sorted(quarantine.iterdir()):
        if not child.is_dir():
            skips[child.name] = "loose file in quarantine — inspect manually"
            indeterminate.add(child.name)
            continue
        if child.name in malformed_records or malformed_unscoped_record:
            skips[child.name] = "malformed quarantine record — restore and re-classify"
            indeterminate.add(child.name)
            continue
        ids = claimants.get(child.name)
        if ids is None:
            skips[child.name] = "no quarantine record — inspect manually"
            indeterminate.add(child.name)
            continue
        bad = ""
        claimant_indeterminate = False
        for plan_id in sorted(ids):
            if plan_id in stale_ids:
                claimant_indeterminate = True
                if not bad:
                    bad = (
                        f"{plan_names.get(plan_id, plan_id)} "
                        f"[{plan_id}: archive is stale]"
                    )
                continue
            if plan_id in file_ids:
                if plan_id not in gate1_ids:
                    # The live plan is known, so a failed archive gate means
                    # it is unreleased, not that the quarantine's claimant
                    # identity is indeterminate.
                    if not bad:
                        bad = (
                            f"{plan_names.get(plan_id, plan_id)} "
                            f"[{plan_id}: "
                            f"{gate1_reason.get(plan_id, 'no archive folder')}]"
                        )
            elif plan_id not in by_plan:
                claimant_indeterminate = True
                if not bad:
                    bad = (
                        f"{plan_names.get(plan_id, plan_id)} "
                        f"[{plan_id}: no plan file and no manifest]"
                    )
        record = quarantine_records[child.name]
        record_indeterminate = False
        generation = record.get("generation")
        # Bind the record to the exact moved tree. A reused basename (old
        # record, new directory) must not authorize deleting the new
        # directory's frames; a record with no generation at all carries no
        # identity to bind, so it is kept.
        if "generation" not in record:
            record_indeterminate = True
            if not bad:
                bad = "no quarantine generation — restore and re-classify"
        else:
            generation_issue = _generation_issue(child, generation)
            if generation_issue:
                record_indeterminate = True
                if not bad:
                    bad = generation_issue
        pooled_counts = record.get("pooled_calibration_counts")
        non_calibration = False
        if isinstance(pooled_counts, dict):
            counts_valid = all(
                image_type in _CALIBRATION_TYPES
                and isinstance(count, int)
                and not isinstance(count, bool)
                and count > 0
                for image_type, count in pooled_counts.items()
            )
            if not counts_valid:
                record_indeterminate = True
                if not bad:
                    bad = "malformed quarantine record — restore and re-classify"
            else:
                non_calibration = not any(pooled_counts.values())
        elif "pooled_calibration_counts" in record:
            record_indeterminate = True
            if not bad:
                bad = "malformed quarantine record — restore and re-classify"
        if not non_calibration:
            receipt_issue = _receipt_issue(record)
            if receipt_issue:
                record_indeterminate = True
                if not bad:
                    bad = receipt_issue
        if bad:
            skips[child.name] = bad
            if claimant_indeterminate or record_indeterminate:
                indeterminate.add(child.name)
        else:
            # _generation_issue returned None, so this is a validated dict.
            purgeable[child.name] = cast(dict[str, Any], generation)
    return quarantine, claimants, purgeable, skips, indeterminate


def _sweep_plan_files(
    records: list[dict[str, Any]],
    *,
    root: Path,
    dirs: list[dict[str, Any]],
    held_claimants: set[str],
    purge: bool,
    retained: set[str],
) -> tuple[int, int, int]:
    """Print each plan file's final status — the LAST step per plan.

    A file is removable only when its gates pass AND no frame of its plan
    remains: still on disk in a directory this run would not prune (report)
    or still present after the purge (``purge``), or inside a quarantine
    directory the gates kept (``held_claimants``). Under ``purge`` the file
    is actually unlinked — only after its non-retained frames are gone.
    Retained shared calibration is not this plan's data and does not pin the
    plan file; lights and every other selected frame still do. Every
    evaluated file appends a ``plan_file_deleted`` record to the root's
    purge index; a report run writes nothing. Returns
    ``(removed, kept, failed)``.
    This sweep may only run when every remaining quarantine child has a
    trustworthy claimant set.
    """
    verdict_by_dir = {entry["dir"]: entry["verdict"] for entry in dirs}
    root_resolved = root.resolve()
    removed = kept = failed = 0

    def index_plan_file(
        record: dict[str, Any],
        plan_file: Path,
        *,
        deleted: bool,
        reason: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "at": _now().isoformat(timespec="seconds"),
            "action": "plan-file",
            "plan_id": record["plan_id"],
            "plan_file": str(plan_file),
            "folder": record["folder"],
            "plan_file_deleted": deleted,
        }
        if reason is not None:
            entry["reason"] = reason
        _append_index(root, entry)

    for record in records:
        plan_file = record["file"]
        if not plan_file.is_file():
            continue  # already gone: nothing to do for this plan
        reason = ""
        if record["stale"] or not record["archive_ok"]:
            reason = record["gate_reason"]
        elif record["plan_id"] in held_claimants:
            reason = "frames still in quarantine"
        else:
            for path in record["selected"]:
                if _norm(path) in retained:
                    continue
                frame = Path(path)
                if not frame.is_file():
                    continue  # gone — the state this step waits for
                if purge:
                    reason = "frames still present"
                    break
                try:
                    top = frame.resolve().relative_to(root_resolved).parts[0]
                except (ValueError, IndexError):
                    reason = "frames still present"  # outside the root
                    break
                if verdict_by_dir.get(top) != "prune":
                    reason = "frames still present"
                    break
        if reason:
            kept += 1
            print(f"  ⏭ kept plan file {plan_file} ({reason})")
            if purge:
                index_plan_file(record, plan_file, deleted=False, reason=reason)
            continue
        if not purge:
            print(f"  🗄 would remove plan file {plan_file}")
            continue
        try:
            plan_file.unlink()
        except OSError as exc:
            print(f"  ✗ cannot remove plan file {plan_file}: {exc}", file=sys.stderr)
            failed += 1
            index_plan_file(record, plan_file, deleted=False, reason=str(exc))
            continue
        removed += 1
        print(f"  🗄 removed plan file {plan_file}")
        index_plan_file(record, plan_file, deleted=True)
    return removed, kept, failed


# ------------------------------------------------------------------- CLI


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nina-purge",
        description=(
            "Retire archived frames from the N.I.N.A. imaging root "
            "(quarantine first, delete only on request) — including each "
            "purged plan's original plan JSON. Report-only by default "
            "(there is no --dry-run flag); --apply quarantines, --purge "
            "really deletes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  nina-purge                                    # verdict table\n"
            "  nina-purge --apply                            # quarantine\n"
            "  nina-purge --purge                            # real delete\n"
            "  nina-purge --imaging-root /mnt/c/Users/me/Documents/N.I.N.A"
        ),
    )
    parser.add_argument(
        "--dest",
        default=".archive",
        help=(
            "archive directory whose manifest.json receipts prove a frame "
            "was copied out (default: ./.archive — must match the "
            "directory nina-archive wrote to; a mismatch means nothing "
            "reads as preserved and purge deletes nothing)"
        ),
    )
    parser.add_argument(
        "--imaging-root",
        default=None,
        help=(
            "N.I.N.A. image save path to purge frames from; overrides the "
            "site-profile lookup, so purging works while NINA is down"
        ),
    )
    parser.add_argument(
        "--project-dir",
        default=None,
        help="project directory holding the plan files (default: cwd)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="quarantine prunable directories (default: report only)",
    )
    parser.add_argument(
        "--purge",
        action="store_true",
        help=(
            "delete the quarantine for real and remove each purged plan's "
            "original plan JSON (independent of --apply; idempotent)"
        ),
    )
    parser.add_argument(
        "--purge-calibration",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Reclaim preserved ordinary pooled DARK/BIAS/FLAT sources when "
            "every claimant is released and ExposureStartUTC is at least "
            "--calibration-retention-days old (default: enabled; use "
            "--no-purge-calibration to retain the calibration library)."
        ),
    )
    parser.add_argument(
        "--calibration-retention-days",
        type=int,
        default=_DEFAULT_RETENTION_DAYS,
        help=(
            "minimum age in days for calibration reclamation (default: 365), "
            "measured from ExposureStartUTC; missing or unusable timestamps "
            "never expire"
        ),
    )
    return parser


async def run(args: argparse.Namespace) -> int:
    """Execute the purge pipeline for ``args``; return the process exit code.

    Dry-run by default: frames are only quarantined with ``--apply`` and
    only deleted with ``--purge``. Exit 0 means the requested work (or an
    idempotent no-op) happened; 1 means an error or nothing found to act on.
    """
    days = getattr(args, "calibration_retention_days", _DEFAULT_RETENTION_DAYS)
    if days < 1:
        print(
            "nina-purge: error: --calibration-retention-days must be a "
            "positive integer",
            file=sys.stderr,
        )
        return 2
    purge_calibration = bool(getattr(args, "purge_calibration", True))
    project_dir = (
        Path(args.project_dir).expanduser() if args.project_dir else config.PROJECT_DIR
    )
    if not project_dir.is_absolute():
        project_dir = config.PROJECT_DIR / project_dir
    dest = Path(args.dest).expanduser()
    if not dest.is_absolute():
        dest = Path.cwd() / dest

    try:
        root = await _resolve_root(args)
    except PurgeError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    if _inside(dest, root):
        # Archived ImageMetaData.csv copies inside the root would be read
        # by the next attribution pass and double-count every frame.
        print(
            f"✗ --dest ({dest}) is inside the imaging root ({root}); its "
            "archived CSV copies would double-count every frame on the next "
            "attribution pass. Pick a destination outside the image save "
            "path.",
            file=sys.stderr,
        )
        return 1

    try:
        # One walk over the imaging root for every frame type (was one walk
        # per type).
        rows, dropped_rows = read_imaging_csv(
            root=root, image_type=None, report_dropped=True
        )
    except FileNotFoundError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    darkflat_rows = sum(
        str(row.get("image_type") or "").strip().upper() == "DARKFLAT"
        for metadata_path in imaging.visible_rglob(root, "ImageMetaData.csv")
        for row in imaging._read_csv(metadata_path)
    )
    if darkflat_rows:
        print(
            f"⚠ {darkflat_rows} DARKFLAT row(s) are not a supported frame type — "
            "they ride with their directory and are never classified"
        )

    try:
        inventory = await plan_utils.load_plan_token_inventory(
            project_dir, exclude_paths=(dest,)
        )
    except Exception as exc:
        print(f"✗ cannot build plan-token inventory: {exc}", file=sys.stderr)
        return 1

    now = _now()
    (
        by_plan,
        preserved,
        junk_sources,
        ordinary_calibration,
        manifest_warnings,
    ) = _read_manifests(dest)
    effective_junk_sources = junk_sources - ordinary_calibration
    retained = _retained_calibration_sources(
        rows,
        effective_junk_sources,
        now=now,
        opt_in=purge_calibration,
        days=days,
    )
    for warning in manifest_warnings:
        print(f"  ⚠ {warning}", file=sys.stderr)

    # Claims: invert the archive's own selection. A plan-shaped file that
    # fails to load aborts — its claims are unknown, and a deletion made
    # on unknown claims is unsafe. Every file also runs its archive gates
    # (see _plan_file_gate) BEFORE anything is deleted; a stale archive
    # refuses the whole plan id.
    claims: dict[str, set[str]] = {}
    plan_names: dict[str, str] = {}
    released: set[str] = set()
    notes: dict[str, str] = {}
    errors: list[tuple[Path, str]] = []
    plan_records: list[dict[str, Any]] = []
    refusals: list[tuple[Path, str]] = []
    ignored = 0
    for plan_file in [
        p for p in plan_utils.plan_files(project_dir) if not _inside(p, dest)
    ]:
        try:
            plan: ObservationPlan = await plan_utils.load_plan(str(plan_file))
        except Exception as exc:  # noqa: BLE001 - report, then refuse below
            if _looks_like_plan_file(plan_file):
                errors.append((plan_file, str(exc).splitlines()[0]))
            else:
                ignored += 1
            continue
        plan_id = plan._base_plan_id()
        plan_names.setdefault(plan_id, plan_file.name)
        try:
            folder, archive_ok, stale, gate_reason = _plan_file_gate(
                plan_file, plan, dest
            )
        except ArchiveError as exc:
            # _folder_name refused this plan's name ("." / ".." plan_id):
            # its archive folder is indeterminate, so its claims are too —
            # record it like a load failure (nothing purged) instead of
            # crashing the sweep.
            errors.append((plan_file, str(exc).splitlines()[0]))
            continue
        if stale:
            refusals.append((plan_file, gate_reason))
        with archive._using_token_inventory(inventory):
            selected = _select_frames(plan, rows, now)
        plan_records.append(
            {
                "file": plan_file,
                "plan": plan,
                "plan_id": plan_id,
                "folder": folder,
                "archive_ok": archive_ok,
                "stale": stale,
                "gate_reason": gate_reason,
                "selected": [
                    str(row["file_path"])
                    for frames in selected.values()
                    for row in frames
                    if row.get("file_path")
                ],
            }
        )
        for frames in selected.values():
            for row in frames:
                file_path = row.get("file_path")
                if file_path:
                    claims.setdefault(_norm(file_path), set()).add(plan_id)
    if errors:
        for plan_file, reason in errors:
            print(
                f"✗ {plan_file.name}: {reason} — purge refuses to guess "
                "this plan's claims",
                file=sys.stderr,
            )
        print(
            "✗ fix or move out the file(s) above; nothing was purged", file=sys.stderr
        )
        return 1

    if refusals:
        # Gate 2: the plan file and its archive disagree — refuse the whole
        # plan (frames held, file kept), keep sweeping the other plans.
        for plan_file, reason in refusals:
            print(
                f"✗ {plan_file.name}: {reason} — refusing to release or "
                "remove this plan's frames or file",
                file=sys.stderr,
            )

    # Release: archived AND gates pass AND (archive-done now OR archived
    # under --all). The manifest answers "archived", ``plan_done`` answers
    # "still finished" (lights + plan-level calibration, age-independent),
    # the waiver covers a deliberately shipped incomplete plan, and the gates
    # keep a stale or vanished archive from releasing anything. Computed per
    # plan id after the loop: any file carrying a stale copy refuses the whole
    # id, while an id archived through at least one gate-passing file stays
    # eligible.
    for plan_id in sorted({r["plan_id"] for r in plan_records}):
        records = [r for r in plan_records if r["plan_id"] == plan_id]
        if any(r["stale"] for r in records):
            notes[plan_id] = "archive is stale, re-run nina-archive --force first"
            continue
        manifest = by_plan.get(plan_id)
        if manifest is None:
            # Not archived: nothing else can release it, so skip the
            # (expensive) completeness recomputation.
            notes[plan_id] = "not archived"
            continue
        passing = [r for r in records if r["archive_ok"]]
        if not passing:
            notes[plan_id] = records[0]["gate_reason"]
            continue
        waived = manifest.get("complete") is False  # only an explicit --all
        report = plan_done(passing[0]["plan"], rows, now=now, inventory=inventory)
        if waived or report.done:
            released.add(plan_id)
        else:
            deficit = ", ".join(
                f"{t.upper()} {n['acquired']}/{n['expected']}"
                for t, n in report.counts().items()
                if n["acquired"] < n["expected"]
            )
            notes[plan_id] = f"archived, incomplete now ({deficit})"

    # BAD_ twins: the CSV names the pre-rename file, so read_imaging_csv
    # dropped the row; the twin on disk is N.I.N.A.'s reject — garbage
    # that was never archived and can never be claimed.
    rejects: list[Path] = []
    gone = 0
    for row in dropped_rows:
        path = str(row.get("file_path") or "")
        if not path:
            continue
        twin = Path(path).with_name(f"BAD_{Path(path).name}")
        if twin.is_file():
            rejects.append(twin)
        else:
            gone += 1

    dirs, outside = _classify(
        root,
        rows,
        rejects,
        claims,
        released,
        preserved,
        plan_names,
        notes,
        now=now,
        purge_calibration=purge_calibration,
        retention_days=days,
        junk_sources=effective_junk_sources,
        retained=retained,
    )
    prunable = [e for e in dirs if e["verdict"] == "prune"]
    held = [e for e in dirs if e["verdict"] == "hold"]

    print(
        f"🔍 {len(dirs)} director(y|ies) under {root}: "
        f"{len(prunable)} prunable, {len(held)} held"
        + (
            f", {len(outside)} frame(s) outside the root (never pruned)"
            if outside
            else ""
        )
    )
    for entry in dirs:
        icon = "✂️ " if entry["verdict"] == "prune" else "🔒"
        known_types = ("LIGHT", "DARK", "BIAS", "FLAT")
        image_types = (
            *(
                image_type
                for image_type in known_types
                if image_type in entry["image_type_counts"]
            ),
            *sorted(set(entry["image_type_counts"]) - set(known_types)),
        )
        type_summary = " ".join(
            f"{image_type.lower()}={entry['image_type_counts'][image_type]}"
            for image_type in image_types
            if image_type in entry["image_type_counts"]
        )
        reason = entry["reason"]
        if type_summary:
            reason = f"{reason}; {type_summary}"
        print(
            f"  {icon} {entry['dir']:<40} {entry['verdict'].upper():<6} "
            f"{entry['frames']} frames, {entry['rejects']} rejects, "
            f"{_human_bytes(entry['bytes'])}  ({reason})"
        )
    if rejects:
        print(
            f"  💽 {len(rejects)} BAD_ reject twin(s) ride with their "
            "directories (never archived, never block)"
        )
    if gone:
        print(f"  💽 {gone} recorded frame(s) already gone — nothing to prune")
    for item in outside[:5]:
        print(f"  ⚠ {item['path']}: outside the imaging root — not prunable")
    if ignored:
        print(f"  ({ignored} unrelated JSON file(s) ignored)")

    errors_occurred = False
    actionable = 0

    # Root mutations: refuse while a sequence may be writing.
    root_wants_mutation = (args.apply and prunable) or args.purge
    if root_wants_mutation:
        allowed, message = await _idle_state()
        if not allowed:
            print(f"✗ {message}", file=sys.stderr)
            errors_occurred = True
        elif message:
            print(f"  ⚠ {message}")

    if args.apply and prunable and not errors_occurred:
        moved = _quarantine(root, prunable, retained=retained)
        if moved is None:
            errors_occurred = True
        else:
            actionable += len(moved)
            if moved:
                print(
                    f"\n✅ {len(moved)} director(y|ies) quarantined — nothing "
                    "was deleted. Live with it, then: nina-purge --purge"
                )
                hinted = sorted(
                    {
                        plan_names[pid]
                        for entry in moved
                        for pid in entry["plan_ids"]
                        if pid in plan_names
                    }
                )
                if hinted:
                    print(
                        "📌 the quarantined plan(s)' files read as NEVER_SHOT "
                        "until nina-purge --purge removes them automatically "
                        "(their verbatim plan.json is in the archive):"
                    )
                    for name in hinted:
                        print(f"     {name}")
    elif args.apply and not errors_occurred:
        print("\n🔍 nothing to quarantine")

    if args.purge and not errors_occurred:
        # Gates first (they were checked before any deletion above): only
        # directories whose claiming plans still pass them are unlinked.
        (
            quarantine_dir,
            claimants,
            purgeable,
            skip_reasons,
            indeterminate,
        ) = _quarantine_gates(root, plan_records, by_plan, plan_names)
        purged, kept_dirs, failed = _purge_quarantine(root, purgeable, skip_reasons)
        actionable += purged
        if kept_dirs or failed:
            print(
                f"  ⚠ {kept_dirs + failed} quarantined item(s) kept — fix "
                "the reason(s) above, then re-run nina-purge --purge",
                file=sys.stderr,
            )
            errors_occurred = True
        # Plan files: the FINAL step per plan — only once its frames are
        # actually gone. Anything still on disk (or still quarantined in a
        # kept directory) keeps its file for the re-run.
        held_ids: set[str] = set()
        if quarantine_dir is not None and quarantine_dir.is_dir():
            for child in quarantine_dir.iterdir():
                held_ids |= claimants.get(child.name, set())
        if indeterminate:
            print(
                f"⏭ plan files kept: {len(indeterminate)} quarantined "
                "director(y|ies) have no trustworthy claimant record — "
                "restore and re-classify before retiring plan files",
                file=sys.stderr,
            )
        elif failed:
            # A frame deletion (or its tombstone rollback) failed. Never unlink
            # a plan file while its frames may still sit in quarantine.
            print(
                "⏭ plan files kept: at least one quarantined directory could "
                "not be deleted — fix the error and re-run --purge",
                file=sys.stderr,
            )
        else:
            swept, _kept, sweep_failed = _sweep_plan_files(
                plan_records,
                root=root,
                dirs=dirs,
                held_claimants=held_ids,
                purge=True,
                retained=retained,
            )
            actionable += swept
            if sweep_failed:
                errors_occurred = True

    # A pure verdict-table run (no action flags) is actionable when it
    # FOUND work: exit 0 means "something would be quarantined" per the
    # documented contract. Explicit legs count only their own results, so
    # e.g. `--purge` on an empty quarantine honestly exits 1.
    if not (args.apply or args.purge):
        actionable += len(prunable)
        # Plan-file preview: what the --apply → --purge chain would remove.
        # Not counted as actionable — only --purge ever removes a file.
        (
            _qdir,
            q_claimants,
            q_purgeable,
            q_skips,
            q_indeterminate,
        ) = _quarantine_gates(root, plan_records, by_plan, plan_names)
        for dirname, why in sorted(q_skips.items()):
            print(f"  ⏭ {dirname}: would keep in quarantine — {why}")
        held_ids = {
            plan_id
            for dirname, ids in q_claimants.items()
            if dirname not in q_purgeable
            for plan_id in ids
        }
        if q_indeterminate:
            print(
                f"⏭ plan files kept: {len(q_indeterminate)} quarantined "
                "director(y|ies) have no trustworthy claimant record — "
                "restore and re-classify before retiring plan files",
                file=sys.stderr,
            )
        else:
            _sweep_plan_files(
                plan_records,
                root=root,
                dirs=dirs,
                held_claimants=held_ids,
                purge=False,
                retained=retained,
            )

    if errors_occurred or refusals:
        return 1
    if actionable == 0:
        pure_report = not (args.apply or args.purge)
        print("\n🔍 nothing to do" + (" (dry run)" if pure_report else ""))
        # --purge is idempotent: an already-purged state is success, not
        # "nothing to do". Report/--apply/dest legs keep the chainable
        # contract: 1 means nothing was found to act on.
        return 0 if args.purge else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: parse ``argv`` (default ``sys.argv[1:]``) and purge.

    Returns:
        The exit code from :func:`run`; argparse exits 2 on bad usage itself.
    """
    args = _build_parser().parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
