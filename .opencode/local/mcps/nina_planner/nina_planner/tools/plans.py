"""Plan MCP tools: write, read, audit and report observation-plan progress."""

import json
import os
import re
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
from pydantic import ConfigDict

from .. import client, config, metadata, plan_utils
from ..app import mcp
from ..completion import PlanCompletion, plan_done
from ..imaging import (
    _prunable_dir,
    _walk_visible,
    deduplicate_imaging_rows,
)
from ..models.frame import FrameStats
from ..models.plan import ObservationPlan
from ..models.profile import ObservatoryProfile
from ..mosaic import grid_size, pane_fov_arcmins, plan_mosaic
from ..progress import (
    _calibration_source_counts,
    _light_target_matches,
    _path_plan_ids,
    classify_plan_token,
    group_verdict,
    is_junk_row,
    plan_progress,
    progress_verdict,
)
from . import equipment as equipment_tools


@mcp.tool()
async def get_frame_stats(image_type: str | None = None) -> dict[str, Any]:
    """Returns N.I.N.A.'s live per-frame statistics for the current (most recently captured) frame, read from the image-history API.

    This is the on-demand mirror of the quality watchdog's own data source, so on a QUALITY-WATCHDOG wake you can read exactly the numbers it saw instead of waiting for ImageMetaData.csv to be written. Returns the full record: HFR, HFR standard deviation (`hfr_st_dev`), detected star count (`stars`), background ADU statistics (`mean`, `median`, `st_dev`, `min`, `max`), guiding RMS text (`rms_text`), camera temperature, gain, offset, filter, exposure time, target name, and filename. `date` is the frame's capture timestamp.

    Scope: despite its name, image-history serves only the current frame (a single record; there is no paging and no count parameter). For a multi-frame trend read the per-date folders on the imaging drive, or `get_events`/`get_logs` for the timeline — there is no session-wide per-frame table tool. A genuine `0` (e.g. `stars: 0`) is a real reading, not a missing value.

    `image_type` (optional, e.g. "light", "dark") is passed through as the API's imageType filter to assert the current frame's type; when the current frame is not of that type the tool reports `count: 0` rather than erroring. This tool is read-only and takes no action.

    Returns a dict: `count` (1 when a frame is present, else 0), `image_type` (the frame's type, or the requested filter when empty), `frame` (the full statistics record as snake_case fields, or null), and `note` (present only when count is 0).
    """
    path = "/image-history"
    if image_type:
        path += f"?imageType={image_type.upper()}"
    try:
        payload = await client.api_get(path)
    except RuntimeError as e:
        # The API reports an unmatchable/absent image as a failed envelope:
        # HTTP 200 with Success=false and Error="Index out of range", which
        # unwrap_response surfaces as a RuntimeError carrying that text. That
        # is an expected empty state (no frame yet, or none of this type), not
        # a fault — so it degrades to count 0 instead of raising.
        if "Index out of range" in str(e):
            note = (
                f"no {image_type.upper()} frame recorded yet"
                if image_type
                else "no frame recorded yet"
            )
            return {
                "count": 0,
                "image_type": image_type.upper() if image_type else None,
                "frame": None,
                "note": note,
            }
        raise

    # image-history returns a list whose single element is the current frame;
    # be tolerant of a bare object too, in case a future version changes shape.
    record: Any
    if isinstance(payload, list):
        record = payload[0] if payload else None
    elif isinstance(payload, dict):
        record = payload
    else:
        record = None

    if not isinstance(record, dict) or not record:
        return {
            "count": 0,
            "image_type": image_type.upper() if image_type else None,
            "frame": None,
            "note": "image-history returned no frame record",
        }

    frame = FrameStats.model_validate(record)
    res = {
        "count": 1,
        "image_type": frame.image_type or (image_type.upper() if image_type else None),
        "frame": frame.model_dump(mode="json"),
        "note": None,
    }
    client.log_payload("FrameStats:", json.dumps(res, indent=2))
    return res


# plan tools


def _expand_mosaic(
    plan: ObservationPlan, profile: ObservatoryProfile
) -> tuple[ObservationPlan, dict[str, Any]]:
    """Derive a mosaic plan's pointings from its ``mosaic`` block.

    The pane FOV comes from the profile's optics (never a guess — a missing
    value raises from ``pane_fov_arcmins``), the grid is sized per axis by
    ``grid_size`` (``ceil``, so it always covers the request), the pointings
    are built symmetric about the center, and the derived cols/rows/pane FOV
    are stamped back onto the block as provenance. Returns the expanded plan
    plus a summary of the derivation for the tool's response.
    """
    mosaic = plan.mosaic
    assert mosaic is not None  # guarded by the caller
    pane_w, pane_h = pane_fov_arcmins(profile.optics)
    cols, rows = grid_size(
        mosaic.coverage_width_arcmins,
        mosaic.coverage_height_arcmins,
        pane_w,
        pane_h,
        mosaic.overlap_pct,
    )
    overlap_fraction = 1.0 - mosaic.overlap_pct / 100.0
    # grid_size works in arcmins (the model's units); the sky math in
    # plan_mosaic works in degrees.
    step_w_deg = (pane_w / 60.0) * overlap_fraction
    step_h_deg = (pane_h / 60.0) * overlap_fraction
    pointings = plan_mosaic(
        mosaic.center_ra_hours,
        mosaic.center_dec_deg,
        cols,
        rows,
        step_w_deg,
        step_h_deg,
        mosaic.pa_deg,
    )
    stamped = mosaic.model_copy(
        update={
            "cols": cols,
            "rows": rows,
            "pane_fov_arcmins": (round(pane_w, 3), round(pane_h, 3)),
        }
    )
    expanded = plan.model_copy(update={"pointings": pointings, "mosaic": stamped})
    summary: dict[str, Any] = {
        "cols": cols,
        "rows": rows,
        "pane_w": pane_w,
        "pane_h": pane_h,
        "step_w": pane_w * overlap_fraction,
        "step_h": pane_h * overlap_fraction,
        # What n panes actually span: pane + (n - 1) * step.
        "achieved_w": pane_w + (cols - 1) * pane_w * overlap_fraction,
        "achieved_h": pane_h + (rows - 1) * pane_h * overlap_fraction,
        # What was asked for, so the response never re-reads the block.
        "requested_w": mosaic.coverage_width_arcmins,
        "requested_h": mosaic.coverage_height_arcmins,
    }
    return expanded, summary


