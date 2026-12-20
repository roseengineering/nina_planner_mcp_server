"""nina-archive — copy completed observation plans into a portable folder.

Archives a completed plan's frames plus its plan JSON into one
self-contained directory, ready to be moved into cloud storage and pulled
down to a workstation for calibration and stacking::

    <dest>/<plan-file-stem>__<plan-id>/
        plan.json              verbatim copy of the plan file
        manifest.json          identity, per-type counts, file list, a disk
                               report (rejected/gone/not_selected/junk) and
                               warnings
        lights/ImageMetaData.csv archived light metadata (+ joined weather)
        lights/*.fits.fz       attributed light frames
        flats/  darks/  biases/ matched calibration frames (+ sidecar CSVs)
        junk/                  own-token frames no plan ships into a type
                               folder (degenerate + uncredited), with
                               junk_reason (+ weather for lights)

Folder names are lowercase and plural (``_FOLDER_NAMES``): the header-driven
stackers (PixInsight WBPP, Astro Pixel Processor, DeepSkyStacker) sort on the
FITS ``IMAGETYP`` header and ignore directory names, while Siril's built-in
preprocessing scripts (``OSC_Preprocessing.ssf`` and friends) read exactly
four case-sensitive directories — ``lights``, ``darks``, ``flats``,
``biases``. Matching those costs the header-driven tools nothing. The
manifest's ``type`` stays uppercase: N.I.N.A.'s ``ImageType`` verbatim.

Frame selection: lights reuse the attribution matchers behind
``get_plan_progress`` / ``audit_plans`` (``progress.filter_metadata_rows``),
so "archived" means "attributed to this plan" — a deliberate superset of what
progress *credits* for lights (attribution is token-only: every pointing of a
mosaic, any filter/exposure, surplus included). Calibration copies the rows
``completion.plan_done`` credits (plan-level and shared-pool) PLUS any
in-window matching pool frame, so surplus beyond every group's total is still
preserved rather than stranded. Flats match FLAT type, usable path, exact
filter, and the calibration window. Darks match type+exposure and available
light-derived settings; biases match by type. Temperatures use measured
``CameraTemp`` only for darks; ``CameraTargetTemp`` is never used. In-window
frames are preferred, but age never gates archive-done credits; out-of-window
surplus is not copied.

Decisions: originals are always COPIED, never moved; a plan is archivable
when it is DONE for archive (``completion.plan_done``: every pointing's light
groups satisfied and every flat/dark/bias group satisfiable from the shared
pool, independent of calibration age); ``--all`` overrides the completeness
gate, ``--force`` rebuilds an existing folder, a previously ``--all``-archived
incomplete folder is rebuilt automatically once its plan is done, and
``--dry-run`` writes nothing. The calibration window still drives acquisition
planning (what N.I.N.A. is asked to shoot), but here it is only a warning:
out-of-window matching frames are credited and archived into their type
folders, never diverted to ``junk/`` for age.

JUNK diversion: a live row carrying THIS plan's token that no plan ships
into a type folder is copied to ``junk/`` instead of being skipped, so every
such row lands in ``manifest.files[]`` and reads *preserved* to
``nina-purge``. Two kinds share the folder with the reason kept per file —
``degenerate`` (a capture with no data in it: ``progress.is_junk_row``, the
0.00003s Smart Exposure dark) and ``uncredited`` (real calibration data no
group credited: surplus frames, an exposure no group asked for, or a row with
no timestamp — never merely "outside the window", because age no longer
withholds credit). Pathless rows are skipped entirely and never reach
``junk/``.
A row ANY plan selects is left alone. The invariant this buys: **every live
own-token row is in the manifest**, either in its type folder or in
``junk/`` — only a genuine cross-plan claim can still hold a landing
directory.

Copy semantics: each folder is assembled in a hidden ``.<name>.partial``
sibling and atomically renamed into place, so an interrupted run can never
leave a folder that looks complete. The swap with any previous folder leaves a
``.<name>.replaced`` sibling while it is in flight; a leftover of that name is
reconciled before the next commit or skip decision — restored when the folder
itself is missing (the interrupted swap's only surviving copy), dropped when
the folder is present (an interrupted cleanup's stale duplicate). Every file's
size is verified after copying (``--checksum`` adds sha256);
``<dest>/archive-index.jsonl`` is an
append-only log of archived plans. A selected file that vanishes between the
metadata read and the copy fails the plan and its partial staging directory is
discarded. N.I.N.A. ``BAD_`` rejects
never reach the copy loop at all (``read_imaging_csv`` drops their rows at
read time) and are reported by ``audit_plans``' ``bad`` disk count and the
manifest's ``disk.rejected``; the rest of that row-driven classification
(``disk.gone`` / ``disk.not_selected`` / ``disk.junk``) comes from
``disk_report``: existence probes over CSV records, never a directory walk.

The destination must live OUTSIDE the imaging root: archived folders carry
their own ``ImageMetaData.csv`` copies, and a later attribution pass reading
them from inside the root would double-count every archived frame.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import shutil
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from . import config, metadata, plan_utils
from .completion import GroupCompletion, PlanCompletion, plan_done
from .imaging import (
    _read_imaging_csv_detailed,
    canonical_file_identity,
    deduplicate_imaging_rows,
    read_weather_rows,
)
from .models.plan import ObservationPlan
from .models.profile import ObservatoryProfile
from .nina_utils import to_local_display
from .progress import (
    PlanTokenInventory,
    _calibration_source_counts,
    classify_plan_token,
    filter_metadata_rows,
    is_junk_row,
)

_ARCHIVE_TYPES = ("LIGHT", "FLAT", "DARK", "BIAS")

# The manifest's ``type`` is N.I.N.A.'s ImageType, uppercase, everywhere in
# this file; only the DIRECTORY on disk is lowercased (Siril's case-sensitive
# preprocessing scripts — see the module docstring).
_FOLDER_NAMES: dict[str, str] = {
    "LIGHT": "lights",
    "FLAT": "flats",
    "DARK": "darks",
    "BIAS": "biases",
    "JUNK": "junk",
}
_INDEX_NAME = "archive-index.jsonl"
_MANIFEST_NAME = "manifest.json"
_PLAN_KEYS = ("pointings", "light_frames", "plan_id")
_TOKEN_INVENTORY: ContextVar[PlanTokenInventory | None] = ContextVar(
    "nina_archive_token_inventory", default=None
)


class ArchiveError(Exception):
    """A plan could not be archived; the message is user-facing."""


@contextmanager
def _using_token_inventory(inventory: PlanTokenInventory) -> Iterator[None]:
    """Make the loaded-plan inventory available to stable helper contracts."""
    token = _TOKEN_INVENTORY.set(inventory)
    try:
        yield
    finally:
        _TOKEN_INVENTORY.reset(token)


# ---------------------------------------------------------------- helpers


def _human_bytes(count: int) -> str:
    size = float(count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PiB"  # pragma: no cover - unreachable


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _looks_like_plan_file(path: Path) -> bool:
    """True when a JSON file carries plan-shaped keys.

    Used to separate a *broken plan* (report it) from unrelated project JSON
    such as opencode configs (ignore silently) — the distinction
    ``audit_plans`` draws between load ``errors`` and ignored config files.
    An unparseable file answers False: with no evidence it is a plan, it is
    nobody's problem yet, mirroring ``_probe_plan_id``.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and any(key in data for key in _PLAN_KEYS)


def _folder_name(plan_file: Path, plan: ObservationPlan) -> str:
    """Unique, greppable folder name: ``<plan stem>__<plan id>``.

    Raises ``ArchiveError`` when the name would not be a plain directory
    component: the plan-id charset admits ``"."`` and ``".."`` (see
    ``_PLAN_ID_ALLOWED``), and ``dest / "."`` IS ``dest`` — the commit step
    would then ``shutil.rmtree(dest)`` under ``--force``, deleting the
    WHOLE archive before renaming the staging folder into it, while
    ``dest / ".."`` names dest's parent. ``sanitize_filename`` only strips
    path SEPARATORS, so it cannot catch either.
    """
    stem = plan_utils.sanitize_filename(plan_file.stem)
    plan_id = plan._base_plan_id()
    if plan_id and plan_id in stem:
        name = stem
    elif plan_id:
        name = f"{stem}__{plan_utils.sanitize_filename(plan_id)}"
    else:
        name = stem
    if name in ("", ".", ".."):
        # The only names for which `dest / name` is NOT a strict child.
        raise ArchiveError(
            f"{plan_file.name}: refusing folder name {name!r} (from plan_id "
            f"{plan_id!r}) — it is not a plain directory name: it would "
            "resolve to the archive destination itself (or its parent), "
            "which --force would delete. Give the plan a real plan_id "
            "(nina-pin-id) or rename the plan file."
        )
    return name


