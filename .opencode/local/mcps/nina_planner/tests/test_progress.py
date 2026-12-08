"""Tests for plan progress: attribution, filtering, windows, and verdicts."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from conftest import make_metadata_row as _row
from pydantic import ValidationError

from nina_planner.models.plan import ObservationPlan
from nina_planner.progress import (
    _calibration_source_counts,
    allocate_group_rows,
    classify_plan_token,
    filter_metadata_rows,
    group_verdict,
    light_calibration_reference,
    plan_progress,
    plan_with_remaining,
    progress_verdict,
)


def _plan(**overrides):
    data = {
        "plan_id": "plan-abc123",
        "target": "M31",
        "pointings": [{"ra_hours": 0.71, "dec_deg": 41.27}],
        "light_frames": [
            {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 20}
        ],
        "flat_frames": [{"filter_name": "LP", "total_count": 10}],
        "dark_frames": [{"exposure_time_seconds": 60.0, "total_count": 10}],
        "bias_frames": [{"total_count": 10}],
    }
    data.update(overrides)
    return ObservationPlan(**data)


def _rows(count: int, **overrides):
    """Build distinct captures with unique source paths."""
    return [_row(**overrides) for _ in range(count)]


class PlanProgressTest(unittest.TestCase):
    """Frame attribution in plan_progress: counts per plan group."""

    def test_embedded_plan_id_matching(self):
        """Only rows embedding this plan's id count toward its lights."""
        plan = _plan(plan_id="plan-abc123")
        rows = [
            _row(target="M31 _plan-abc123_"),
            _row(target="M31 _plan-abc123_"),
            _row(target="M31 _other-id-1_"),  # different plan, ignored
            _row(target="M31"),  # no embedded id, ignored
        ]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 2)
        self.assertEqual(lights["remaining_count"], 18)

    def test_filter_name_token_does_not_steal_attribution(self):
        """A filter-like path token never outvotes the plan's real token."""
        # The consumed-delimiter attribution parser finds "plan-abc123" even
        # though "L-Extreme" and the timestamp sit beside it; the broad
        # fingerprint parser is deliberately not used here.
        plan = _plan(plan_id="plan-abc123")
        path = (
            "/NINA/2026-09-20/LIGHT/"
            "2026-09-20_21-59-36_L-Extreme_M31 _plan-abc123__60.00s_0000.fits"
        )
        self.assertEqual(classify_plan_token(path, "plan-abc123"), "own_token")
        lights = plan_progress(plan, [_row(file_path=path)])["light"][0]
        self.assertEqual(lights["acquired_count"], 1)
        self.assertEqual(lights["remaining_count"], 19)

    def test_legacy_bracket_and_paren_tokens_still_attributed(self):
        """Legacy [id] and (id) target tokens still count; other pointings' do not."""
        # Frames shot before the token switched to underscores carry the
        # bracketed form (square brackets, then parentheses) and still count
        # — N.I.N.A. only rewrites them once they reach the path — while the
        # other pointing's token does not leak in.
        plan = _plan(plan_id="plan-abc123")
        rows = [
            _row(target="M31 _plan-abc123-1_"),
            _row(target="M31 [plan-abc123-1]"),
            _row(target="M31 (plan-abc123-1)"),
            _row(target="M31 [plan-abc123-2]"),
        ]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 3)
        self.assertEqual(lights["remaining_count"], 17)

    def test_light_surplus_counts_frames_beyond_the_plan_total(self):
        """The surplus_count field exposes frames shot beyond the plan total."""
        # A mode=full re-shoot asks N.I.N.A. for total_count *more* frames,
        # but acquired is cumulative across every run, so a re-shoot that
        # delivered 17 of 120 still reads remaining=0 and complete=true — the
        # older frames keep satisfying the plan. Surplus is the only count in
        # this output that a truncated re-shoot can be seen through.
        plan = _plan(plan_id="plan-abc123")  # 20 lights
        rows = _rows(25, target="M31 _plan-abc123_")
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 25)
        self.assertEqual(lights["remaining_count"], 0)
        self.assertEqual(lights["surplus_count"], 5)

    def test_light_surplus_zero_at_or_below_the_plan_total(self):
        """Surplus is 0 while acquired is at or below the plan total."""
        plan = _plan(plan_id="plan-abc123")  # 20 lights
        partial = plan_progress(plan, _rows(5, target="M31 _plan-abc123_"))["light"][0]
        self.assertEqual(partial["remaining_count"], 15)
        self.assertEqual(partial["surplus_count"], 0)

        exact = plan_progress(plan, _rows(20, target="M31 _plan-abc123_"))["light"][0]
        self.assertEqual(exact["remaining_count"], 0)
        self.assertEqual(exact["surplus_count"], 0)

    def test_overlapping_light_groups_do_not_manufacture_surplus(self):
        """A row a later group can still claim is not plan surplus."""
        # Two identical groups ask 30 total; only 25 unique frames exist.
        # Group 1 sees all 25 (its acquired_count stays a match count), but
        # the plan is 5 short — it must not read as a 25-frame overshoot.
        plan = _plan(
            plan_id="plan-abc123",
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 10},
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 20},
            ],
        )
        rows = _rows(25, target="M31 _plan-abc123_")
        progress = plan_progress(plan, rows)
        self.assertEqual(sum(g["surplus_count"] for g in progress["light"]), 0)
        self.assertEqual(sum(g["remaining_count"] for g in progress["light"]), 5)
        # acquired_count stays a match count: group 1 saw all 25, group 2 the
        # 15 that group 1 did not claim. Neither is a surplus claim.
        self.assertEqual(progress["light"][0]["acquired_count"], 25)
        self.assertEqual(progress["light"][1]["acquired_count"], 15)

    def test_disjoint_light_surplus_is_reported_once(self):
        """Extras that no other light group can claim are true surplus."""
        plan = _plan(
            plan_id="plan-abc123",
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 10},
                {"filter_name": "R", "exposure_time_seconds": 120.0, "total_count": 10},
            ],
        )
        rows = _rows(15, target="M31 _plan-abc123_") + _rows(
            10, target="M31 _plan-abc123_", filter_name="R", duration="120.0"
        )
        progress = plan_progress(plan, rows)
        self.assertEqual(sum(g["surplus_count"] for g in progress["light"]), 5)
        self.assertEqual(sum(g["remaining_count"] for g in progress["light"]), 0)

    def test_calibration_groups_carry_no_surplus(self):
        """Calibration groups carry no surplus_count field — lights only."""
        # Calibration is pool-credited by type+filter across plans, so a flat
        # group routinely reads 103/20 and a surplus field there would be
        # permanent noise on every plan. Lights only.
        plan = _plan(plan_id="plan-abc123")
        rows = (
            _rows(20, target="M31 _plan-abc123_")
            + _rows(30, image_type="FLAT", target="Calibration pool")
            + _rows(30, image_type="DARK", filter_name=None, target="Calibration pool")
            + _rows(30, image_type="BIAS", filter_name=None, target="Calibration pool")
        )
        progress = plan_progress(plan, rows)
        self.assertIn("surplus_count", progress["light"][0])
        for group in ("flat", "dark", "bias"):
            for item in progress[group]:
                self.assertNotIn("surplus_count", item)

    def test_surplus_does_not_rearm_plan_with_remaining(self):
        """A light surplus must not re-arm remaining mode and double-acquire."""
        # Hard constraint: remaining_count is what plan_with_remaining reads,
        # and it drops finished groups. If a surplus were allowed to affect
        # it, an overshot plan would re-enter remaining mode and double-acquire.
        plan = _plan(plan_id="plan-abc123")  # 20 lights, 25 already attributed
        rows = (
            _rows(25, target="M31 _plan-abc123_")
            # Complete the calibration groups too, so the plan really is
            # finished and the assertion below is about the light surplus
            # rather than an unrelated calibration deficit.
            + _rows(10, image_type="FLAT", target="Calibration pool")
            + _rows(10, image_type="DARK", filter_name=None, target="Calibration pool")
            + _rows(10, image_type="BIAS", filter_name=None, target="Calibration pool")
        )
        progress = plan_progress(plan, rows)
        self.assertEqual(progress["light"][0]["surplus_count"], 5)
        self.assertEqual(progress["light"][0]["remaining_count"], 0)
        rebuilt = plan_with_remaining(plan, progress)
        self.assertEqual(rebuilt.light_frames, [])
        self.assertEqual(rebuilt.flat_frames, [])

    def test_attribution_token_is_underscore_delimited(self):
        """Tokens are underscore-delimited: bare for one pointing, -N for panes."""
        # Underscore-delimited: N.I.N.A. rewrites "[" and "]" to "_" when it
        # substitutes $$TARGETNAME$$ into the file path, so the token is
        # written the way it will be recorded.
        # Single-pointing plan: bare plan-level token (shared with calibration).
        single = _plan(plan_id="plan-abc123")
        self.assertEqual(single.attribution_token(1), "_plan-abc123_")
        # Mosaic: per-pane tokens.
        multi = _plan(
            plan_id="plan-abc123",
            pointings=[{"ra_hours": 0.71, "dec_deg": 41.27}] * 2,
        )
        self.assertEqual(multi.attribution_token(1), "_plan-abc123-1_")
        self.assertEqual(multi.attribution_token(2), "_plan-abc123-2_")

    def test_plan_token_is_underscore_delimited(self):
        """The plan_token is the underscore-delimited plan-level token."""
        plan = _plan(plan_id="plan-abc123")
        self.assertEqual(plan.plan_token(), "_plan-abc123_")

    def test_calibration_prefix_carries_only_a_single_pointing_label(self):
        """Calibration prefix labels only a lone pointing, never a mosaic's panes."""
        # The calibration target name must match the light target name for a
        # single-pointing plan, or $$TARGETNAME$$ splits one plan's frames
        # across two landing folders.
        single_labeled = _plan(
            plan_id="plan-abc123",
            pointings=[{"label": "Pane 1", "ra_hours": 0.71, "dec_deg": 41.27}],
        )
        self.assertEqual(single_labeled.calibration_prefix(), "M31 - Pane 1")
        # No label: bare target, exactly as before.
        self.assertEqual(_plan(plan_id="plan-abc123").calibration_prefix(), "M31")
        # A mosaic's panes own -N tokens no calibration can share, so the
        # first pane's label would only misname the plan-level folder.
        multi = _plan(
            plan_id="plan-abc123",
            pointings=[
                {"label": "Pane 1", "ra_hours": 0.71, "dec_deg": 41.27},
                {"label": "Pane 2", "ra_hours": 0.72, "dec_deg": 41.28},
            ],
        )
        self.assertEqual(multi.calibration_prefix(), "M31")
        # Defensive: the model forbids an empty list, but sequence_calibration
        # must still build when one is forced.
        bare = _plan(plan_id="plan-abc123")
        bare.pointings = []
        self.assertEqual(bare.calibration_prefix(), "M31")

    def test_calibration_prefix_carries_the_intent(self):
        """Plan-level intent appears in both light and calibration prefixes."""
        # The intent is plan-level, so it belongs in BOTH prefixes — lights
        # (sequence_deepsky via target_prefix) and calibration — or the two
        # spellings split one plan's frames across two landing folders.
        labeled = _plan(
            plan_id="plan-abc123",
            intent="Galaxy portrait",
            pointings=[{"label": "Pane 1", "ra_hours": 0.71, "dec_deg": 41.27}],
        )
        self.assertEqual(labeled.calibration_prefix(), "M31 Galaxy portrait - Pane 1")
        unlabeled = _plan(plan_id="plan-abc123", intent="Galaxy portrait")
        self.assertEqual(unlabeled.calibration_prefix(), "M31 Galaxy portrait")
        # A mosaic drops the pane label but not the plan-level intent.
        multi = _plan(
            plan_id="plan-abc123",
            intent="Galaxy portrait",
            pointings=[
                {"label": "Pane 1", "ra_hours": 0.71, "dec_deg": 41.27},
                {"label": "Pane 2", "ra_hours": 0.72, "dec_deg": 41.28},
            ],
        )
        self.assertEqual(multi.calibration_prefix(), "M31 Galaxy portrait")

    def test_token_matches_in_any_path_segment(self):
        """The token counts wherever it appears: directory, filename, or ancestor."""
        plan = _plan(plan_id="plan-abc123")
        rows = [
            {
                # token in the target directory under LIGHT
                **_row(target=None),
                "file_path": (
                    r"C:\NINA\2026-09-28\LIGHT"
                    r"\M31 _plan-abc123_\frame.fits"
                ),
            },
            {
                # token in the filename
                **_row(target=None),
                "file_path": (
                    "/NINA/2026-09-28/LIGHT/M31 _plan-abc123__60.00s_0000.fits"
                ),
            },
            {
                # token in an ancestor directory: FilePattern
                # $$TARGETNAME$$\$$DATEMINUS12$$\$$IMAGETYPE$$\...
                **_row(target=None),
                "file_path": ("/NINA/M31 _plan-abc123_/2026-09-28/LIGHT/frame.fits"),
            },
            {
                # no token anywhere
                **_row(target=None),
                "file_path": "/NINA/2026-09-28/LIGHT/M31/frame.fits",
            },
            {
                # a different plan's token only
                **_row(target=None),
                "file_path": "/NINA/NGC 7331 _other-id-1_/2026-09-28/LIGHT/f.fits",
            },
        ]

        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 3)
        self.assertEqual(lights["remaining_count"], 17)

    def test_derived_plan_id_matching(self):
        """An empty plan_id falls back to the derived base id for matching."""
        plan = _plan(plan_id="")
        self.assertEqual(plan.plan_id, "")
        pid = plan._base_plan_id()
        rows = [
            _row(target=f"M31 _{pid}_"),
            _row(target=f"M31 _{pid}_"),
        ]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 2)
        self.assertEqual(lights["remaining_count"], 18)

    def test_other_target_not_counted(self):
        """Rows attributed to another plan's token count nothing."""
        plan = _plan()
        rows = [_row(target="NGC 7331 _plan-other-1_")]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 0)
        self.assertEqual(lights["remaining_count"], 20)

    def test_filter_and_exposure_match(self):
        """Lights count only when filter and exposure match the group."""
        plan = _plan()
        rows = [
            _row(filter_name="SII", target="M31 _plan-abc123_"),  # wrong filter
            _row(duration="30.0", target="M31 _plan-abc123_"),  # wrong exposure
            _row(),  # match
        ]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_calibration_counts(self):
        """Flat, dark, and bias rows count toward their own groups."""
        plan = _plan()
        rows = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
            ),
            _row(image_type="DARK", duration="60.0", target="Calibration pool"),
            _row(image_type="BIAS", target="Calibration pool"),
        ]
        prog = plan_progress(plan, rows)
        self.assertEqual(prog["flat"][0]["acquired_count"], 2)
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)
        self.assertEqual(prog["bias"][0]["acquired_count"], 1)

    def test_calibration_groups_expose_matched_paths(self):
        """Each calibration group lists the exact files behind acquired_count."""
        plan = _plan()
        flats = [
            _row(image_type="FLAT", filter_name="LP", target="Calibration pool"),
            _row(image_type="FLAT", filter_name="LP", target="Calibration pool"),
        ]
        darks = [
            _row(image_type="DARK", duration="60.0", target="Calibration pool"),
        ]
        biases = [
            _row(image_type="BIAS", target="Calibration pool"),
        ]

        progress = plan_progress(plan, flats + darks + biases)

        for image_type, rows in (("flat", flats), ("dark", darks), ("bias", biases)):
            with self.subTest(image_type=image_type):
                group = progress[image_type][0]
                self.assertEqual(
                    group["paths"], sorted(row["file_path"] for row in rows)
                )
                self.assertEqual(len(group["paths"]), group["acquired_count"])
        # Lights are located by their token; they do not repeat path lists.
        self.assertNotIn("paths", progress["light"][0])

    def test_calibration_groups_expose_empty_paths_without_matches(self):
        """No matching frames means an empty list, never an omitted key."""
        progress = plan_progress(_plan(), [])
        for image_type in ("flat", "dark", "bias"):
            with self.subTest(image_type=image_type):
                self.assertEqual(progress[image_type][0]["paths"], [])

    def test_calibration_paths_include_only_matching_rows(self):
        """A row that fails the group's matching rule never appears in paths."""
        plan = _plan()
        matching = _row(image_type="DARK", duration="60.0", target="Pool")
        wrong_exposure = _row(image_type="DARK", duration="10.0", target="Pool")

        paths = plan_progress(plan, [matching, wrong_exposure])["dark"][0]["paths"]

        self.assertEqual(paths, [matching["file_path"]])

    def test_pathless_calibration_rows_do_not_count(self):
        """Rows without a usable path cannot satisfy copyable calibration groups."""
        plan = _plan()
        rows = [
            _row(image_type="FLAT", filter_name="LP", target=None),
            _row(image_type="DARK", duration="60.0", target=None),
            _row(image_type="BIAS", target=None),
        ]
        progress = plan_progress(plan, rows)
        for image_type in ("flat", "dark", "bias"):
            with self.subTest(image_type=image_type):
                self.assertEqual(progress[image_type][0]["acquired_count"], 0)
                self.assertEqual(
                    filter_metadata_rows(
                        plan,
                        rows,
                        image_type,
                        max_age_days=plan.calibration_window_days,
                    ),
                    [],
                )

    def test_repeated_canonical_dark_path_counts_once(self):
        """Duplicate metadata rows cannot satisfy two required darks."""
        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}])
        first = _row(
            image_type="DARK",
            filter_name=None,
            duration="60.0",
            target="Pool _plan-elsewhere_",
            file_path="/tmp/_plan-elsewhere_/shared-dark.fits",
        )
        duplicate = {
            **first,
            "file_path": "/tmp/./_plan-elsewhere_/shared-dark.fits",
        }

        item = plan_progress(plan, [first, duplicate])["dark"][0]
        counts = _calibration_source_counts(plan, [first, duplicate], "dark")[0]

        self.assertEqual(item["acquired_count"], 1)
        self.assertEqual(item["remaining_count"], 1)
        self.assertEqual(sum(counts.values()), item["acquired_count"])
        self.assertEqual(counts["shared_pool_acquired"], 1)

    def test_conflicting_duplicate_is_excluded_from_matching(self):
        """Conflicting match metadata excludes its whole canonical identity."""
        plan = _plan()
        first = _row(
            image_type="DARK",
            filter_name=None,
            duration="60.0",
            target="Pool",
            file_path="/tmp/conflicting-dark.fits",
        )
        conflicting = {**first, "duration": "300.0"}

        item = plan_progress(plan, [first, conflicting])["dark"][0]

        self.assertEqual(item["acquired_count"], 0)

    def test_shared_calibration_file_can_credit_multiple_plans_and_pointings(self):
        """Identity dedup is local to one plan/pointing allocation."""
        first_plan = _plan(
            plan_id="plan-abc123",
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ],
        )
        other_plan = _plan(plan_id="plan-other123")
        shared = _row(
            image_type="BIAS",
            target="Shared pool",
            file_path="/tmp/shared-bias.fits",
        )

        self.assertEqual(
            plan_progress(first_plan, [shared], pointing_index=1)["bias"][0][
                "acquired_count"
            ],
            1,
        )
        self.assertEqual(
            plan_progress(first_plan, [shared], pointing_index=2)["bias"][0][
                "acquired_count"
            ],
            1,
        )
        self.assertEqual(
            plan_progress(other_plan, [shared])["bias"][0]["acquired_count"], 1
        )

    def test_exact_token_source_classification_and_pane_boundaries(self):
        """Exact wrappers and canonical pane numbers govern ownership."""
        single_id = "plan-abc123"
        for path in (
            f"/data/_{single_id}_/frame.fits",
            f"/data/[{single_id}]/frame.fits",
            f"/data/({single_id})/frame.fits",
            f"/data/_{single_id}-1_/frame.fits",
        ):
            self.assertEqual(classify_plan_token(path, single_id), "own_token")
        self.assertEqual(
            classify_plan_token("/data/_plan-abc123-extra_/frame.fits", single_id),
            "shared_pool",
        )

        mosaic_id = "plan-mosaic123"
        inventory = {mosaic_id: 10}
        self.assertEqual(
            classify_plan_token(
                f"/data/_{mosaic_id}-1_/frame.fits",
                mosaic_id,
                10,
                inventory=inventory,
                pointing_index=1,
            ),
            "own_token",
        )
        self.assertEqual(
            classify_plan_token(
                f"/data/_{mosaic_id}-10_/frame.fits",
                mosaic_id,
                10,
                inventory=inventory,
                pointing_index=1,
            ),
            "unknown_source",
        )
        for suffix in ("0", "01", "11"):
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    classify_plan_token(
                        f"/data/_{mosaic_id}-{suffix}_/frame.fits",
                        mosaic_id,
                        10,
                        inventory=inventory,
                    ),
                    "unknown_source",
                )

    def test_loaded_base_pane_collision_is_unknown_but_still_pool_credit(self):
        """A pane/base collision affects ownership only, never pool matching."""
        mosaic_id = "plan-mosaic123"
        collision_id = f"{mosaic_id}-1"
        inventory = {mosaic_id: 2, collision_id: 1}
        source = _row(
            image_type="DARK",
            filter_name=None,
            duration="60.0",
            target=f"_{collision_id}_",
        )
        self.assertEqual(
            classify_plan_token(
                source["file_path"],
                mosaic_id,
                2,
                inventory=inventory,
            ),
            "unknown_source",
        )
        plan = _plan(
            plan_id=mosaic_id,
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ],
        )
        self.assertEqual(
            plan_progress(plan, [source], inventory=inventory)["dark"][0][
                "acquired_count"
            ],
            1,
        )

    def test_ambiguous_light_cannot_anchor_calibration_window(self):
        """A colliding pane token is neither owned nor a session anchor."""
        mosaic_id = "plan-mosaic123"
        collision_id = f"{mosaic_id}-1"
        plan = _plan(
            plan_id=mosaic_id,
            calibration_window_days=7,
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ],
        )
        now = datetime(2026, 10, 20, tzinfo=UTC)
        old_session = now - timedelta(days=30)
        rows = [
            _row(
                image_type="LIGHT",
                target=f"_{collision_id}_",
                exposure_start=old_session.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
            _row(
                image_type="DARK",
                target=f"_{collision_id}_",
                duration="60.0",
                exposure_start=(old_session + timedelta(days=1)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            ),
        ]

        progress = plan_progress(
            plan,
            rows,
            now=now,
            inventory={mosaic_id: 2, collision_id: 1},
        )

        self.assertEqual(progress["light"][0]["acquired_count"], 0)
        # With the ambiguous light excluded, calibration's existing fallback
        # anchor is `now`, so the old dark is outside the seven-day window.
        self.assertEqual(progress["dark"][0]["acquired_count"], 0)

    def test_flat_progress_ignores_exposure_mismatch(self):
        """Flat exposure and temperature are ignored; only filter and window apply."""
        # Flat specs carry no exposure at all now (N.I.N.A. picks it), and
        # flat matching has no temperature rule either: a flat shot at any
        # duration or sensor temperature still satisfies the group by filter
        # (plus a usable path and the calibration window).
        plan = _plan()
        rows = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="10.0",
                target="Calibration pool",
            ),
            _row(
                image_type="FLAT",
                filter_name="SII",
                duration="10.0",
                target="Calibration pool",
            ),
        ]
        prog = plan_progress(plan, rows)
        self.assertEqual(prog["flat"][0]["acquired_count"], 1)
        self.assertEqual(prog["flat"][0]["remaining_count"], 9)
        # The group reports filter and count only: no exposure_time_seconds.
        self.assertNotIn("exposure_time_seconds", prog["flat"][0])

    def test_non_light_rows_excluded_from_lights(self):
        """Dark and flat rows never count as light frames."""
        plan = _plan()
        rows = [
            _row(image_type="DARK", target="M31 _plan-x-1_"),
            _row(image_type="FLAT", target="M31 _plan-x-1_"),
        ]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 0)