@mcp.tool()
async def write_plan_file(plan: ObservationPlan) -> str:
    """Validates and writes an observation plan to a JSON file for later use by load_sequence. The plan defines one or more target pointings (RA/Dec/PA, optional label), acquisition intent, light and calibration frames, batching, cooling, autofocus, guiding, observing constraints, and the optional light-frame `quality` thresholds that load_sequence and get_plan_progress apply when counting its frames. This tool only creates the plan file; it does not load or start a sequence.

    Mosaics: pass a `mosaic` block INSTEAD of `pointings` — give `center_ra_hours`/`center_dec_deg`, the sky footprint to cover as `coverage_width_arcmins`/`coverage_height_arcmins` (measured in the grid frame before `pa_deg` rotation; round up to the target's full extent), plus optional `overlap_pct` (default 20) and `pa_deg` (default 0). write_plan_file then reads the pane FOV from the active profile's optics (loud error if focal length, pixel size or camera dimensions are missing — no guessed FOV), derives cols x rows per axis with ceil so the grid ALWAYS covers at least the requested footprint (it may over-cover by up to one pane, never under-cover), expands it into pointings labeled `r{row}_c{col}`, and stamps the derived `cols`/`rows`/`pane_fov_arcmins` back onto the mosaic block as provenance. The written file holds both the block and the expanded pointings; `pointings` is the authority and nothing re-derives on read. A coverage that fits in one pane yields a 1x1 plan that behaves like an ordinary single-pointing plan. The response reports the derived grid, pane FOV, step and achieved coverage. With no rotator every pane's PA must be 0 (refused loudly otherwise).
    """
    profile = await equipment_tools.get_site_profile()
    grid_note = ""
    if plan.mosaic is not None and not plan.pointings:
        plan, grid = _expand_mosaic(plan, profile)
        grid_note = (
            f": mosaic {grid['cols']}x{grid['rows']} "
            f"({len(plan.pointings)} pointings), "
            f"pane FOV {grid['pane_w']:.1f}'x{grid['pane_h']:.1f}', "
            f"step {grid['step_w']:.1f}'x{grid['step_h']:.1f}', "
            f"covers {grid['achieved_w']:.1f}'x{grid['achieved_h']:.1f}' "
            f"(requested {grid['requested_w']:.1f}'x"
            f"{grid['requested_h']:.1f}')"
        )
        if grid["cols"] == 1 and grid["rows"] == 1:
            grid_note += (
                " — WARNING: 1x1 grid, the requested coverage fits inside a "
                "single pane; check the coverage units (arcmins, not degrees)"
            )
    await plan_utils.validate_filters(plan, profile)
    plan_utils.validate_position_angle(plan, profile)
    if not plan.plan_id:
        plan = plan.model_copy(update={"plan_id": plan._base_plan_id()})
    timestamp = datetime.now(tz=UTC).astimezone().strftime("%Y%m%dT%H%M%S")
    filename = f"{plan_utils.sanitize_filename(plan.target.lower())}_{plan_utils.sanitize_filename(plan.intent.lower())}_{timestamp}.json"
    filename = filename.replace(" ", "-")
    path = config.PROJECT_DIR / filename
    await anyio.to_thread.run_sync(
        plan_utils.write_text_atomic, path, plan.model_dump_json(indent=2)
    )
    return f"Plan successfully written to {path}{grid_note}"


def _completion_deficits(report: PlanCompletion) -> list[dict[str, Any]]:
    """The incomplete groups of a completion report, counts only (no rows)."""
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


@mcp.tool()
async def get_plan_progress(file_path: str) -> dict[str, Any]:
    """Per-frame-type acquisition progress for every pointing of an observation-plan JSON: each exposure group's `total_count` (from the plan), `acquired_count` (attributed from ImageMetaData.csv), `remaining_count`, and `deficit_count` (raw total − acquired, never window-adjusted). Call before load_sequence to decide what still needs acquiring; one plan per call — use audit_plans for a whole-project sweep.

    Lights are attributed via the underscore-delimited plan id in the recorded path (`_{base_plan_id}_`, `_{base_plan_id}-{pointing_index}_` per mosaic pane; no target-name fallback); flats match type, usable path, exact filter, and the calibration window; darks match type+exposure plus any gain/offset/binning/temperature settings found in this plan's attributed lights; bias matches type alone (its exposure spec carries no exposure). Darks use measured `CameraTemp` only; `CameraTargetTemp` is never used. Dark temperature matching has a 1.0 °C tolerance by default (`NINA_DARK_TEMP_TOLERANCE_C` overrides it). Unspecified reference fields are unconstrained; if a light supplies a field, a dark missing it does not match. Calibration counts only within `calibration_window_days` of the earliest attributed light, on either side of it, and groups therefore carry `window_open` and `window_end`: inside the window `remaining_count` is total − acquired; outside it reads 0, because no frame shot now could ever be credited, while `acquired_count` stays truthful — raise `calibration_window_days` or write a new plan to reopen it. Lights carry neither field.

    Light-frame quality thresholds come from the plan file's `quality` section (`max_hfr`, `max_hfr_st_dev`, `min_detected_stars`, `max_guiding_rms_arcsec`), never from this call — the response's `quality` field echoes what was applied, so you can see the active rules without opening the file. A light frame failing an enabled threshold, or missing the metric it needs (NINA writes 0 for unmeasured values), is not counted; with no thresholds set every attributed frame counts, as before. The same section drives load_sequence's remaining-mode count, so the two can never disagree. `audit_plans` deliberately ignores it — it reports what is on disk, not what qualifies.

    `done_for_archive` is the ARCHIVE answer, deliberately not the acquisition one: true when every pointing's light groups are satisfied and every flat/dark/bias group is satisfiable from the shared calibration pool, **ignoring light quality thresholds and calibration age** (see `archive_completion` for the supporting counts). A plan can therefore read `complete: false` here — the window closed, or a light missed its `quality` bar — and still be `done_for_archive: true`, which is the predicate nina-archive and nina-purge act on. `complete` keeps its sequencing meaning (what still needs shooting), so do not use it to decide whether to archive.

    Returns `plan_id`, `target`, `quality`, `pointing_count`, `complete`, `expired_with_deficit`, `overshot`, `warning`, `done_for_archive`, `archive_completion` (`done`, `lights_complete`, `calibration_complete`, `never_shot`, `calibration_expired`, `window`, `deficits` — counts only, no rows), and `pointings[]` — per pane `pointing_index`, `label`, `plan_id`, `complete`, `status` (`complete` / `incomplete` / `expired_with_deficit`) and `frame_types` — so panes can be acquired sequentially. Every flat, dark, and bias group carries `paths`: the sorted recorded `file_path` values of the frames behind its `acquired_count`, so the caller can read or verify the exact calibration sources (for archive or purge) without re-deriving the matching rules. Light groups carry no `paths`. Non-empty dark groups add a `reference` object describing the light-derived settings used for matching and the earliest light's preferred acquisition values. `complete` is decided from acquired counts and window state, NEVER from `remaining_count == 0` alone: a closed window zeroes remaining under a real deficit, and that case is `expired_with_deficit`, whose fix is a raised window or a new plan, never more shooting. `overshot` (with the light rows' `surplus_count`) marks frames beyond `total_count` — acquired counts are cumulative across runs while the plan total is fixed, so a truncated `mode="full"` re-shoot still reads `complete: true`; treat that as "these frames exist", not "the last run succeeded", and verify the latest run with audit_plans. Read-only.
    """
    plan = await plan_utils.load_plan(file_path)
    inventory = await plan_utils.load_plan_token_inventory(extra_plans=(plan,))
    rows = await metadata.read_metadata()
    now = datetime.now(UTC).replace(microsecond=0)

    def progress_for(index: int) -> dict[str, list[dict[str, Any]]]:
        return plan_progress(
            plan,
            rows,
            pointing_index=index,
            **plan_utils.quality_kwargs(plan),
            now=now,
            inventory=inventory,
        )

    entries: list[dict[str, Any]] = []
    complete = True
    expired_any = False
    for index in range(1, len(plan.pointings) + 1):
        pointings_progress = progress_for(index)
        # Completion from acquired counts + window state via the shared rule
        # (progress_verdict) — remaining_count alone would call a window
        # that expired with frames missing "complete".
        verdict = progress_verdict(pointings_progress)
        pane_status = str(verdict["status"])
        pane_done = bool(verdict["complete"])
        expired_any = expired_any or pane_status == "expired_with_deficit"
        complete = complete and pane_done
        pointing = plan.pointings[index - 1]
        entries.append(
            {
                "pointing_index": index,
                "label": pointing.label,
                "plan_id": plan.effective_plan_id(index),
                "complete": pane_done,
                # Named separately from `incomplete`: an expired deficit is
                # not something a sequence run can fix.
                "status": pane_status,
                "frame_types": pointings_progress,
            }
        )
    res = {
        "plan_id": plan._base_plan_id(),
        "target": plan.target,
        # Only the thresholds actually set — `{}` means no filtering; echoed
        # because the counts below are meaningless without them.
        "quality": plan.quality.model_dump(exclude_none=True),
        "pointing_count": len(plan.pointings),
        "complete": complete,
        "expired_with_deficit": expired_any,
        "overshot": False,
        "warning": None,
        "pointings": entries,
    }
    # `complete: true` with surplus means frames exist, not that the latest
    # re-shoot delivered — acquired counts are cumulative across runs (see
    # the docstring), so surplus is the only trace here.
    surplus = sum(
        item.get("surplus_count", 0)
        for entry in entries
        for item in entry["frame_types"]["light"]
    )
    if surplus:
        res["overshot"] = True
        res["warning"] = (
            f"{surplus} light frame(s) attributed beyond the plan total. That "
            "means this target has been acquired more than once — either a "
            "mode=full re-shoot or separate nights under the same plan id. "
            "`complete: true` only means the plan's frames exist; it does NOT "
            "mean a re-shoot delivered. Confirm what the latest run actually "
            "landed with audit_plans and the per-date frame folders on the "
            "imaging drive."
        )
    if expired_any:
        # Reported apart from `complete` because the fix differs: only a
        # raised window or a new plan can close an expired deficit.
        expired_types = sorted(
            {
                image_type
                for entry in entries
                for image_type in ("flat", "dark", "bias")
                if any(
                    g.get("window_open") is False and int(g.get("deficit_count", 0)) > 0
                    for g in entry["frame_types"][image_type]
                )
            }
        )
        warning = (
            "Calibration window(s) expired with deficits: "
            f"{', '.join(expired_types) or 'calibration'} still short of the "
            "plan's total when the window closed. `complete: false` here does "
            "NOT mean shoot more frames — no frame shot now could be credited. "
            "Raise `calibration_window_days` or write a new plan to reopen "
            "the window; confirm the per-type counts with audit_plans "
            "(EXPIRED rows)."
        )
        if res["warning"]:
            res["warning"] = f"{res['warning']} ALSO: {warning}"
        else:
            res["warning"] = warning
    # The archive predicate, kept apart from `complete` above: no quality
    # thresholds, no calibration-age gate (see the docstring).
    archive = plan_done(plan, rows, now=now, inventory=inventory)
    res["done_for_archive"] = archive.done
    res["archive_completion"] = {
        "done": archive.done,
        "lights_complete": archive.lights_complete,
        "calibration_complete": archive.calibration_complete,
        "never_shot": archive.never_shot,
        "calibration_expired": archive.window.calibration_expired,
        "window": asdict(archive.window),
        "deficits": _completion_deficits(archive),
    }
    client.log_payload("Progress:", json.dumps(res, indent=2))
    return res