def _dest_child(dest: Path, folder: str) -> Path:
    """``dest / folder``, refusing a name that lands ON or ABOVE ``dest``.

    The last line of defense in front of the commit step's
    ``shutil.rmtree(final)``: whatever produced ``folder``, the archive's
    own destination must never be a rmtree target. ``"."`` IS ``dest``
    (``dest / "." == dest``) and ``".."`` is its parent — either would
    delete archives the run never touched. ``_folder_name`` rejects these
    names at the source; this guards the join itself, where the
    destructive use happens.
    """
    child = dest / folder
    if child.resolve() == dest.resolve() or not _inside(child, dest):
        raise ArchiveError(
            f"archive folder {folder!r} resolves to {child.resolve()} — not "
            f"inside the destination {dest.resolve()}; refusing to build or "
            "delete anything there"
        )
    return child


def _recover_replaced(final: Path) -> None:
    """Reconcile a leftover ``.<name>.replaced`` sibling with ``final``.

    The commit step (under ``--force``) renames ``final`` aside to
    ``.<name>.replaced`` before renaming staging into place. A run killed
    between those two renames — or a rollback that itself failed — leaves
    ``.replaced`` as the ONLY surviving copy of the previous archive, with
    ``final`` absent; restore it, or the next run would treat it as
    disposable stale data (``had_previous`` would read False there, so a
    later failed commit would destroy the last copy, and a non-``--force``
    run would rebuild the plan it already has). When BOTH copies are
    present the swap already completed and only its cleanup was
    interrupted: ``final`` is the live archive, so the stale copy goes.
    """
    previous = final.with_name(f".{final.name}.replaced")
    if not previous.exists():
        return
    if final.exists():
        shutil.rmtree(previous, ignore_errors=True)
    else:
        previous.rename(final)


def _existing_archive_state(final: Path, *, dry_run: bool) -> dict[str, Any]:
    """Describe an existing archive folder without mutating anything.

    Returns ``{"exists", "complete", "manifest", "error"}``. ``complete`` is
    the manifest's ``complete`` flag, or ``None`` when there is no readable
    manifest carrying one — an unreadable, non-dict, or ``complete``-less
    manifest is treated exactly like a missing one, so the run rebuilds it
    rather than trusting an unknown receipt.

    A dry run predicts ``_recover_replaced``: when the live folder is absent
    but its ``.<name>.replaced`` sibling survives an interrupted swap, the
    replaced manifest is read (that copy would be restored before the real
    run decided anything).
    """
    replaced = final.with_name(f".{final.name}.replaced")
    live = final
    if not live.exists() and dry_run and replaced.exists():
        live = replaced
    if not live.exists():
        return {"exists": False, "complete": None, "manifest": None, "error": None}
    manifest_path = live / _MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as exc:
        return {
            "exists": True,
            "complete": None,
            "manifest": None,
            "error": f"cannot read {manifest_path.name}: {exc}",
        }
    except ValueError as exc:
        return {
            "exists": True,
            "complete": None,
            "manifest": None,
            "error": f"cannot parse {manifest_path.name}: {exc}",
        }
    if not isinstance(manifest, dict):
        return {
            "exists": True,
            "complete": None,
            "manifest": None,
            "error": f"{manifest_path.name} is not a JSON object",
        }
    complete = manifest.get("complete")
    if not isinstance(complete, bool):
        complete = None
    return {
        "exists": True,
        "complete": complete,
        "manifest": manifest,
        "error": None,
    }


