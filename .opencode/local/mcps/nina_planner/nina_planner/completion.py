"""The single definition of a plan being done for archival.

Done = every pointing's light groups satisfied AND every flat/dark/bias
group satisfiable from the shared pool, independent of calibration age.
Quality thresholds and junk presence are deliberately NOT consulted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .imaging import canonical_file_identity
from .models.plan import ObservationPlan
from .nina_utils import to_local_display
from .progress import (
    PlanTokenInventory,
    _calibration_row_source,
    _exposure_instant,
    _session_start,
    _within_age,
    allocate_group_rows,
    filter_metadata_rows,
    group_verdict,
    plan_progress,
)

_CALIBRATION_TYPES = ("FLAT", "DARK", "BIAS")
_LOWER = {"FLAT": "flat", "DARK": "dark", "BIAS": "bias"}
_CALIBRATION_SOURCE_KEYS = {
    "own_token": "own_token_acquired",
    "shared_pool": "shared_pool_acquired",
    "unknown_source": "unknown_source_acquired",
}


@dataclass
class GroupCompletion:
    """One exposure group's acquired count and the rows credited to it."""

    frame_type: str
    pointing_index: int | None
    group_index: int
    expected: int
    acquired: int
    deficit: int
    verdict: str
    in_window_acquired: int = 0
    out_of_window_acquired: int = 0
    own_token_acquired: int = 0
    shared_pool_acquired: int = 0
    unknown_source_acquired: int = 0
    window_open: bool | None = None
    window_end: str | None = None
    reference: dict[str, Any] = field(default_factory=dict)
    credited: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class PointingCompletion:
    """One pointing's light verdict plus its window-aware calibration diagnostic."""

    pointing_index: int
    label: str | None
    lights_complete: bool
    never_shot: bool
    light_groups: list[GroupCompletion]
    calibration_diagnostic_groups: list[GroupCompletion]
    window_open: bool
    window_end: str | None


@dataclass
class WindowReport:
    """Calibration-window state: diagnostic only, never an archive gate.

    ``expired_with_deficit`` is true only when NO pointing's window is open
    and calibration is still incomplete. A mosaic with one pane still open
    therefore never reports an "expired" calibration deficit.
    """

    calibration_window_days: int
    anchors: list[dict[str, Any]]
    any_open: bool
    expired_with_deficit: bool
    calibration_expired: bool
    out_of_window_credited: int


@dataclass
class PlanCompletion:
    """The full archive-done report for one plan."""

    plan_id: str
    done: bool
    never_shot: bool
    lights_complete: bool
    calibration_complete: bool
    pointings: list[PointingCompletion]
    calibration: list[GroupCompletion]
    window: WindowReport
    credited: dict[str, list[dict[str, Any]]]
    counts_by_type: dict[str, dict[str, int]]

    def deficits(self) -> list[GroupCompletion]:
        """Every incomplete light group, plus calibration when the plan was shot.

        A never-shot plan's blocker is its lights: its calibration groups read
        ``0/expected`` only because nothing was ever acquired, so reporting them
        as deficits would bury the actual reason under three phantom ones.
        """
        groups = [
            *(group for pointing in self.pointings for group in pointing.light_groups)
        ]
        if not self.never_shot:
            groups.extend(self.calibration)
        return [group for group in groups if group.verdict != "complete"]

    def counts(self) -> dict[str, dict[str, int]]:
        """Expected/acquired (plus calibration diagnostics) per frame type.

        Returns a copy: ``archive._archive_one`` fills in ``archived`` on its
        own dict, and callers must not be able to mutate this report.
        """
        return {
            frame_type: dict(values)
            for frame_type, values in self.counts_by_type.items()
        }


def _normalize_now(now: datetime) -> datetime:
    """Mirror ``plan_progress``'s clock: aware -> naive UTC, naive stays UTC."""
    if now.tzinfo is not None:
        return now.astimezone(UTC).replace(tzinfo=None)
    return now


def _light_group(
    item: dict[str, Any], *, pointing_index: int, group_index: int
) -> GroupCompletion:
    """Turn one ``plan_progress`` light item into a completion group."""
    expected = int(item["total_count"])
    acquired = int(item["acquired_count"])
    return GroupCompletion(
        frame_type="light",
        pointing_index=pointing_index,
        group_index=group_index,
        expected=expected,
        acquired=acquired,
        deficit=max(expected - acquired, 0),
        verdict="complete" if acquired >= expected else "incomplete",
    )