def _forbid_unknown_arguments() -> None:
    """Swap in an argument model that refuses unknown fields.

    ``get_plan_progress`` takes only ``file_path`` — thresholds live in the
    plan file's ``quality`` section — but FastMCP's generated argument model
    ignores extra keys, so a caller passing ``max_hfr`` would silently get
    unfiltered counts. This subclasses the registered model with
    ``extra="forbid"`` (fields untouched; the published schema only gains
    ``additionalProperties: false``) so a stray key is a validation error.
    Raises if FastMCP's registration surface ever moves: silently losing
    this helper would silently reintroduce the ignored-key bug.
    """
    tool = mcp._tool_manager.get_tool("get_plan_progress")
    if tool is None:
        raise RuntimeError(
            "get_plan_progress is not registered on the MCP server — the "
            "unknown-argument refusal cannot be installed"
        )
    arg_model = tool.fn_metadata.arg_model
    strict_model = type(
        arg_model.__name__,
        (arg_model,),
        {"model_config": ConfigDict(extra="forbid")},
    )
    tool.fn_metadata = tool.fn_metadata.model_copy(update={"arg_model": strict_model})


_forbid_unknown_arguments()


# capture audit


_AUDIT_TYPES = ("light", "flat", "dark", "bias")
_FITS_SUFFIXES = (".fits", ".fits.fz")
_CALIBRATION_POOL_RE = re.compile(
    r"^(DARK|FLAT|BIAS|CAL|CALIBRATION)(?:[_-].*)?\Z",
    re.IGNORECASE,
)
# Statuses that mean "not everything is saved/counted right" — the
# `all_saved` verdict fails on any of them (see audit_plans' docstring).
# NEVER_SHOT belongs here: a pointing no light row references is as
# un-acquired as a partial MISSING_FILES deficit, just wholly so.
_AUDIT_BROKEN = ("MISSING_FILES", "EXPIRED", "SUSPECT_JUNK", "NEVER_SHOT")


def _is_calibration_pool_dir(name: str) -> bool:
    """True for reserved top-level calibration-pool directory names."""
    return bool(_CALIBRATION_POOL_RE.match(name))


def _probe_plan_id(path: Path) -> str | None:
    """Best-effort ``plan_id`` from a plan file that failed to validate.

    Used only to decide whether a *load failure* has frames in
    ImageMetaData.csv: JSON that parses but fails ObservationPlan validation
    still carries its id, so its frames can be attributed to the failing
    file instead of being reported as an unidentifiable gap. Returns None
    for unparseable JSON or a file without an id (never-shot, not a plan).
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    plan_id = data.get("plan_id") if isinstance(data, dict) else None
    return plan_id if isinstance(plan_id, str) and plan_id else None


def _probe_plan_pointing_count(path: Path) -> int:
    """Best-effort pointing count for exact pane-token checks on broken plans."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 1
    pointings = data.get("pointings") if isinstance(data, dict) else None
    return len(pointings) if isinstance(pointings, list) and pointings else 1


def _plan_ids_in_path(path: str) -> list[str]:
    """Conservative plan-id candidates in a recorded path, in path order.

    The shared progress parser applies the letter/dash/length filter used by
    calibration source attribution too.
    """
    return _path_plan_ids(path)


async def _load_project_plans(
    plan_dir: Path, selected: list[str] | None = None
) -> tuple[list[tuple[Path, ObservationPlan]], list[dict[str, str]]]:
    """Load plan files from ``plan_dir`` (or the ``selected`` paths).

    Returns ``(path, plan)`` pairs so callers like ``list_plans`` can report
    the file behind each plan. A broken/unparseable plan must not abort a
    whole-project sweep, so every failure is collected into ``errors`` as
    ``{file, reason}`` and the rest keep going — the audit reports partial
    truth rather than none. Default discovery walks ``plan_dir`` recursively
    through unpruned directories only (see ``plan_utils.plan_files``).
    """
    if selected:
        files = []
        for entry in selected:
            path = Path(entry)
            if not path.is_absolute():
                path = plan_dir / path
            files.append(path)
    else:
        files = plan_utils.plan_files(plan_dir)
    plans: list[tuple[Path, ObservationPlan]] = []
    errors: list[dict[str, str]] = []
    for file in files:
        try:
            plans.append((file, await plan_utils.load_plan(str(file))))
        except Exception as exc:  # noqa: BLE001 - one bad file, whole sweep lives
            errors.append({"file": file.name, "reason": str(exc)})
    return plans, errors


def _plan_type_totals(
    progress: dict[str, list[dict[str, Any]]], image_type: str
) -> dict[str, Any]:
    """Sum one frame type's plan-progress groups into expected/acquired/remaining.

    ``plan_progress`` returns a *list* of exposure groups per type (one per
    filter/exposure combination); lights vary per pointing, calibration is
    plan-level. ``window_open``/``window_end`` are identical across a type's
    groups, so the first group carries them.
    """
    groups = progress.get(image_type) or []
    return {
        "expected": sum(int(g.get("total_count", 0)) for g in groups),
        "attributed": sum(int(g.get("acquired_count", 0)) for g in groups),
        "remaining": sum(int(g.get("remaining_count", 0)) for g in groups),
        "surplus": sum(int(g.get("surplus_count", 0)) for g in groups),
        "window_open": groups[0].get("window_open") if groups else None,
        "window_end": groups[0].get("window_end") if groups else None,
    }


