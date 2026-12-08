"""Tests for imaging-root/profile resolution and calibration layout advice."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nina_planner import metadata
from nina_planner.models.profile import (
    EquipmentConfig,
    ObservatoryProfile,
    OpticalTrainInfo,
    SiteLocationInfo,
)

_TARGET = r"$$TARGETNAME$$\$$IMAGETYPE$$\$$DATETIME$$_$$FILTER$$"
_DATE_ROOT = r"$$DATEMINUS12$$\$$IMAGETYPE$$\$$DATETIME$$_$$FILTER$$"
_POOL = (
    r"$$IMAGETYPE$$_$$DATEMINUS12$$\$$DATETIME$$_$$TARGETNAME$$_"
    r"$$FILTER$$_$$EXPOSURETIME$$s_$$FRAMENR$$"
)


def _profile(**overrides) -> ObservatoryProfile:
    values = {
        "profile_name": "TestProfile",
        "profile_id": "abc-123",
        "site": SiteLocationInfo(),
        "optics": OpticalTrainInfo(),
        "filters": [],
        "image_save_path": r"C:\N.I.N.A.",
        "equipment": EquipmentConfig(
            has_mount=True,
            has_camera=True,
            has_focuser=True,
            has_guider=True,
            has_filter_wheel=True,
            has_flat_device=False,
            has_rotator=False,
            has_dome=False,
            has_weather=False,
            has_safety_monitor=False,
            has_switch=False,
        ),
    }
    values.update(overrides)
    return ObservatoryProfile(**values)


class CalibrationLayoutTest(unittest.TestCase):
    """The calibration-pattern advisory mirrors NINA's per-type fallback."""

    def test_blank_specific_patterns_fall_back_to_the_target_folder(self):
        """Unset calibration patterns inherit the plan-scoped light pattern."""
        layout = metadata.calibration_layout(_profile(file_pattern=_TARGET))

        self.assertTrue(layout["assessed"])
        self.assertEqual(layout["status"], "inside_plan")
        self.assertTrue(layout["recommended"])
        for image_type in ("dark", "bias", "flat"):
            self.assertEqual(layout["types"][image_type]["status"], "inside_plan")
            self.assertFalse(layout["types"][image_type]["explicit"])
            self.assertEqual(layout["types"][image_type]["top_level"], "$$TARGETNAME$$")
        self.assertIn("DARK, BIAS and FLAT → $$TARGETNAME$$", layout["message"])
        self.assertIn(metadata.RECOMMENDED_CALIBRATION_PATTERN, layout["message"])
        self.assertIn("Existing frames keep their recorded paths", layout["message"])

    def test_recommended_per_type_pool_is_not_flagged(self):
        """A per-night, per-type root passes the assessment."""
        layout = metadata.calibration_layout(
            _profile(
                file_pattern=_TARGET,
                file_pattern_dark=_POOL,
                file_pattern_bias=_POOL,
                file_pattern_flat=_POOL,
            )
        )

        self.assertTrue(layout["assessed"])
        self.assertEqual(layout["status"], "pool")
        self.assertFalse(layout["recommended"])
        self.assertEqual(layout["message"], "")
        self.assertEqual(
            layout["types"]["dark"]["top_level"], "$$IMAGETYPE$$_$$DATEMINUS12$$"
        )
        self.assertTrue(layout["types"]["dark"]["explicit"])

    def test_default_date_root_is_mixed_with_lights(self):
        """The stock NINA pattern shares one date folder between types."""
        layout = metadata.calibration_layout(_profile(file_pattern=_DATE_ROOT))

        self.assertEqual(layout["status"], "mixed_with_lights")
        self.assertTrue(layout["recommended"])
        self.assertEqual(layout["types"]["flat"]["top_level"], "$$DATEMINUS12$$")
        self.assertIn("shared with lights", layout["message"])

    def test_undated_type_roots_are_single_calibration_roots(self):
        """A bare DARK/FLAT/BIAS root has no session cut for purge."""
        layout = metadata.calibration_layout(
            _profile(
                file_pattern=_TARGET,
                file_pattern_dark=r"DARK\$$DATETIME$$_$$FILTER$$",
                file_pattern_bias=r"BIAS\$$DATETIME$$_$$FILTER$$",
                file_pattern_flat=r"FLAT\$$DATETIME$$_$$FILTER$$",
            )
        )

        self.assertEqual(layout["status"], "single_calibration_root")
        self.assertTrue(layout["recommended"])
        self.assertIn("single root, no date token", layout["message"])

    def test_reserved_session_root_is_a_pool(self):
        """CALIBRATION_$$DATEMINUS12$$ is an acceptable per-session root."""
        layout = metadata.calibration_layout(
            _profile(
                file_pattern=_TARGET,
                file_pattern_dark=r"CALIBRATION_$$DATEMINUS12$$\$$DATETIME$$",
                file_pattern_bias=r"CALIBRATION_$$DATEMINUS12$$\$$DATETIME$$",
                file_pattern_flat=r"CALIBRATION_$$DATEMINUS12$$\$$DATETIME$$",
            )
        )

        self.assertEqual(layout["status"], "pool")
        self.assertFalse(layout["recommended"])

    def test_one_unpooled_type_wins_over_pooled_siblings(self):
        """The worst type sets the overall verdict and is named."""
        layout = metadata.calibration_layout(
            _profile(
                file_pattern=_TARGET,
                file_pattern_dark=_POOL,
                file_pattern_bias=_POOL,
            )
        )

        self.assertEqual(layout["status"], "inside_plan")
        self.assertTrue(layout["recommended"])
        self.assertEqual(layout["types"]["dark"]["status"], "pool")
        self.assertEqual(layout["types"]["flat"]["status"], "inside_plan")
        self.assertIn("FLAT → $$TARGETNAME$$", layout["message"])

    def test_missing_patterns_are_unknown_not_a_false_alarm(self):
        """No pattern means no assessment and no recommendation."""
        layout = metadata.calibration_layout(_profile())

        self.assertFalse(layout["assessed"])
        self.assertEqual(layout["status"], "unknown")
        self.assertFalse(layout["recommended"])
        self.assertEqual(layout["message"], "")

    def test_an_unknown_type_does_not_hide_a_known_problem(self):
        """A known plan-scoped type still recommends when siblings are unreadable."""
        layout = metadata.calibration_layout(
            _profile(file_pattern_dark=r"$$TARGETNAME$$\$$IMAGETYPE$$")
        )

        self.assertFalse(layout["assessed"])
        self.assertEqual(layout["status"], "inside_plan")
        self.assertTrue(layout["recommended"])
        self.assertIn("FLAT (pattern unknown)", layout["message"])

    def test_forward_slashes_are_treated_as_separators(self):
        """A POSIX-style pattern classifies on the same top-level segment."""
        layout = metadata.calibration_layout(
            _profile(file_pattern=r"$$TARGETNAME$$/$$IMAGETYPE$$/$$DATETIME$$")
        )

        self.assertEqual(layout["status"], "inside_plan")


