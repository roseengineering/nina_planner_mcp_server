"""Tests for archive-done completion: lights plus age-independent calibration."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from conftest import make_metadata_row as _row

from nina_planner.completion import credited_calibration_rows, plan_done
from nina_planner.models.plan import ObservationPlan

_SESSION = datetime(2026, 9, 20, 21, 0, 0)
_STAMP = "%Y-%m-%dT%H:%M:%SZ"
_TOKEN = "M31 _plan-abc123_"


def _now(days: int = 1) -> datetime:
    """An aware-UTC reference clock some days after the session."""
    return (_SESSION + timedelta(days=days)).replace(tzinfo=UTC)


def _plan(**overrides):
    data = {
        "plan_id": "plan-abc123",
        "target": "M31",
        "pointings": [{"ra_hours": 0.71, "dec_deg": 41.27, "label": "M31 core"}],
        "calibration_window_days": 7,
        "light_frames": [
            {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 2}
        ],
        "flat_frames": [{"filter_name": "LP", "total_count": 2}],
        "dark_frames": [{"exposure_time_seconds": 60.0, "total_count": 2}],
        "bias_frames": [{"total_count": 2}],
    }
    data.update(overrides)
    return ObservationPlan(**data)


def _lights(
    count: int,
    *,
    token: str = _TOKEN,
    session: datetime = _SESSION,
    start: int = 0,
):
    """Distinct light captures attributed to ``token``."""
    return [
        _row(
            target=token,
            exposure_start=(session + timedelta(minutes=index)).strftime(_STAMP),
        )
        for index in range(start, start + count)
    ]


def _calibration(count: int, image_type: str, *, at: datetime = _SESSION):
    """Distinct calibration captures of one type, timestamped at ``at``."""
    return [
        _row(
            image_type=image_type,
            target="Calibration pool",
            exposure_start=(at + timedelta(minutes=index)).strftime(_STAMP),
        )
        for index in range(count)
    ]


def _complete_calibration(*, at: datetime = _SESSION):
    return [
        *_calibration(2, "FLAT", at=at),
        *_calibration(2, "DARK", at=at),
        *_calibration(2, "BIAS", at=at),
    ]


class PlanDoneLightsTest(unittest.TestCase):
    """Lights decide ``lights_complete``; calibration never gates them."""

    def test_lights_complete_with_shared_pool_calibration_is_done(self):
        """A complete plan is done when calibration lives under another token."""
        plan = _plan()
        rows = [
            *_lights(2),
            *_calibration(2, "FLAT"),
            *_calibration(2, "DARK"),
            *_calibration(2, "BIAS"),
        ]
        for row in rows[2:]:
            row["file_path"] = row["file_path"].replace(
                "Calibration pool", "Other _plan-shared999_"
            )

        report = plan_done(plan, rows, now=_now())

        self.assertTrue(report.done)
        self.assertTrue(report.lights_complete)
        self.assertTrue(report.calibration_complete)
        self.assertFalse(report.never_shot)
        for group in report.calibration:
            with self.subTest(frame_type=group.frame_type):
                self.assertEqual(group.acquired, 2)
                self.assertEqual(group.own_token_acquired, 0)
                self.assertEqual(group.shared_pool_acquired, 2)

    def test_missing_light_group_is_not_done(self):
        """One short light group leaves ``lights_complete`` false."""
        plan = _plan(
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 2},
                {"filter_name": "R", "exposure_time_seconds": 60.0, "total_count": 2},
            ]
        )
        rows = [*_lights(2), *_complete_calibration()]

        report = plan_done(plan, rows, now=_now())

        self.assertFalse(report.done)
        self.assertFalse(report.lights_complete)
        self.assertFalse(report.never_shot)
        self.assertEqual(report.pointings[0].light_groups[1].acquired, 0)

    def test_surplus_lights_are_done(self):
        """More lights than requested still satisfy the group."""
        plan = _plan()
        rows = [*_lights(4), *_complete_calibration()]

        report = plan_done(plan, rows, now=_now())

        self.assertTrue(report.done)
        self.assertEqual(report.pointings[0].light_groups[0].acquired, 4)
        self.assertEqual(report.pointings[0].light_groups[0].deficit, 0)

    def test_degenerate_lights_still_count_for_acquisition(self):
        """Junk-duration lights are never excluded from the acquisition count."""
        from nina_planner.progress import is_junk_row

        plan = _plan(
            light_frames=[
                {
                    "filter_name": "LP",
                    "exposure_time_seconds": 0.06,
                    "total_count": 2,
                }
            ]
        )
        degenerate = [
            _row(
                target=_TOKEN,
                duration="0.02",
                exposure_start=_SESSION.strftime(_STAMP),
            )
            for _ in range(2)
        ]
        self.assertTrue(all(is_junk_row(plan, row, "light") for row in degenerate))

        report = plan_done(plan, [*degenerate, *_complete_calibration()], now=_now())

        self.assertTrue(report.done)
        self.assertTrue(report.lights_complete)
        self.assertEqual(report.pointings[0].light_groups[0].acquired, 2)

    def test_never_shot_reports_never_shot_not_done(self):
        """No attributed lights is never shot — and never done."""
        plan = _plan()
        rows = _complete_calibration()

        report = plan_done(plan, rows, now=_SESSION)

        self.assertTrue(report.never_shot)
        self.assertFalse(report.done)
        self.assertFalse(report.lights_complete)
        self.assertTrue(report.pointings[0].never_shot)

    def test_deficits_lists_only_incomplete_groups(self):
        """``deficits()`` returns only groups whose verdict is not complete."""
        plan = _plan(
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 2},
                {"filter_name": "R", "exposure_time_seconds": 60.0, "total_count": 2},
            ]
        )
        rows = [*_lights(2), *_complete_calibration()]

        incomplete = plan_done(plan, rows, now=_now())
        deficits = incomplete.deficits()
        self.assertEqual(len(deficits), 1)
        self.assertEqual(deficits[0].frame_type, "light")
        self.assertEqual(deficits[0].acquired, 0)

        complete = plan_done(
            _plan(), [*_lights(2), *_complete_calibration()], now=_now()
        )
        self.assertEqual(complete.deficits(), [])

    def test_never_shot_plan_credits_no_calibration(self):
        """A never-shot plan claims neither credit nor credited rows."""
        plan = _plan()
        rows = _complete_calibration()

        report = plan_done(plan, rows, now=_now())

        self.assertTrue(report.never_shot)
        self.assertFalse(report.done)
        self.assertFalse(report.calibration_complete)
        self.assertEqual(len(report.calibration), 3)
        for group in report.calibration:
            with self.subTest(frame_type=group.frame_type):
                self.assertEqual(group.acquired, 0)
                self.assertEqual(group.deficit, group.expected)
                self.assertEqual(group.verdict, "incomplete")
                self.assertEqual(group.credited, [])
                self.assertEqual(group.in_window_acquired, 0)
                self.assertEqual(group.out_of_window_acquired, 0)
                self.assertEqual(group.own_token_acquired, 0)
                self.assertEqual(group.shared_pool_acquired, 0)
                self.assertEqual(group.unknown_source_acquired, 0)
        self.assertEqual(report.credited, {"flat": [], "dark": [], "bias": []})
        for image_type in ("flat", "dark", "bias"):
            self.assertEqual(report.counts()[image_type]["acquired"], 0)

    def test_never_shot_deficits_list_only_lights(self):
        """A never-shot plan's calibration groups are not reported deficits."""
        report = plan_done(_plan(), [], now=_SESSION)

        self.assertTrue(report.never_shot)
        deficits = report.deficits()
        self.assertTrue(deficits)
        self.assertTrue(all(group.frame_type == "light" for group in deficits))