def _count_fits(token_dir: Path) -> dict[str, int]:
    """Count frame files under ``token_dir``, bucketed by parent directory name.

    Layout: ``<token_dir>/<YYYY-MM-DD>/<TYPE>/<file>.fits.fz`` — the
    immediate parent is the image type in the normal case, but the name is
    NOT gated on the LIGHT/DARK/BIAS/FLAT list: every fits file lands in
    *some* bucket (keyed by parent name, lowercased), so the sum is always
    the truth about what is on disk, and an unexpected folder is reported
    under its own name rather than skipped. The ``.fits``/``.fits.fz``
    filter keeps sidecar CSVs out; hidden dirs are never walked (see
    ``_walk_visible``), so snapshot/trash copies cannot inflate the count.

    N.I.N.A. marks a rejected frame with a ``BAD_`` filename prefix — those
    count under ``bad_<parent>`` instead of ``<parent>``, so the light
    row's ``bad`` field (which reads ``bad_light``) reports rejects while
    the CSV row (pointing at the pre-rename name) stays out of attribution.
    """
    counts: dict[str, int] = {}
    for directory, filenames in _walk_visible(token_dir):
        # No TYPE allow-list: an unexpected folder name is counted and
        # reported under its own name, never skipped.
        key = directory.name.lower()
        for name in filenames:
            lower = name.lower()
            if not lower.endswith(_FITS_SUFFIXES):
                continue
            bucket = f"bad_{key}" if lower.startswith("bad_") else key
            counts[bucket] = counts.get(bucket, 0) + 1
    return counts