class LightCalibrationReferenceTest(unittest.TestCase):
    """Dark calibration settings are derived from attributed light rows."""

    @staticmethod
    def _light(target: str = "M31 _plan-abc123_", **settings):
        row = _row(image_type="LIGHT", target=target)
        row.update(settings)
        return row

    @staticmethod
    def _dark(**settings):
        row = _row(image_type="DARK", target="Calibration pool")
        row.update(settings)
        return row

    def test_extracts_settings_from_attributed_lights_without_quality_gating(self):
        """Only attributed lights contribute, even when their quality is poor."""
        plan = _plan(quality={"max_hfr": 1.0})
        light = self._light(
            gain="100",
            offset="20",
            binning="1X1",
            camera_temp="-10.0",
            hfr="9.0",
        )
        unrelated = self._light(
            target="M31 _other-plan999_",
            gain="500",
            offset="99",
            binning="2x2",
            camera_target_temp="-30",
        )
        other_type = self._dark(
            gain="900",
            offset="900",
            binning="2x2",
            camera_target_temp="-30",
        )

        reference = light_calibration_reference(plan, [light, unrelated, other_type])

        self.assertEqual(reference.gains, frozenset({100}))
        self.assertEqual(reference.offsets, frozenset({20}))
        self.assertEqual(reference.binnings, frozenset({(1, 1)}))
        self.assertEqual(reference.temperatures, frozenset({-10.0}))
        self.assertEqual(reference.preferred_gain, 100)
        self.assertEqual(reference.preferred_offset, 20)
        self.assertEqual(reference.preferred_binning, (1, 1))
        self.assertEqual(reference.preferred_temperature, -10.0)
        self.assertFalse(reference.is_empty())

    def test_includes_every_mosaic_pointing(self):
        """A mosaic reference pools settings from each attributed pointing."""
        plan = _plan(
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ]
        )
        pane_one = self._light(
            target="M31 _plan-abc123-1_", gain="100", offset="10", binning="1x1"
        )
        pane_two = self._light(
            target="M31 _plan-abc123-2_", gain="200", offset="20", binning="2X2"
        )

        reference = light_calibration_reference(plan, [pane_two, pane_one])

        self.assertEqual(reference.gains, frozenset({100, 200}))
        self.assertEqual(reference.offsets, frozenset({10, 20}))
        self.assertEqual(reference.binnings, frozenset({(1, 1), (2, 2)}))

    def test_prefers_earliest_light_settings_and_stable_missing_timestamp_order(self):
        """Preferred values come from the earliest parseable timestamp."""
        first = self._light(gain="101", offset="11", binning="1x1")
        first["exposure_start_utc"] = "2026-09-20T20:00:00Z"
        second = self._light(gain="202", offset="22", binning="2x2")
        second["exposure_start_utc"] = "2026-09-20T21:00:00Z"
        missing_stamp = self._light(gain="303", offset="33", binning="3x3")
        missing_stamp.pop("exposure_start_utc")

        reference = light_calibration_reference(_plan(), [second, first, missing_stamp])

        self.assertEqual(reference.preferred_gain, 101)
        self.assertEqual(reference.preferred_offset, 11)
        self.assertEqual(reference.preferred_binning, (1, 1))
        self.assertEqual(reference.gains, frozenset({101, 202, 303}))

    def test_measured_temperature_ignores_target_and_invalid_values(self):
        """Measured temperatures are the only source; invalid values are ignored."""
        light = self._light(
            camera_target_temp="-5.0",
            camera_temp="-12.5",
            gain="NaN",
            offset="",
            binning="NaN",
        )
        ignored = self._light(
            target="M31 _other-plan999_",
            camera_temp="inf",
            gain="",
            offset="NaN",
            binning="",
        )

        reference = light_calibration_reference(_plan(), [light, ignored])

        self.assertEqual(reference.temperatures, frozenset({-12.5}))
        self.assertEqual(reference.preferred_temperature, -12.5)
        self.assertFalse(reference.gains)
        self.assertFalse(reference.offsets)
        self.assertFalse(reference.binnings)

    def test_measured_temperature_ignores_cooler_target(self):
        """CameraTargetTemp does not contribute beside a measured value."""
        light = self._light(camera_temp="-11.5", camera_target_temp="-5.0")

        reference = light_calibration_reference(_plan(), [light])

        self.assertEqual(reference.temperatures, frozenset({-11.5}))
        self.assertEqual(reference.preferred_temperature, -11.5)

    def test_missing_and_nan_settings_produce_an_empty_reference(self):
        """No parseable attributed light fields leaves matching unconstrained."""
        light = self._light(
            gain="NaN",
            offset="",
            binning="NaN",
            camera_temp="inf",
            camera_target_temp="NaN",
        )

        reference = light_calibration_reference(_plan(), [light])

        self.assertTrue(reference.is_empty())
        self.assertIsNone(reference.preferred_gain)
        self.assertIsNone(reference.preferred_offset)
        self.assertIsNone(reference.preferred_binning)
        self.assertIsNone(reference.preferred_temperature)

    def test_dark_matching_is_exact_for_settings_and_tolerant_for_temperature(self):
        """A dark needs exact gain/offset/binning and close temperature."""
        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}])
        light = self._light(
            gain="100",
            offset="20",
            binning="1x1",
            camera_temp="-10",
        )

        cases = (
            (
                "match",
                self._dark(
                    gain="100",
                    offset="20",
                    binning="1X1",
                    camera_temp="-10.9",
                ),
                1,
            ),
            (
                "wrong gain",
                self._dark(gain="101", offset="20", binning="1x1", camera_temp="-10"),
                0,
            ),
            (
                "wrong offset",
                self._dark(gain="100", offset="21", binning="1x1", camera_temp="-10"),
                0,
            ),
            (
                "wrong binning",
                self._dark(gain="100", offset="20", binning="2x2", camera_temp="-10"),
                0,
            ),
            (
                "outside temperature tolerance",
                self._dark(
                    gain="100", offset="20", binning="1x1", camera_temp="-11.01"
                ),
                0,
            ),
            (
                "missing gain",
                self._dark(offset="20", binning="1x1", camera_temp="-10"),
                0,
            ),
            (
                "missing offset",
                self._dark(gain="100", binning="1x1", camera_temp="-10"),
                0,
            ),
            (
                "missing binning",
                self._dark(gain="100", offset="20", camera_temp="-10"),
                0,
            ),
            (
                "missing temperature",
                self._dark(gain="100", offset="20", binning="1x1"),
                0,
            ),
        )
        for label, dark, expected in cases:
            with self.subTest(case=label):
                item = plan_progress(plan, [light, dark])["dark"][0]
                self.assertEqual(item["acquired_count"], expected)

    def test_missing_reference_fields_are_unconstrained(self):
        """A setting not recorded by the lights does not constrain dark rows."""
        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}])
        light = self._light(gain="100")
        dark = self._dark(gain="100", offset="999", binning="2x2", camera_temp="-30")

        item = plan_progress(plan, [light, dark])["dark"][0]

        self.assertEqual(item["acquired_count"], 1)

    def test_no_attributed_lights_preserves_exposure_only_dark_matching(self):
        """An empty reference leaves historical type/exposure matching intact."""
        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}])
        dark = self._dark()

        item = plan_progress(plan, [dark])["dark"][0]

        self.assertEqual(item["acquired_count"], 1)
        self.assertNotIn("reference", item)

    def test_dark_allocation_excludes_nonmatching_rows_before_first_fit(self):
        """First-fit allocation sees only darks matching the light reference."""
        plan = _plan(
            dark_frames=[
                {"exposure_time_seconds": 60.0, "total_count": 1},
                {"exposure_time_seconds": 60.0, "total_count": 1},
            ]
        )
        light = self._light(gain="100")
        mismatched = self._dark(
            gain="200", file_path="/pool/mismatched.fits", duration="60.0"
        )
        matching_one = self._dark(
            gain="100", file_path="/pool/matching-one.fits", duration="60.0"
        )
        matching_two = self._dark(
            gain="100", file_path="/pool/matching-two.fits", duration="60.0"
        )

        groups = allocate_group_rows(
            plan, [light, mismatched, matching_one, matching_two], "DARK"
        )

        self.assertEqual(
            [row["file_path"] for row in groups[0]],
            ["/pool/matching-one.fits", "/pool/matching-two.fits"],
        )
        self.assertEqual(
            [row["file_path"] for row in groups[1]],
            ["/pool/matching-two.fits"],
        )

    def test_extreme_integer_settings_are_rejected_without_huge_int_conversion(self):
        """Malformed enormous gain/offset values are ignored, not converted."""
        from nina_planner.progress import _row_int

        self.assertEqual(_row_int({"gain": "100"}, "gain"), 100)
        self.assertIsNone(_row_int({"gain": "1e1000000"}, "gain"))
        self.assertIsNone(_row_int({"gain": "9" * 100}, "gain"))

        light = self._light(
            gain="1e1000000",
            offset="9" * 100,
            binning="1x1",
        )
        reference = light_calibration_reference(_plan(), [light])
        self.assertFalse(reference.gains)
        self.assertFalse(reference.offsets)