class CalibrationAgeCompletionTest(unittest.TestCase):
    """Calibration age changes preference and warnings, never eligibility."""

    def test_out_of_window_calibration_counts_toward_done(self):
        """Frames outside every window still satisfy the plan-level groups."""
        plan = _plan()
        late = _SESSION + timedelta(days=30)
        rows = [*_lights(2), *_complete_calibration(at=late)]

        report = plan_done(plan, rows, now=_now(days=31))

        self.assertTrue(report.done)
        self.assertTrue(report.calibration_complete)
        for group in report.calibration:
            with self.subTest(frame_type=group.frame_type):
                self.assertEqual(group.acquired, 2)
                self.assertEqual(group.in_window_acquired, 0)
                self.assertEqual(group.out_of_window_acquired, 2)
        self.assertTrue(report.window.calibration_expired)
        self.assertEqual(report.window.out_of_window_credited, 6)
        self.assertFalse(report.window.expired_with_deficit)

    def test_in_window_frames_are_preferred_over_out_of_window(self):
        """An out-of-window surplus never displaces a fresh frame."""
        plan = _plan()
        stale_at = _SESSION + timedelta(days=30)
        fresh_at = _SESSION + timedelta(days=1)
        stale = [
            _row(
                image_type="DARK",
                filter_name=None,
                target="Calibration pool",
                file_path=f"/pool/stale-dark-{index}.fits",
                exposure_start=(stale_at + timedelta(minutes=index)).strftime(_STAMP),
            )
            for index in range(2)
        ]
        fresh = [
            _row(
                image_type="DARK",
                filter_name=None,
                target="Calibration pool",
                file_path=f"/pool/fresh-dark-{index}.fits",
                exposure_start=(fresh_at + timedelta(minutes=index)).strftime(_STAMP),
            )
            for index in range(2)
        ]
        rows = [
            *_lights(2),
            *stale,
            *fresh,
            *_calibration(2, "FLAT", at=fresh_at),
            *_calibration(2, "BIAS", at=fresh_at),
        ]

        report = plan_done(plan, rows, now=_now(days=1))

        dark = next(g for g in report.calibration if g.frame_type == "dark")
        self.assertEqual(dark.acquired, 2)
        self.assertEqual(dark.in_window_acquired, 2)
        self.assertEqual(dark.out_of_window_acquired, 0)
        self.assertEqual(
            {row["file_path"] for row in report.credited["dark"]},
            {f"/pool/fresh-dark-{index}.fits" for index in range(2)},
        )
        self.assertFalse(report.window.calibration_expired)

    def test_missing_timestamp_never_credits(self):
        """A calibration row with no ExposureStartUTC can never satisfy a group."""
        plan = _plan()
        biases = _calibration(2, "BIAS")
        del biases[1]["exposure_start_utc"]
        rows = [
            *_lights(2),
            *_calibration(2, "FLAT"),
            *_calibration(2, "DARK"),
            *biases,
        ]

        report = plan_done(plan, rows, now=_now())

        bias = next(g for g in report.calibration if g.frame_type == "bias")
        self.assertEqual(bias.acquired, 1)
        self.assertEqual(len(report.credited["bias"]), 1)
        self.assertFalse(report.done)
        self.assertFalse(report.calibration_complete)

    def test_dark_credit_requires_the_attributed_lights_reference(self):
        """Only matching dark settings count toward archive completion."""
        plan = _plan()
        lights = _lights(2)
        for row in lights:
            row.update(
                gain="100",
                offset="20",
                binning="1x1",
                camera_target_temp="-10",
            )
        matching = _row(
            image_type="DARK",
            target="Calibration pool",
            duration="60.0",
            file_path="/pool/matching-dark.fits",
        )
        matching.update(
            gain="100",
            offset="20",
            binning="1X1",
            camera_temp="-10.5",
        )
        mismatched = _row(
            image_type="DARK",
            target="Calibration pool",
            duration="60.0",
            file_path="/pool/mismatched-dark.fits",
        )
        mismatched.update(
            gain="200",
            offset="20",
            binning="1x1",
            camera_temp="-10",
        )
        rows = [
            *lights,
            *_calibration(2, "FLAT"),
            matching,
            mismatched,
            *_calibration(2, "BIAS"),
        ]

        report = plan_done(plan, rows, now=_now())

        dark = next(group for group in report.calibration if group.frame_type == "dark")
        self.assertEqual(dark.acquired, 1)
        self.assertEqual(
            [row["file_path"] for row in report.credited["dark"]],
            ["/pool/matching-dark.fits"],
        )
        self.assertEqual(report.calibration[1].reference["gains"], [100])
        diagnostic_dark = next(
            group
            for group in report.pointings[0].calibration_diagnostic_groups
            if group.frame_type == "dark"
        )
        self.assertEqual(diagnostic_dark.reference["gains"], [100])
        self.assertFalse(report.done)

    def test_out_of_window_dark_still_credits_when_reference_matches(self):
        """Settings matching does not age-gate archive calibration credit."""
        plan = _plan()
        lights = _lights(2)
        for row in lights:
            row.update(gain="100", offset="20", binning="1x1")
        late = _SESSION + timedelta(days=30)
        dark = _row(
            image_type="DARK",
            target="Calibration pool",
            duration="60.0",
            file_path="/pool/late-dark.fits",
            exposure_start=(late).strftime(_STAMP),
        )
        dark.update(gain="100", offset="20", binning="1x1")
        rows = [
            *lights,
            *_calibration(2, "FLAT", at=late),
            dark,
            *_calibration(2, "BIAS", at=late),
        ]

        report = plan_done(plan, rows, now=_now(days=31))

        dark_group = next(
            group for group in report.calibration if group.frame_type == "dark"
        )
        self.assertEqual(dark_group.acquired, 1)
        self.assertEqual(dark_group.out_of_window_acquired, 1)

    def test_timestamp_less_light_contributes_dark_reference(self):
        """A timestamp-less light still constrains age-independent dark credit."""
        plan = _plan(
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 2}
            ],
            flat_frames=[{"filter_name": "LP", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        lights = _lights(2)
        lights[1].pop("exposure_start_utc")
        lights[1].update(
            gain="100",
            offset="20",
            binning="1x1",
            camera_temp="-12.0",
            camera_target_temp="-10.0",
        )
        late = _SESSION + timedelta(days=30)
        mismatched = _row(
            image_type="DARK",
            target="Calibration pool",
            duration="60.0",
            file_path="/pool/mismatched-dark.fits",
            exposure_start=(late + timedelta(minutes=1)).strftime(_STAMP),
        )
        mismatched.update(
            gain="200",
            offset="20",
            binning="1x1",
            camera_temp="-12.0",
        )
        matching = _row(
            image_type="DARK",
            target="Calibration pool",
            duration="60.0",
            file_path="/pool/matching-dark.fits",
            exposure_start=late.strftime(_STAMP),
        )
        matching.update(
            gain="100",
            offset="20",
            binning="1X1",
            camera_temp="-12.5",
        )
        rows = [
            *lights,
            mismatched,
            matching,
            *_calibration(1, "FLAT"),
            *_calibration(1, "BIAS"),
        ]

        report = plan_done(plan, rows, now=_now(days=31))

        dark = next(group for group in report.calibration if group.frame_type == "dark")
        self.assertEqual(dark.acquired, 1)
        self.assertEqual(dark.out_of_window_acquired, 1)
        self.assertEqual(
            [row["file_path"] for row in report.credited["dark"]],
            ["/pool/matching-dark.fits"],
        )
        self.assertEqual(dark.reference["gains"], [100])
        self.assertEqual(dark.reference["offsets"], [20])
        self.assertEqual(dark.reference["binnings"], ["1x1"])
        self.assertEqual(dark.reference["temperatures"], [-12.0])
        self.assertTrue(report.done)

    def test_window_report_marks_calibration_expired(self):
        """A done plan leaning on old frames reports the expired window."""
        plan = _plan()
        late = _SESSION + timedelta(days=30)
        rows = [*_lights(2), *_complete_calibration(at=late)]

        report = plan_done(plan, rows, now=_now(days=31))

        self.assertTrue(report.window.calibration_expired)
        self.assertEqual(report.window.out_of_window_credited, 6)
        self.assertFalse(report.window.any_open)
        self.assertEqual(len(report.window.anchors), 1)
        self.assertEqual(report.window.anchors[0]["pointing_index"], 1)
        self.assertFalse(report.window.anchors[0]["open"])
        self.assertIsNotNone(
            datetime.fromisoformat(report.window.anchors[0]["anchor"]).tzinfo
        )


class MosaicCompletionTest(unittest.TestCase):
    """Calibration is plan-level: any pane anchor can hold it in-window."""

    def _mosaic(self):
        return _plan(
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27, "label": "West"},
                {"ra_hours": 0.72, "dec_deg": 41.28, "label": "East"},
            ],
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "LP", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )

    def test_calibration_is_plan_level_across_anchors(self):
        """Pane 2's later anchor cannot block calibration matching pane 1."""
        plan = self._mosaic()
        pane2_session = _SESSION + timedelta(days=30)
        calibration_at = _SESSION + timedelta(days=1)
        rows = [
            *_lights(1, token="M31 _plan-abc123-1_", session=_SESSION),
            *_lights(1, token="M31 _plan-abc123-2_", session=pane2_session),
            *_calibration(1, "FLAT", at=calibration_at),
            *_calibration(1, "DARK", at=calibration_at),
            *_calibration(1, "BIAS", at=calibration_at),
        ]

        report = plan_done(plan, rows, now=_now(days=31))

        self.assertTrue(report.done)
        self.assertTrue(report.lights_complete)
        self.assertTrue(report.calibration_complete)
        self.assertFalse(report.pointings[0].window_open)
        self.assertTrue(report.pointings[1].window_open)
        for group in report.calibration:
            self.assertEqual(group.in_window_acquired, 1)
            self.assertEqual(group.out_of_window_acquired, 0)

    def test_one_unshot_pane_makes_plan_not_done(self):
        """An unshot pane is never shot itself, but lights stay incomplete."""
        plan = self._mosaic()
        rows = [
            *_lights(1, token="M31 _plan-abc123-1_"),
            *_calibration(1, "FLAT"),
            *_calibration(1, "DARK"),
            *_calibration(1, "BIAS"),
        ]

        report = plan_done(plan, rows, now=_now())

        self.assertFalse(report.done)
        self.assertFalse(report.lights_complete)
        self.assertFalse(report.never_shot)
        self.assertFalse(report.pointings[0].never_shot)
        self.assertTrue(report.pointings[1].never_shot)

    def test_one_open_pane_with_deficit_is_not_expired(self):
        """A still-open pane means the deficit is not an expired one."""
        plan = self._mosaic()
        old = _SESSION - timedelta(days=30)
        rows = [
            *_lights(1, token="M31 _plan-abc123-1_", session=_SESSION),
            *_lights(1, token="M31 _plan-abc123-2_", session=old),
        ]

        report = plan_done(plan, rows, now=_now())

        self.assertTrue(report.window.any_open)
        self.assertFalse(report.window.expired_with_deficit)
        self.assertFalse(report.calibration_complete)
        self.assertFalse(report.done)
        self.assertTrue(report.pointings[0].window_open)
        self.assertFalse(report.pointings[1].window_open)

    def test_plan_level_window_end_is_latest_anchor(self):
        """Plan-level calibration reports the latest anchor's window end."""
        plan = self._mosaic()
        later = _SESSION + timedelta(days=30)
        rows = [
            *_lights(1, token="M31 _plan-abc123-1_", session=_SESSION),
            *_lights(1, token="M31 _plan-abc123-2_", session=later),
        ]

        report = plan_done(plan, rows, now=_now())

        earliest, latest = report.window.anchors
        self.assertNotEqual(earliest["window_end"], latest["window_end"])
        self.assertEqual(report.calibration[0].window_end, latest["window_end"])
        self.assertEqual(
            report.calibration[0].window_end, report.calibration[-1].window_end
        )

    def test_plan_level_window_end_uses_max_anchor_not_last_pointing(self):
        """The newest pane wins even when the last pointing is the older one."""
        plan = self._mosaic()
        newer = _SESSION + timedelta(days=30)
        rows = [
            *_lights(1, token="M31 _plan-abc123-1_", session=newer),
            *_lights(1, token="M31 _plan-abc123-2_", session=_SESSION),
        ]

        report = plan_done(plan, rows, now=_now())

        newest, older = report.window.anchors
        self.assertGreater(newest["window_end"], older["window_end"])
        # Plan-level groups use the max anchor, not the last pointing's.
        self.assertEqual(report.calibration[0].window_end, newest["window_end"])
        self.assertNotEqual(report.calibration[0].window_end, older["window_end"])