def _diagnostic_group(
    item: dict[str, Any],
    *,
    frame_type: str,
    pointing_index: int,
    group_index: int,
) -> GroupCompletion:
    """Turn one ``plan_progress`` calibration item into a diagnostic group."""
    expected = int(item["total_count"])
    acquired = int(item["acquired_count"])
    return GroupCompletion(
        frame_type=frame_type,
        pointing_index=pointing_index,
        group_index=group_index,
        expected=expected,
        acquired=acquired,
        deficit=max(expected - acquired, 0),
        verdict=group_verdict(item),
        window_open=item.get("window_open"),
        window_end=item.get("window_end"),
        reference=dict(item.get("reference") or {}),
    )


def plan_done(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    *,
    now: datetime,
    inventory: PlanTokenInventory | None = None,
) -> PlanCompletion:
    """Judge whether a plan's lights and plan-level calibration are complete.

    Lights keep ``plan_progress``'s per-pointing, per-group semantics with no
    quality thresholds. Calibration is plan-level: every flat/dark/bias group
    must be satisfiable from the shared pool, and frames carry credit
    regardless of age. A frame is preferred when it falls inside any pointing's
    calibration window (the union of anchors), so out-of-window frames are
    claimed only to fill a deficit. ``never_shot`` is token-based: a plan is
    never shot only when no LIGHT row carries any pane's token. A plan whose
    captured lights match no group (filter renamed, exposure drift, edited
    plan) was shot, so it reports a light deficit — not "never shot" — and its
    attributed frames remain archivable with ``--all``. A never-shot plan
    credits no calibration at all, so it can never claim shared-pool frames.
    """
    reference_now = _normalize_now(now)
    window = timedelta(days=plan.calibration_window_days)

    pointings: list[PointingCompletion] = []
    anchors: list[dict[str, Any]] = []
    anchor_instants: list[datetime] = []
    light_groups: list[GroupCompletion] = []
    calibration_references: dict[str, dict[str, Any]] = {}
    lights_complete = True
    never_shot = True

    for index, pointing in enumerate(plan.pointings, start=1):
        progress = plan_progress(
            plan,
            rows,
            pointing_index=index,
            now=reference_now,
            inventory=inventory,
        )
        for frame_type in ("flat", "dark", "bias"):
            for item in progress[frame_type]:
                if item.get("reference"):
                    calibration_references[frame_type] = dict(item["reference"])
                    break
        pointing_groups = [
            _light_group(item, pointing_index=index, group_index=group_index)
            for group_index, item in enumerate(progress["light"], start=1)
        ]
        light_groups.extend(pointing_groups)
        pointing_lights_complete = all(
            group.verdict == "complete" for group in pointing_groups
        )
        # Token-based, not group-based: a frame carrying the pane's token is a
        # real capture even when its filter/exposure matches no plan group.
        pointing_never_shot = (
            len(
                filter_metadata_rows(
                    plan, rows, "LIGHT", pointing_index=index, inventory=inventory
                )
            )
            == 0
        )
        lights_complete = lights_complete and pointing_lights_complete
        never_shot = never_shot and pointing_never_shot

        anchor = _session_start(plan, rows, index, inventory) or reference_now
        anchor_instants.append(anchor)
        window_end = anchor + window
        anchor_open = anchor - window <= reference_now <= anchor + window
        anchors.append(
            {
                "pointing_index": index,
                "anchor": to_local_display(anchor.replace(tzinfo=UTC)),
                "window_end": to_local_display(window_end.replace(tzinfo=UTC)),
                "open": anchor_open,
            }
        )

        diagnostics = [
            _diagnostic_group(
                item,
                frame_type=_LOWER[image_type],
                pointing_index=index,
                group_index=group_index,
            )
            for image_type in _CALIBRATION_TYPES
            for group_index, item in enumerate(progress[_LOWER[image_type]], start=1)
        ]
        pointings.append(
            PointingCompletion(
                pointing_index=index,
                label=getattr(pointing, "label", None),
                lights_complete=pointing_lights_complete,
                never_shot=pointing_never_shot,
                light_groups=pointing_groups,
                calibration_diagnostic_groups=diagnostics,
                window_open=anchor_open,
                window_end=to_local_display(window_end.replace(tzinfo=UTC)),
            )
        )

    def in_any_window(row: dict[str, Any]) -> bool:
        """True when the frame sits inside any pointing's calibration window."""
        return any(
            _within_age(row, plan.calibration_window_days, anchor)
            for anchor in anchor_instants
        )

    creditable = [row for row in rows if _exposure_instant(row) is not None]
    any_open = any(anchor["open"] for anchor in anchors)
    plan_window_end = (
        to_local_display((max(anchor_instants) + window).replace(tzinfo=UTC))
        if anchor_instants
        else None
    )

    calibration: list[GroupCompletion] = []
    credited_by_type: dict[str, list[dict[str, Any]]] = {
        _LOWER[image_type]: [] for image_type in _CALIBRATION_TYPES
    }
    if never_shot:
        # No attributed lights means the plan will never archive. Crediting
        # calibration here would let --all stage a calibration-only folder
        # and let nina-purge treat pool frames as this plan's claim.
        for image_type in _CALIBRATION_TYPES:
            lower = _LOWER[image_type]
            for group_index, group in enumerate(
                getattr(plan, f"{lower}_frames"), start=1
            ):
                expected = int(group.total_count)
                calibration.append(
                    GroupCompletion(
                        frame_type=lower,
                        pointing_index=None,
                        group_index=group_index,
                        expected=expected,
                        acquired=0,
                        deficit=expected,
                        verdict="incomplete",
                        window_open=any_open,
                        window_end=plan_window_end,
                        reference=calibration_references.get(lower, {}),
                    )
                )
    else:
        for image_type in _CALIBRATION_TYPES:
            lower = _LOWER[image_type]
            matched_groups = allocate_group_rows(
                plan,
                creditable,
                image_type,
                max_age_days=None,
                session_start=None,
                inventory=inventory,
                prefer=in_any_window,
                reference_rows=rows,
            )
            groups = getattr(plan, f"{lower}_frames")
            for group_index, (group, matched) in enumerate(
                zip(groups, matched_groups, strict=True), start=1
            ):
                expected = int(group.total_count)
                claimed = matched[:expected]
                acquired = len(claimed)
                in_window = sum(1 for row in claimed if in_any_window(row))
                sources = {
                    "own_token_acquired": 0,
                    "shared_pool_acquired": 0,
                    "unknown_source_acquired": 0,
                }
                for row in claimed:
                    source = _calibration_row_source(plan, row, inventory=inventory)
                    sources[_CALIBRATION_SOURCE_KEYS[source]] += 1
                calibration.append(
                    GroupCompletion(
                        frame_type=lower,
                        pointing_index=None,
                        group_index=group_index,
                        expected=expected,
                        acquired=acquired,
                        deficit=max(expected - acquired, 0),
                        verdict="complete" if acquired >= expected else "incomplete",
                        in_window_acquired=in_window,
                        out_of_window_acquired=acquired - in_window,
                        window_open=any_open,
                        window_end=plan_window_end,
                        credited=claimed,
                        reference=calibration_references.get(lower, {}),
                        **sources,
                    )
                )
                credited_by_type[lower].extend(claimed)

    calibration_complete = all(group.verdict == "complete" for group in calibration)
    done = lights_complete and calibration_complete

    credited: dict[str, list[dict[str, Any]]] = {}
    for image_type in _CALIBRATION_TYPES:
        lower = _LOWER[image_type]
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for row in credited_by_type[lower]:
            identity = canonical_file_identity(row.get("file_path"))
            if identity is not None:
                if identity in seen:
                    continue
                seen.add(identity)
            unique.append(row)
        credited[lower] = sorted(unique, key=lambda row: str(row.get("file_path")))

    out_of_window_credited = sum(group.out_of_window_acquired for group in calibration)
    window_report = WindowReport(
        calibration_window_days=plan.calibration_window_days,
        anchors=anchors,
        any_open=any_open,
        expired_with_deficit=(not any_open and not calibration_complete),
        calibration_expired=done and out_of_window_credited > 0,
        out_of_window_credited=out_of_window_credited,
    )

    counts_by_type: dict[str, dict[str, int]] = {
        "light": {
            "expected": sum(group.expected for group in light_groups),
            "acquired": sum(group.acquired for group in light_groups),
            "archived": 0,
        }
    }
    for image_type in _CALIBRATION_TYPES:
        lower = _LOWER[image_type]
        groups = [group for group in calibration if group.frame_type == lower]
        counts_by_type[lower] = {
            "expected": sum(group.expected for group in groups),
            "acquired": sum(group.acquired for group in groups),
            "in_window_acquired": sum(group.in_window_acquired for group in groups),
            "out_of_window_acquired": sum(
                group.out_of_window_acquired for group in groups
            ),
            "archived": 0,
        }

    return PlanCompletion(
        plan_id=plan._base_plan_id(),
        done=done,
        never_shot=never_shot,
        lights_complete=lights_complete,
        calibration_complete=calibration_complete,
        pointings=pointings,
        calibration=calibration,
        window=window_report,
        credited=credited,
        counts_by_type=counts_by_type,
    )


def credited_calibration_rows(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    *,
    now: datetime,
    inventory: PlanTokenInventory | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The exact calibration rows ``plan_done`` credits, keyed flat/dark/bias."""
    return plan_done(plan, rows, now=now, inventory=inventory).credited