class DarkTemperatureToleranceEnvTest(unittest.TestCase):
    """The dark temperature tolerance is overridable via the environment."""

    def _tolerance(self, value: str | None) -> float:

        from nina_planner.progress import (
            _DARK_TEMP_TOLERANCE_ENV,
            _dark_temperature_tolerance_c,
        )

        env = {} if value is None else {_DARK_TEMP_TOLERANCE_ENV: value}
        with patch.dict(os.environ, env, clear=False):
            if value is None:
                os.environ.pop(_DARK_TEMP_TOLERANCE_ENV, None)
            return _dark_temperature_tolerance_c()

    def test_defaults_to_one_degree_when_unset(self):
        """No environment entry keeps the historical 1.0 °C tolerance, silently."""
        from nina_planner import progress

        with patch.object(progress._LOG, "warning") as warn:
            self.assertEqual(self._tolerance(None), 1.0)
        warn.assert_not_called()

    def test_reads_override(self):
        """NINA_DARK_TEMP_TOLERANCE_C widens the window to the given value."""
        self.assertEqual(self._tolerance("2"), 2.0)
        self.assertEqual(self._tolerance(" 2.5 "), 2.5)

    def test_invalid_values_fall_back_instead_of_raising(self):
        """Malformed or negative values warn and keep the default."""
        for value in ("warm", "nan", "inf", "-1"):
            with self.subTest(value=value):
                with self.assertLogs("nina_planner.progress", level="WARNING"):
                    self.assertEqual(self._tolerance(value), 1.0)

    def test_blank_value_warns_and_keeps_default(self):
        """An explicitly blank value warns; only an unset variable is quiet."""
        for value in ("", "   "):
            with self.subTest(value=value):
                with self.assertLogs("nina_planner.progress", level="WARNING") as logs:
                    self.assertEqual(self._tolerance(value), 1.0)
                self.assertEqual(
                    logs.output,
                    [
                        "WARNING:nina_planner.progress:"
                        f"NINA_DARK_TEMP_TOLERANCE_C={value!r} is blank; "
                        "using 1.0 °C"
                    ],
                )

    def test_reference_uses_the_configured_tolerance(self):
        """The dataclass default carries the configured value, not a literal."""
        from nina_planner.progress import (
            DARK_TEMPERATURE_TOLERANCE_C,
            LightCalibrationReference,
        )

        self.assertEqual(
            LightCalibrationReference().temperature_tolerance_c,
            DARK_TEMPERATURE_TOLERANCE_C,
        )


class MeasuredTemperatureSourceTest(unittest.TestCase):
    """Darks use measured CameraTemp only; flats have no temperature rule."""

    @staticmethod
    def _light(**settings):
        row = _row(image_type="LIGHT", target="M31 _plan-abc123_")
        row.update(settings)
        return row

    @staticmethod
    def _dark(**settings):
        row = _row(image_type="DARK", target="Calibration pool")
        row.update(settings)
        return row

    def test_reference_uses_measured_camera_temp_only(self):
        """Only measured light sensor temperatures enter the reference."""
        measured_and_target = self._light(
            camera_temp="-12.5", camera_target_temp="-5.0"
        )
        target_only = self._light(
            camera_target_temp="-30",
        )

        reference = light_calibration_reference(
            _plan(), [measured_and_target, target_only]
        )

        self.assertEqual(reference.temperatures, frozenset({-12.5}))
        self.assertEqual(reference.preferred_temperature, -12.5)

    def test_target_only_lights_leave_dark_temperature_unconstrained(self):
        """Cooler targets alone do not constrain dark matching."""
        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}])
        light = self._light(camera_target_temp="-10")
        dark = self._dark(camera_temp="-30")

        item = plan_progress(plan, [light, dark])["dark"][0]

        self.assertEqual(item["acquired_count"], 1)

    def test_dark_with_only_target_temperature_fails_closed_when_reference_exists(self):
        """A target-only dark fails when measured light temperatures constrain it."""
        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}])
        light = self._light(camera_temp="-10")
        target_only_dark = self._dark(camera_target_temp="-10")

        item = plan_progress(plan, [light, target_only_dark])["dark"][0]

        self.assertEqual(item["acquired_count"], 0)

    def test_preferred_temperature_is_none_without_measured_lights(self):
        """Preferred temperature is absent when lights record only targets."""
        light = self._light(camera_target_temp="-10")

        reference = light_calibration_reference(_plan(), [light])

        self.assertEqual(reference.temperatures, frozenset())
        self.assertIsNone(reference.preferred_temperature)

    def test_empty_reference_still_reports_other_light_settings(self):
        """Removing target temperatures leaves gain, offset and binning intact."""
        light = self._light(
            gain="100",
            offset="20",
            binning="1x1",
            camera_target_temp="-10",
        )

        reference = light_calibration_reference(_plan(), [light])

        self.assertEqual(reference.gains, frozenset({100}))
        self.assertEqual(reference.offsets, frozenset({20}))
        self.assertEqual(reference.binnings, frozenset({(1, 1)}))
        self.assertFalse(reference.temperatures)
        self.assertIsNone(reference.preferred_temperature)