class CreditAllocationTest(unittest.TestCase):
    """First-fit calibration claims, deduplicated by canonical identity."""

    def test_credited_rows_are_unique_by_canonical_identity(self):
        """Duplicate metadata for one source cannot satisfy two frames."""
        plan = _plan(dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}])
        first = _row(
            image_type="DARK",
            filter_name=None,
            target="Calibration pool",
            file_path="/tmp/pool/shared-dark.fits",
            exposure_start=_SESSION.strftime(_STAMP),
        )
        alias = {**first, "file_path": "/tmp/pool/./shared-dark.fits"}
        rows = [
            *_lights(2),
            *_calibration(2, "FLAT"),
            first,
            alias,
            *_calibration(2, "BIAS"),
        ]

        report = plan_done(plan, rows, now=_now())

        dark = next(g for g in report.calibration if g.frame_type == "dark")
        self.assertEqual(dark.acquired, 1)
        self.assertEqual(len(report.credited["dark"]), 1)
        self.assertFalse(report.done)

    def test_surplus_in_window_feeds_later_group(self):
        """In-window surplus not claimed by group 1 is available to group 2."""
        plan = _plan(
            light_frames=[
                {"filter_name": "LP", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[
                {"filter_name": "LP", "total_count": 1},
                {"filter_name": "LP", "total_count": 1},
            ],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        flats = [
            _row(
                image_type="FLAT",
                filter_name="LP",
                target="Calibration pool",
                file_path=f"/pool/flat-{index}.fits",
                exposure_start=(_SESSION + timedelta(minutes=index)).strftime(_STAMP),
            )
            for index in range(3)
        ]
        rows = [
            *_lights(1),
            *flats,
            *_calibration(1, "DARK"),
            *_calibration(1, "BIAS"),
        ]

        report = plan_done(plan, rows, now=_now())

        flat_groups = [g for g in report.calibration if g.frame_type == "flat"]
        self.assertEqual([group.acquired for group in flat_groups], [1, 1])
        self.assertTrue(report.done)
        self.assertEqual(len(report.credited["flat"]), 2)

    def test_credited_calibration_rows_match_counts(self):
        """The wrapper returns exactly the rows the counts describe."""
        plan = _plan()
        rows = [*_lights(2), *_complete_calibration()]
        now = _now()

        report = plan_done(plan, rows, now=now)
        credited = credited_calibration_rows(plan, rows, now=now)

        self.assertEqual(credited, report.credited)
        for image_type in ("flat", "dark", "bias"):
            with self.subTest(image_type=image_type):
                self.assertEqual(
                    len(credited[image_type]),
                    report.counts()[image_type]["acquired"],
                )
                paths = [row["file_path"] for row in credited[image_type]]
                self.assertEqual(paths, sorted(paths))


class CountsContractTest(unittest.TestCase):
    """``counts()`` exposes a copy, not the report's mutable internals."""

    def test_counts_returns_a_copy(self):
        """Filling ``archived`` in a returned dict must not touch the report."""
        report = plan_done(_plan(), [*_lights(2), *_complete_calibration()], now=_now())

        counts = report.counts()
        counts["light"]["archived"] = 99
        counts["dark"]["archived"] = 99

        self.assertEqual(report.counts()["light"]["archived"], 0)
        self.assertEqual(report.counts()["dark"]["archived"], 0)


if __name__ == "__main__":
    unittest.main()