def _own_token_rows(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    image_type: str,
    *,
    pointing_index: int,
    inventory: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Rows of ``image_type`` whose recorded path carries this plan's token.

    Deliberately *not* ``filter_metadata_rows``: that applies the pooled
    calibration matchers (flats: type+usable path+filter+window and optional
    light-derived measured ``CameraTemp``; darks: exposure plus light-derived
    settings and window). Both use measured ``CameraTemp`` only;
    ``CameraTargetTemp`` is never used. Those matchers
    exclude exactly the rows junk detection cares about — a 0.00003s dark
    never matches a 60s plan group, so scanning only matched rows would make
    junk invisible. Exact delimited-token ownership plus the row's own
    image_type is the right scope for "this plan's frame files". Duplicate
    canonical paths collapse, and ambiguous base/pane collisions are unknown.
    """
    type_upper = image_type.upper()
    rows, _diagnostics = deduplicate_imaging_rows(rows)
    matched: list[dict[str, Any]] = []
    for row in rows:
        if (row.get("image_type") or "").upper() != type_upper:
            continue
        path = (row.get("file_path") or "").strip()
        if not path:
            continue
        if (
            classify_plan_token(
                path,
                plan._base_plan_id(),
                len(plan.pointings),
                inventory=inventory,
                pointing_index=pointing_index if image_type == "light" else None,
            )
            == "own_token"
        ):
            matched.append(row)
    return matched


def _junk_count(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    image_type: str,
    *,
    pointing_index: int,
    inventory: dict[str, int] | None = None,
) -> int:
    """Count degenerate frames among this plan's own token rows.

    The rule itself lives in ``progress.is_junk_row`` (duration below
    ``max(0.01, half the plan's smallest exposure)`` — the 0.00003s Smart
    Exposure dark; bias and flat exempt), shared with ``nina-archive``'s
    ``junk/`` diversion so the audit and the archive can never disagree
    about which frames are worthless.

    Scope trade-off: a junk *dark* is excluded from ``attributed`` by the
    ±0.05s exposure matcher, so such a plan surfaces as MISSING_FILES (those
    frames genuinely should be re-shot) with ``junk`` naming the cause.
    SUSPECT_JUNK fires when attribution is satisfied while junk rides along —
    lights match on token alone, so junk lights *do* count.
    """
    return sum(
        1
        for row in _own_token_rows(
            plan,
            rows,
            image_type,
            pointing_index=pointing_index,
            inventory=inventory,
        )
        if is_junk_row(plan, row, image_type)
    )


def _status_for(
    *,
    image_type: str,
    expected: int,
    own_rows: int,
    attributed: int,
    remaining: int,
    surplus: int,
    window_open: bool | None,
    junk: int,
) -> str:
    """First-match-wins audit verdict (see audit_plans' docstring, `status` list).

    Order matters: the window-closed deficit (EXPIRED) must win over the
    ``remaining == 0`` contract that would otherwise read it as done, and
    NEVER_SHOT (zero light attributions) precedes MISSING_FILES so an
    unattempted pointing is named as such rather than as an ordinary
    deficit.

    ``own_rows`` is the count of *this* type's ImageMetaData.csv rows whose
    recorded path carries this plan's token — the CSV-side replacement for
    the old on-disk count (see ``_own_token_rows``). It is consulted only
    for calibration, where it separates "this plan shot its own frames" from
    "the plan-wide pool satisfied this plan".
    """
    is_calibration = image_type != "light"
    # EXPIRED is progress.group_verdict's rule read off this row's summed
    # numbers — one shared rule for "expired", never a second spelling.
    if (
        is_calibration
        and group_verdict(
            {
                "acquired_count": attributed,
                "total_count": expected,
                "window_open": window_open,
            }
        )
        == "expired_with_deficit"
    ):
        return "EXPIRED"
    if not is_calibration and expected > 0 and attributed == 0:
        # Never attempted: nothing was ever attributed to this pointing (a
        # different fact from a partial deficit, and identified from the
        # attribution count itself — remaining_count cannot tell them apart).
        return "NEVER_SHOT"
    if remaining > 0:
        return "MISSING_FILES"
    if junk > 0:
        return "SUSPECT_JUNK"
    if is_calibration and attributed >= expected and own_rows < expected:
        # Enough frames exist plan-wide, but this plan's own recorded frames
        # fall short — shot under a different plan's token.
        return "POOL_CREDITED"
    if not is_calibration and surplus > 0:
        # True plan-wide extras only: ``surplus`` already excludes rows an
        # overlapping group can still claim, so duplicate light groups with
        # a shared pool cannot masquerade as a full-mode re-shoot.
        return "OVERSHOT"
    return "OK"


def _audit_row(
    *,
    plan: ObservationPlan,
    image_type: str,
    expected: int,
    own_rows: int,
    attributed: int,
    remaining: int,
    surplus: int,
    window_open: bool | None,
    window_end: str | None,
    junk: int,
    bad: int,
    pointing_index: int | None,
) -> dict[str, Any]:
    status = _status_for(
        image_type=image_type,
        expected=expected,
        own_rows=own_rows,
        attributed=attributed,
        remaining=remaining,
        surplus=surplus,
        window_open=window_open,
        junk=junk,
    )
    # Lights carry the pointing-specific id (base, or base-N for a mosaic
    # pane); calibration is plan-level and always the bare base id — the
    # token a single-pointing plan's lights carry too, so their landing
    # dirs coincide (see plan.calibration_prefix).
    effective = (
        plan.effective_plan_id(pointing_index or 1)
        if image_type == "light"
        else plan._base_plan_id()
    )
    row: dict[str, Any] = {
        "plan_id": plan._base_plan_id(),
        "effective_plan_id": effective,
        "target": plan.target,
        "intent": plan.intent,
        "pointing_index": pointing_index,
        "type": image_type,
        "expected": expected,
        "attributed": attributed,
        "remaining": remaining,
        "junk": junk,
        "status": status,
    }
    if image_type == "light":
        # The pointing's label (mosaic pane name or subtitle) — the human
        # handle for what pointing_index expresses numerically. Light-only,
        # like `bad`; "" when unset, the same contract as `intent`.
        row["label"] = plan.pointings[(pointing_index or 1) - 1].label or ""
        # N.I.N.A.'s BAD_ rejects: the CSV row names the pre-rename file, so
        # a rejected frame never reaches `attributed`; `bad` names the cause.
        row["bad"] = bad
        row["surplus"] = surplus
    if image_type != "light":
        row["window_open"] = window_open
        row["window_end"] = window_end
        # This plan's OWN-token rows — the evidence behind POOL_CREDITED.
        # Calibration-only: for lights, `attributed` already requires it.
        row["own_rows"] = own_rows
    return row


def _action_for(image_type: str) -> str:
    return {
        "light": "load_sequence light for this plan",
        "flat": "load_sequence flat (dawn or dusk) for this plan",
        "dark": "load_sequence dark for this plan",
        "bias": "load_sequence bias for this plan",
    }[image_type]


def _written_iso(path: Path) -> str | None:
    """File mtime as ISO-8601 local with offset — same shape as list_plans."""
    try:
        return (
            datetime.fromtimestamp(path.stat().st_mtime)
            .astimezone()
            .isoformat(timespec="seconds")
        )
    except OSError:
        return None


def _light_expected_per_pointing(plan: ObservationPlan) -> int:
    """Light frames ONE pointing asks for: the sum of its groups' total_count.

    A mosaic's light groups are plan-level but each pointing acquires them
    independently, so the plan's whole light ask is this times the pointing
    count (what a `load_sequence light` per pointing resolves to).
    """
    return sum(group.total_count for group in plan.light_frames)


def _never_shot_report(
    pairs: list[tuple[Path, ObservationPlan]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Report the loadable plans no recorded frame references.

    Discovery is a LEFT JOIN driven by ImageMetaData.csv, so a plan that was
    written but never shot has no row to join on and would vanish from the
    audit entirely — a real blind spot for the work-list question this tool
    answers: those frames are as missing as any MISSING_FILES deficit, just
    missing all of them.

    These plans are reported here (plan-level, matched on the base plan id:
    a twin file of an already-shot plan is NOT never-shot, and two unshot
    copies of one plan report once, from the shallowest file) and as
    ``left_to_do`` entries with ``reason="NEVER_SHOT"`` and ``missing`` = the
    full light ask — nothing else in the audit can cover that work. They
    still get no ``rows``: expected-vs-attributed is meaningless for frames
    that were never attempted, and a row would drown the real per-plan
    deficits.

    Returns ``(never_shot, left_to_do)``; the todo entries carry one
    pointing each (mosaic panes load one at a time, exactly like the light
    rows they mirror).
    """
    entries: list[dict[str, Any]] = []
    todos: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path, plan in pairs:
        base = plan._base_plan_id()
        if base in seen:
            continue
        seen.add(base)
        per_pointing = _light_expected_per_pointing(plan)
        multi = len(plan.pointings) > 1
        entries.append(
            {
                "plan_id": base,
                "file": path.name,
                "target": plan.target,
                "intent": plan.intent,
                "pointing_count": len(plan.pointings),
                "light_expected": per_pointing * len(plan.pointings),
                "written": _written_iso(path),
            }
        )
        for i in range(1, len(plan.pointings) + 1):
            todos.append(
                {
                    "plan_id": base,
                    "target": plan.target,
                    "intent": plan.intent,
                    "pointing_index": i if multi else None,
                    "type": "light",
                    "missing": per_pointing,
                    "reason": "NEVER_SHOT",
                    "action": _action_for("light"),
                    # Same normalization as the light rows: the pointing's
                    # label is the human handle, "" when unset.
                    "label": plan.pointings[i - 1].label or "",
                }
            )
    return entries, todos


@mcp.tool()
async def audit_plans(
    plans: list[str] | None = None,
    project_dir: str | None = None,
    types: list[str] | None = None,
    include_orphans: bool = True,
) -> dict[str, Any]:
    """Audits every observation plan in one call: are all captures saved, and what is left to do? Replaces per-plan `get_plan_progress` sweeps.

    Args: `plans` — exact files/names resolved against `project_dir`; explicit mode audits exactly those files even if the CSV never mentions them, and any load failure among them is an error. Naming a file IS the request to audit it, so `never_shot` stays empty and an unshot plan named there audits as an ordinary row. `project_dir` — default: the project directory; discovery is recursive but pruned, shallowest-first (see `list_plans`). `types` — subset of `light`/`flat`/`dark`/`bias`, case-insensitive. `include_orphans=false` omits `orphans`.

    Each plan × type row reconciles two truth sources: `expected` (the plan's `total_count` — per pointing for lights, plan-level for calibration) against `attributed`/`remaining`, exactly what `get_plan_progress` reports (lights match the recorded underscore token AND exposure duration ±0.05s; calibration is pooled plan-wide within `calibration_window_days` of the earliest attributed light, and while that window is closed `remaining` reads 0 even under a true deficit — this audit surfaces that case as EXPIRED). Flats require type, usable path, exact filter, and the calibration window. Dark attribution also requires the dark's gain, offset, binning, and temperature to match any corresponding settings in the plan's attributed lights. Darks use measured `CameraTemp` only; `CameraTargetTemp` is never used. Dark temperature matching has a 1.0 °C tolerance by default (`NINA_DARK_TEMP_TOLERANCE_C` overrides it). Both come from ImageMetaData.csv, plus the one fact it cannot hold: frames N.I.N.A. rejected via its `BAD_` filename prefix, reported as the light row's `bad`. Calibration rows also carry `own_rows` — how many of that type's frames sit under THIS plan's token rather than the shared pool. Rows and `left_to_do`/`blocked`/`never_shot` entries carry `target` and `intent`; light rows additionally carry the pointing's `label` (mosaic pane like `r2_c3`, or subtitle like `M47 center`); calibration rows carry none (plan-level, `label` empty).

    `status` per row, first match wins:
    - `EXPIRED` — window closed with an uncredited deficit; shooting cannot fix it (raise `calibration_window_days` or write a new plan) → `blocked`.
    - `NEVER_SHOT` — a light row with zero attributed frames: no run ever delivered one, so the whole ask is untried → `left_to_do`.
    - `MISSING_FILES` — `remaining > 0`: shoot more, `missing` = `remaining` → `left_to_do`.
    - `SUSPECT_JUNK` — light/dark rows under half the plan's exposure or 0.01s (Smart-Exposure junk) riding an otherwise-complete set; bias and flats exempt. When junk instead leaves a deficit the status is MISSING_FILES with the junk count as cause.
    - `POOL_CREDITED` — calibration satisfied from the pool while this plan's `own_rows` fall short: informational, not a gap (so `attributed` may legitimately exceed `own_rows`).
    - `OVERSHOT` — lights above expected from a full-mode re-run; harmless.
    - `OK`.

    Top level: `all_saved` (false if any row is MISSING_FILES/EXPIRED/NEVER_SHOT/SUSPECT_JUNK, any error, or `never_shot` is non-empty), `totals` (incl. `never_shot` count), `left_to_do` (ONLY what a sequence run can fix — MISSING_FILES and row-level NEVER_SHOT with `missing` = remaining, plus one NEVER_SHOT entry per unshot pointing of a wholly unshot plan), `blocked` (EXPIRED), `never_shot` (loadable plan files no recorded light frame references — the LEFT JOIN's blind spot, since a plan with zero frames has no CSV row; matched on plan id so a rewritten twin of an already-shot plan is not flagged, deduped shallowest-first, carrying `plan_id`/`file`/`target`/`intent`/`pointing_count`/`light_expected`/`written`; empty in explicit mode), `archive` (the plan-level archive verdict for every audited plan — `done`/`not_done`/`never_shot` plan-id lists plus `by_plan[plan_id]` = `done`, `lights_complete`, `calibration_complete`, `never_shot`, `calibration_expired`, `deficits`), `rows` (every plan × type, plus per-pointing light rows for mosaics — `pointing_index` null for single-pointing plans), `orphans` (landing-token directories no current plan claims — deleted plans, the dual of `never_shot`), `errors` (light frames no loadable plan file claims, plus plan files that fail to load *while the CSV references their id*; never fatal to the sweep), and `root` (the imaging directory actually scanned). For the detailed dark `reference` object, see the dark groups returned by `get_plan_progress`.

    The row statuses above answer "what is on disk and what to shoot"; `archive.done` answers a different question — "may nina-archive archive this plan" — computed from the same `completion.plan_done` predicate the archive and purge use, so it ignores light quality and calibration age (out-of-window matching frames still count, and an EXPIRED row can sit under an `archive.done` plan while a quality-failing light can leave `archive.done` true). The two verdicts are independent: `archive.done` may be true while `all_saved` is false and vice versa.

    A missing/unmounted imaging root RAISES rather than reporting empty counts — "no frames" and "no mount" must never look alike (check the site profile's image save path and, on non-Windows hosts, `NINA_DRIVE_MOUNT`). There is deliberately no disk-vs-CSV cross-check: a frame the Session Metadata plugin never recorded appears in neither source and surfaces as an ordinary MISSING_FILES deficit — rare and safe to re-shoot. Read-only; makes no N.I.N.A. calls beyond the site profile.
    """
    plan_dir = plan_utils.resolve_plan_dir(project_dir)

    wanted = tuple(t.lower() for t in (types or _AUDIT_TYPES))
    unknown = [t for t in wanted if t not in _AUDIT_TYPES]
    if unknown:
        raise ValueError(
            f"unknown types {unknown}: valid types are {', '.join(_AUDIT_TYPES)}"
        )

    now = datetime.now(UTC).replace(microsecond=0)
    explicit = bool(plans)
    # all_loaded: every loadable plan file (drives disk/orphan accounting —
    # a plan file's landing dirs are not orphans just because the plan was
    # never shot). audited: the plans rows are built for. errors: load
    # failures that matter + light frames no plan claims (see below).
    all_loaded: list[tuple[Path, ObservationPlan]] = []
    audited: list[tuple[Path, ObservationPlan]] = []
    # Loadable plan files no recorded frame references — the join's blind
    # spot, reported under `never_shot` + `left_to_do` (see
    # _never_shot_report). Empty in explicit mode, where naming a file IS
    # the request to audit it.
    unreferenced: list[tuple[Path, ObservationPlan]] = []
    errors: list[dict[str, Any]] = []
    root: Path | None = None
    rows: list[dict[str, Any]] = []
    inventory: dict[str, int] = {}

    if explicit:
        # Caller named exact files: audit exactly those (even never-shot —
        # that is the point of naming one) and every load failure is an
        # error — no discovery pass gets to soften an explicit request.
        all_loaded, errors = await _load_project_plans(plan_dir, plans)
        inventory = await plan_utils.load_plan_token_inventory(
            plan_dir, extra_plans=(plan for _path, plan in all_loaded)
        )
        audited = all_loaded
        if audited:
            # read_metadata validates the imaging root (_require_root)
            # before any counting: a dead mount must raise here, not
            # surface as zero frames.
            root = await metadata.resolve_imaging_root()
            rows = await metadata.read_metadata()
            rows, metadata_conflicts = deduplicate_imaging_rows(rows)
            if metadata_conflicts:
                client.log_payload(
                    "MetadataConflicts:", json.dumps(metadata_conflicts, indent=2)
                )
    elif not plan_utils.plan_files(plan_dir):
        # Nothing to join against: report before touching the imaging root,
        # so an empty project dir stays NINA-free (root: null below).
        pass
    else:
        # LEFT JOIN — ImageMetaData.csv's recorded plan ids drive, plan
        # files are the joined side:
        #   * CSV references a plan id + plan file loads   -> audited;
        #   * CSV references a plan id + no loadable file  -> error (gap);
        #   * plan file loads + CSV never mentions it      -> not audited
        #     (never-shot plan, reported under `never_shot`/`left_to_do`;
        #     or unrelated JSON such as config files — list_plans still
        #     reports unparseable files).
        root = await metadata.resolve_imaging_root()
        rows = await metadata.read_metadata()
        rows, metadata_conflicts = deduplicate_imaging_rows(rows)
        if metadata_conflicts:
            client.log_payload(
                "MetadataConflicts:", json.dumps(metadata_conflicts, indent=2)
            )
        path_rows = [r for r in rows if (r.get("file_path") or "").strip()]
        all_loaded, load_errors = await _load_project_plans(plan_dir)
        inventory = await plan_utils.load_plan_token_inventory(plan_dir)

        # One pass: which plan (if any) claims each recorded row. Matching
        # reuses progress._light_target_matches, so every token form the
        # attribution logic accepts (underscore/bracket/paren, per-pointing,
        # single-pointing legacy) counts as a reference here too.
        #
        # LIGHT rows only decide whether a plan was referenced. Calibration
        # is pool-credited under the shared `_{base}_` token, so a plan whose
        # id appears only on flat/dark/bias rows has never had a single light
        # acquired — it IS never-shot, and joining it into `audited` on
        # calibration rows would hide exactly that blind spot.
        claimed_by: list[int | None] = []
        for row in path_rows:
            hit: int | None = None
            if (
                row.get("image_type") or row.get("frame_type") or ""
            ).upper() == "LIGHT":
                for idx, (_path, plan) in enumerate(all_loaded):
                    if any(
                        _light_target_matches(
                            plan, row, pointing_index=i, inventory=inventory
                        )
                        for i in range(1, len(plan.pointings) + 1)
                    ):
                        hit = idx
                        break
            claimed_by.append(hit)
        referenced = {i for i in claimed_by if i is not None}
        audited = [pair for idx, pair in enumerate(all_loaded) if idx in referenced]
        # The same pass's other side: plans no LIGHT row claims (see
        # _never_shot_report). ID-level, not file-level: two files may share
        # one plan id (a rewritten plan, an archived copy) and only the
        # shallowest claims the rows — reporting the twin as never-shot
        # would double-count one target's work.
        claimed_ids = {all_loaded[i][1]._base_plan_id() for i in referenced}
        unreferenced = [
            pair for pair in all_loaded if pair[1]._base_plan_id() not in claimed_ids
        ]

        # A load failure is an error only when recorded frames reference
        # its plan id AND no loadable file provides that id — an
        # unreadable, never-shot file is nobody's problem yet (junk JSON
        # rarely carries an id at all), and a corrupt duplicate whose id a
        # valid twin still serves needs no verdict either.
        failed_ids: set[str] = set()
        failed_inventory = dict(inventory)
        loadable_ids = {plan._base_plan_id() for _f, plan in all_loaded}
        for err in load_errors:
            failed_path = plan_dir / err["file"]
            plan_id = _probe_plan_id(failed_path)
            pointing_count = _probe_plan_pointing_count(failed_path)
            if (
                plan_id
                and plan_id not in loadable_ids
                and any(
                    classify_plan_token(
                        (r.get("file_path") or ""),
                        plan_id,
                        pointing_count,
                        inventory={**inventory, plan_id: pointing_count},
                    )
                    == "own_token"
                    for r in path_rows
                )
            ):
                failed_ids.add(plan_id)
                failed_inventory.setdefault(plan_id, pointing_count)
                errors.append(
                    {
                        "file": err["file"],
                        "plan_id": plan_id,
                        "reason": err["reason"],
                    }
                )

        # The left side of the join: light frames whose plan id no
        # loadable file claims. Light only — calibration pools across
        # plans regardless of whose dir it was shot in, so unowned
        # calibration rows are normal, not a gap.
        gaps: dict[str | None, int] = {}
        for i, row in enumerate(path_rows):
            if claimed_by[i] is not None:
                continue
            if (row.get("image_type") or "").upper() != "LIGHT":
                continue
            path = row.get("file_path") or ""
            if any(
                classify_plan_token(
                    path,
                    fid,
                    failed_inventory.get(fid, 1),
                    inventory=failed_inventory,
                )
                == "own_token"
                for fid in failed_ids
            ):
                continue  # already reported as that file's load failure
            candidates = _plan_ids_in_path(path)
            ambiguous = any(
                classify_plan_token(
                    path,
                    plan_id,
                    count,
                    inventory=failed_inventory,
                )
                == "unknown_source"
                for plan_id, count in failed_inventory.items()
            )
            key = candidates[0] if len(candidates) == 1 and not ambiguous else None
            gaps[key] = gaps.get(key, 0) + 1
        for key, count in gaps.items():
            if key:
                reason = (
                    f"{count} light frames in ImageMetaData.csv reference "
                    f"plan-id {key!r}, but no loadable plan file in "
                    f"{plan_dir} claims them (deleted or corrupt plan file?)"
                )
            else:
                reason = (
                    f"{count} light frames in ImageMetaData.csv carry no "
                    f"plan id and match no plan file in {plan_dir}"
                )
            errors.append({"file": None, "plan_id": key, "reason": reason})

    never_shot, never_shot_todos = _never_shot_report(unreferenced)

    if not audited:
        res: dict[str, Any] = {
            "all_saved": not errors and not never_shot,
            "totals": {
                "expected": 0,
                "attributed": 0,
                "plans": 0,
                "plan_errors": len(errors),
                "never_shot": len(never_shot),
            },
            "left_to_do": never_shot_todos,
            "blocked": [],
            "never_shot": never_shot,
            "archive": {"done": [], "not_done": [], "never_shot": [], "by_plan": {}},
            "rows": [],
            "orphans": [],
            "errors": errors,
            "root": str(root) if root is not None else None,
        }
        if errors:
            res["warning"] = f"no plan could be loaded from {plan_dir}"
        elif explicit or not all_loaded:
            res["warning"] = f"no plan files in {plan_dir}"
        else:
            res["warning"] = (
                "no captured frames in ImageMetaData.csv reference any "
                f"plan file in {plan_dir} — every plan file is unshot; "
                "they are listed under never_shot / left_to_do"
            )
        client.log_payload("Audit:", json.dumps(res, indent=2))
        return res

    # Every branch above resolves root before it can load a plan, so an
    # audited result always has one; this both documents that invariant
    # and narrows the type for mypy before the disk scan.
    assert root is not None

    # One filesystem pass: bucket each landing token directory by its
    # trailing token, longest-first so pane tokens (base-N) win over base.
    # What remains of this pass is the `bad` reject count (a filesystem
    # fact: N.I.N.A. renames the file, the CSV keeps the old name) and
    # orphan detection — everything else about a row now comes from the
    # plan and ImageMetaData.csv, not from how the folders are named.
    known: dict[str, tuple[str, int | None]] = {}
    for _path, plan in all_loaded:
        base = plan._base_plan_id()
        multi = len(plan.pointings) > 1
        for i in range(1, len(plan.pointings) + 1):
            known[f"_{plan.effective_plan_id(i)}_"] = (
                base,
                i if multi else None,
            )
        # Calibration is plan-level: it may share the base token dir (and,
        # for mosaics, the pane dirs' TYPE folders are still counted per
        # pane above; the base token below covers plan-level calibration).
        known.setdefault(f"_{base}_", (base, None))
    tokens_longest_first = sorted(known, key=len, reverse=True)

    bad_files: dict[tuple[str, int | None], int] = {}
    unclaimed: list[Path] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or _prunable_dir(entry.name):
            continue
        matched_key = None
        for token in tokens_longest_first:
            if entry.name.endswith(token):
                matched_key = known[token]
                break
        if matched_key is None:
            if _is_calibration_pool_dir(entry.name):
                continue
            # Pruned walk: a share's .snapshot/.Trashes copy is never an
            # orphan candidate — it is a copy, not frames nobody claims.
            if any(
                name.lower().endswith(_FITS_SUFFIXES)
                for _dir, names in _walk_visible(entry)
                for name in names
            ):
                unclaimed.append(entry)
            continue
        # Only the `bad_light` bucket is read below: `bad` is a light-row
        # field, and it is the one fact about this plan's own files that
        # ImageMetaData.csv cannot carry — the row still points at the
        # pre-rename name. Calibration rejects are not reported anywhere
        # (no field asks for them), so they are deliberately not summed in.
        count = _count_fits(entry).get("bad_light", 0)
        if count:
            bad_files[matched_key] = bad_files.get(matched_key, 0) + count

    rows_out: list[dict[str, Any]] = []
    left_to_do: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []

    for _path, plan in audited:
        base = plan._base_plan_id()
        multi = len(plan.pointings) > 1
        for i in range(1, len(plan.pointings) + 1):
            progress = plan_progress(
                plan, rows, pointing_index=i, now=now, inventory=inventory
            )
            pointing = i if multi else None

            totals = _plan_type_totals(progress, "light")
            light_bad = bad_files.get((base, pointing), 0)
            junk = _junk_count(
                plan, rows, "light", pointing_index=i, inventory=inventory
            )
            row = _audit_row(
                plan=plan,
                image_type="light",
                expected=totals["expected"],
                # Unused for lights: `_status_for` consults own_rows only for
                # calibration, and `_audit_row` emits it only there.
                own_rows=0,
                attributed=totals["attributed"],
                remaining=totals["remaining"],
                surplus=totals["surplus"],
                window_open=totals["window_open"],
                window_end=totals["window_end"],
                junk=junk,
                bad=light_bad,
                pointing_index=pointing,
            )
            rows_out.append(row)

        # Calibration is plan-level: derive it once (pointing 1 anchors the
        # session window). `own_rows` counts this plan's own recorded frames
        # of that type, which is what separates a pool credit from a plan
        # that shot its own calibration.
        if len(plan.pointings) >= 1:
            progress = plan_progress(
                plan, rows, pointing_index=1, now=now, inventory=inventory
            )
            for image_type in ("flat", "dark", "bias"):
                if image_type not in wanted:
                    continue
                totals = _plan_type_totals(progress, image_type)
                source_counts = _calibration_source_counts(
                    plan,
                    rows,
                    image_type,
                    pointing_index=1,
                    now=now,
                    inventory=inventory,
                )
                source_attributed = sum(sum(group.values()) for group in source_counts)
                if source_attributed != totals["attributed"]:
                    raise RuntimeError(
                        f"{image_type} source counts ({source_attributed}) do not "
                        f"match progress attribution ({totals['attributed']})"
                    )
                own_rows = len(
                    _own_token_rows(
                        plan,
                        rows,
                        image_type,
                        pointing_index=1,
                        inventory=inventory,
                    )
                )
                junk = _junk_count(
                    plan, rows, image_type, pointing_index=1, inventory=inventory
                )
                row = _audit_row(
                    plan=plan,
                    image_type=image_type,
                    expected=totals["expected"],
                    own_rows=own_rows,
                    attributed=totals["attributed"],
                    remaining=totals["remaining"],
                    surplus=totals["surplus"],
                    window_open=totals["window_open"],
                    window_end=totals["window_end"],
                    junk=junk,
                    bad=0,
                    pointing_index=None,
                )
                rows_out.append(row)

    if "light" not in wanted:
        rows_out = [r for r in rows_out if r["type"] != "light"]

    for row in rows_out:
        status = row["status"]
        if status in ("MISSING_FILES", "NEVER_SHOT"):
            todo = {
                "plan_id": row["plan_id"],
                "target": row["target"],
                "intent": row["intent"],
                "pointing_index": row["pointing_index"],
                "type": row["type"],
                "missing": row["remaining"],
                # Distinguished so a consumer can tell an untried pointing
                # (nothing ever attributed) from a partial one (frames shot,
                # some uncounted) — the fix is the same sequence run either
                # way, but the operator's expectation differs.
                "reason": status,
                "action": _action_for(row["type"]),
            }
            # Light rows only (same rule as rows): calibration entries are
            # plan-level and have no pointing to label.
            if "label" in row:
                todo["label"] = row["label"]
            left_to_do.append(todo)
        elif status == "EXPIRED":
            blocked.append(
                {
                    "plan_id": row["plan_id"],
                    "target": row["target"],
                    "intent": row["intent"],
                    "type": row["type"],
                    "expected": row["expected"],
                    "attributed": row["attributed"],
                    "window_end": row["window_end"],
                    "reason": status,
                    "action": (
                        "raise calibration_window_days or write a new plan "
                        "to reopen the window"
                    ),
                }
            )

    orphans = []
    if include_orphans:
        for entry in unclaimed:
            counts = _count_fits(entry)
            orphans.append(
                {
                    "dir": entry.name,
                    "frames": sum(counts.values()),
                    "types": counts,
                    "note": "no plan file with this plan_id",
                }
            )

    broken = [r for r in rows_out if r["status"] in _AUDIT_BROKEN]
    # Per-plan deficits first (the shape callers have always seen), then the
    # plans nothing could ever have counted: a NEVER_SHOT entry's `missing`
    # is the whole light ask, and it is work a sequence run fixes exactly
    # like a MISSING_FILES row.
    left_to_do.extend(never_shot_todos)
    # The archive answer for every audited plan, from the one predicate
    # nina-archive and nina-purge gate on: lights plus plan-level calibration
    # from the shared pool, with no quality thresholds and no calibration-age
    # gate. Additive only — `all_saved`, row statuses and `left_to_do` keep the
    # "what is on disk / what to shoot" meaning above.
    archive_by_plan: dict[str, dict[str, Any]] = {}
    for _path, plan in audited:
        completion = plan_done(plan, rows, now=now, inventory=inventory)
        archive_by_plan[plan._base_plan_id()] = {
            "done": completion.done,
            "lights_complete": completion.lights_complete,
            "calibration_complete": completion.calibration_complete,
            "never_shot": completion.never_shot,
            "calibration_expired": completion.window.calibration_expired,
            "deficits": _completion_deficits(completion),
        }
    archive = {
        "done": [pid for pid, entry in archive_by_plan.items() if entry["done"]],
        "not_done": [
            pid for pid, entry in archive_by_plan.items() if not entry["done"]
        ],
        "never_shot": [
            pid for pid, entry in archive_by_plan.items() if entry["never_shot"]
        ],
        "by_plan": archive_by_plan,
    }
    res = {
        # never_shot breaks the verdict on purpose: "are all captures saved"
        # is answered by the frames that exist, and these plans have none.
        # A plan file you never intend to shoot pins this false — delete it
        # or move it out of the project dir (unrelated JSON is already
        # ignored: it never loads as a plan).
        "all_saved": not broken and not errors and not never_shot,
        "totals": {
            "expected": sum(r["expected"] for r in rows_out),
            "attributed": sum(r["attributed"] for r in rows_out),
            "plans": len(audited),
            "plan_errors": len(errors),
            "never_shot": len(never_shot),
        },
        "left_to_do": left_to_do,
        "blocked": blocked,
        "never_shot": never_shot,
        "archive": archive,
        "rows": rows_out,
        "orphans": orphans,
        "errors": errors,
        "root": str(root),
    }
    client.log_payload("Audit:", json.dumps(res, indent=2))
    return res


@mcp.tool()
async def list_plans(project_dir: str | None = None) -> dict[str, Any]:
    """Returns every observation plan file under the project directory with its identity, so an agent can enumerate plans without globbing.

    Discovery is recursive but pruned: any directory starting with "." or
    named ``node_modules``/``__pycache__`` is skipped (the project dir also
    holds the agent's own installation and its hundreds of package JSONs),
    and files are ordered shallowest-first so a top-level plan precedes an
    archived copy. Each entry carries ``file``, absolute ``path``,
    ``plan_id``, ``target``, ``intent``, ``pointing_count``, and ``written``
    (file mtime, ISO-8601 local with offset). Unparseable JSON files are
    reported per file under ``errors`` instead of failing the call.
    Read-only.
    """
    plan_dir = plan_utils.resolve_plan_dir(project_dir)
    plans, errors = await _load_project_plans(plan_dir)
    entries = []
    for path, plan in plans:
        entries.append(
            {
                "file": path.name,
                "path": str(path),
                "plan_id": plan._base_plan_id(),
                "target": plan.target,
                "intent": plan.intent,
                "pointing_count": len(plan.pointings),
                "written": _written_iso(path),
            }
        )
    res = {"plans": entries, "errors": errors}
    client.log_payload("Plans:", json.dumps(res, indent=2))
    return res


_SETTING_NAMES = (
    "NINA_ARCHIVE_DEST",
    "NINA_UPLOAD_CMD",
    "NINA_VERIFY_CMD",
    "NINA_ENDPOINT",
    "NINA_DRIVE_MOUNT",
)
# Only the archive trio gates the archive flow: NINA_ENDPOINT and
# NINA_DRIVE_MOUNT have working defaults, so their absence is diagnostic
# context, never a reason to refuse.
_ARCHIVE_GATE_NAMES = _SETTING_NAMES[:3]


@mcp.tool()
async def get_nina_settings() -> dict[str, Any]:
    """Returns this server's N.I.N.A.-related environment as it actually was at launch (the `environment` block of its opencode.json entry plus anything inherited from the shell) — ground truth, unlike re-reading a config file after the server started. Runs nothing and touches no files.

    - ``NINA_ARCHIVE_DEST``: the local folder `nina-archive --dest` writes to (``~`` is expanded).
    - ``NINA_UPLOAD_CMD``: the user's own command that uploads that folder to cloud storage (gcloud, rclone, aws ...).
    - ``NINA_VERIFY_CMD``: the user's own command that confirms the upload is complete. Purge must not proceed without it.
    - ``NINA_ENDPOINT``: where N.I.N.A.'s REST API is reached; when unset the default is ``127.0.0.1:1888``.
    - ``NINA_DRIVE_MOUNT``: local mount point replacing the drive letter of the profile's ``image_save_path``; when unset it defaults to ``/mnt/<drive>`` on non-Windows hosts — usually wrong on macOS, and the usual cause of `imaging root does not exist or is not a directory … NINA_DRIVE_MOUNT`.

    Returns ``settings`` (name -> value, only those set), ``missing`` (names unset or blank) and ``ready`` (True only when the three archive settings are all set; ``NINA_ENDPOINT``/``NINA_DRIVE_MOUNT`` never gate the archive — they are reported so a root/connection failure can be explained rather than grepped for). Values are returned verbatim because they are the user's own configuration; keep credentials in the cloud tool's own config, not in these variables.
    """
    settings = {
        name: os.environ[name].strip()
        for name in _SETTING_NAMES
        if os.environ.get(name, "").strip()
    }
    if "NINA_ARCHIVE_DEST" in settings:
        settings["NINA_ARCHIVE_DEST"] = str(
            Path(settings["NINA_ARCHIVE_DEST"]).expanduser()
        )
    missing = [name for name in _SETTING_NAMES if name not in settings]
    ready = all(name in settings for name in _ARCHIVE_GATE_NAMES)
    return {"settings": settings, "missing": missing, "ready": ready}