class QualityFilterTest(unittest.TestCase):
    """Quality thresholds gate which light frames count toward the plan."""

    def _hfr_row(self, hfr, stars=10):
        row = _row()
        row["hfr"] = str(hfr)
        row["detected_stars"] = str(stars)
        return row

    def _guiding_rms_row(self, rms_arcsec, hfr=1.0, stars=10):
        row = _row()
        row["hfr"] = str(hfr)
        row["detected_stars"] = str(stars)
        row["guiding_rms_arc_sec"] = str(rms_arcsec)
        return row

    def test_max_hfr_excludes_blur(self):
        """Frames with HFR above max_hfr do not count."""
        plan = _plan()
        rows = [self._hfr_row(2.0), self._hfr_row(4.0), self._hfr_row(1.5)]
        lights = plan_progress(plan, rows, max_hfr=2.5)["light"][0]
        self.assertEqual(lights["acquired_count"], 2)

    def test_min_detected_stars_excludes_blank(self):
        """Frames below the star floor do not count."""
        plan = _plan()
        rows = [self._hfr_row(2.0, stars=3), self._hfr_row(2.0, stars=50)]
        lights = plan_progress(plan, rows, min_detected_stars=10)["light"][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_min_detected_stars_accepts_equivalent_integral_spellings(self):
        """Every integral spelling of the threshold is the same passing count."""
        # The gate shares imaging's exact Decimal parser, so "100", "100.0",
        # and "1e2" denote the SAME count rather than 100 vs 100 vs 1.
        plan = _plan()
        for stars in ("100", "100.0", "1e2", " 100 ", 100):
            with self.subTest(stars=stars):
                row = _row()
                row["hfr"] = "2.0"
                row["detected_stars"] = stars
                lights = plan_progress(plan, [row], min_detected_stars=100)["light"][0]
                self.assertEqual(lights["acquired_count"], 1)

    def test_min_detected_stars_integral_below_threshold_fails(self):
        """An integral count below the threshold fails in every spelling."""
        plan = _plan()
        for stars in ("99", "99.0", "9.9e1", 99):
            with self.subTest(stars=stars):
                row = _row()
                row["hfr"] = "2.0"
                row["detected_stars"] = stars
                lights = plan_progress(plan, [row], min_detected_stars=100)["light"][0]
                self.assertEqual(lights["acquired_count"], 0)

    def test_min_detected_stars_rejects_non_integral_and_invalid(self):
        """Fractional, non-finite, negative, blank, and malformed counts fail."""
        # Fail-closed: the parser never truncates 100.5 to 100, never reads
        # NaN/inf as a large value, and never invents a passing count.
        plan = _plan()
        bad = (
            "100.5",
            "NaN",
            "nan",
            "Infinity",
            float("inf"),
            float("-inf"),
            "abc",
            "-5",
            "-100.0",
            "",
            "   ",
        )
        for stars in bad:
            with self.subTest(stars=stars):
                row = _row()
                row["hfr"] = "2.0"
                row["detected_stars"] = stars
                lights = plan_progress(plan, [row], min_detected_stars=100)["light"][0]
                self.assertEqual(lights["acquired_count"], 0)
        # A missing column is equally unusable under an active gate.
        missing = _row()
        missing["hfr"] = "2.0"
        lights = plan_progress(plan, [missing], min_detected_stars=100)["light"][0]
        self.assertEqual(lights["acquired_count"], 0)

    def test_min_detected_stars_rejects_unbounded_magnitudes(self):
        """Absurd exponents and thousands-of-digits literals fail, not crash."""
        # The shared parser bounds magnitude before any int conversion, so
        # these spellings are simply unparseable counts: the gate is
        # fail-closed and plan_progress returns normally.
        plan = _plan()
        huge = ("1e5000", "1" + "0" * 5000, "1e100000000")
        for label, stars in enumerate(huge):
            with self.subTest(huge=label):
                row = _row()
                row["hfr"] = "2.0"
                row["detected_stars"] = stars
                lights = plan_progress(plan, [row], min_detected_stars=100)["light"][0]
                self.assertEqual(lights["acquired_count"], 0)

    def test_min_detected_stars_zero_still_rejected(self):
        """A zero-star sentinel fails the gate even when the floor is zero."""
        plan = _plan()
        rows = [
            self._hfr_row(2.0, stars=0),
            self._hfr_row(2.0, stars=0.0),
            self._hfr_row(2.0, stars="0e19"),
            self._hfr_row(2.0, stars="-0"),
        ]
        lights = plan_progress(plan, rows, min_detected_stars=0)["light"][0]
        self.assertEqual(lights["acquired_count"], 0)

    def test_zero_star_spellings_count_without_a_star_floor(self):
        """Without an active star gate, every zero spelling counts the frame."""
        plan = _plan()
        rows = [self._hfr_row(2.0, stars=s) for s in ("0", "0.0", "0e19", "-0")]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 4)

    def test_star_count_spellings_dedup_identically_in_both_orders(self):
        """Duplicate rows for one identity progress the same in either order."""
        # "100", "100.0" and "1e2" fingerprint as the same canonical count, so
        # which alias happens to come first cannot change the answer.
        plan = _plan()
        first = _row(file_path="/tmp/_plan-abc123_/dup-frame.fits")
        first["hfr"] = "2.0"
        first["detected_stars"] = "100"
        for alias in ("100.0", "1e2"):
            duplicate = {
                **first,
                "file_path": "/tmp/./_plan-abc123_/dup-frame.fits",
                "detected_stars": alias,
            }
            for rows in ([first, duplicate], [duplicate, first]):
                with self.subTest(
                    alias=alias,
                    order=[row["detected_stars"] for row in rows],
                ):
                    lights = plan_progress(plan, rows, min_detected_stars=100)["light"][
                        0
                    ]
                    self.assertEqual(lights["acquired_count"], 1)

    def test_fractional_stars_still_count_without_a_star_floor(self):
        """With no star floor, fractional values count as before (no gate)."""
        plan = _plan()
        rows = []
        for stars in ("100.5", "NaN", ""):
            row = _row()
            row["detected_stars"] = stars
            rows.append(row)
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 3)

    def test_missing_quality_field_excluded_when_filtered(self):
        """A frame missing a filtered metric is excluded, not passed."""
        plan = _plan()
        rows = [
            self._hfr_row(1.5),
            _row(),
        ]  # second has no HFR/DetectedStars
        lights = plan_progress(plan, rows, max_hfr=2.5)["light"][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_no_filter_counts_all(self):
        """With no threshold active, every frame counts regardless of quality."""
        plan = _plan()
        rows = [self._hfr_row(9.0), _row()]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 2)

    def test_calibration_unaffected_by_quality(self):
        """Quality thresholds never apply to calibration frames."""
        plan = _plan()
        rows = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
            ),
            _row(image_type="DARK", duration="60.0", target="Calibration pool"),
            _row(image_type="BIAS", target="Calibration pool"),
        ]
        prog = plan_progress(plan, rows, max_hfr=1.0, min_detected_stars=50)
        self.assertEqual(prog["flat"][0]["acquired_count"], 1)
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)
        self.assertEqual(prog["bias"][0]["acquired_count"], 1)

    def test_max_guiding_rms_excludes_poor(self):
        """Guiding RMS above the limit excludes the frame."""
        plan = _plan()
        rows = [
            self._guiding_rms_row(1.0),
            self._guiding_rms_row(3.0),
            self._guiding_rms_row(2.5),
        ]
        lights = plan_progress(plan, rows, max_guiding_rms_arcsec=2.5)["light"][0]
        self.assertEqual(lights["acquired_count"], 2)

    def test_missing_guiding_rms_excluded_when_filtered(self):
        """A frame with no guiding RMS is excluded once RMS is filtered."""
        plan = _plan()
        rows = [self._guiding_rms_row(1.5), _row()]
        lights = plan_progress(plan, rows, max_guiding_rms_arcsec=2.5)["light"][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_guiding_rms_combined_with_hfr(self):
        """HFR and guiding RMS thresholds are ANDed: only rows passing both count."""
        plan = _plan()
        rows = [
            self._guiding_rms_row(1.0, hfr=1.5),
            self._guiding_rms_row(3.0, hfr=1.5),
            self._guiding_rms_row(2.0, hfr=3.0),
        ]
        lights = plan_progress(plan, rows, max_hfr=2.5, max_guiding_rms_arcsec=2.5)[
            "light"
        ][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_non_finite_and_out_of_range_rejected_per_metric(self):
        """NaN, ±inf, and over-limit readings never pass an active threshold."""
        # Every float metric: NaN/±inf never pass an active threshold, and
        # neither does a reading above the limit.
        plan = _plan()
        cases = (
            ("max_hfr", 5.0, self._hfr_row, 6.0),
            ("max_guiding_rms_arcsec", 2.0, self._guiding_rms_row, 3.0),
            ("max_hfr_st_dev", 0.6, self._sigma_row, 1.2),
        )
        bad = ("NaN", "nan", float("inf"), float("-inf"))
        for metric, limit, make_row, over in cases:
            for value in (*bad, over):
                with self.subTest(metric=metric, value=value):
                    lights = plan_progress(plan, [make_row(value)], **{metric: limit})[
                        "light"
                    ][0]
                    self.assertEqual(lights["acquired_count"], 0)

    def test_nan_accepted_when_no_threshold(self):
        """NaN readings count when no threshold on that metric is active."""
        # With no threshold active the sentinel question does not arise.
        plan = _plan()
        for make_row in (self._hfr_row, self._guiding_rms_row, self._sigma_row):
            with self.subTest(row=make_row.__name__):
                lights = plan_progress(plan, [make_row("NaN")])["light"][0]
                self.assertEqual(lights["acquired_count"], 1)

    # --- HFR sigma (max_hfr_st_dev) ---

    def _sigma_row(self, sigma, hfr=2.0, stars=10):
        """A light row with a test-chosen HFR spread.

        Its mean HFR passes max_hfr=2.5, so only the sigma threshold can
        reject it — catching a frame the mean HFR lets through.
        """
        row = _row()
        row["hfr"] = str(hfr)
        row["hfr_st_dev"] = str(sigma)
        row["detected_stars"] = str(stars)
        return row

    def test_max_hfr_st_dev_excludes_uneven(self):
        """A frame whose HFR spread exceeds the sigma limit does not count."""
        plan = _plan()
        rows = [self._sigma_row(0.2), self._sigma_row(0.9), self._sigma_row(0.4)]
        lights = plan_progress(plan, rows, max_hfr_st_dev=0.6)["light"][0]
        self.assertEqual(lights["acquired_count"], 2)

    def test_missing_hfr_st_dev_excluded_when_filtered(self):
        """A frame with no HFR sigma is excluded once sigma is filtered."""
        plan = _plan()
        rows = [self._sigma_row(0.3), self._hfr_row(2.0)]  # second has no sigma
        lights = plan_progress(plan, rows, max_hfr_st_dev=0.6)["light"][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_zero_hfr_st_dev_excluded_when_filtered(self):
        """A zero sigma (the unmeasured sentinel) fails an active threshold."""
        # NINA writes 0 for an unmeasured ASCOM value: under an active
        # threshold that is "not measured", never a passing reading.
        plan = _plan()
        rows = [self._sigma_row(0.0), self._sigma_row(0.3)]
        lights = plan_progress(plan, rows, max_hfr_st_dev=0.6)["light"][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_no_sigma_threshold_counts_all(self):
        """Without a sigma threshold, every frame counts regardless of spread."""
        plan = _plan()
        rows = [self._sigma_row(9.0), self._sigma_row(0.2)]
        lights = plan_progress(plan, rows)["light"][0]
        self.assertEqual(lights["acquired_count"], 2)

    def test_hfr_st_dev_and_hfr_are_anded(self):
        """HFR and sigma thresholds are ANDed: only rows passing both count."""
        # Row 1: mean HFR fails. Row 2: mean HFR passes, sigma fails.
        # Row 3: both pass. Only row 3 counts.
        plan = _plan()
        rows = [
            self._sigma_row(0.2, hfr=4.0),
            self._sigma_row(0.9, hfr=2.0),
            self._sigma_row(0.2, hfr=2.0),
        ]
        lights = plan_progress(plan, rows, max_hfr=2.5, max_hfr_st_dev=0.6)["light"][0]
        self.assertEqual(lights["acquired_count"], 1)

    def test_calibration_unaffected_by_hfr_st_dev(self):
        """Calibration frames are never gated by the HFR sigma threshold."""
        plan = _plan()
        rows = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
            ),
            _row(image_type="DARK", duration="60.0", target="Calibration pool"),
            _row(image_type="BIAS", target="Calibration pool"),
        ]
        prog = plan_progress(plan, rows, max_hfr_st_dev=0.001)
        self.assertEqual(prog["flat"][0]["acquired_count"], 1)
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)
        self.assertEqual(prog["bias"][0]["acquired_count"], 1)


class PlanWithRemainingTest(unittest.TestCase):
    """The remaining-mode rebuild of a partially acquired plan."""

    def test_reduces_and_drops_completed(self):
        """Partial light groups shrink; groups with no rows stay untouched."""
        plan = _plan()
        rows = [_row() for _ in range(4)]  # 4 of 20 lights for pointing 1
        progress = plan_progress(plan, rows)
        reduced = plan_with_remaining(plan, progress)

        self.assertEqual(reduced.light_frames[0].total_count, 16)
        # flats/darks/bias untouched (no matching rows)
        self.assertEqual(reduced.flat_frames[0].total_count, 10)
        self.assertEqual(reduced.dark_frames[0].total_count, 10)
        self.assertEqual(reduced.bias_frames[0].total_count, 10)

    def test_drops_fully_acquired_group(self):
        """A fully acquired light group is dropped from the rebuilt plan."""
        plan = _plan()
        rows = [_row() for _ in range(20)]
        progress = plan_progress(plan, rows)
        reduced = plan_with_remaining(plan, progress)

        self.assertEqual(reduced.light_frames, [])

    def test_partial_group_survives(self):
        """Unacquired and partial light groups survive with reduced counts."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 5},
                {"filter_name": "SII", "exposure_time_seconds": 60.0, "total_count": 5},
            ]
        )
        rows = [_row(filter_name="SII") for _ in range(3)]
        progress = plan_progress(plan, rows)
        reduced = plan_with_remaining(plan, progress)

        self.assertEqual(len(reduced.light_frames), 2)
        counts = {exp.filter_name: exp.total_count for exp in reduced.light_frames}
        self.assertEqual(counts["L"], 5)
        self.assertEqual(counts["SII"], 2)


class CalibrationAgeTest(unittest.TestCase):
    """The calibration window: which frames are fresh enough to count."""

    def test_calibration_window_days_default_and_override(self):
        """The calibration window defaults to 7 days and cannot be 0."""
        self.assertEqual(_plan().calibration_window_days, 7)
        self.assertEqual(_plan(calibration_window_days=1).calibration_window_days, 1)
        # 0 is reserved (ge=1), so it is rejected.
        with self.assertRaises(ValidationError):
            _plan(calibration_window_days=0)

    def test_stale_calibration_excluded_from_progress(self):
        """Calibration older than the window does not count."""
        plan = _plan()
        now = datetime.now(UTC)
        fresh = now.strftime("%Y-%m-%d %H:%M:%S")
        stale = (now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            _row(
                image_type="DARK",
                duration="60.0",
                target="Calibration pool",
                exposure_start=fresh,
            ),
            _row(
                image_type="DARK",
                duration="60.0",
                target="Calibration pool",
                exposure_start=stale,
            ),
        ]
        prog = plan_progress(plan, rows)
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)
        self.assertEqual(prog["dark"][0]["remaining_count"], 9)

    def test_calibration_missing_time_excluded(self):
        """A calibration row with no timestamp does not count."""
        plan = _plan()
        row = _row(image_type="BIAS", target="Calibration pool")
        del row["exposure_start_utc"]
        prog = plan_progress(plan, [row])
        self.assertEqual(prog["bias"][0]["acquired_count"], 0)

    def test_one_day_window_counts_recent_only(self):
        """A one-day window counts only frames from the last day."""
        plan = _plan(calibration_window_days=1)
        now = datetime.now(UTC)
        recent = now.strftime("%Y-%m-%d %H:%M:%S")
        old = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
                exposure_start=recent,
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
                exposure_start=old,
            ),
        ]
        prog = plan_progress(plan, rows)
        self.assertEqual(prog["flat"][0]["acquired_count"], 1)

    def test_calibration_after_lights_counts_without_reacquisition(self):
        """Darks shot within the window after the lights still count."""
        # Session-anchored: darks shot *within the window* after the lights
        # stay counted, so the plan does not keep re-acquiring them on later
        # runs (no infinite loop).
        plan = _plan()
        session = datetime(2026, 9, 1, 22, 0, 0)
        light = _row(exposure_start=session.strftime("%Y-%m-%d %H:%M:%S"))
        dark = _row(
            image_type="DARK",
            duration="60.0",
            target="Calibration pool",
            exposure_start=(session + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        prog = plan_progress(plan, [light, dark], now=session + timedelta(days=4))
        self.assertEqual(prog["light"][0]["acquired_count"], 1)
        self.assertTrue(prog["dark"][0]["window_open"])
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)
        self.assertEqual(prog["dark"][0]["remaining_count"], 9)

    def test_calibration_outside_window_not_attributed(self):
        """Calibration beyond the window's end is not attributed at all."""
        # Upper bound: a dark shot well after (earliest light + window) is not
        # attributed to the plan at all.
        plan = _plan()
        session = datetime(2026, 9, 1, 22, 0, 0)
        light = _row(exposure_start=session.strftime("%Y-%m-%d %H:%M:%S"))
        dark = _row(
            image_type="DARK",
            duration="60.0",
            target="Calibration pool",
            exposure_start=(session + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        prog = plan_progress(plan, [light, dark], now=session + timedelta(days=31))
        self.assertEqual(prog["light"][0]["acquired_count"], 1)
        self.assertEqual(prog["dark"][0]["acquired_count"], 0)

    def test_closed_window_reports_zero_remaining(self):
        """A closed window reports zero remaining, not an unsatisfiable deficit."""
        # Once `now` is outside the window no frame shot now could ever be
        # credited, so remaining is reported as 0 instead of an unsatisfiable
        # deficit — otherwise every later run would re-acquire the darks.
        plan = _plan()
        session = datetime(2026, 9, 1, 22, 0, 0)
        light = _row(exposure_start=session.strftime("%Y-%m-%d %H:%M:%S"))
        prog = plan_progress(plan, [light], now=session + timedelta(days=60))
        for key in ("flat", "dark", "bias"):
            item = prog[key][0]
            self.assertFalse(item["window_open"])
            self.assertEqual(item["remaining_count"], 0)
        # Lights are unaffected by the window.
        self.assertNotIn("window_open", prog["light"][0])
        self.assertEqual(prog["light"][0]["remaining_count"], 19)

    def test_closed_window_keeps_truthful_acquired_count(self):
        """A closed window zeroes demand, not the record or the deficit."""
        # A closed window zeroes the *demand*, not the record: frames shot
        # inside the window are still reported as acquired.
        plan = _plan()
        session = datetime(2026, 9, 1, 22, 0, 0)
        light = _row(exposure_start=session.strftime("%Y-%m-%d %H:%M:%S"))
        dark = _row(
            image_type="DARK",
            duration="60.0",
            target="Calibration pool",
            exposure_start=(session + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        prog = plan_progress(plan, [light, dark], now=session + timedelta(days=60))
        self.assertFalse(prog["dark"][0]["window_open"])
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)
        self.assertEqual(prog["dark"][0]["remaining_count"], 0)
        # The shortfall survives the window closure as deficit_count — the
        # field completion checks read, since remaining_count is 0 here
        # whether the plan finished or the window expired mid-deficit.
        self.assertEqual(prog["dark"][0]["deficit_count"], 9)

    def test_deficit_count_matches_remaining_while_window_open(self):
        """With the window open, deficit and remaining report the same number."""
        # Inside the window there is no adjustment to hide: the raw
        # shortfall and the demand are the same number, and both readings
        # agree on lights too (which have no window at all).
        plan = _plan()
        session = datetime(2026, 9, 1, 22, 0, 0)
        light = _row(exposure_start=session.strftime("%Y-%m-%d %H:%M:%S"))
        prog = plan_progress(plan, [light], now=session)
        self.assertEqual(
            prog["dark"][0]["deficit_count"], prog["dark"][0]["remaining_count"]
        )
        self.assertEqual(prog["light"][0]["deficit_count"], 19)
        self.assertEqual(prog["light"][0]["remaining_count"], 19)

    def test_window_end_is_anchor_plus_window(self):
        """The window_end is the anchor plus the window, with a tz offset."""
        plan = _plan(calibration_window_days=3)
        session = datetime(2026, 9, 1, 22, 0, 0)
        light = _row(exposure_start=session.strftime("%Y-%m-%d %H:%M:%S"))
        prog = plan_progress(plan, [light], now=session)
        self.assertTrue(prog["dark"][0]["window_open"])
        # Rendered in the host's local zone, so assert the instant rather
        # than a literal string (which would bake in one machine's offset).
        rendered = prog["dark"][0]["window_end"]
        self.assertIsNotNone(datetime.fromisoformat(rendered).tzinfo)
        self.assertEqual(
            datetime.fromisoformat(rendered),
            (session + timedelta(days=3)).replace(tzinfo=UTC),
        )

    def test_window_open_when_plan_has_no_lights(self):
        """With no lights the anchor is now, so the calibration window is open."""
        # With no lights the anchor is `now`, so the window is open and
        # calibration is still demanded.
        plan = _plan()
        now = datetime(2026, 9, 1, 22, 0, 0)
        prog = plan_progress(plan, [], now=now)
        self.assertTrue(prog["dark"][0]["window_open"])
        self.assertEqual(prog["dark"][0]["remaining_count"], 10)

    def test_pre_session_calibration_older_than_window_excluded(self):
        """Only pre-session calibration inside the window counts."""
        plan = _plan(calibration_window_days=7)
        session = datetime(2026, 9, 1, 22, 0, 0)
        light = _row(exposure_start=session.strftime("%Y-%m-%d %H:%M:%S"))
        old = _row(
            image_type="DARK",
            duration="60.0",
            target="Calibration pool",
            exposure_start=(session - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        recent = _row(
            image_type="DARK",
            duration="60.0",
            target="Calibration pool",
            exposure_start=(session - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        prog = plan_progress(plan, [light, old, recent], now=session)
        # Only the pre-session frame inside the window counts.
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)

    def test_no_lights_falls_back_to_now(self):
        """With no lights the age anchor falls back to now."""
        plan = _plan()
        now = datetime.now(UTC)
        rows = [
            _row(
                image_type="DARK",
                duration="60.0",
                target="Calibration pool",
                exposure_start=now.strftime("%Y-%m-%d %H:%M:%S"),
            )
        ]
        prog = plan_progress(plan, rows, now=now)
        self.assertEqual(prog["dark"][0]["acquired_count"], 1)


class FilterMetadataRowsTest(unittest.TestCase):
    """Which metadata rows filter_metadata_rows attributes to a plan."""

    def _ref(self):
        return datetime.now(UTC)

    def test_lights_match_plan_id(self):
        """Only light rows embedding this plan's id pass the filter."""
        plan = _plan()
        rows = [
            _row(target="M31 _plan-abc123_"),
            _row(target="M31 _other-id-1_"),
            _row(target="M31"),
        ]
        out = filter_metadata_rows(plan, rows, "light")
        self.assertEqual(len(out), 1)
        self.assertIn("plan-abc123", out[0]["file_path"])

    def test_dark_matches_exposure_and_age(self):
        """Dark rows pass only on a matching exposure and a fresh timestamp."""
        plan = _plan()
        ref = self._ref()
        fresh = ref.strftime("%Y-%m-%d %H:%M:%S")
        stale = (ref - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            _row(
                image_type="DARK",
                duration="60.0",
                target="Calibration pool",
                exposure_start=fresh,
            ),
            _row(
                image_type="DARK",
                duration="60.0",
                target="Calibration pool",
                exposure_start=stale,
            ),
            _row(
                image_type="DARK",
                duration="300.0",
                target="Calibration pool",
                exposure_start=fresh,
            ),
        ]
        out = filter_metadata_rows(plan, rows, "dark", max_age_days=7, now=ref)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["duration"], "60.0")

    def test_flat_matches_filter_only(self):
        """Flat rows match exact filter and window; exposure remains ignored."""
        # Exposure is not part of flat attribution: any flat through the
        # right filter inside the window counts, whatever duration it was
        # shot at. The wrong filter still does not.
        plan = _plan()
        rows = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
            ),
            _row(
                image_type="FLAT",
                filter_name="SII",
                duration="5.0",
                target="Calibration pool",
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="10.0",
                target="Calibration pool",
            ),
        ]
        out = filter_metadata_rows(plan, rows, "flat", max_age_days=7, now=self._ref())
        self.assertEqual(len(out), 2)
        self.assertTrue(all(r["filter_name"] == "LP" for r in out))

    def test_bias_returns_within_window(self):
        """Bias rows inside the window pass; stale ones do not."""
        plan = _plan()
        ref = self._ref()
        fresh = ref.strftime("%Y-%m-%d %H:%M:%S")
        stale = (ref - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            _row(
                image_type="BIAS",
                target="Calibration pool",
                exposure_start=fresh,
            ),
            _row(
                image_type="BIAS",
                target="Calibration pool",
                exposure_start=stale,
            ),
        ]
        out = filter_metadata_rows(plan, rows, "bias", max_age_days=1, now=ref)
        self.assertEqual(len(out), 1)

    def test_missing_time_excluded_when_window_set(self):
        """A row with no timestamp fails an active age window."""
        plan = _plan()
        row = _row(image_type="BIAS", target="Calibration pool")
        del row["exposure_start_utc"]
        out = filter_metadata_rows(plan, [row], "bias", max_age_days=7, now=self._ref())
        self.assertEqual(out, [])

    def test_empty_result(self):
        """An empty row list filters to an empty result for any type."""
        plan = _plan()
        self.assertEqual(filter_metadata_rows(plan, [], "light"), [])
        self.assertEqual(filter_metadata_rows(plan, [], "dark"), [])


class FrameGroupConstraintsTest(unittest.TestCase):
    """The per-type matching rule lives in ONE place; both call paths read it.

    ``filter_metadata_rows`` and ``plan_progress`` each used to derive these
    constraints independently — a ``specs`` table in one, ``data.get(...)`` in
    the other, each comment claiming to mirror the other. Nothing enforced
    that: mutating the dark exposure gate in ``filter_metadata_rows`` left
    ``audit_plans`` (which reads ``plan_progress``) completely unaffected, so
    a fix could land in one copy and silently never reach the other.
    """

    def _ref(self):
        return datetime.now(UTC)

    def test_constraints_stated_per_type(self):
        """Each type's tuple constraints are explicit; flats have no extra gate."""
        from nina_planner.progress import frame_group_constraints

        plan = _plan()
        # Flat: filter in the tuple; no temperature or exposure constraint.
        self.assertEqual(
            frame_group_constraints("FLAT", plan.flat_frames[0]), ("LP", None)
        )
        # Dark: exposure only (dark current scales with duration; no filter).
        self.assertEqual(
            frame_group_constraints("DARK", plan.dark_frames[0]), (None, 60.0)
        )
        # Bias: neither — every bias frame is equivalent.
        self.assertEqual(
            frame_group_constraints("BIAS", plan.bias_frames[0]), (None, None)
        )
        # Light: both.
        self.assertEqual(
            frame_group_constraints("LIGHT", plan.light_frames[0]), ("LP", 60.0)
        )

    def test_dict_groups_are_narrowed_by_type_not_by_stray_keys(self):
        """Type narrows dict groups even when the dict carries stray keys."""
        # Frame groups can surface as plain dicts (see `_junk_count`). The
        # type must still narrow the match even when the dict carries a key
        # the type is supposed to ignore — otherwise a stray key silently
        # widens a rule both call sites promised.
        from nina_planner.progress import frame_group_constraints

        self.assertEqual(
            frame_group_constraints(
                "FLAT",
                {"filter_name": "LP", "exposure_time_seconds": 3.0, "total_count": 1},
            ),
            ("LP", None),
        )
        self.assertEqual(
            frame_group_constraints(
                "DARK",
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 1},
            ),
            (None, 60.0),
        )
        self.assertEqual(
            frame_group_constraints("BIAS", {"total_count": 1, "filter_name": "LP"}),
            (None, None),
        )

    def test_both_callers_agree_on_calibration(self):
        """Both call paths agree on calibration counts for the same rows."""
        # The drift detector itself: for every calibration type, the number
        # of rows `filter_metadata_rows` returns must equal the
        # `acquired_count` that `plan_progress` derives from the same rows.
        # If either call site stops reading the shared rule, these diverge.
        plan = _plan()
        ref = self._ref()
        stamp = ref.strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            # matching
            _row(
                image_type="DARK",
                duration="60.0",
                target="Calibration pool",
                exposure_start=stamp,
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                duration="5.0",
                target="Calibration pool",
                exposure_start=stamp,
            ),
            _row(image_type="BIAS", target="Calibration pool", exposure_start=stamp),
            # non-matching: wrong exposure / wrong filter
            _row(
                image_type="DARK",
                duration="300.0",
                target="Calibration pool",
                exposure_start=stamp,
            ),
            _row(
                image_type="FLAT",
                filter_name="SII",
                duration="5.0",
                target="Calibration pool",
                exposure_start=stamp,
            ),
        ]
        for image_type in ("flat", "dark", "bias"):
            with self.subTest(image_type=image_type):
                filtered = filter_metadata_rows(
                    plan,
                    rows,
                    image_type,
                    max_age_days=plan.calibration_window_days,
                    now=ref,
                )
                progress = plan_progress(plan, rows, now=ref)[image_type]
                acquired = sum(group["acquired_count"] for group in progress)
                self.assertEqual(
                    len(filtered),
                    acquired,
                    f"{image_type}: filter_metadata_rows returned {len(filtered)}, "
                    f"plan_progress counted {acquired} — the two no longer agree",
                )

    def test_both_callers_agree_on_light_constrained_darks(self):
        """Progress and row selection share light-derived dark constraints."""
        plan = _plan()
        light = _row(target="M31 _plan-abc123_")
        light.update(gain="100", offset="10", binning="1x1", camera_temp="-10")
        matching = _row(
            image_type="DARK",
            target="Calibration pool",
            duration="60.0",
        )
        matching.update(gain="100", offset="10", binning="1X1", camera_temp="-10.5")
        mismatched = _row(
            image_type="DARK",
            target="Calibration pool",
            duration="60.0",
        )
        mismatched.update(gain="200", offset="10", binning="1x1", camera_temp="-10")
        rows = [light, matching, mismatched]

        selected = filter_metadata_rows(plan, rows, "dark")
        progress = plan_progress(plan, rows)["dark"]

        self.assertEqual(len(selected), 1)
        self.assertEqual(progress[0]["acquired_count"], 1)
        self.assertEqual(selected[0]["file_path"], matching["file_path"])

    def test_lights_differ_between_the_two_by_design(self):
        """The two callers intentionally disagree about light attribution."""
        # The one place the callers intentionally do NOT share the rule.
        # `filter_metadata_rows` answers "every frame attributable to this
        # pointing" (the archive's view of it) so it applies no
        # filter/exposure constraint; `plan_progress` counts per group, so a
        # light must match its own group's filter and exposure. A light on
        # the right token but the wrong filter counts in one and not the
        # other — pin it so a future unification is a deliberate choice.
        plan = _plan()
        ref = self._ref()
        stamp = ref.strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            _row(
                target="M31 _plan-abc123_",
                filter_name="R",
                duration="60.0",
                exposure_start=stamp,
            ),
        ]
        filtered = filter_metadata_rows(plan, rows, "light", now=ref)
        acquired = sum(
            g["acquired_count"] for g in plan_progress(plan, rows, now=ref)["light"]
        )
        self.assertEqual(len(filtered), 1)  # token matches: attributable
        self.assertEqual(acquired, 0)  # wrong filter: no group counts it


class PointingIndexTest(unittest.TestCase):
    """Effective plan ids and per-pointing progress isolation."""

    def test_effective_plan_id_shape_depends_on_pointing_count(self):
        """A lone pointing keeps the plan-level id; a mosaic gets -N suffixes."""
        # A lone pointing is not a pane: the id stays plan-level.
        single = _plan(plan_id="plan-abc123")
        self.assertEqual(single.effective_plan_id(1), "plan-abc123")
        # A mosaic appends the 1-based pane index.
        multi = _plan(
            plan_id="plan-abc123",
            pointings=[{"ra_hours": 0.71, "dec_deg": 41.27}] * 2,
        )
        self.assertEqual(multi.effective_plan_id(1), "plan-abc123-1")
        self.assertEqual(multi.effective_plan_id(2), "plan-abc123-2")

    def test_pointing_index_isolates_progress(self):
        """Each pointing's progress counts only its own pane token."""
        plan = _plan(
            plan_id="plan-abc123",
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ],
        )
        rows = [
            _row(target="M31 _plan-abc123-1_"),
            _row(target="M31 _plan-abc123-1_"),
            _row(target="M31 _plan-abc123-2_"),
        ]
        lights_p1 = plan_progress(plan, rows, pointing_index=1)["light"][0]
        lights_p2 = plan_progress(plan, rows, pointing_index=2)["light"][0]
        self.assertEqual(lights_p1["acquired_count"], 2)
        self.assertEqual(lights_p1["remaining_count"], 18)
        self.assertEqual(lights_p2["acquired_count"], 1)
        self.assertEqual(lights_p2["remaining_count"], 19)

    def test_out_of_range_pointing_index_excluded_via_filter(self):
        """Pointing indexes outside 1..N raise ValueError; 1 is valid."""
        plan = _plan(pointings=[{"ra_hours": 0.71, "dec_deg": 41.27}])
        with self.assertRaises(ValueError):
            from nina_planner.plan_utils import (
                check_pointing_index as _check_pointing_index,
            )

            _check_pointing_index(plan, 0)
        with self.assertRaises(ValueError):
            _check_pointing_index(plan, 2)
        # valid index 1 does not raise
        _check_pointing_index(plan, 1)

    def test_labeled_pointing_targets(self):
        """A lone labeled pointing still keeps plan-level ids and tokens."""
        plan = _plan(
            plan_id="plan-abc123",
            pointings=[{"label": "Pane 1", "ra_hours": 0.71, "dec_deg": 41.27}],
        )
        self.assertEqual(plan.pointings[0].label, "Pane 1")
        # A lone pointing is not a pane: its id/token stay plan-level.
        self.assertEqual(plan.effective_plan_id(1), "plan-abc123")