def _merge_weather(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge sibling WeatherData.csv columns into light rows.

    Weather is resolved per source folder (derived from each row's ``file_path``)
    so ExposureNumber resets across date folders never cross-attach weather.
    Shared identity keys (``exposure_number``, ``exposure_start``,
    ``exposure_start_utc``) keep their image-metadata values.
    """
    if not rows:
        return rows
    cache: dict[Path, dict[str, dict[str, Any]]] = {}
    merged: list[dict[str, Any]] = []
    for row in rows:
        file_path_str = str(row.get("file_path") or "")
        if not file_path_str:
            merged.append(row)
            continue
        parent_dir = Path(file_path_str).parent
        if parent_dir not in cache:
            cache[parent_dir] = read_weather_rows(parent_dir)
        weather_map = cache[parent_dir]
        exp_nr = str(row.get("exposure_number", "")).strip()
        wx = weather_map.get(exp_nr)
        if not wx:
            merged.append(row)
            continue
        out = dict(row)
        for k, v in wx.items():
            if k not in out:
                out[k] = v
        merged.append(out)
    return merged


def _write_image_metadata_csv(
    path: Path, rows: list[dict[str, Any]], rel_paths: dict[str, str]
) -> None:
    """Write one ``ImageMetaData.csv`` for the archived frames of a type.

    ``rows`` are the read-side metadata dicts (snake_cased keys);
    ``rel_paths`` maps each row's original absolute ``file_path`` to the
    archive-relative path (the added ``archive_path`` column), so downstream
    tools can join manifest and CSV without re-deriving names.
    """
    if not rows:
        return
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    if "archive_path" not in fieldnames:
        fieldnames.append("archive_path")
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, restval="")
        writer.writeheader()
        for row in rows:
            out = dict(row)
            out["archive_path"] = rel_paths.get(str(row.get("file_path")), "")
            writer.writerow(out)


# ------------------------------------------------------------ collection


def _eligibility_facts(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    now: datetime,
    *,
    report: PlanCompletion | None = None,
    inventory: PlanTokenInventory | None = None,
) -> dict[str, Any]:
    """Return the archive-done report, with per-pointing diagnostics.

    ``done``/``lights_complete``/``calibration_complete``/``never_shot`` and
    the plan-level ``calibration``/``window`` blocks come from
    ``completion.plan_done``. The per-pointing groups keep their historical
    shape (window-aware verdicts, remaining, source counts) purely as
    diagnostics: only an unsatisfied LIGHT group, or a short plan-level
    calibration group, sets ``blocks_gate`` — except for a never-shot plan,
    whose calibration groups never block (its lights are the blocker).
    """
    report = report or plan_done(plan, rows, now=now, inventory=inventory)
    pointings: list[dict[str, Any]] = []
    for completion_pointing in report.pointings:
        index = completion_pointing.pointing_index
        groups: list[dict[str, Any]] = []
        for light in completion_pointing.light_groups:
            groups.append(
                {
                    "frame_type": "light",
                    "group_index": light.group_index,
                    "expected": light.expected,
                    "acquired": light.acquired,
                    "deficit": light.deficit,
                    "remaining": light.deficit,
                    "verdict": light.verdict,
                    "blocks_gate": light.verdict != "complete",
                }
            )
        diagnostics_by_type: dict[str, list[GroupCompletion]] = {}
        for diagnostic in completion_pointing.calibration_diagnostic_groups:
            diagnostics_by_type.setdefault(diagnostic.frame_type, []).append(diagnostic)
        for frame_type in ("flat", "dark", "bias"):
            source_counts = _calibration_source_counts(
                plan,
                rows,
                frame_type,
                pointing_index=index,
                now=now,
                inventory=inventory,
            )
            for group_index, diagnostic in enumerate(
                diagnostics_by_type.get(frame_type, []), start=1
            ):
                group: dict[str, Any] = {
                    "frame_type": frame_type,
                    "group_index": group_index,
                    "expected": diagnostic.expected,
                    "acquired": diagnostic.acquired,
                    "deficit": diagnostic.deficit,
                    # plan_progress zeroes remaining once the window closes.
                    "remaining": (
                        0 if diagnostic.window_open is False else diagnostic.deficit
                    ),
                    "verdict": diagnostic.verdict,
                    "blocks_gate": False,
                    "window_open": diagnostic.window_open,
                    "window_end": diagnostic.window_end,
                    "reference": diagnostic.reference,
                }
                if group_index <= len(source_counts):
                    group.update(source_counts[group_index - 1])
                groups.append(group)
        diagnostic_groups = [
            group for group in groups if group["frame_type"] != "light"
        ]
        pointings.append(
            {
                "pointing_index": index,
                "label": completion_pointing.label,
                "complete": completion_pointing.lights_complete,
                "lights_complete": completion_pointing.lights_complete,
                "calibration_diagnostic_complete": all(
                    group["verdict"] == "complete" for group in diagnostic_groups
                ),
                "never_shot": completion_pointing.never_shot,
                "window_open": completion_pointing.window_open,
                "window_end": completion_pointing.window_end,
                "groups": groups,
            }
        )

    calibration: list[dict[str, Any]] = [
        {
            "frame_type": group.frame_type.upper(),
            "pointing_index": None,
            "group_index": group.group_index,
            "expected": group.expected,
            "acquired": group.acquired,
            "deficit": group.deficit,
            "verdict": group.verdict,
            "in_window_acquired": group.in_window_acquired,
            "out_of_window_acquired": group.out_of_window_acquired,
            "own_token_acquired": group.own_token_acquired,
            "shared_pool_acquired": group.shared_pool_acquired,
            "unknown_source_acquired": group.unknown_source_acquired,
            "window_open": group.window_open,
            "window_end": group.window_end,
            "reference": group.reference,
            # A never-shot plan's blocker is its lights: its calibration groups
            # are empty only because nothing was acquired, so they must not
            # read as the reason the gate is closed.
            "blocks_gate": group.verdict != "complete" and not report.never_shot,
        }
        for group in report.calibration
    ]
    return {
        "complete": report.done,
        "done": report.done,
        "lights_complete": report.lights_complete,
        "calibration_complete": report.calibration_complete,
        "never_shot": report.never_shot,
        "window": asdict(report.window),
        "calibration": calibration,
        "pointings": pointings,
    }


def _manifest_eligibility(
    facts: dict[str, Any], *, all_override: bool
) -> dict[str, Any]:
    """Add the policy and explicit acquisition-override fields to eligibility."""
    done = bool(facts["done"])
    override_applied = bool(all_override and not done)
    return {
        "complete": done,
        "done": done,
        "override_applied": override_applied,
        "override_flag": "--all" if override_applied else None,
        "policy": "shared_calibration_pool",
        "lights_complete": facts["lights_complete"],
        "calibration_complete": facts["calibration_complete"],
        "never_shot": facts["never_shot"],
        "window": facts["window"],
        "calibration": facts["calibration"],
        "pointings": facts["pointings"],
    }


def _eligibility_decision(
    *,
    done: bool,
    all_override: bool,
    existing: bool,
    existing_complete: bool | None,
    force: bool,
) -> str:
    """Return a gate outcome for archive handling.

    The logic prioritises safety and explicit overrides.  The decision is
    independent of the plan’s natural verdict, allowing callers to act
    consistently based on the current state.
    """
    # Skip incomplete plans unless an ``--all`` override is supplied.
    if not done and not all_override:
        return "skip_incomplete"
    # Force rebuild ignores completeness state.
    if force and existing:
        return "rebuild_with_force"
    # Existing folder that already contains a complete archive
    if existing and existing_complete:
        return "already_archived"
    # An incomplete plan: either already archived (if the folder exists) or
    # requires staging with an ``--all`` override.
    if not done:
        return "already_archived" if existing else "stage_with_all_override"
    # All remaining cases involve a complete plan.
    if existing:
        return "rebuild_upgrade"
    return "stage"


def _print_eligibility(
    plan_file: Path, facts: dict[str, Any], decision: str, *, all_supplied: bool
) -> None:
    """Print the archive-done verdict and the diagnostic group detail."""
    natural = "complete" if facts["complete"] else "incomplete"
    done = "true" if facts["done"] else "false"
    lights = "complete" if facts["lights_complete"] else "incomplete"
    calibration = (
        "n/a (never shot)"
        if facts["never_shot"]
        else ("complete" if facts["calibration_complete"] else "incomplete")
    )
    override = "; --all supplied" if all_supplied else ""
    print(
        f"📊 {plan_file.name}: natural completion={natural}; done={done}; "
        f"lights={lights}; calibration={calibration}; decision={decision}"
        f"{override}; policy=shared_calibration_pool"
    )
    mosaic = len(facts["pointings"]) > 1
    for pointing in facts["pointings"]:
        label = f" {pointing['label']!r}" if pointing["label"] else ""
        result = "complete" if pointing["complete"] else "incomplete"
        print(
            f"  pointing {pointing['pointing_index']}{label}: "
            f"natural completion={result} (lights; calibration is plan-level)"
        )
        for group in pointing["groups"]:
            detail = (
                f"expected={group['expected']} acquired={group['acquired']} "
                f"deficit={group['deficit']} remaining={group['remaining']} "
                f"verdict={group['verdict']}"
            )
            if group["frame_type"] == "light":
                blocker = " [blocks archive gate]" if group["blocks_gate"] else ""
                print(f"    LIGHT group {group['group_index']}: {detail}{blocker}")
                continue
            # Per-pane calibration is a diagnostic only: it is window-aware
            # and never gates, because calibration is credited plan-level.
            if not mosaic:
                continue
            print(
                f"    calibration {group['frame_type'].upper()} group "
                f"{group['group_index']} [diagnostic (not a gate)]: "
                f"{detail} window_open={group['window_open']} "
                f"window_end={group['window_end']} "
                f"own_token_acquired={group['own_token_acquired']} "
                f"shared_pool_acquired={group['shared_pool_acquired']} "
                f"unknown_source_acquired={group['unknown_source_acquired']}"
            )
    for group in facts["calibration"]:
        blocker = " [blocks archive gate]" if group["blocks_gate"] else ""
        print(
            f"  calibration {group['frame_type']} group {group['group_index']}: "
            f"expected={group['expected']} acquired={group['acquired']} "
            f"in_window={group['in_window_acquired']} "
            f"out_of_window={group['out_of_window_acquired']} "
            f"own_token_acquired={group['own_token_acquired']} "
            f"shared_pool_acquired={group['shared_pool_acquired']} "
            f"unknown_source_acquired={group['unknown_source_acquired']} "
            f"verdict={group['verdict']}{blocker}"
        )
    window = facts["window"]
    print(
        f"  window: days={window['calibration_window_days']} "
        f"any_open={str(window['any_open']).lower()} "
        f"calibration_expired={str(window['calibration_expired']).lower()} "
        f"out_of_window_credited={window['out_of_window_credited']}"
    )


def _select_frames(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    now: datetime,
    *,
    report: PlanCompletion | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Rows to archive per frame type: lights attributed, calibration matched.

    For lights that is a deliberate superset of per-group *credited*
    frames: attribution is token-only (see ``filter_metadata_rows``), so
    any filter/exposure the plan shot ships — credited counts answer a
    narrower, per-group question.

    Calibration ships the union of (i) the rows ``completion.plan_done``
    credits (age-independent, possibly out-of-window) and (ii) every row
    ``filter_metadata_rows`` matches inside the calibration window of any
    pointing. Part (ii) is the historical whole-window preservation: an
    in-window frame beyond every group's ``total_count`` still ships, so
    pooled surplus cannot be stranded with no plan to archive it.

    A never-shot plan (no LIGHT row carries any pane token) selects no
    calibration: it has no attributed lights, so crediting pool frames would
    let ``--all`` stage a calibration-only folder and let ``nina-purge`` read
    pool frames as its claim. Its token-only LIGHT loop still runs, because a
    plan whose captured lights match no group was shot and its frames must
    remain archivable with ``--all``; a truly frameless plan still ends with
    zero selected frames and the ``no frames on disk match this plan``
    refusal.

    Deduped by canonical path identity and sorted by path.  A frame outside
    every calibration window is copied into its type folder when credited,
    never diverted to ``junk/`` for age.  Rows with no recorded file path are
    dropped — they can never be copied (and can never reach ``junk/``).
    """
    report = report or plan_done(plan, rows, now=now, inventory=_TOKEN_INVENTORY.get())
    selected: dict[str, dict[str, dict[str, Any]]] = {
        t.lower(): {} for t in _ARCHIVE_TYPES
    }
    unique_rows, _diagnostics = deduplicate_imaging_rows(rows)
    inventory = _TOKEN_INVENTORY.get()

    def add(image_type: str, row: dict[str, Any]) -> None:
        file_path = str(row.get("file_path") or "").strip()
        if file_path:
            identity = canonical_file_identity(file_path)
            if identity is not None:
                selected[image_type][identity] = row

    for index in range(1, len(plan.pointings) + 1):
        for row in filter_metadata_rows(
            plan, unique_rows, "LIGHT", pointing_index=index, inventory=inventory
        ):
            add("light", row)
    if not report.never_shot:
        for image_type in ("flat", "dark", "bias"):
            for row in report.credited.get(image_type, []):
                add(image_type, row)
            for index in range(1, len(plan.pointings) + 1):
                for row in filter_metadata_rows(
                    plan,
                    unique_rows,
                    image_type,
                    pointing_index=index,
                    max_age_days=plan.calibration_window_days,
                    now=now,
                    inventory=inventory,
                ):
                    add(image_type, row)
    return {
        image_type: sorted(bucket.values(), key=lambda r: str(r.get("file_path")))
        for image_type, bucket in selected.items()
    }


def _without_degenerate(
    plan: ObservationPlan, selected: dict[str, list[dict[str, Any]]]
) -> dict[str, list[dict[str, Any]]]:
    """``selected`` minus the rows that are degenerate captures of ``plan``.

    Lights are selected on their token ALONE, so a 0.00003s Smart Exposure
    light is claimed by ``_select_frames`` and would otherwise ship into
    ``lights/`` — exactly where a stacking pipeline would pick it up.
    Dropping it here is what lets ``_divert_frames`` send it to ``junk/``
    rather than leaving it in a type folder or in ``disk.not_selected``.
    Calibration can never hit this branch: the ±0.05s exposure matcher
    already refuses a degenerate dark.
    """
    return {
        image_type: [row for row in frames if not is_junk_row(plan, row, image_type)]
        for image_type, frames in selected.items()
    }


def _divert_frames(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    shipped: set[str],
    *,
    inventory: PlanTokenInventory | None = None,
) -> list[tuple[dict[str, Any], str]]:
    """Own-token rows no plan ships into a type folder → ``(row, reason)``.

    Recorded under this plan's token, live on disk, shipped nowhere — both
    kinds are this plan's own frames, neither surplus to it, so both are
    archived under ``junk/`` with the distinction preserved per file:

    - ``degenerate`` — no data in the frame at all
      (``progress.is_junk_row``): the 0.00003s Smart Exposure dark.
    - ``uncredited`` — real calibration data no group credited: a surplus
      frame, an exposure no group asked for, or a row with no timestamp. Age
      is never the reason: out-of-window matching frames are credited and
      copied into their type folder.

    ``shipped`` is the union of EVERY plan's canonical file identities, so a
    pooled frame another plan archives into its own ``darks/`` is left alone
    here — one good dark must not be duplicated into this folder and
    mislabelled as junk. Own-token scoping uses the exact inventory-aware
    token classifier, so malformed pane suffixes and base-ID/pane-ID
    collisions are not claimed.
    """
    normalized, _diagnostics = deduplicate_imaging_rows(rows)
    diverted: list[tuple[dict[str, Any], str]] = []
    for row in normalized:
        path = str(row.get("file_path") or "")
        identity = canonical_file_identity(path)
        if not path or identity is None or identity in shipped:
            continue
        if (
            classify_plan_token(
                path,
                plan._base_plan_id(),
                len(plan.pointings),
                inventory=inventory,
            )
            != "own_token"
        ):
            continue
        image_type = str(row.get("image_type") or "").upper()
        reason = "degenerate" if is_junk_row(plan, row, image_type) else "uncredited"
        diverted.append((row, reason))
    diverted.sort(key=lambda pair: str(pair[0].get("file_path")))
    return diverted


def disk_report(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    dropped: list[dict[str, Any]],
    selected: dict[str, list[dict[str, Any]]],
    divert: list[tuple[dict[str, Any], str]],
    *,
    inventory: PlanTokenInventory | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The manifest's ``disk`` section — CSV-row-driven, NO directory walk.

    Every entry starts as a CSV record and is classified by an existence
    probe, answering the four "why isn't it in a type folder" questions:

    - ``rejected`` — a dropped row whose ``BAD_<name>`` twin exists: N.I.N.A.
      discarded the frame. Correctly excluded everywhere (not credited, not
      selected, not shipped); listed so an OFFLINE reader can explain
      expected-vs-shipped without observatory access. A live agent reads
      ``audit_plans``' ``bad`` instead.
    - ``gone`` — a dropped row with no ``BAD_`` twin: recorded once, now
      nowhere on disk (deleted, moved, renamed outside N.I.N.A). Anomaly, so
      it earns a manifest warning and a console line.
    - ``junk`` — a live own-token row this run shipped to ``junk/`` instead
      of a type folder (see ``_divert_frames``), each entry carrying its
      ``reason``. These ARE in the folder — under ``junk/`` — which is what
      makes them read *preserved* to ``nina-purge`` instead of holding the
      directory.
    - ``not_selected`` — a live row exactly owned by this plan that this run
      did not ship because ANOTHER plan's selection ships it (pooled
      calibration): informational, preserved by that plan's manifest.

    Scope: rows only. Canonical path identity prevents aliases or duplicate
    records from appearing twice. A file no CSV row ever recorded is invisible
    by construction (the Session Metadata plugin is trusted). Own-token
    scoping uses the exact inventory-aware classifier, so broad-prefix
    lookalikes and ambiguous tokens never leak into ``not_selected``.
    """
    selected_paths = {
        identity
        for frames in selected.values()
        for row in frames
        if (identity := canonical_file_identity(row.get("file_path"))) is not None
    }
    rejected: list[dict[str, Any]] = []
    gone: list[dict[str, Any]] = []
    unique_dropped, _dropped_diagnostics = deduplicate_imaging_rows(dropped)
    seen_dropped: set[str] = set()
    for row in unique_dropped:
        path = str(row.get("file_path") or "")
        identity = canonical_file_identity(path)
        if identity is not None and identity in seen_dropped:
            continue
        if identity is not None:
            seen_dropped.add(identity)
        entry: dict[str, Any] = {
            "type": str(row.get("image_type") or "").upper(),
            "source": path,
        }
        twin = Path(path).with_name(f"BAD_{Path(path).name}") if path else None
        if twin is not None and twin.is_file():
            entry["found"] = twin.name
            rejected.append(entry)
        else:
            gone.append(entry)

    divert_paths = {
        identity
        for row, _reason in divert
        if (identity := canonical_file_identity(row.get("file_path"))) is not None
    }
    not_selected: list[dict[str, Any]] = []
    normalized, _diagnostics = deduplicate_imaging_rows(rows)
    seen_not_selected: set[str] = set()
    for row in normalized:
        path = str(row.get("file_path") or "")
        identity = canonical_file_identity(path)
        if (
            not path
            or identity is None
            or identity in selected_paths
            or identity in divert_paths
            or identity in seen_not_selected
        ):
            continue
        if (
            classify_plan_token(
                path,
                plan._base_plan_id(),
                len(plan.pointings),
                inventory=inventory,
            )
            == "own_token"
        ):
            seen_not_selected.add(identity)
            not_selected.append(
                {
                    "type": str(row.get("image_type") or "").upper(),
                    "source": path,
                }
            )
    junk = [
        {
            "type": str(row.get("image_type") or "").upper(),
            "source": str(row.get("file_path") or ""),
            "reason": reason,
        }
        for row, reason in divert
    ]
    return {
        "rejected": rejected,
        "gone": gone,
        "not_selected": not_selected,
        "junk": junk,
    }


def _archive_source_identities(
    selected: dict[str, list[dict[str, Any]]],
    divert: list[tuple[dict[str, Any], str]],
) -> set[str]:
    """Canonical identities of every frame selected for this plan archive."""
    identities: set[str] = set()
    rows = [row for frames in selected.values() for row in frames]
    rows.extend(row for row, _reason in divert)
    for row in rows:
        identity = canonical_file_identity(row.get("file_path"))
        if identity is not None:
            identities.add(identity)
    return identities


# -------------------------------------------------------------- copying


def _copy_file(src: Path, dst: Path, *, checksum: bool) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    src_size = src.stat().st_size
    if dst.stat().st_size != src_size:
        raise ArchiveError(f"size mismatch after copy: {src} -> {dst}")
    if checksum and _sha256(src) != _sha256(dst):
        raise ArchiveError(f"checksum mismatch after copy: {src} -> {dst}")
    return src_size


def _archive_one(
    plan_file: Path,
    plan: ObservationPlan,
    selected: dict[str, list[dict[str, Any]]],
    *,
    dest: Path,
    complete: bool,
    counts: dict[str, dict[str, int]],
    disk: dict[str, list[dict[str, Any]]],
    divert: list[tuple[dict[str, Any], str]],
    imaging_root: Path,
    write_metadata: bool,
    checksum: bool,
    eligibility: dict[str, Any] | None = None,
    metadata_conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Copy one plan's frames + JSON into ``dest`` (atomic per folder).

    Builds in ``dest/.<folder>.partial`` then renames, so an interrupted run
    never leaves a folder that looks complete.  ``counts[..]["archived"]`` is
    set HERE from what actually shipped (not from what was selected) and
    counts TYPE-FOLDER frames only — ``divert`` frames ride along under
    ``junk/`` and are tallied separately (``file_count`` includes them; the
    per-type ``archived`` numbers must stay comparable to ``expected``).
    ``disk`` (the row-driven rejected/gone/not_selected/junk classification —
    see ``disk_report``) lands in the manifest verbatim.  Raises
    ``ArchiveError`` when the copy/verify itself fails — or when no selected
    frame at all could be copied, even if every ``divert`` file copied fine
    (a folder of nothing but junk must never masquerade as an archive), or if
    any source file vanishes/cannot be copied — with the staging dir cleaned
    up first.
    """
    folder = _folder_name(plan_file, plan)
    # _dest_child, not a bare `dest / folder`: `final` is the commit
    # step's shutil.rmtree target (under --force), so the join itself is
    # guarded — dest ("/." IS dest) must never be that target.
    final = _dest_child(dest, folder)
    staging = dest / f".{folder}.partial"
    dest.mkdir(parents=True, exist_ok=True)
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()

    manifest_files: list[dict[str, Any]] = []
    missing: list[dict[str, str]] = []
    copied_by_type: dict[str, int] = {t.lower(): 0 for t in _ARCHIVE_TYPES}
    selected_count = sum(len(v) for v in selected.values())
    total_bytes = 0
    copied = 0
    junk_copied = 0
    junk_kept: list[tuple[dict[str, Any], str]] = []
    selected_source_identities = _archive_source_identities(selected, divert)
    copied_source_identities: set[str] = set()

    def copy_one(
        row: dict[str, Any],
        *,
        type_name: str,
        type_dir: Path,
        rel_map: dict[str, str],
        used_names: set[str],
    ) -> tuple[Path, str, int] | None:
        """Copy one row's file into ``type_dir``; ``(src, rel_path, size)``.

        Returns None when the source vanished BETWEEN the metadata read and
        this copy (recorded under ``missing``), or when this canonical source
        was already copied into the plan archive. read_imaging_csv already
        drops rows gone at read time — which is also how N.I.N.A. BAD_
        rejects never reach selection (the CSV names the pre-rename file).
        """
        src = Path(str(row.get("file_path") or ""))
        if not src.is_file():
            missing.append({"type": type_name, "source": str(src)})
            return None
        identity = canonical_file_identity(src)
        if identity is None:
            missing.append({"type": type_name, "source": str(src)})
            return None
        if identity in copied_source_identities:
            # A source can satisfy multiple pooled groups, but one plan archive
            # must contain only one copy of its canonical file identity.
            return None
        name = src.name
        if name in used_names:
            # Same filename from two date folders: keep both.
            stem, dot, ext = name.partition(".fits")
            name = (
                f"{stem}_dup{len(used_names)}{dot}{ext}"
                if dot
                else f"{name}_{len(used_names)}"
            )
        used_names.add(name)
        try:
            size = _copy_file(src, type_dir / name, checksum=checksum)
        except Exception as exc:
            raise ArchiveError(f"could not copy source {src}: {exc}") from exc
        copied_source_identities.add(identity)
        rel_path = f"{type_dir.name}/{name}"
        rel_map[str(row["file_path"])] = rel_path
        return src, rel_path, size

    try:
        for image_type in _ARCHIVE_TYPES:
            rows_for_type = selected.get(image_type.lower(), [])
            # Lowercase plural on disk (Siril), uppercase type in the manifest.
            type_dir = staging / _FOLDER_NAMES[image_type]
            rel_map: dict[str, str] = {}
            kept_rows: list[dict[str, Any]] = []
            used_names: set[str] = set()
            for row in rows_for_type:
                copied_one = copy_one(
                    row,
                    type_name=image_type,
                    type_dir=type_dir,
                    rel_map=rel_map,
                    used_names=used_names,
                )
                if copied_one is None:
                    continue
                src, rel_path, size = copied_one
                kept_rows.append(row)
                manifest_files.append(
                    {
                        "type": image_type,
                        "path": rel_path,
                        "source": str(src),
                        "bytes": size,
                    }
                )
                total_bytes += size
                copied += 1
            copied_by_type[image_type.lower()] = len(kept_rows)
            if write_metadata and kept_rows:
                # Only rows whose file actually SHIPPED: the sidecar's
                # archive_path column must never point at a skipped file.
                _write_image_metadata_csv(
                    type_dir / "ImageMetaData.csv", kept_rows, rel_map
                )

        # junk/: the own-token rows no plan ships into a type folder
        # (see _divert_frames).  Same copy machinery, one flat folder, and
        # each entry keeps its reason so a reader can tell a worthless frame
        # from merely-uncredited real data.
        if divert:
            junk_dir = staging / _FOLDER_NAMES["JUNK"]
            rel_map = {}
            used_names = set()
            sidecar_rows: list[dict[str, Any]] = []
            for row, reason in divert:
                copied_one = copy_one(
                    row,
                    type_name="JUNK",
                    type_dir=junk_dir,
                    rel_map=rel_map,
                    used_names=used_names,
                )
                if copied_one is None:
                    continue
                src, rel_path, size = copied_one
                sidecar_row = dict(row)
                sidecar_row["junk_reason"] = reason
                sidecar_rows.append(sidecar_row)
                junk_kept.append((row, reason))
                manifest_files.append(
                    {
                        "type": "JUNK",
                        "path": rel_path,
                        "source": str(src),
                        "bytes": size,
                        "frame_type": str(
                            row.get("image_type") or row.get("frame_type") or ""
                        ).upper(),
                        "reason": reason,
                    }
                )
                total_bytes += size
                junk_copied += 1
            if write_metadata and sidecar_rows:
                _write_image_metadata_csv(
                    junk_dir / "ImageMetaData.csv", sidecar_rows, rel_map
                )

        if missing:
            paths = ", ".join(entry["source"] for entry in missing)
            raise ArchiveError(f"selected source file(s) vanished before copy: {paths}")
        if copied_source_identities != selected_source_identities:
            raise ArchiveError(
                "archive copy integrity mismatch: selected and copied source "
                "identities differ"
            )
        if copied == 0:
            # Selection was non-empty (the CLI checks that earlier), but not
            # one selected file could be copied — committing a folder with a
            # manifest and zero frames would masquerade as an archive.
            # junk copies deliberately do NOT rescue this: a folder holding
            # nothing but diverted frames is not an archive of the plan.
            raise ArchiveError(
                f"none of the {selected_count} selected frame(s) could be "
                f"copied ({len(missing)} missing on disk) — nothing to archive"
            )
        # archived = what actually SHIPPED, not what was selected: skipped
        # files adjust it, and the manifest's warnings below compare these
        # numbers against expected.
        for image_type in _ARCHIVE_TYPES:
            counts[image_type.lower()]["archived"] = copied_by_type[image_type.lower()]

        # plan.json verbatim, then manifest.json.
        shutil.copy2(plan_file, staging / "plan.json")
        window = (eligibility or {}).get("window", {})
        done = bool((eligibility or {}).get("done", complete))
        calibration_expired = bool(window.get("calibration_expired", False))
        warnings: list[str] = []
        if not complete:
            deficits = [
                (
                    f"P{pointing['pointing_index']} "
                    f"{group['frame_type'].upper()} group {group['group_index']} "
                    f"deficit={group['deficit']} ({group['verdict']})"
                )
                for pointing in (eligibility or {}).get("pointings", [])
                for group in pointing.get("groups", [])
                if group["frame_type"] == "light"
                and int(group.get("deficit", 0)) > 0
                and group.get("verdict") != "complete"
            ]
            deficits += [
                (
                    f"{group['frame_type'].upper()} group "
                    f"{group['group_index']} deficit={group['deficit']} "
                    f"(incomplete"
                    f"{'' if group.get('window_open') else '; window expired'})"
                )
                for group in (eligibility or {}).get("calibration", [])
                if int(group.get("deficit", 0)) > 0
                and group.get("verdict") != "complete"
            ]
            detail = "; ".join(deficits) or "one or more groups have deficits"
            warnings.append(f"archived with --all while incomplete: {detail}")
        if calibration_expired:
            credited = ", ".join(
                f"{image_type.upper()} {numbers['out_of_window_acquired']}"
                for image_type, numbers in counts.items()
                if image_type != "light" and numbers["out_of_window_acquired"]
            )
            warnings.append(
                "calibration window expired: out-of-window matching frames "
                f"credited and archived ({credited}) — policy: acquisition "
                "completeness, not calibration age"
            )
        for diagnostic in metadata_conflicts or []:
            warnings.append(diagnostic["message"])
        for image_type, numbers in counts.items():
            if numbers["archived"] < numbers["expected"]:
                warnings.append(
                    f"{image_type.upper()}: {numbers['archived']} archived "
                    f"of {numbers['expected']} expected — credited frames "
                    "could not be copied"
                )
        if junk_kept:
            degenerate = sum(1 for _row, reason in junk_kept if reason == "degenerate")
            warnings.append(
                f"{len(junk_kept)} own-token frame(s) no plan ships "
                f"into a type folder — archived under {_FOLDER_NAMES['JUNK']}/ "
                f"({degenerate} degenerate, {len(junk_kept) - degenerate} "
                "uncredited; see disk.junk)"
            )
        if disk["gone"]:
            warnings.append(
                f"{len(disk['gone'])} recorded frame(s) were already gone "
                "before the archive ran — see disk.gone (deleted or renamed "
                "outside N.I.N.A? N.I.N.A. rejects appear under "
                "disk.rejected instead)"
            )
        manifest = {
            "tool": "nina-archive",
            # 2 adds the junk diversion (disk.junk + files[].type == "JUNK",
            # with a per-file reason) — v1 manifests ship nothing outside the
            # four type folders, so a reader can tell the two apart.  The
            # version says nothing about FOLDER NAMES: files[].path carries
            # the lowercase plural Siril wants, files[].type the uppercase
            # ImageType, and neither is read back to find a file.
            # 3 changes what ``complete`` MEANS (window-aware acquisition
            # verdict -> age-independent archive-done) and adds the ``done``,
            # ``calibration_expired``, window and plan-level calibration
            # fields; every v2 field is retained, so older readers still work.
            "version": 3,
            "archived_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "plan_file": str(plan_file),
            "plan_id": plan._base_plan_id(),
            "target": plan.target,
            "intent": plan.intent,
            "pointing_count": len(plan.pointings),
            "imaging_root": str(imaging_root),
            "complete": complete,
            "done": done,
            "calibration_expired": calibration_expired,
            "eligibility": eligibility
            or {
                "complete": complete,
                "done": complete,
                "override_applied": False,
                "override_flag": None,
                "policy": "shared_calibration_pool",
                "lights_complete": complete,
                "calibration_complete": complete,
                "never_shot": False,
                "window": window,
                "calibration": [],
                "pointings": [],
            },
            "archive_integrity": {
                "status": "verified",
                "selected_source_count": len(selected_source_identities),
                "copied_source_count": len(copied_source_identities),
                "unverified_source_count": len(
                    selected_source_identities - copied_source_identities
                ),
            },
            "counts": counts,
            "files": manifest_files,
            "file_count": copied + junk_copied,
            "total_bytes": total_bytes,
            "missing": missing,
            "disk": disk,
            "warnings": warnings,
        }
        (staging / _MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        # Commit: move any previous folder aside, rename staging into place,
        # and delete the old copy only once the new one is live. If the rename
        # fails, the previous archive is restored.
        _recover_replaced(final)
        previous = final.with_name(f".{final.name}.replaced")
        had_previous = final.exists()
        if had_previous:
            final.rename(previous)
        try:
            staging.rename(final)
        except BaseException:
            if had_previous:
                previous.rename(final)
            raise
        if had_previous:
            shutil.rmtree(previous, ignore_errors=True)
    except ArchiveError:
        # Staging must never survive as a half-built archive; the caller
        # records the message and moves on to the next plan.
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001 - one bad plan must not crash the run
        shutil.rmtree(staging, ignore_errors=True)
        raise ArchiveError(f"{exc}") from exc

    record = {
        "archived_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "plan_id": plan._base_plan_id(),
        "plan_file": str(plan_file),
        "folder": folder,
        "target": plan.target,
        "complete": complete,
        "done": done,
        "calibration_expired": calibration_expired,
        "archive_integrity": {
            "status": "verified",
            "selected_source_count": len(selected_source_identities),
            "copied_source_count": len(copied_source_identities),
            "unverified_source_count": 0,
        },
        "counts": counts,
        "file_count": copied + junk_copied,
        "junk": junk_copied,
        "total_bytes": total_bytes,
        "missing": len(missing),
        "disk": {k: len(v) for k, v in disk.items()},
    }
    with (dest / _INDEX_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


# ------------------------------------------------------------------- CLI


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nina-archive",
        description=(
            "Archive every done observation plan (its frames + JSON) into a "
            "self-contained directory for cloud transfer and local "
            "calibration/stacking. A plan is done when its lights are complete "
            "and its flat/dark/bias groups are satisfiable from the shared "
            "calibration pool, regardless of calibration age. Frames are "
            "copied, never moved."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  nina-archive --dest ~/cloud/nina-archive\n"
            "  nina-archive --dry-run\n"
            "  nina-archive plans/m15_globular-cluster_20261003T112008.json\n"
            "  nina-archive --imaging-root /mnt/c/Users/me/Documents/N.I.N.A\n"
            "  nina-archive --report-json archive-report.json"
        ),
    )
    parser.add_argument(
        "plans",
        nargs="*",
        metavar="PLAN.json",
        help=(
            "plan files to archive (default: every plan discovered under --project-dir)"
        ),
    )
    parser.add_argument(
        "--dest",
        default=".archive",
        help="archive destination directory (default: ./.archive)",
    )
    parser.add_argument(
        "--imaging-root",
        default=None,
        help=(
            "N.I.N.A. image save path to read frames from; overrides the "
            "site-profile lookup, so archiving works while NINA is down"
        ),
    )
    parser.add_argument(
        "--project-dir",
        default=None,
        help="project directory holding the plan files (default: cwd)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "also archive plans that are NOT done (explicit acquisition "
            "override); done plans are always archived"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="rebuild folders that already exist in the destination",
    )
    parser.add_argument(
        "--report-json",
        default=None,
        metavar="PATH",
        help="write a machine-readable per-plan archive report to PATH",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be archived; write nothing",
    )
    parser.add_argument(
        "--explain-progress",
        action="store_true",
        help=(
            "show per-pointing progress, plan-level calibration credit, the "
            "calibration-window diagnostic, and gate decisions"
        ),
    )
    parser.add_argument(
        "--checksum",
        action="store_true",
        help="verify sha256 of every copied frame (slower)",
    )
    parser.add_argument(
        "--no-image-metadata",
        action="store_true",
        help="skip writing per-type ImageMetaData.csv sidecars",
    )
    parser.add_argument(
        "--no-weather",
        dest="weather",
        action="store_false",
        default=True,
        help="skip joining WeatherData.csv into LIGHT ImageMetaData.csv sidecars",
    )
    return parser


async def _resolve_root_and_profile(
    args: argparse.Namespace,
) -> tuple[Path, ObservatoryProfile | None]:
    """Root plus the profile (``None`` when ``--imaging-root`` bypasses NINA)."""
    return await metadata.resolve_cli_root_and_profile(
        args.imaging_root, ArchiveError, "archive"
    )


def _light_deficit_text(facts: dict[str, Any]) -> str:
    """``LIGHT acquired/expected`` for every unsatisfied light group."""
    return "; ".join(
        f"LIGHT {group['acquired']}/{group['expected']}"
        for pointing in facts["pointings"]
        for group in pointing["groups"]
        if group["frame_type"] == "light" and group["verdict"] != "complete"
    )


def _deficit_text(facts: dict[str, Any]) -> str:
    """The compact per-group deficit list used in skip lines and warnings."""
    parts = [
        f"P{pointing['pointing_index']} LIGHT {group['acquired']}/"
        f"{group['expected']} ({group['verdict']})"
        for pointing in facts["pointings"]
        for group in pointing["groups"]
        if group["frame_type"] == "light" and group["verdict"] != "complete"
    ]
    parts += [
        f"{group['frame_type']} {group['acquired']}/{group['expected']} "
        f"({group['verdict']})"
        for group in facts["calibration"]
        if group["verdict"] != "complete"
    ]
    return "; ".join(parts) or "one or more groups have deficits"


def _deficit_records(report: PlanCompletion | None) -> list[dict[str, Any]]:
    """The unsatisfied groups of a completion report, as JSON-safe dicts."""
    if report is None:
        return []
    return [
        {
            "frame_type": group.frame_type,
            "pointing_index": group.pointing_index,
            "group_index": group.group_index,
            "expected": group.expected,
            "acquired": group.acquired,
            "deficit": group.deficit,
            "verdict": group.verdict,
        }
        for group in report.deficits()
    ]


def _is_upgrade(decision: str, state: dict[str, Any], *, done: bool) -> bool:
    """Whether this run replaces an incomplete archive with a complete one.

    True for the automatic ``rebuild_upgrade`` and for ``--force`` rebuilding
    a folder whose manifest said ``complete: false`` — but only when the plan
    is now done. ``--all --force`` rebuilding a folder while the plan is
    still not done produces another ``complete: false`` manifest; calling that
    an upgrade would misreport it. ``--force`` rebuilding a complete folder
    is a plain rebuild, not an upgrade.
    """
    if not done:
        return False
    return decision == "rebuild_upgrade" or (
        decision == "rebuild_with_force" and state.get("complete") is False
    )


def _print_calibration_layout(layout: dict[str, Any]) -> None:
    """One per-run advisory when calibration layout couples purge to retention."""
    lines = str(layout.get("message") or "").splitlines()
    if not lines:
        return
    print(f"  ⚠ {lines[0]}")
    for line in lines[1:]:
        print(f"    {line}")
    print()


def _print_calibration_expired(plan_file: Path, report: PlanCompletion) -> None:
    """One ``⚠`` line naming a plan that leaned on out-of-window calibration."""
    credited = ", ".join(
        f"{image_type.upper()} {numbers['out_of_window_acquired']}"
        for image_type, numbers in report.counts().items()
        if image_type != "light" and numbers["out_of_window_acquired"]
    )
    print(
        f"  ⚠ {plan_file.name}: calibration window expired — "
        f"out-of-window matching frames credited and archived ({credited}); "
        "policy: acquisition completeness, not calibration age"
    )


def _outcome_entry(
    plan_file: Path,
    plan: ObservationPlan | None,
    report: PlanCompletion | None,
    outcome: str,
    *,
    decision: str | None = None,
    reason: str | None = None,
    folder: str | None = None,
    file_count: int = 0,
    total_bytes: int = 0,
    error: str | None = None,
) -> dict[str, Any]:
    """One per-plan record for the summary partition and ``--report-json``."""
    return {
        "plan_file": plan_file,
        "plan_id": plan._base_plan_id() if plan is not None else None,
        "target": plan.target if plan is not None else None,
        "intent": plan.intent if plan is not None else None,
        "outcome": outcome,
        "decision": decision,
        "reason": reason,
        "folder": folder,
        "file_count": file_count,
        "total_bytes": total_bytes,
        "error": error,
        "report": report,
    }


def _report_plan(entry: dict[str, Any]) -> dict[str, Any]:
    """Render one outcome entry in the ``--report-json`` schema."""
    report = entry["report"]
    window = asdict(report.window) if report is not None else None
    return {
        "plan_file": str(entry["plan_file"]),
        "plan_id": entry["plan_id"],
        "target": entry["target"],
        "intent": entry["intent"],
        "outcome": entry["outcome"],
        "done": report.done if report is not None else None,
        "lights_complete": report.lights_complete if report is not None else None,
        "calibration_complete": (
            report.calibration_complete if report is not None else None
        ),
        "never_shot": report.never_shot if report is not None else None,
        "calibration_expired": (
            report.window.calibration_expired if report is not None else None
        ),
        "window": window,
        "deficits": _deficit_records(report),
        "folder": entry["folder"],
        "file_count": entry["file_count"],
        "total_bytes": entry["total_bytes"],
        "error": entry["error"],
    }


def _print_outcome(entry: dict[str, Any]) -> None:
    """Print one summary partition line for a processed plan."""
    name = entry["plan_file"].name
    outcome = entry["outcome"]
    folder = entry["folder"]
    if outcome == "archived":
        print(f"  📦 staged   {name} → {folder}/")
    elif outcome == "upgraded":
        print(f"  🆙 upgraded {name} → {folder}/ (previous archive was incomplete)")
    elif outcome == "would_archive":
        print(f"  🔍 would archive {name} → {folder}/")
    elif outcome == "would_upgrade":
        print(
            f"  🔍 would upgrade {name} → {folder}/ (previous archive was incomplete)"
        )
    elif outcome == "already_archived":
        print(f"  ✅ already  {name} → {folder}/")
    elif outcome == "not_done":
        print(
            f"  ⏭  not done {name}: incomplete ({entry['reason']}) "
            "— pass --all to archive"
        )
    elif outcome == "never_shot":
        print(f"  🌑 never shot {name}: no light frames attributed ({entry['reason']})")


async def run(args: argparse.Namespace) -> int:
    """Archive every plan whose lights and calibration are done.

    A plan is gated on ``completion.plan_done`` (age-independent archive-done)
    unless ``--all``; an existing folder whose manifest says ``complete=false``
    is rebuilt automatically once the plan is done, while a ``complete=true``
    folder is left alone. Per-plan failures are reported and counted without
    aborting the remaining archives. Returns the process exit code.
    """
    project_dir = (
        Path(args.project_dir).expanduser() if args.project_dir else config.PROJECT_DIR
    )
    if not project_dir.is_absolute():
        project_dir = config.PROJECT_DIR / project_dir
    dest = Path(args.dest).expanduser()
    if not dest.is_absolute():
        dest = Path.cwd() / dest
    explicit = bool(args.plans)

    # Discover plan files: explicit args, else the project's plans.
    if explicit:
        plan_files = []
        for entry in args.plans:
            path = Path(entry).expanduser()
            if not path.is_absolute():
                path = project_dir / path
            if not path.is_file():
                print(f"✗ plan file not found: {path}", file=sys.stderr)
                return 1
            plan_files.append(path)
    else:
        plan_files = [
            p
            for p in plan_utils.plan_files(project_dir)
            # Never re-archive what an earlier run wrote into --dest: a
            # plan.json copy under dest would read as a fresh plan file,
            # and its ImageMetaData.csv copies would double-count frames.
            if not _inside(p, dest)
        ]

    if not plan_files:
        print(f"no plan files found under {project_dir}", file=sys.stderr)
        return 1

    try:
        imaging_root, profile = await _resolve_root_and_profile(args)
    except ArchiveError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    if _inside(dest, imaging_root):
        print(
            f"✗ --dest ({dest}) is inside the imaging root "
            f"({imaging_root}); archived ImageMetaData.csv copies there "
            "would double-count every frame on the next attribution pass. "
            "Pick a destination outside the image save path.",
            file=sys.stderr,
        )
        return 1

    try:
        # One walk over the imaging root for every frame type (was one walk
        # per type), with the weather sidecar merged into the light rows.
        rows, dropped_rows, metadata_conflicts = _read_imaging_csv_detailed(
            root=imaging_root, image_type=None, report_dropped=True
        )
        for diagnostic in metadata_conflicts:
            print(f"⚠ metadata conflict: {diagnostic['message']}", file=sys.stderr)
        if getattr(args, "weather", True):
            merged = iter(
                _merge_weather([r for r in rows if r["frame_type"] == "LIGHT"])
            )
            rows = [next(merged) if r["frame_type"] == "LIGHT" else r for r in rows]
    except FileNotFoundError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1

    now = datetime.now(UTC).replace(microsecond=0)
    archived: list[dict[str, Any]] = []
    errors: list[tuple[Path, str]] = []
    outcomes: list[dict[str, Any]] = []
    ignored = 0

    # PASS 1 — load every plan file first. A load failure is collected,
    # never raised, exactly as before: discovery mode ignores unrelated
    # JSON, naming a file explicitly makes its failure an error.
    loaded: list[tuple[Path, ObservationPlan]] = []
    for plan_file in plan_files:
        try:
            plan = await plan_utils.load_plan(str(plan_file))
        except Exception as exc:  # noqa: BLE001 - report, keep sweeping
            if explicit or _looks_like_plan_file(plan_file):
                # Naming a file IS the request to archive it, so any
                # failure counts; in discovery mode only plan-shaped JSON
                # earns an error — opencode configs are ignored silently.
                message = str(exc).splitlines()[0]
                errors.append((plan_file, message))
                outcomes.append(
                    _outcome_entry(plan_file, None, None, "error", error=message)
                )
            else:
                ignored += 1
            continue
        loaded.append((plan_file, plan))

    # Calibration-layout advisory: profile-level and best-effort. It is only
    # relevant when a loaded plan actually asks for calibration, and
    # --imaging-root (NINA offline) has no profile to assess.
    calibration_layout: dict[str, Any] | None = None
    if profile is not None and any(
        plan.flat_frames or plan.dark_frames or plan.bias_frames
        for _path, plan in loaded
    ):
        calibration_layout = metadata.calibration_layout(profile)
        if calibration_layout["recommended"]:
            _print_calibration_layout(calibration_layout)

    try:
        inventory = await plan_utils.load_plan_token_inventory(
            project_dir,
            extra_plans=(plan for _path, plan in loaded),
            exclude_paths=(dest,),
        )
    except Exception as exc:
        print(f"✗ cannot build plan-token inventory: {exc}", file=sys.stderr)
        return 1

    # PASS 2 — one completion report and one selection for EVERY loaded plan,
    # including the ones pass 3 skips: `shipped` is what tells _divert_frames
    # whether another plan already archives a row (pooled calibration), and an
    # incomplete plan's selection answers that too. Degenerate rows are dropped
    # from every selection — they never ship into a type folder, they ride to
    # junk/ instead (see _without_degenerate).
    shipped: set[str] = set()
    reports: list[PlanCompletion] = []
    selections: list[dict[str, list[dict[str, Any]]]] = []
    for _loaded_file, loaded_plan in loaded:
        with _using_token_inventory(inventory):
            report = plan_done(loaded_plan, rows, now=now, inventory=inventory)
            selected = _without_degenerate(
                loaded_plan,
                _select_frames(loaded_plan, rows, now, report=report),
            )
        reports.append(report)
        selections.append(selected)
        shipped.update(
            identity
            for frames in selected.values()
            for row in frames
            if (identity := canonical_file_identity(row.get("file_path"))) is not None
        )

    # PASS 3 — gate, divert, report, copy.
    for (plan_file, plan), report, selected in zip(
        loaded, reports, selections, strict=True
    ):
        done = report.done
        counts = report.counts()
        facts = _eligibility_facts(plan, rows, now, report=report, inventory=inventory)

        # The incomplete gate precedes existing-folder handling: --force alone
        # never bypasses "not done" (only --all does).
        if not done and not args.all:
            decision = _eligibility_decision(
                done=done,
                all_override=False,
                existing=False,
                existing_complete=None,
                force=args.force,
            )
            if args.explain_progress:
                _print_eligibility(plan_file, facts, decision, all_supplied=args.all)
            if report.never_shot:
                reason = _light_deficit_text(facts)
                outcomes.append(
                    _outcome_entry(
                        plan_file,
                        plan,
                        report,
                        "never_shot",
                        decision=decision,
                        reason=reason,
                    )
                )
            else:
                reason = _deficit_text(facts)
                outcomes.append(
                    _outcome_entry(
                        plan_file,
                        plan,
                        report,
                        "not_done",
                        decision=decision,
                        reason=reason,
                    )
                )
            continue

        try:
            folder = _folder_name(plan_file, plan)
        except ArchiveError as exc:
            # A folder name that would resolve to dest (or above it) is a
            # per-plan error like any other — reported and swept past, never
            # raised out of the run, and never used to build dest/folder.
            errors.append((plan_file, str(exc)))
            outcomes.append(
                _outcome_entry(plan_file, plan, report, "error", error=str(exc))
            )
            continue

        # An interrupted --force swap can leave the previous archive at
        # .<folder>.replaced with the folder itself absent. Restore it before
        # classifying a live destination. A dry-run predicts that recovery
        # without changing either sibling.
        final = dest / folder
        if not args.dry_run:
            try:
                _recover_replaced(final)
            except OSError as exc:
                message = f"could not restore interrupted swap: {exc}"
                errors.append((plan_file, message))
                outcomes.append(
                    _outcome_entry(plan_file, plan, report, "error", error=message)
                )
                continue
        state = _existing_archive_state(final, dry_run=args.dry_run)
        decision = _eligibility_decision(
            done=done,
            all_override=args.all,
            existing=bool(state["exists"]),
            existing_complete=state["complete"],
            force=args.force,
        )
        if args.explain_progress:
            _print_eligibility(plan_file, facts, decision, all_supplied=args.all)

        if decision == "already_archived":
            outcomes.append(
                _outcome_entry(
                    plan_file,
                    plan,
                    report,
                    "already_archived",
                    decision=decision,
                    folder=folder,
                )
            )
            continue

        # Own-token rows no plan ships: diverted to junk/ so they land in
        # manifest.files[] and stop holding their directory in nina-purge.
        divert = _divert_frames(plan, rows, shipped, inventory=inventory)
        # counts[..]["archived"] is set inside _archive_one from what
        # actually shipped — skipped files must not count as archived.
        disk = disk_report(
            plan,
            rows,
            dropped_rows,
            selected,
            divert,
            inventory=inventory,
        )
        file_count = sum(len(v) for v in selected.values())
        source_count = len(_archive_source_identities(selected, divert))
        if file_count == 0:
            message = "no frames on disk match this plan"
            errors.append((plan_file, message))
            outcomes.append(
                _outcome_entry(
                    plan_file,
                    plan,
                    report,
                    "error",
                    decision=decision,
                    error=message,
                )
            )
            continue

        eligibility = _manifest_eligibility(facts, all_override=args.all)
        if args.dry_run:
            total = 0
            for row_path in [
                *(
                    str(row["file_path"])
                    for frames in selected.values()
                    for row in frames
                ),
                *(str(row["file_path"]) for row, _reason in divert),
            ]:
                src = Path(row_path)
                if src.is_file():
                    total += src.stat().st_size
            anomalies = ""
            if disk["rejected"] or disk["gone"]:
                anomalies = (
                    f" [{len(disk['rejected'])} rejected, "
                    f"{len(disk['gone'])} gone on disk]"
                )
            junk_part = f", {len(divert)} junk" if divert else ""
            upgrade_decision = _is_upgrade(decision, state, done=done)
            print(
                f"🔍 would archive {plan_file.name} → {folder}/ "
                f"({file_count + len(divert)} frame files, {source_count} "
                f"distinct source(s) selected for copy{junk_part}, "
                f"{_human_bytes(total)}, "
                f"natural completion={'complete' if done else 'incomplete'}, "
                f"decision={decision}{anomalies})"
            )
            if report.window.calibration_expired:
                _print_calibration_expired(plan_file, report)
            archived.append(
                {
                    "plan_id": plan._base_plan_id(),
                    "folder": folder,
                    "file_count": file_count + len(divert),
                    "selected_source_count": source_count,
                    "total_bytes": total,
                }
            )
            outcomes.append(
                _outcome_entry(
                    plan_file,
                    plan,
                    report,
                    "would_upgrade" if upgrade_decision else "would_archive",
                    decision=decision,
                    folder=folder,
                    file_count=file_count + len(divert),
                    total_bytes=total,
                )
            )
            continue

        try:
            record = _archive_one(
                plan_file,
                plan,
                selected,
                dest=dest,
                complete=done,
                counts=counts,
                disk=disk,
                divert=divert,
                imaging_root=imaging_root,
                write_metadata=not args.no_image_metadata,
                checksum=args.checksum,
                eligibility=eligibility,
                metadata_conflicts=metadata_conflicts,
            )
        except ArchiveError as exc:
            errors.append((plan_file, str(exc)))
            outcomes.append(
                _outcome_entry(
                    plan_file,
                    plan,
                    report,
                    "error",
                    decision=decision,
                    error=str(exc),
                )
            )
            continue
        archived.append(record)
        upgraded_now = _is_upgrade(decision, state, done=done)
        outcomes.append(
            _outcome_entry(
                plan_file,
                plan,
                report,
                "upgraded" if upgraded_now else "archived",
                decision=decision,
                folder=record["folder"],
                file_count=record["file_count"],
                total_bytes=record["total_bytes"],
            )
        )
        integrity = record["archive_integrity"]
        print(
            f"📦 {plan_file.name} → {record['folder']}/ "
            f"({record['file_count']} frame files; "
            f"{integrity['selected_source_count']} distinct source(s) selected, "
            f"{integrity['copied_source_count']} copied+verified; "
            f"{_human_bytes(record['total_bytes'])}, "
            f"natural completion={'complete' if done else 'incomplete'}, "
            f"decision={decision})"
        )
        if record.get("junk"):
            print(
                f"  🗑 {plan_file.name}: {record['junk']} own-token frame(s) "
                "no plan ships → junk/ (degenerate or uncredited)"
            )
        if disk["rejected"] or disk["gone"]:
            print(
                f"  💽 {plan_file.name}: {len(disk['rejected'])} rejected "
                f"(BAD_), {len(disk['gone'])} recorded-but-gone — see the "
                "manifest's disk section"
            )
        if record.get("calibration_expired"):
            _print_calibration_expired(plan_file, report)

    # ---------------------------------------------------------- summary
    staged = sum(1 for entry in outcomes if entry["outcome"] == "archived")
    upgraded = sum(1 for entry in outcomes if entry["outcome"] == "upgraded")
    would_archive = sum(1 for entry in outcomes if entry["outcome"] == "would_archive")
    would_upgrade = sum(1 for entry in outcomes if entry["outcome"] == "would_upgrade")
    already = sum(1 for entry in outcomes if entry["outcome"] == "already_archived")
    not_done = sum(1 for entry in outcomes if entry["outcome"] == "not_done")
    never_shot = sum(1 for entry in outcomes if entry["outcome"] == "never_shot")
    skipped_count = already + not_done + never_shot
    if args.dry_run:
        print(
            f"\n🔍 dry run: {len(archived)} plan(s) would be archived to "
            f"{dest}, {skipped_count} skipped, {len(errors)} error(s) — "
            "nothing written"
        )
    else:
        print(
            f"\n✅ {len(archived)} plan(s) archived to {dest}, "
            f"{skipped_count} skipped, {len(errors)} error(s)"
            + (f", {ignored} unrelated JSON file(s) ignored" if ignored else "")
        )
    print(
        f"📊 archive summary: {staged + would_archive} staged, "
        f"{upgraded + would_upgrade} upgraded, {already} already archived, "
        f"{not_done} not done, {never_shot} never shot, "
        f"{len(errors)} error(s)"
    )
    for entry in outcomes:
        _print_outcome(entry)
    for plan_file, reason in errors:
        print(f"  ✗ {plan_file.name}: {reason}", file=sys.stderr)

    if getattr(args, "report_json", None):
        report_path = Path(args.report_json).expanduser()
        if not report_path.is_absolute():
            report_path = Path.cwd() / report_path
        payload = {
            "tool": "nina-archive",
            "version": 1,
            "generated_at": to_local_display(datetime.now(UTC)),
            "dest": str(dest),
            "imaging_root": str(imaging_root),
            "dry_run": bool(args.dry_run),
            "calibration_layout": calibration_layout,
            "plans": [_report_plan(entry) for entry in outcomes],
            "summary": {
                "archived": staged + upgraded,
                "upgraded": upgraded,
                "would_archive": would_archive,
                "would_upgrade": would_upgrade,
                "already_archived": already,
                "not_done": not_done,
                "never_shot": never_shot,
                # Only outcomes that actually staged (or would stage) this run
                # count: an already-archived or not-done plan changes nothing,
                # however expired its window is.
                "calibration_expired": sum(
                    1
                    for entry in outcomes
                    if entry["outcome"]
                    in ("archived", "upgraded", "would_archive", "would_upgrade")
                    and entry["report"] is not None
                    and entry["report"].window.calibration_expired
                ),
                "errors": len(errors),
                "ignored": ignored,
            },
        }
        try:
            # Best effort: a report write failure must not change the exit
            # code the sweep just computed.
            plan_utils.write_text_atomic(
                report_path,
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            )
        except OSError as exc:
            print(
                f"⚠ could not write --report-json {report_path}: {exc}",
                file=sys.stderr,
            )

    if errors:
        return 1
    if not archived and already == 0:
        # Nothing archivable: every plan not done (or never shot).
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: parse ``argv`` (default ``sys.argv[1:]``) and archive.

    A plan that is merely not done is *not* an error: a sweep that archived or
    found already archived at least one done plan still exits 0. Returns 1
    when nothing was archived and nothing was already archived, or when any
    plan failed; argparse exits 2 on bad usage itself.
    """
    args = _build_parser().parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