class ResolveCliRootAndProfileTest(unittest.IsolatedAsyncioTestCase):
    """The CLI resolver returns the profile unless --imaging-root is used."""

    async def test_override_returns_root_and_no_profile(self):
        """An explicit --imaging-root never fetches the profile."""
        with tempfile.TemporaryDirectory() as tmp:
            root, profile = await metadata.resolve_cli_root_and_profile(
                tmp, RuntimeError, "archive"
            )

        self.assertEqual(root, Path(tmp))
        self.assertIsNone(profile)

    async def test_missing_override_raises_the_given_error(self):
        """The caller's error type carries the CLI hint."""
        with self.assertRaisesRegex(RuntimeError, "does not exist"):
            await metadata.resolve_cli_root_and_profile(
                "/definitely/not/a/root", RuntimeError, "archive"
            )

    async def test_profile_lookup_returns_both(self):
        """Without an override, the profile is fetched and returned."""
        profile = _profile(image_save_path=r"C:\N.I.N.A.")
        with mock.patch(
            "nina_planner.metadata.equipment_tools.get_site_profile",
            new=mock.AsyncMock(return_value=profile),
        ):
            root, returned = await metadata.resolve_cli_root_and_profile(
                None, RuntimeError, "archive"
            )

        self.assertEqual(root, Path(profile.local_image_save_path))
        self.assertIs(returned, profile)