class PrivateHelperDefensivePathsTest(unittest.TestCase):
    """Defensive branches in the private helpers of progress.py."""

    def _plan(self, **overrides):
        data = {
            "plan_id": "plan-test123",
            "target": "M31",
            "pointings": [{"ra_hours": 0.71, "dec_deg": 41.27}],
            "light_frames": [
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            "flat_frames": [{"filter_name": "L", "total_count": 1}],
            "dark_frames": [{"exposure_time_seconds": 60.0, "total_count": 1}],
            "bias_frames": [{"total_count": 1}],
        }
        data.update(overrides)
        return ObservationPlan(**data)

    # ---- _exposure_matches ----

    def test_exposure_matches_returns_false_when_duration_empty(self):
        """An empty or missing duration never matches an exposure gate."""
        from nina_planner.progress import _exposure_matches

        self.assertFalse(_exposure_matches({"duration": ""}, 60.0))
        self.assertFalse(_exposure_matches({"duration": None}, 60.0))
        self.assertFalse(_exposure_matches({}, 60.0))

    def test_exposure_matches_returns_false_when_duration_invalid(self):
        """An unparseable duration string never matches an exposure gate."""
        from nina_planner.progress import _exposure_matches

        self.assertFalse(_exposure_matches({"duration": "abc"}, 60.0))
        self.assertFalse(_exposure_matches({"duration": "not a number"}, 60.0))

    # ---- _light_target_matches ----

    def test_light_target_matches_returns_false_when_file_path_empty(self):
        """An empty or blank file_path never matches a light target."""
        from nina_planner.progress import _light_target_matches

        plan = self._plan()
        self.assertFalse(_light_target_matches(plan, {}))
        self.assertFalse(_light_target_matches(plan, {"file_path": ""}))
        self.assertFalse(_light_target_matches(plan, {"file_path": "   "}))

    def test_light_target_matches_delimiter_blocks_cross_pointing_match(self):
        """The closing underscore stops pane 1's token matching pane 10's."""
        from nina_planner.progress import _light_target_matches

        # 10-pane mosaic: the closing underscore keeps "_plan-test123-1_"
        # from matching inside "_plan-test123-10_", and "_plan-test123-11_"
        # from matching "_plan-test123-1_". N.I.N.A. records exactly this
        # shape — it rewrites "[" and "]" to "_" — and the bracketed and
        # parenthesised spellings behave the same way (see the legacy test
        # below), so the delimiter argument holds for every accepted form.
        plan = self._plan(pointings=[{"ra_hours": 0.71, "dec_deg": 41.27}] * 10)
        row_p1 = {"file_path": r"C:\lights\M31 _plan-test123-1_\img001.fits"}
        row_p10 = {"file_path": r"C:\lights\M31 _plan-test123-10_\img001.fits"}
        row_p11 = {"file_path": r"C:\lights\M31 _plan-test123-11_\img001.fits"}
        row_p1_bracket = {"file_path": r"C:\lights\[plan-test123-1]\img001.fits"}
        row_p10_bracket = {"file_path": r"C:\lights\[plan-test123-10]\img001.fits"}
        self.assertTrue(_light_target_matches(plan, row_p1, pointing_index=1))
        self.assertFalse(_light_target_matches(plan, row_p10, pointing_index=1))
        self.assertTrue(_light_target_matches(plan, row_p10, pointing_index=10))
        self.assertFalse(_light_target_matches(plan, row_p1, pointing_index=10))
        self.assertFalse(_light_target_matches(plan, row_p11, pointing_index=1))
        self.assertFalse(_light_target_matches(plan, row_p11, pointing_index=11))
        self.assertTrue(_light_target_matches(plan, row_p1_bracket, pointing_index=1))
        self.assertFalse(_light_target_matches(plan, row_p10_bracket, pointing_index=1))

    def test_light_target_matches_single_pointing_token_and_legacy(self):
        """Bare and legacy tokens match for a single pointing, without leaks."""
        from nina_planner.progress import _light_target_matches

        # Single-pointing plan: the bare underscore token is primary, the
        # legacy shapes still count as acquired ("_base-1" stamped before the
        # bare form existed, "[base]" and "[base-1]" from the square-bracket
        # era before N.I.N.A.'s rewrite was matched, "(base)" from the
        # parenthesis era), and "_plan-test123_" never appears inside
        # "_plan-test123-2_".
        plan = self._plan()
        bare = {"file_path": r"C:\lights\M31 _plan-test123_\img001.fits"}
        legacy_underscore_per_pointing = {
            "file_path": r"C:\lights\M31 _plan-test123-1_\img001.fits"
        }
        legacy_bracket = {"file_path": r"C:\lights\[plan-test123]\img001.fits"}
        legacy_bracket_per_pointing = {
            "file_path": r"C:\lights\[plan-test123-1]\img001.fits"
        }
        legacy_paren = {"file_path": r"C:\lights\(plan-test123)\img001.fits"}
        legacy_paren_per_pointing = {
            "file_path": r"C:\lights\(plan-test123-1)\img001.fits"
        }
        other = {"file_path": r"C:\lights\M31 _plan-test123-2_\img001.fits"}
        other_bracket = {"file_path": r"C:\lights\[plan-test123-2]\img001.fits"}
        self.assertTrue(_light_target_matches(plan, bare, pointing_index=1))
        self.assertTrue(
            _light_target_matches(
                plan, legacy_underscore_per_pointing, pointing_index=1
            )
        )
        self.assertTrue(_light_target_matches(plan, legacy_bracket, pointing_index=1))
        self.assertTrue(
            _light_target_matches(plan, legacy_bracket_per_pointing, pointing_index=1)
        )
        self.assertTrue(_light_target_matches(plan, legacy_paren, pointing_index=1))
        self.assertTrue(
            _light_target_matches(plan, legacy_paren_per_pointing, pointing_index=1)
        )
        self.assertFalse(_light_target_matches(plan, other, pointing_index=1))
        self.assertFalse(_light_target_matches(plan, other_bracket, pointing_index=1))

    def test_audit_parser_stays_conservative_for_leading_punctuation(self):
        """The audit heuristic rejects leading punctuation the fingerprint keeps."""
        from nina_planner.imaging import _parsed_plan_tokens
        from nina_planner.progress import _path_plan_ids

        self.assertEqual(_path_plan_ids("_.foo_"), [])
        self.assertEqual(_parsed_plan_tokens("_.foo_"), (".foo",))

    # ---- _quality_accepted ----

    def test_quality_unparseable_metric_strings_return_false(self):
        """A parse quirk never invents a passing or failing reading."""
        from nina_planner.progress import _quality_accepted

        # A parse quirk must never invent a passing OR a failing reading.
        for args in (
            ({"hfr": "abc"}, 5.0, None),
            ({}, None, 10),
            ({"detected_stars": ""}, None, 10),
            ({"detected_stars": "abc"}, None, 10),
            ({"guiding_rms_arc_sec": "abc"}, None, None, 2.0),
            ({"hfr_st_dev": "abc"}, None, None, None, 1.0),
        ):
            with self.subTest(args=args):
                self.assertFalse(_quality_accepted(*args))
        self.assertTrue(_quality_accepted({"hfr_st_dev": "0.3"}, None, None, None, 1.0))

    def test_quality_hfr_zero_sentinel_rejected(self):
        """Zero HFR fails an active filter; a real measurement still passes."""
        from nina_planner.progress import _quality_accepted

        # NINA writes 0 for unmeasured ASCOM values in ImageMetaData.csv;
        # under an active filter a 0 HFR means "not measured" and must not pass.
        self.assertFalse(_quality_accepted({"hfr": 0}, 5.0, None))
        self.assertFalse(_quality_accepted({"hfr": 0.0}, 5.0, None))
        self.assertFalse(_quality_accepted({"hfr": "0"}, 5.0, None))
        self.assertFalse(_quality_accepted({"hfr": "0.0"}, 5.0, None))
        # A real measurement still passes.
        self.assertTrue(_quality_accepted({"hfr": 0.42}, 5.0, None))

    def test_quality_rms_zero_sentinel_rejected(self):
        """Zero guiding RMS fails an active limit; a real value passes."""
        from nina_planner.progress import _quality_accepted

        self.assertFalse(_quality_accepted({"guiding_rms_arc_sec": 0}, None, None, 2.0))
        self.assertFalse(
            _quality_accepted({"guiding_rms_arc_sec": "0.0"}, None, None, 2.0)
        )
        self.assertTrue(
            _quality_accepted({"guiding_rms_arc_sec": 0.7}, None, None, 2.0)
        )

    def test_quality_stars_zero_sentinel_rejected(self):
        """Zero detected stars fails even a star floor of zero."""
        from nina_planner.progress import _quality_accepted

        # 0 stars is the unmeasured sentinel, so it fails a star floor even
        # of 0: the shared star gate is fail-closed.
        self.assertFalse(_quality_accepted({"detected_stars": 0}, None, 0))
        self.assertTrue(_quality_accepted({"detected_stars": 1}, None, 0))

    def test_quality_zero_without_active_filter_still_accepted(self):
        """With no filter active, zero sentinels still count the frame."""
        from nina_planner.progress import _quality_accepted

        # No filter active: the sentinel question does not arise; the frame
        # counts, matching the pre-sentinel count-all behavior.
        self.assertTrue(_quality_accepted({"hfr": 0, "detected_stars": 0}, None, None))

    def test_quality_hfr_st_dev_invalid_string_returns_false(self):
        """An unparseable sigma fails the limit; a valid one passes it."""
        from nina_planner.progress import _quality_accepted

        # HFR sigma="abc" → float() raises ValueError → returns False, the
        # same non-junk read as a bad mean-HFR string: a parse quirk must
        # never invent a passing OR a failing reading.
        self.assertFalse(
            _quality_accepted({"hfr_st_dev": "abc"}, None, None, None, 1.0)
        )
        self.assertTrue(_quality_accepted({"hfr_st_dev": "0.3"}, None, None, None, 1.0))

    def test_junk_row_reads_plain_dict_frame_groups(self):
        """The junk check reads a group's exposure from plain dicts too."""
        from nina_planner.progress import is_junk_row

        # frame_group_constraints hands plain dicts on the audit path, so
        # is_junk_row must read a group's exposure either way — a group it
        # cannot read would silently yield floor=0.01 and call every frame
        # of the plan junk.
        plan = self._plan()
        plan.light_frames = [{"exposure_time_seconds": 60.0}]
        self.assertFalse(is_junk_row(plan, {"duration": "60.0"}, "light"))
        self.assertTrue(is_junk_row(plan, {"duration": "0.00003"}, "light"))
        # A group with no exposure still leaves the absolute floor in place.
        plan.light_frames = [{}]
        self.assertFalse(is_junk_row(plan, {"duration": "60.0"}, "light"))
        self.assertTrue(is_junk_row(plan, {"duration": "0.00003"}, "light"))

    # ---- _within_age ----

    def test_within_age_returns_true_when_max_age_days_none(self):
        """No max age means every timestamp is within the window."""
        from nina_planner.progress import _within_age

        self.assertTrue(
            _within_age(
                {"exposure_start_utc": "2026-09-22 10:00:00"},
                None,
                datetime(2026, 9, 22, 12, 0),
            )
        )

    def test_within_age_returns_true_when_session_start_none(self):
        """No session anchor means the age window is not enforced."""
        from nina_planner.progress import _within_age

        self.assertTrue(
            _within_age({"exposure_start_utc": "2026-09-22 10:00:00"}, 7, None)
        )

    def test_within_age_returns_false_when_time_string_invalid(self):
        """An invalid or missing timestamp never counts as within age."""
        from nina_planner.progress import _within_age

        ref = datetime(2026, 9, 22, 12, 0)
        self.assertFalse(_within_age({"exposure_start_utc": "garbage"}, 7, ref))
        self.assertFalse(_within_age({"exposure_start_utc": ""}, 7, ref))
        self.assertFalse(_within_age({"exposure_start_utc": None}, 7, ref))

    def test_within_age_counts_from_session_minus_window(self):
        """The age window is [session - window, session], bounds inclusive."""
        from nina_planner.progress import _within_age

        session = datetime(2026, 9, 22, 12, 0)
        # At or after session - window counts (inclusive)...
        self.assertTrue(
            _within_age({"exposure_start_utc": "2026-09-20 12:00:00"}, 2, session)
        )
        # ...earlier does not...
        self.assertFalse(
            _within_age({"exposure_start_utc": "2026-09-20 11:59:00"}, 2, session)
        )
        # ...the upper bound is inclusive too...
        self.assertTrue(
            _within_age({"exposure_start_utc": "2026-09-24 12:00:00"}, 2, session)
        )
        # ...and anything beyond it does not count.
        self.assertFalse(
            _within_age({"exposure_start_utc": "2026-09-24 12:01:00"}, 2, session)
        )
        self.assertFalse(
            _within_age({"exposure_start_utc": "2026-10-05 00:00:00"}, 2, session)
        )

    def test_within_age_ignores_local_column(self):
        """The naive local ExposureStart column is not a time fallback.

        A row carrying only it cannot be placed in the window: mixing it
        with UTC stamps would shift the frame by the offset.
        """
        from nina_planner.progress import _within_age

        session = datetime(2026, 9, 22, 12, 0)
        self.assertFalse(
            _within_age({"exposure_start": "2026-09-22 12:00:00"}, 7, session)
        )

    def test_within_age_converts_offset_to_utc(self):
        """An offset-bearing stamp is converted to UTC rather than stripped.

        The discriminating row's wall clock sits inside the window while
        its true UTC instant does not; stripping the offset would count it.
        """
        from nina_planner.progress import _within_age

        # Session 2026-09-22T12:00:00Z, 2-day window ->
        # [2026-09-20T12:00:00Z, 2026-09-24T12:00:00Z].
        session = datetime(2026, 9, 22, 12, 0)
        # Wall clock 13:00 is inside the window, but +08:00 makes the true
        # instant 05:00Z, before the lower bound.
        self.assertFalse(
            _within_age({"exposure_start_utc": "2026-09-20T13:00:00+08:00"}, 2, session)
        )
        # The same instant written in UTC lands on the lower bound exactly.
        self.assertTrue(
            _within_age({"exposure_start_utc": "2026-09-20T12:00:00Z"}, 2, session)
        )

    def test_within_age_converts_session_offset(self):
        """The session anchor's offset is converted to UTC as well.

        Both sides must be the same UTC instant: a 12:00:00-05:00 anchor is
        17:00:00Z, so a 12:00:00Z shot falls short of the lower bound.
        """
        from nina_planner.progress import _within_age

        # 12:00:00-05:00 is 17:00:00Z, so the lower bound is
        # 2026-09-20T17:00:00Z — a 12:00:00Z shot falls short of it.
        session = datetime.fromisoformat("2026-09-22T12:00:00-05:00")
        self.assertFalse(
            _within_age({"exposure_start_utc": "2026-09-20T12:00:00Z"}, 2, session)
        )
        # 17:00:00Z is exactly on the bound, so it counts.
        self.assertTrue(
            _within_age({"exposure_start_utc": "2026-09-20T17:00:00Z"}, 2, session)
        )

    # ---- filter_metadata_rows ----

    def test_filter_metadata_returns_empty_for_unknown_image_type(self):
        """An unknown image type filters to nothing, in any letter case."""
        from nina_planner.progress import filter_metadata_rows

        plan = self._plan()
        rows = [{"image_type": "LIGHT", "duration": "60.0", "filter_name": "L"}]
        self.assertEqual(filter_metadata_rows(plan, rows, "UNKNOWN"), [])
        # Case-insensitive: lowercase form of an unrecognized type.
        self.assertEqual(filter_metadata_rows(plan, rows, "unrecognized"), [])


class GroupVerdictTest(unittest.TestCase):
    """The completion rule exists ONCE: progress.group_verdict.

    ``get_plan_progress``, ``load_sequence``, and ``audit_plans`` each used
    to re-derive it (and a naive ``remaining_count == 0`` copy called a
    closed window "complete"), so these tests pin the shared rule itself.
    """

    def test_satisfied_group_is_complete_even_with_a_closed_window(self):
        """A fully acquired group stays complete even with a closed window."""
        # Acquired >= total means the frames exist; a closed window changes
        # nothing about that.
        item = {
            "acquired_count": 10,
            "total_count": 10,
            "remaining_count": 0,
            "window_open": False,
        }
        self.assertEqual(group_verdict(item), "complete")

    def test_remaining_zero_deficit_and_closed_window_is_expired(self):
        """Zero remaining plus a closed window with a deficit reads expired."""
        # THE trap: plan_progress zeroes remaining_count once the window
        # closes, so the acquisition answer reads 0 while the plan is 2
        # short — remaining alone would call this done.
        item = {
            "acquired_count": 8,
            "total_count": 10,
            "remaining_count": 0,
            "deficit_count": 2,
            "window_open": False,
        }
        self.assertEqual(group_verdict(item), "expired_with_deficit")

    def test_open_window_deficit_is_incomplete(self):
        """A deficit under an open window is merely incomplete."""
        item = {
            "acquired_count": 8,
            "total_count": 10,
            "remaining_count": 2,
            "window_open": True,
        }
        self.assertEqual(group_verdict(item), "incomplete")

    def test_light_item_without_window_never_expires(self):
        """A light deficit without a window is always incomplete, never expired."""
        # Light items carry no window_open at all: a light deficit is
        # always ordinary "shoot more".
        item = {"acquired_count": 3, "total_count": 20, "remaining_count": 17}
        self.assertEqual(group_verdict(item), "incomplete")

    def test_progress_verdict_precedence_and_vacuous_truth(self):
        """Expired outranks incomplete; no groups at all is vacuously complete."""
        ok = {"acquired_count": 20, "total_count": 20, "remaining_count": 0}
        short = {
            "acquired_count": 1,
            "total_count": 20,
            "remaining_count": 19,
            "window_open": True,
        }
        expired = {
            "acquired_count": 1,
            "total_count": 20,
            "remaining_count": 0,
            "deficit_count": 19,
            "window_open": False,
        }
        verdict = progress_verdict({"dark": [ok], "flat": [ok]})
        self.assertEqual(verdict["status"], "complete")
        self.assertTrue(verdict["complete"])

        verdict = progress_verdict({"dark": [ok], "flat": [short]})
        self.assertEqual(verdict["status"], "incomplete")
        self.assertFalse(verdict["complete"])

        # expired outranks incomplete: the two need opposite fixes.
        verdict = progress_verdict({"dark": [expired], "flat": [short]})
        self.assertEqual(verdict["status"], "expired_with_deficit")
        self.assertTrue(verdict["expired_with_deficit"])
        self.assertFalse(verdict["complete"])

        # No groups at all is vacuously complete.
        self.assertEqual(
            progress_verdict({"light": [], "dark": []})["status"], "complete"
        )

    def test_expired_window_rolls_up_from_real_plan_progress(self):
        """A closed-window deficit from real plan_progress rolls up to expired."""
        # Integrated: the verdict must come out of the REAL plan_progress
        # output for a session whose window has closed with darks missing.
        plan = _plan()  # asks 10 darks at 60s; window default is well < 30d
        old = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [_row(exposure_start=old)]  # attributed light, 30 days ago
        progress = plan_progress(plan, rows)
        dark = progress["dark"][0]
        self.assertEqual(dark["remaining_count"], 0)  # acquisition answer
        self.assertFalse(dark["window_open"])  # window closed
        self.assertEqual(group_verdict(dark), "expired_with_deficit")
        # Rolled up over all four types (the light is merely incomplete,
        # which expired outranks).
        verdict = progress_verdict(progress)
        self.assertEqual(verdict["status"], "expired_with_deficit")


class FirstFitCreditTest(unittest.TestCase):
    """Each frame is credited toward at most ONE group of its type.

    Before first-fit credit, overlapping groups counted the same rows
    twice: a plan with duplicate groups read complete at half its ask.
    """

    def test_duplicate_light_groups_do_not_double_count(self):
        """Duplicate light groups claim each frame once, never twice."""
        plan = _plan(
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 20},
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 20},
            ]
        )
        rows = [_row(target="M31 _plan-abc123_") for _ in range(20)]
        progress = plan_progress(plan, rows)
        first, second = progress["light"]
        self.assertEqual(first["acquired_count"], 20)
        # The 20 frames are ALL claimed by group 1; group 2 still wants 20.
        self.assertEqual(second["acquired_count"], 0)
        self.assertEqual(second["remaining_count"], 20)
        # Sum of remaining == total (40) - unique frames (20).
        self.assertEqual(sum(g["remaining_count"] for g in progress["light"]), 20)
        self.assertEqual(progress_verdict(progress)["status"], "incomplete")
        # Remaining mode rebuild keeps the unsatisfied group.
        rebuilt = plan_with_remaining(plan, progress)
        self.assertEqual(len(rebuilt.light_frames), 1)
        self.assertEqual(rebuilt.light_frames[0].total_count, 20)

    def test_same_filter_flat_groups_share_one_pool(self):
        """Overlapping flat groups share one pool instead of double-counting."""
        # Flat matching deliberately ignores exposure, so two flat groups
        # on one filter overlap completely: 15 LP flats must not read 30.
        plan = _plan(
            flat_frames=[
                {"filter_name": "LP", "total_count": 10},
                {"filter_name": "LP", "total_count": 10},
            ]
        )
        rows = _rows(
            15,
            image_type="FLAT",
            filter_name="LP",
            duration="5.0",
            target="Calibration pool",
        )
        progress = plan_progress(plan, rows)
        first, second = progress["flat"]
        # Group 1 sees all 15 (claiming 10 — its ask); group 2 sees the
        # other 5. Single-group reads are unaffected (see the surplus
        # tests above).
        self.assertEqual(first["acquired_count"], 15)
        self.assertEqual(first["remaining_count"], 0)
        self.assertEqual(second["acquired_count"], 5)
        self.assertEqual(second["remaining_count"], 5)
        # Truth: 15 frames exist, 20 wanted → short 5 (was 15+15 "acquired"
        # and complete before).
        self.assertEqual(sum(g["remaining_count"] for g in progress["flat"]), 5)

    def test_bias_groups_split_a_short_pool(self):
        """A short bias pool is split first-fit across the two groups."""
        # Two bias groups ask 10 + 10; 15 frames exist. The old counting
        # credited all 15 to BOTH groups (complete at 15/20).
        plan = _plan(bias_frames=[{"total_count": 10}, {"total_count": 10}])
        rows = _rows(15, image_type="BIAS", target="Calibration pool")
        progress = plan_progress(plan, rows)
        first, second = progress["bias"]
        self.assertEqual(first["acquired_count"], 15)
        self.assertEqual(first["remaining_count"], 0)
        self.assertEqual(second["acquired_count"], 5)
        self.assertEqual(second["remaining_count"], 5)
        self.assertEqual(sum(g["remaining_count"] for g in progress["bias"]), 5)

    def test_distinct_constraint_groups_are_untouched(self):
        """First-fit changes nothing for groups with disjoint constraints."""
        # The normal case: groups with disjoint constraints each see all
        # their own rows — first-fit changes nothing.
        plan = _plan(
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 2},
                {"filter_name": "R", "exposure_time_seconds": 120.0, "total_count": 2},
            ]
        )
        rows = [
            _row(),  # LP 60s
            _row(),  # LP 60s
            _row(filter_name="R", duration="120.0"),  # R 120s
        ]
        progress = plan_progress(plan, rows)
        first, second = progress["light"]
        self.assertEqual(first["acquired_count"], 2)
        self.assertEqual(first["remaining_count"], 0)
        self.assertEqual(second["acquired_count"], 1)
        self.assertEqual(second["remaining_count"], 1)

    def test_calibration_source_counts_follow_matching_and_first_fit(self):
        """Source counts mirror valid matched rows and first-fit group claims."""
        plan = _plan(
            calibration_window_days=1,
            flat_frames=[
                {"filter_name": "LP", "total_count": 2},
                {"filter_name": "LP", "total_count": 2},
            ],
        )
        session = datetime(2026, 9, 1, 22, 0, 0)
        stamp = session.strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [
            _row(
                image_type="LIGHT",
                target="M31 _plan-abc123_",
                exposure_start=stamp,
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                target="M31 _plan-abc123_",
                exposure_start=stamp,
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                target="Other _plan-999999_",
                exposure_start=stamp,
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                target="Shared calibration pool",
                exposure_start=stamp,
            ),
            # These rows fail matching and must not leak into source counts.
            _row(
                image_type="FLAT",
                filter_name="SII",
                target="Other _plan-999999_",
                exposure_start=stamp,
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                target="Other _plan-999999_",
                exposure_start=(session - timedelta(days=3)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            ),
            _row(
                image_type="FLAT",
                filter_name="LP",
                target=None,
                exposure_start=stamp,
            ),
        ]
        progress = plan_progress(plan, rows, now=session)
        counts = _calibration_source_counts(plan, rows, "flat", now=session)

        self.assertEqual(
            [group["acquired_count"] for group in progress["flat"]], [3, 1]
        )
        self.assertEqual(
            counts,
            [
                {
                    "own_token_acquired": 1,
                    "shared_pool_acquired": 1,
                    "unknown_source_acquired": 1,
                },
                {
                    "own_token_acquired": 0,
                    "shared_pool_acquired": 0,
                    "unknown_source_acquired": 1,
                },
            ],
        )
        self.assertEqual(
            [sum(group.values()) for group in counts],
            [group["acquired_count"] for group in progress["flat"]],
        )


class AllocateGroupRowsTest(unittest.TestCase):
    """The shared first-fit allocator, including the completion prefer hook."""

    def test_prefer_orders_in_window_first(self):
        """In-window rows are sorted ahead before the group claims its total."""
        from nina_planner.progress import _within_age, allocate_group_rows

        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}])
        anchor = datetime(2026, 9, 20, 21, 0, 0)
        stamp = "%Y-%m-%dT%H:%M:%SZ"
        rows = [
            _row(
                image_type="DARK",
                filter_name=None,
                target="Calibration pool",
                file_path="/tmp/pool/old-dark.fits",
                exposure_start=(anchor + timedelta(days=30)).strftime(stamp),
            ),
            _row(
                image_type="DARK",
                filter_name=None,
                target="Calibration pool",
                file_path="/tmp/pool/new-dark.fits",
                exposure_start=(anchor + timedelta(days=1)).strftime(stamp),
            ),
        ]

        # max_age_days=None keeps both frames matched (completion's usage);
        # prefer alone decides which one is claimed first.
        groups = allocate_group_rows(
            plan,
            rows,
            "DARK",
            max_age_days=None,
            session_start=None,
            prefer=lambda row: _within_age(row, 7, anchor),
        )

        self.assertEqual(
            [row["file_path"] for row in groups[0]],
            ["/tmp/pool/new-dark.fits", "/tmp/pool/old-dark.fits"],
        )

    def test_prefer_none_preserves_claim_order(self):
        """Without prefer, matches stay in input order exactly as before."""
        from nina_planner.progress import allocate_group_rows

        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}])
        anchor = datetime(2026, 9, 20, 21, 0, 0)
        stamp = "%Y-%m-%dT%H:%M:%SZ"
        rows = [
            _row(
                image_type="DARK",
                filter_name=None,
                target="Calibration pool",
                file_path="/tmp/pool/first-dark.fits",
                exposure_start=anchor.strftime(stamp),
            ),
            _row(
                image_type="DARK",
                filter_name=None,
                target="Calibration pool",
                file_path="/tmp/pool/second-dark.fits",
                exposure_start=anchor.strftime(stamp),
            ),
        ]

        groups = allocate_group_rows(
            plan, rows, "DARK", max_age_days=7, session_start=anchor
        )

        self.assertEqual(
            [row["file_path"] for row in groups[0]],
            ["/tmp/pool/first-dark.fits", "/tmp/pool/second-dark.fits"],
        )

    def test_surplus_flows_to_later_group(self):
        """Rows beyond one group's total stay unclaimed for later groups."""
        from nina_planner.progress import allocate_group_rows

        plan = _plan(
            flat_frames=[
                {"filter_name": "LP", "total_count": 1},
                {"filter_name": "LP", "total_count": 1},
            ]
        )
        anchor = datetime(2026, 9, 20, 21, 0, 0)
        stamp = "%Y-%m-%dT%H:%M:%SZ"
        rows = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                target="Calibration pool",
                file_path=f"/tmp/pool/flat-{index}.fits",
                exposure_start=anchor.strftime(stamp),
            )
            for index in range(3)
        ]

        first, second = allocate_group_rows(
            plan, rows, "FLAT", max_age_days=7, session_start=anchor
        )

        # Group 1 sees all three but claims only its total; group 2 sees the
        # two it did not claim, so the surplus still satisfies the ask.
        self.assertEqual(
            [row["file_path"] for row in first],
            [f"/tmp/pool/flat-{index}.fits" for index in range(3)],
        )
        self.assertEqual(
            [row["file_path"] for row in second],
            [f"/tmp/pool/flat-{index}.fits" for index in range(1, 3)],
        )


if __name__ == "__main__":
    unittest.main()
