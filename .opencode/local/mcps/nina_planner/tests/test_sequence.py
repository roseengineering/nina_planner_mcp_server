"""Tests for the sequence generator: builders, batching, and payloads."""

import unittest
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

from sequence_helpers import build_sequence_lights

from nina_planner.models.camera import CameraDevice
from nina_planner.models.mount import MountDevice
from nina_planner.models.observatory import ObservatoryEquipment
from nina_planner.models.plan import ObservationPlan
from nina_planner.models.profile import FilterInfo, ObservatoryProfile


def _plan(**overrides):
    data = {
        "plan_id": "plan-test123",
        "target": "Test Target",
        "pointings": [{"ra_hours": 5.0, "dec_deg": 10.0}],
        "light_frames": [
            {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 5}
        ],
        "flat_frames": [{"filter_name": "L", "total_count": 5}],
        "dark_frames": [{"exposure_time_seconds": 60.0, "total_count": 5}],
        "bias_frames": [{"total_count": 5}],
    }
    data.update(overrides)
    return ObservationPlan(**data)


def _profile() -> ObservatoryProfile:
    """Real profile with the filters used by the test plans.

    ``build_sequence_lights``/``build_sequence_flats`` resolve filter
    positions through this, so every filter referenced by a plan must be
    present here — as must ``Dark``, which the default (``wheel``) darks/
    bias step parks on (the ``cover`` variant never looks for it).
    """
    return ObservatoryProfile(
        profile_name="test",
        profile_id="profile-test123",
        site={},
        optics={},
        filters=[FilterInfo(name="L", position=3), FilterInfo(name="Dark", position=4)],
        image_save_path="C:\\images",
        equipment={
            "has_mount": True,
            "has_camera": True,
            "has_focuser": True,
            "has_guider": True,
            "has_filter_wheel": True,
            "has_flat_device": False,
            "has_rotator": True,
            "has_dome": True,
            "has_weather": True,
            "has_safety_monitor": True,
            "has_switch": True,
        },
    )


def _park_equipment() -> ObservatoryEquipment:
    """The best case for the teardown builders: a mount that can park.

    A camera that can cool completes the pair teardown acts on.
    """
    return ObservatoryEquipment(
        mount=MountDevice(connected=True, name="m", can_park=True),
        camera=CameraDevice(connected=True, name="cam", can_set_temperature=True),
    )


@dataclass
class _Exp:
    filter_name: str
    exposure_time_seconds: float
    total_count: int


class RoundRobinBatchingTest(unittest.TestCase):
    """Covers the ``_round_robin`` batching algorithm in ``sequence/nodes.py``.

    The one grouping left in the generator, used by lights only.
    """

    def test_unbatched_emits_full_sequence(self):
        """batch_size=0 → unbatched: emits the full count for each filter."""
        from nina_planner.sequence import _round_robin

        exps = [_Exp("L", 60.0, 5), _Exp("R", 60.0, 3)]
        result = _round_robin(exps, batch_size=0)
        self.assertEqual(result, [(5, 60.0, "L"), (3, 60.0, "R")])

    def test_single_filter_special_cases_to_full_count(self):
        """A single filter emits its full count regardless of batch_size.

        Single-filter batched is meaningless.
        """
        from nina_planner.sequence import _round_robin

        exps = [_Exp("L", 60.0, 5)]
        result = _round_robin(exps, batch_size=2)
        self.assertEqual(result, [(5, 60.0, "L")])

    def test_multi_filter_batched_split_entries(self):
        """batch_size < total_count: emits multiple batched entries per filter."""
        from nina_planner.sequence import _round_robin

        exps = [_Exp("L", 60.0, 10), _Exp("R", 60.0, 10)]
        result = _round_robin(exps, batch_size=3)
        self.assertEqual(
            result,
            [
                (3, 60.0, "L"),
                (3, 60.0, "R"),
                (3, 60.0, "L"),
                (3, 60.0, "R"),
                (3, 60.0, "L"),
                (3, 60.0, "R"),
                (1, 60.0, "L"),
                (1, 60.0, "R"),
            ],
        )


class ContainerDefaultsTest(unittest.TestCase):
    """Container helpers normalize omitted lists to empty ``$values`` lists.

    The normalization lives in ``_container_base``.
    """

    def _assert_empty_values_list(self, container_func, field_name):
        """When the field is None, the result still holds ``$values=[]``.

        None arrives as the ``_values`` wrapper around the empty list.
        """
        result = container_func()
        self.assertEqual(result[field_name]["$values"], [])

    def test_container_base_default_empty_conditions(self):
        """``_container_base`` defaults Conditions to an empty ``$values`` list."""
        from nina_planner.sequence import _container_base

        self._assert_empty_values_list(
            lambda: _container_base("Test.Container, Test"), "Conditions"
        )

    def test_container_base_default_empty_items(self):
        """``_container_base`` uses the key ``Items``, not ``Instructions``.

        That key holds the container's instructions list in the JSON.
        """
        from nina_planner.sequence import _container_base

        self._assert_empty_values_list(
            lambda: _container_base("Test.Container, Test"), "Items"
        )

    def test_container_base_default_empty_triggers(self):
        """``_container_base`` defaults Triggers to an empty ``$values`` list."""
        from nina_planner.sequence import _container_base

        self._assert_empty_values_list(
            lambda: _container_base("Test.Container, Test"), "Triggers"
        )

    def test_container_base_explicit_values_preserved(self):
        """Explicit conditions, triggers, and instructions survive normalization."""
        from nina_planner.sequence import _container_base

        sentinel = {"$ref": "42"}
        result = _container_base(
            "Test.Container, Test",
            conditions=[sentinel],
            triggers=[sentinel],
            instructions=[sentinel],
        )
        self.assertEqual(result["Conditions"]["$values"], [sentinel])
        self.assertEqual(result["Triggers"]["$values"], [sentinel])
        self.assertEqual(result["Items"]["$values"], [sentinel])

    def test_container_root_default_items(self):
        """container_root applies _fix_provider; Items is a list under $values."""
        from nina_planner.sequence import container_root

        result = container_root()
        self.assertEqual(result["Items"]["$values"], [])

    def test_container_start_default_items(self):
        """``container_start`` defaults Items to an empty ``$values`` list."""
        from nina_planner.sequence import container_start

        result = container_start()
        self.assertEqual(result["Items"]["$values"], [])

    def test_container_target_default_items(self):
        """``container_target`` defaults Items to an empty ``$values`` list."""
        from nina_planner.sequence import container_target

        result = container_target()
        self.assertEqual(result["Items"]["$values"], [])

    def test_container_end_default_items(self):
        """``container_end`` defaults Items to an empty ``$values`` list."""
        from nina_planner.sequence import container_end

        result = container_end()
        self.assertEqual(result["Items"]["$values"], [])

    def test_container_sequential_default_items(self):
        """``container_sequential`` defaults its three lists to empty."""
        from nina_planner.sequence import container_sequential

        result = container_sequential()
        self.assertEqual(result["Conditions"]["$values"], [])
        self.assertEqual(result["Triggers"]["$values"], [])
        self.assertEqual(result["Items"]["$values"], [])

    def test_container_deepsky_default_items(self):
        """``container_deepsky`` defaults Items to an empty ``$values`` list."""
        from nina_planner.sequence import container_deepsky

        result = container_deepsky(name="DSO", target="M31", ra=5.0, dec=10.0, posang=0)
        self.assertEqual(result["Items"]["$values"], [])

    def test_safetynet_defaults_none_instructions_and_conditions(self):
        """Omitted ``None`` args arrive at container_sequential as lists."""
        from nina_planner.sequence import sequence_safetynet

        # Callers pass one or the other (lights: conditions+triggers, flats:
        # instructions+conditions); the omitted argument must still arrive at
        # container_sequential as a list, not None.
        result = sequence_safetynet(
            name="Image Object",
            equipment=ObservatoryEquipment(),
            instructions=None,
            conditions=None,
        )
        # conditions=None → only safetynet's own sunrise loop is present.
        conditions = result["Conditions"]["$values"]
        self.assertEqual(len(conditions), 1)
        self.assertIn("TimeCondition", conditions[0]["$type"])
        # instructions=None → the On Safe container holds just its end marker.
        on_safe = result["Items"]["$values"][0]
        ends = on_safe["Items"]["$values"]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["InstructionSetName"], "Image Object")

    def test_container_deepsky_explicit_lists_are_preserved(self):
        """Explicit lists on ``container_deepsky`` are preserved as given."""
        from nina_planner.sequence import container_deepsky

        result = container_deepsky(
            name="DSO",
            target="M31",
            ra=5.0,
            dec=10.0,
            triggers=[],
            conditions=[],
            instructions=[],
        )

        self.assertEqual(result["Conditions"]["$values"], [])
        self.assertEqual(result["Triggers"]["$values"], [])
        self.assertEqual(result["Items"]["$values"], [])


class ReferenceNormalizationTest(unittest.TestCase):
    """``_add_refs`` assigns ``$id``s and wires the ``Parent`` references."""

    def test_container_with_instructions_keeps_its_parent_reference(self):
        """A container with Instructions keeps Parent on itself and its child."""
        from nina_planner.sequence import _add_refs

        result = _add_refs(
            {
                "$id": None,
                "Parent": None,
                "Items": [
                    {
                        "$id": None,
                        "Parent": None,
                        "Instructions": [{"$id": None, "Parent": None}],
                    }
                ],
            }
        )

        container = result["Items"][0]
        self.assertEqual(container["Parent"], {"$ref": "1"})
        self.assertEqual(container["Instructions"][0]["Parent"], {"$ref": "1"})

    def test_every_node_gets_a_parent_reference(self):
        """Every node — plugin and core — points at the container holding it.

        ``Parent`` is required at both ends: N.I.N.A. evaluates expressions
        while applying it (safe once ``declare_variable`` stores the name —
        it emits ``Parent`` last), and at run time ``GetArray`` resolves its
        result variable with ``Symbol.FindSymbol(name, Parent)`` while
        ``SetVariable.Validate()`` needs the attachment to set ``Issues``.
        """
        from nina_planner.sequence import _add_refs

        result = _add_refs(
            {
                "$id": None,
                "Parent": None,
                "Items": [
                    {
                        "$id": None,
                        "$type": (
                            "NINA.Sequencer.Container.SequentialContainer, "
                            "NINA.Sequencer"
                        ),
                        "Parent": None,
                        "Items": [
                            {
                                "$id": None,
                                "$type": (
                                    "NINA.Plugin.SequencerPlus.GetArray, "
                                    "NINA.Plugin.SequencerPlus"
                                ),
                                "Parent": None,
                            },
                            {
                                "$id": None,
                                "$type": (
                                    "NINA.Plugin.SequencerPlus.SetVariable, "
                                    "NINA.Plugin.SequencerPlus"
                                ),
                                "Parent": None,
                                "Identifier": "n",
                                "OriginalDefinition": "0",
                            },
                            {
                                "$id": None,
                                "$type": (
                                    "NINA.Sequencer.SequenceItem.Imaging."
                                    "TakeExposure, NINA.Sequencer"
                                ),
                                "Parent": None,
                            },
                        ],
                    }
                ],
            }
        )

        container = result["Items"][0]
        plugin, variable, core = container["Items"]
        self.assertIn("$id", plugin)
        # All three point at the container holding them — plugin ones too.
        self.assertEqual(plugin["Parent"], {"$ref": container["$id"]})
        self.assertEqual(variable["Parent"], {"$ref": container["$id"]})
        # The core sibling still points at the container holding it.
        self.assertEqual(core["Parent"], {"$ref": container["$id"]})
        self.assertEqual(container["Parent"], {"$ref": "1"})


class PointingIndexValidationTest(unittest.TestCase):
    """Out-of-range ``pointing_index`` on the lights path raises ValueError.

    Both the payload and the container builder it delegates to name the
    index, the pointing count, and the valid range — never a bare IndexError.
    """

    def test_pointing_index_zero_raises(self):
        """A pointing_index of 0 is below the 1-based range, so ValueError."""
        from sequence_helpers import build_sequence_lights

        plan = _plan()
        with self.assertRaises(ValueError):
            build_sequence_lights(
                plan,
                equipment=ObservatoryEquipment(),
                profile=_profile(),
                pointing_index=0,
            )

    def test_pointing_index_too_high_raises(self):
        """A pointing_index past the plan's pointings raises ValueError."""
        from sequence_helpers import build_sequence_lights

        plan = _plan()
        with self.assertRaises(ValueError):
            build_sequence_lights(
                plan,
                equipment=ObservatoryEquipment(),
                profile=_profile(),
                pointing_index=99,
            )

    def test_sequence_deepsky_rejects_out_of_range_index(self):
        """``sequence_deepsky`` validates a caller-supplied index directly.

        It is the one place that indexes ``plan.pointings`` by caller input,
        so it must raise even when called outside ``target_payload_lights``.
        """
        from nina_planner.sequence import sequence_deepsky

        plan = _plan()
        for bad in (0, -1, 99):
            with self.assertRaises(ValueError) as ctx:
                sequence_deepsky(plan, instructions=[], pointing_index=bad)
            self.assertIn(
                f"pointing_index={bad} out of range (plan has 1 pointings; valid 1..1)",
                str(ctx.exception),
            )

    def test_sequence_deepsky_accepts_valid_index(self):
        """The in-range index 1 yields the plan's single pointing target."""
        from nina_planner.sequence import sequence_deepsky

        plan = _plan()
        result = sequence_deepsky(plan, instructions=[], pointing_index=1)
        self.assertEqual(len(_deepsky_targets(result)), 1)

    def test_empty_pointings_raises_value_error_not_index_error(self):
        """An empty pointings list reports a range error, not IndexError.

        ObservationPlan forbids the empty list (no mosaic block to derive
        pointings from); clearing it directly is what reaches this defensive
        branch.
        """
        from sequence_helpers import build_sequence_lights

        from nina_planner.sequence import sequence_deepsky

        plan = _plan()
        plan.pointings = []
        calls = [
            lambda: sequence_deepsky(plan, instructions=[], pointing_index=1),
            lambda: build_sequence_lights(
                plan,
                equipment=ObservatoryEquipment(),
                profile=_profile(),
                pointing_index=1,
            ),
        ]
        for call in calls:
            with self.assertRaises(ValueError) as ctx:
                call()
            self.assertIn(
                "pointing_index=1 out of range (plan has 0 pointings",
                str(ctx.exception),
            )


class JsonTemplateBuildersTest(unittest.TestCase):
    """Pin the CLR ``$type`` names and key fields of the template wrappers.

    A N.I.N.A. type rename must be caught here.
    """

    def _assert_clr_type(self, result, expected_substring):
        self.assertIn("$type", result)
        self.assertIn(expected_substring, result["$type"])

    # ---- mount ----

    def test_connect_all_equipment(self):
        """The connect wrapper emits the ConnectAllEquipment CLR type."""
        from nina_planner.sequence import connect_all_equipment

        self._assert_clr_type(connect_all_equipment(), "ConnectAllEquipment")

    def test_unpark_scope(self):
        """The unpark wrapper emits the UnparkScope CLR type."""
        from nina_planner.sequence import unpark_scope

        self._assert_clr_type(unpark_scope(), "UnparkScope")

    def test_park_scope(self):
        """The park wrapper emits the ParkScope CLR type."""
        from nina_planner.sequence import park_scope

        self._assert_clr_type(park_scope(), "ParkScope")

    # ---- camera ----

    def test_warm_camera(self):
        """The warm wrapper emits WarmCamera with a zero duration."""
        from nina_planner.sequence import warm_camera

        result = warm_camera()
        self._assert_clr_type(result, "WarmCamera")
        self.assertEqual(result["Duration"], 0)

    def test_cool_camera(self):
        """The cool wrapper carries the setpoint temperature and zero duration."""
        from nina_planner.sequence import cool_camera

        result = cool_camera(-10.0)
        self._assert_clr_type(result, "CoolCamera")
        self.assertEqual(result["Temperature"], -10.0)
        self.assertEqual(result["Duration"], 0)

    # ---- slew/track ----

    def test_slew_to_azalt(self):
        """The az/alt slew converts coordinates to degrees, minutes, seconds."""
        from nina_planner.sequence import slew_to_azalt

        result = slew_to_azalt(180.0, 45.0)
        self._assert_clr_type(result, "SlewScopeToAltAz")
        # Coordinates are converted to degrees + minutes + seconds.
        self.assertEqual(result["Coordinates"]["AzDegrees"], 180)
        self.assertEqual(result["Coordinates"]["AltDegrees"], 45)

    def test_annotation(self):
        """The annotation wrapper emits the Annotation CLR type."""
        from nina_planner.sequence import annotation

        result = annotation()
        self._assert_clr_type(result, "Annotation")

    def test_switch_filter(self):
        """Switch filter carries both the filter name and its position."""
        from nina_planner.sequence import switch_filter

        result = switch_filter("L", 3)
        self._assert_clr_type(result, "SwitchFilter")
        self.assertEqual(result["Filter"]["_name"], "L")
        self.assertEqual(result["Filter"]["_position"], 3)

    def test_sky_flats(self):
        """Sky flats emits a SkyFlat named Twilight Sky Flats."""
        from nina_planner.sequence import sky_flats

        result = sky_flats(10, "L", 3)
        self._assert_clr_type(result, "SkyFlat")
        self.assertEqual(result["Name"], "Twilight Sky Flats")

    # ---- time/wait helpers ----
    # wait_until_dawn/sunset return a WaitForTime with SelectedProvider
    # nested — the provider name lives in SelectedProvider.$type, not the top
    # level $type.

    def test_wait_until_dawn(self):
        """The dawn wait nests DawnProvider under SelectedProvider, not top level."""
        from nina_planner.sequence import wait_until_dawn

        result = wait_until_dawn()
        self._assert_clr_type(result, "WaitForTime")
        self.assertIn("SelectedProvider", result)
        self.assertIn("DawnProvider", result["SelectedProvider"]["$type"])

    def test_wait_until_sunset(self):
        """The sunset wait nests SunsetProvider under SelectedProvider."""
        from nina_planner.sequence import wait_until_sunset

        result = wait_until_sunset()
        self._assert_clr_type(result, "WaitForTime")
        self.assertIn("SelectedProvider", result)
        self.assertIn("SunsetProvider", result["SelectedProvider"]["$type"])

    def test_sequence_wait_until_sunset(self):
        """Wait For Sunset: park, wait for time, then wait for sun altitude."""
        from nina_planner.sequence import sequence_wait_until_sunset

        mount = MountDevice(connected=True, name="m", can_park=True)
        eq = ObservatoryEquipment(mount=mount)
        result = sequence_wait_until_sunset(eq)
        self.assertEqual(result["Name"], "Wait For Sunset")
        self.assertEqual(len(_find_items(result, "TimeCondition")), 1)
        self.assertEqual(len(_find_items(result, "ParkScope")), 1)
        self.assertEqual(len(_find_items(result, "WaitForTime")), 1)
        self.assertEqual(len(_find_items(result, "WaitForSunAltitude")), 1)

    def test_sequence_wait_until_dawn(self):
        """Wait For Dawn: park, wait for time, then wait for sun altitude."""
        from nina_planner.sequence import sequence_wait_until_dawn

        mount = MountDevice(connected=True, name="m", can_park=True)
        eq = ObservatoryEquipment(mount=mount)
        result = sequence_wait_until_dawn(eq)
        self.assertEqual(result["Name"], "Wait For Dawn")
        self.assertEqual(len(_find_items(result, "TimeCondition")), 1)
        self.assertEqual(len(_find_items(result, "ParkScope")), 1)
        self.assertEqual(len(_find_items(result, "WaitForTime")), 1)
        self.assertEqual(len(_find_items(result, "WaitForSunAltitude")), 1)

    def test_sequence_wait_until_dusk(self):
        """Wait For Dusk: park and wait for time, with no sun-altitude wait."""
        from nina_planner.sequence import sequence_wait_until_dusk

        mount = MountDevice(connected=True, name="m", can_park=True)
        eq = ObservatoryEquipment(mount=mount)
        result = sequence_wait_until_dusk(eq)
        self.assertEqual(result["Name"], "Wait For Dusk")
        self.assertEqual(len(_find_items(result, "TimeCondition")), 1)
        self.assertEqual(len(_find_items(result, "ParkScope")), 1)
        self.assertEqual(len(_find_items(result, "WaitForTime")), 1)

    def test_wait_containers_loop_boundary_matches_inner_wait(self):
        """The loop condition and the inner wait must name the same instant.

        NINA loops an instruction set while its condition is fulfilled, and a
        TimeCondition stays fulfilled until its target time passes. If the loop
        target is later than where the inner waits end, the set takes a second
        pass: WaitForTime re-resolves, either spinning on instant returns until
        the loop target arrives or rolling its provider to the next day. The
        trailing sun-altitude wait is what carries each container past its
        boundary, so the providers matching is what keeps the set to one pass.
        """
        from nina_planner.sequence import (
            sequence_wait_until_dawn,
            sequence_wait_until_dusk,
            sequence_wait_until_sunset,
        )

        mount = MountDevice(connected=True, name="m", can_park=True)
        eq = ObservatoryEquipment(mount=mount)
        for builder in (
            sequence_wait_until_sunset,
            sequence_wait_until_dawn,
            sequence_wait_until_dusk,
        ):
            result = builder(eq)
            with self.subTest(container=result["Name"]):
                conditions = _find_items(result, "TimeCondition")
                self.assertEqual(len(conditions), 1)
                waits = _find_items(result, "WaitForTime")
                self.assertEqual(len(waits), 1)
                self.assertEqual(
                    conditions[0]["SelectedProvider"]["$type"],
                    waits[0]["SelectedProvider"]["$type"],
                )

    def test_wait_if_sun_altitude_above(self):
        """The above-threshold wait emits a WaitForSunAltitude instruction."""
        from nina_planner.sequence import wait_if_sun_altitude_above

        self._assert_clr_type(wait_if_sun_altitude_above(15.0), "WaitForSunAltitude")

    def test_wait_if_sun_altitude_below(self):
        """The below-threshold wait emits a WaitForSunAltitude instruction."""
        from nina_planner.sequence import wait_if_sun_altitude_below

        self._assert_clr_type(wait_if_sun_altitude_below(-8.0), "WaitForSunAltitude")

    def test_loop_until_sun_altitude_above(self):
        """Looping above the threshold emits a SunAltitudeCondition."""
        from nina_planner.sequence import loop_until_sun_altitude_above

        self._assert_clr_type(
            loop_until_sun_altitude_above(15.0), "SunAltitudeCondition"
        )

    def test_loop_until_sun_altitude_below(self):
        """Looping below the threshold emits a SunAltitudeCondition."""
        from nina_planner.sequence import loop_until_sun_altitude_below

        self._assert_clr_type(
            loop_until_sun_altitude_below(-8.0), "SunAltitudeCondition"
        )

    # ---- imaging ----

    def test_take_exposure(self):
        """Take exposure carries the exposure time and image type."""
        from nina_planner.sequence import take_exposure

        result = take_exposure(60.0, "LIGHT")
        self._assert_clr_type(result, "TakeExposure")
        self.assertEqual(result["ImageType"], "LIGHT")
        self.assertEqual(result["ExposureTime"], 60.0)
        self.assertEqual(result["Gain"], -1)
        self.assertEqual(result["Offset"], -1)
        self.assertEqual(result["Binning"]["X"], 1)
        self.assertEqual(result["Binning"]["Y"], 1)

    def test_take_exposure_accepts_custom_calibration_settings(self):
        """A dark exposure carries its supplied gain, offset and binning."""
        from nina_planner.sequence import take_exposure

        result = take_exposure(60.0, "DARK", gain=120, offset=35, binning=2)

        self.assertEqual(result["Gain"], 120)
        self.assertEqual(result["Offset"], 35)
        self.assertEqual(result["Binning"]["X"], 2)
        self.assertEqual(result["Binning"]["Y"], 2)


class SequenceBuildersTest(unittest.TestCase):
    """Coverage of the ``build_sequence_*`` entry points: teardown, darks, flats.

    Calibration builders are plan-level: they carry no ``pointing_index``
    (calibration is not per-pane).
    """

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

    def _profile(self):
        return _profile()

    def test_build_sequence_teardown(self):
        """The park — an empty request list — builds the three areas.

        Parking and warming are carried by the End area.
        """
        from nina_planner.sequence import build_sequence_many

        result = build_sequence_many(ObservatoryEquipment(), [])
        self.assertIsInstance(result, dict)
        areas = [item.get("Name") for item in result["Items"]["$values"]]
        self.assertEqual(areas, ["Start Sequence", "Target Sequence", "End Sequence"])

    def test_build_sequence_park_parks_then_warms(self):
        """The park sequence's park and warm instructions both live in End."""
        from sequence_helpers import build_sequence_park

        result = build_sequence_park(_park_equipment())

        end = _items(result)[-1]
        self.assertEqual(
            _find_items(end, "ParkScope"), _find_items(result, "ParkScope")
        )
        self.assertEqual(
            _find_items(end, "WarmCamera"), _find_items(result, "WarmCamera")
        )
        self.assertTrue(_find_items(result, "ParkScope"), "park parks")
        self.assertTrue(_find_items(result, "WarmCamera"), "park then warms")

    def test_flats_container_is_plan_level_with_kind_name(self):
        """Flats carry the plan-level token; the kind names the container."""
        from sequence_helpers import build_sequence_flats

        plan = self._plan()
        for dusk, kind in ((False, "Dawn Flats"), (True, "Dusk Flats")):
            result = build_sequence_flats(
                plan,
                equipment=ObservatoryEquipment(),
                profile=self._profile(),
                dusk=dusk,
            )
            dsos = _deepsky_targets(result)
            self.assertEqual(len(dsos), 1)
            # Plan-level token — no pointing suffix. The kind lives in the
            # container name, not the target name: $$TARGETNAME$$ would put
            # the target name in the file path and split the folder.
            self.assertEqual(dsos[0]["Target"]["TargetName"], "M31 _plan-test123_")
            self.assertEqual(dsos[0]["Name"], kind)

    def test_calibration_events_carry_kind_tag_but_target_does_not(self):
        """Calibration events carry the kind tag; the target name does not."""
        from sequence_helpers import build_sequence_flats

        from nina_planner.sequence import target_payload_darks

        plan = self._plan()
        equipment = ObservatoryEquipment()

        def messages(payload) -> list[str]:
            found: list[str] = []

            def walk(node):
                if isinstance(node, dict):
                    if "Message" in node:
                        found.append(node["Message"])
                    for value in node.values():
                        walk(value)
                elif isinstance(node, list):
                    for value in node:
                        walk(value)

            walk(payload)
            return found

        cases = [
            (target_payload_darks(plan, equipment, self._profile()), "dark"),
            (
                target_payload_darks(plan, equipment, self._profile(), bias=True),
                "bias",
            ),
        ]
        for dusk, tag in ((False, "dawn flats"), (True, "dusk flats")):
            cases.append(
                (
                    build_sequence_flats(plan, equipment, self._profile(), dusk=dusk),
                    tag,
                )
            )
        for payload, tag in cases:
            msgs = messages(payload)
            # The event text is self-describing: kind-tagged, plan-level.
            self.assertIn(f"ACQUISITION-STARTING: [{tag}] M31 _plan-test123_", msgs)
            self.assertIn(f"ACQUISITION-FINISHED: [{tag}] M31 _plan-test123_", msgs)
            # The tag stays out of the target name — $$TARGETNAME$$ would put
            # it in the file path and split the folder.
            dsos = _deepsky_targets(payload)
            self.assertEqual(dsos[0]["Target"]["TargetName"], "M31 _plan-test123_")

    def test_calibration_builds_with_empty_pointings(self):
        """Calibration builds with an empty pointings list — no IndexError.

        It never indexes by ``pointing_index``, so it falls back to
        decorative 0/0 coordinates with the plan-level token.

        ObservationPlan forbids the empty list (no mosaic block to derive
        pointings from); clearing it directly is what reaches this defensive
        branch in sequence_calibration.
        """
        from sequence_helpers import build_sequence_darks, build_sequence_flats

        plan = self._plan()
        plan.pointings = []
        equipment = ObservatoryEquipment()
        results = [
            build_sequence_darks(plan, equipment=equipment, profile=self._profile()),
            build_sequence_darks(
                plan, equipment=equipment, profile=self._profile(), bias=True
            ),
            build_sequence_flats(
                plan, equipment=equipment, profile=self._profile(), dusk=False
            ),
            build_sequence_flats(
                plan, equipment=equipment, profile=self._profile(), dusk=True
            ),
        ]
        for result in results:
            dsos = _deepsky_targets(result)
            self.assertEqual(len(dsos), 1)
            target = dsos[0]["Target"]
            coords = target["InputCoordinates"]
            self.assertEqual(
                (coords["RAHours"], coords["RAMinutes"], coords["RASeconds"]),
                (0, 0, 0),
            )
            self.assertEqual(
                (
                    coords["DecDegrees"],
                    coords["DecMinutes"],
                    coords["DecSeconds"],
                    coords["NegativeDec"],
                ),
                (0, 0, 0, False),
            )
            self.assertEqual(target["PositionAngle"], 0)
            # still the plan-level token: no pane suffix to append
            self.assertEqual(target["TargetName"], "M31 _plan-test123_")


def _nodes(d: Any) -> list[dict]:
    """Every dict in the tree, in document order."""
    if isinstance(d, dict):
        return [d] + [x for v in d.values() for x in _nodes(v)]
    if isinstance(d, list):
        return [x for v in d for x in _nodes(v)]
    return []


def _find_items(d: Any, type_substring: str) -> list[dict]:
    """Recursively find all dicts whose $type contains the given substring."""
    out = []
    if isinstance(d, dict):
        t = d.get("$type")
        if isinstance(t, str) and type_substring in t:
            out.append(d)
        for v in d.values():
            out.extend(_find_items(v, type_substring))
    elif isinstance(d, list):
        for item in d:
            out.extend(_find_items(item, type_substring))
    return out


def _find_named(d: Any, name: str) -> list[dict]:
    """Recursively find all dicts whose ``Name`` equals the given name."""
    out = []
    if isinstance(d, dict):
        if d.get("Name") == name:
            out.append(d)
        for v in d.values():
            out.extend(_find_named(v, name))
    elif isinstance(d, list):
        for item in d:
            out.extend(_find_named(item, name))
    return out


def _deepsky_targets(seq: dict) -> list[dict]:
    return _find_items(seq, "DeepSkyObjectContainer")


def _kind(node: dict) -> str:
    return node["$type"].split(",")[0].split(".")[-1]


def _countdown_groups(seq: dict) -> list[dict]:
    """The lights exposure groups: containers bounded by the array countdown.

    Each carries a ``LoopWhile`` condition (``n > 0``) next to its loop
    condition — that pairing is what tells them apart from every other
    container in the sequence (the end area's pre-park delay loops too, but
    on ``loop_while_safe`` alone).
    """
    return [
        n
        for n in _nodes(seq)
        if isinstance(n.get("Conditions"), dict)
        and any("PredicateExpr" in c for c in n["Conditions"].get("$values", []))
    ]


def _lights_head(seq: dict) -> list[dict]:
    """The lights container's direct children ahead of ``Image Object``.

    Priming (declare → initialize → one cell per exposure group) runs there,
    before the safetynet whose reads spend it.
    """
    items = _deepsky_targets(seq)[0]["Items"]["$values"]
    image_object = next(i for i in items if i.get("Name") == "Image Object")
    return items[: items.index(image_object)]


def _items(seq: dict) -> list[dict]:
    return seq["Items"]["$values"]


def _event_messages(seq: dict) -> list[str]:
    """Every SendEvent message anywhere in the sequence, in tree order."""
    return [e["Message"] for e in _find_items(seq, "SendEventInstruction")]


class DitherTriggerTest(unittest.TestCase):
    """A dither of 0 means "never dither" — for the countdown group.

    The two builders differ deliberately. A countdown group is a plain
    ``SequentialContainer`` with no positional expectations, so gating on the
    value keeps a meaningless ``DitherAfterExposures: 0`` off it.
    ``smart_exposure`` cannot: N.I.N.A.'s ``SmartExposure`` reads its children
    positionally (``Triggers[0]``), so the trigger must exist even when it
    counts to nothing — see ``test_smart_exposure_always_carries_a_trigger``.
    """

    def test_countdown_group_omits_the_trigger_at_zero(self):
        """With dither=0 the countdown group omits DitherAfterExposures."""
        from nina_planner.sequence import sequence_count_exposure

        steps = sequence_count_exposure(
            index=0, count=3, exposure=60.0, image_type="LIGHT"
        )
        self.assertEqual(
            _find_items(steps, "Guider.DitherAfterExposures, NINA.Sequencer"), []
        )

    def test_countdown_group_emits_the_trigger_when_asked(self):
        """With dither=4 the group's trigger counts to AfterExposures=4."""
        from nina_planner.sequence import sequence_count_exposure

        steps = sequence_count_exposure(
            index=0, count=3, exposure=60.0, image_type="LIGHT", dither=4
        )
        (dither,) = _find_items(steps, "Guider.DitherAfterExposures, NINA.Sequencer")
        self.assertEqual(dither["AfterExposures"], 4)

    def test_smart_exposure_always_carries_a_trigger(self):
        """``dither=0`` still emits the trigger — N.I.N.A. indexes ``Triggers[0]``.

        ``SmartExposure.GetDitherAfterExposures()`` is ``Triggers[0]`` and
        ``Validate()`` calls it before it looks at ``AfterExposures``, so an
        empty ``Triggers`` collection throws out of validation and the whole
        run aborts before the first instruction: ``SEQUENCE-STARTING`` then
        ``SEQUENCE-FINISHED`` in the same second with the step still
        ``CREATED``. ``AfterExposures: 0`` is N.I.N.A.'s own "never"
        (``Validate()`` only checks it when ``> 0``), which is what makes the
        placeholder safe to always send.
        """
        from nina_planner.sequence import smart_exposure

        (dither,) = _find_items(
            smart_exposure(count=5, exposure=60.0, image_type="DARK"),
            "Guider.DitherAfterExposures, NINA.Sequencer",
        )
        self.assertEqual(dither["AfterExposures"], 0)

    def test_smart_exposure_passes_custom_camera_settings(self):
        """SmartExposure forwards settings to its positional TakeExposure child."""
        from nina_planner.sequence import smart_exposure

        take = _find_items(
            smart_exposure(
                count=2,
                exposure=60.0,
                image_type="DARK",
                gain=100,
                offset=25,
                binning=2,
            ),
            "Imaging.TakeExposure, NINA.Sequencer",
        )[0]

        self.assertEqual(take["Gain"], 100)
        self.assertEqual(take["Offset"], 25)
        self.assertEqual((take["Binning"]["X"], take["Binning"]["Y"]), (2, 2))

    def test_smart_exposure_emits_the_trigger_when_asked(self):
        """With dither=4 SmartExposure's trigger carries AfterExposures=4."""
        from nina_planner.sequence import smart_exposure

        (dither,) = _find_items(
            smart_exposure(count=5, exposure=60.0, image_type="DARK", dither=4),
            "Guider.DitherAfterExposures, NINA.Sequencer",
        )
        self.assertEqual(dither["AfterExposures"], 4)

    def test_smart_exposure_keeps_ninas_positional_child_order(self):
        """N.I.N.A. reads SmartExposure's children by index, not by type.

        ``Items[0]`` = SwitchFilter, ``Items[1]`` = TakeExposure,
        ``Conditions[0]`` = LoopCondition, ``Triggers[0]`` =
        DitherAfterExposures — exactly what its ``ImportingConstructor``
        builds. Reorder or drop one and validation throws at run time.
        """
        from nina_planner.sequence import smart_exposure

        node = smart_exposure(
            count=5, exposure=60.0, image_type="DARK", filter_name="Dark"
        )
        items = node["Items"]["$values"]
        self.assertIn("FilterWheel.SwitchFilter", items[0]["$type"])
        self.assertIn("Imaging.TakeExposure", items[1]["$type"])
        self.assertEqual(len(items), 2)
        self.assertIn("LoopCondition", node["Conditions"]["$values"][0]["$type"])
        self.assertIn("DitherAfterExposures", node["Triggers"]["$values"][0]["$type"])

    def test_smart_exposure_without_a_filter_still_carries_the_switch_child(self):
        """``filter_name=None`` nulls the filter — it never drops the child.

        N.I.N.A. reads ``Items[0]`` as the SwitchFilter positionally and
        ``Validate()`` dereferences ``sw.Filter``, so an omitted child throws
        out of validation and aborts the whole run before the first
        instruction (SEQUENCE-STARTING → FINISHED same second, step stays
        CREATED, nothing logged) — the same abort as an absent dither
        trigger, proven live 2026-11-16 with three A/B/C probes. The correct
        "don't touch the wheel" shape is ``Filter: null``, which N.I.N.A.
        skips (``SequenceItemSkippedException`` → ``Status=SKIPPED``) and
        then runs the exposure — also proven live.
        """
        from nina_planner.sequence import smart_exposure

        node = smart_exposure(count=5, exposure=60.0, image_type="DARK")
        items = node["Items"]["$values"]
        self.assertEqual(len(items), 2, "both positional children must exist")
        self.assertIn("FilterWheel.SwitchFilter", items[0]["$type"])
        self.assertIsNone(items[0]["Filter"], "null filter = wheel untouched")
        self.assertIn("Imaging.TakeExposure", items[1]["$type"])


class SequenceBehaviorTest(unittest.TestCase):
    """Behavioral assertions on generated sequence contents.

    The SnapshotBuildersTest only checks ``isinstance(result, dict)``; these
    tests confirm that the right instructions and triggers actually appear in
    the right places.
    """

    def _plan(self, **overrides):
        data = {
            "plan_id": "plan-test123",
            "target": "M31",
            "pointings": [{"ra_hours": 0.71, "dec_deg": 41.27, "label": "core"}],
            "light_frames": [
                {
                    "filter_name": "L",
                    "exposure_time_seconds": 60.0,
                    "total_count": 3,
                }
            ],
            "flat_frames": [
                {
                    "filter_name": "L",
                    "total_count": 3,
                }
            ],
            "dark_frames": [{"exposure_time_seconds": 60.0, "total_count": 3}],
            "bias_frames": [{"total_count": 3}],
        }
        data.update(overrides)
        return ObservationPlan(**data)

    def test_lights_target_name_includes_label_and_plan_id(self):
        """A labeled single-pointing target name carries label and plan token."""
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        dsos = _deepsky_targets(result)
        self.assertEqual(len(dsos), 1)
        target = dsos[0]["Target"]["TargetName"]
        self.assertIn("M31 - core", target)
        # Single-pointing plan: bare plan-level token, shared with calibration.
        self.assertIn("_plan-test123_", target)

    def test_lights_mosaic_target_name_appends_pane_index(self):
        """A mosaic pane's target name carries its per-pane -N token."""
        plan = self._plan(
            pointings=[
                {"label": "core", "ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ]
        )
        result = build_sequence_lights(
            plan,
            equipment=ObservatoryEquipment(),
            profile=_profile(),
            pointing_index=2,
        )
        dsos = _deepsky_targets(result)
        target = dsos[0]["Target"]["TargetName"]
        # Mosaic pane: per-pane token.
        self.assertTrue(target.startswith("M31 _plan-test123-2_"), target)

    def test_lights_without_pointing_label_omits_label_segment(self):
        """An unlabeled pointing omits the label segment from the name."""
        plan = self._plan(pointings=[{"ra_hours": 0.71, "dec_deg": 41.27}])
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        dsos = _deepsky_targets(result)
        self.assertEqual(len(dsos), 1)
        target = dsos[0]["Target"]["TargetName"]
        self.assertTrue(target.startswith("M31 _plan-test123_"))

    def test_calibration_shares_the_labeled_single_pointing_folder(self):
        """A labeled single pointing must not split the target folder.

        Lights and calibration carry the same "<target> - <label> _<token>_"
        prefix, so darks/bias/flats land beside the lights instead of in a
        second directory.
        """
        from sequence_helpers import build_sequence_darks

        plan = self._plan()
        equipment = ObservatoryEquipment()
        lights = _deepsky_targets(
            build_sequence_lights(plan, equipment=equipment, profile=_profile())
        )[0]["Target"]["TargetName"]
        darks = _deepsky_targets(
            build_sequence_darks(plan, equipment=equipment, profile=_profile())
        )[0]["Target"]["TargetName"]
        self.assertEqual(lights, "M31 - core _plan-test123_")
        self.assertEqual(darks, lights)

    def test_target_name_carries_intent(self):
        """The intent rides in the target name, hence in the folder name.

        A bare catalog designation says what was shot, not why — the same
        shape the plan file already names itself with
        (<target> <intent>_<timestamp>.json).
        """
        plan = self._plan(intent="Galaxy portrait")
        target = _deepsky_targets(
            build_sequence_lights(
                plan, equipment=ObservatoryEquipment(), profile=_profile()
            )
        )[0]["Target"]["TargetName"]
        self.assertEqual(target, "M31 Galaxy portrait - core _plan-test123_")

    def test_intent_stays_out_of_the_folder_when_unset(self):
        """An empty intent reproduces the pre-intent name verbatim.

        No stray separator lands before the label or the token.
        """
        plan = self._plan(intent="")
        target = _deepsky_targets(
            build_sequence_lights(
                plan, equipment=ObservatoryEquipment(), profile=_profile()
            )
        )[0]["Target"]["TargetName"]
        self.assertEqual(target, "M31 - core _plan-test123_")

    def test_intent_does_not_split_lights_from_calibration(self):
        """Lights and calibration must spell the intent identically.

        Or $$TARGETNAME$$ puts one plan's frames in two directories (the
        label bug, reintroduced via intent).
        """
        from sequence_helpers import build_sequence_darks

        plan = self._plan(intent="Galaxy portrait")
        equipment = ObservatoryEquipment()
        lights = _deepsky_targets(
            build_sequence_lights(plan, equipment=equipment, profile=_profile())
        )[0]["Target"]["TargetName"]
        darks = _deepsky_targets(
            build_sequence_darks(plan, equipment=equipment, profile=_profile())
        )[0]["Target"]["TargetName"]
        self.assertEqual(lights, "M31 Galaxy portrait - core _plan-test123_")
        self.assertEqual(darks, lights)
        # A mosaic's calibration still drops the pane label (no -N token it
        # could share) but keeps the plan-level intent.
        mosaic = self._plan(
            intent="Galaxy portrait",
            pointings=[
                {"label": "core", "ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ],
        )
        mosaic_darks = _deepsky_targets(
            build_sequence_darks(
                mosaic, equipment=ObservatoryEquipment(), profile=_profile()
            )
        )[0]["Target"]["TargetName"]
        self.assertEqual(mosaic_darks, "M31 Galaxy portrait _plan-test123_")

    def test_mosaic_calibration_keeps_the_bare_plan_target(self):
        """Plan-level calibration keeps the bare plan target name.

        A mosaic's panes carry -N tokens calibration cannot share, so the
        first pane's label stays out — it would only misname the folder.
        """
        from sequence_helpers import build_sequence_darks

        plan = self._plan(
            pointings=[
                {"label": "core", "ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ]
        )
        darks = _deepsky_targets(
            build_sequence_darks(
                plan, equipment=ObservatoryEquipment(), profile=_profile()
            )
        )[0]["Target"]["TargetName"]
        self.assertEqual(darks, "M31 _plan-test123_")

    def test_lights_slew_and_center_when_position_angle_none(self):
        """No position angle means slew plus center, with no rotation."""
        plan = self._plan(pointings=[{"ra_hours": 0.71, "dec_deg": 41.27}])
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        centers = _find_items(result, "Platesolving.Center, NINA.Sequencer")
        rotates = _find_items(result, "CenterAndRotate")
        self.assertEqual(len(centers), 1)
        self.assertEqual(rotates, [])

    def test_lights_slew_center_and_rotate_when_position_angle_set(self):
        """A set position angle swaps Center for CenterAndRotate."""
        plan = self._plan(
            pointings=[{"ra_hours": 0.71, "dec_deg": 41.27, "position_angle_deg": 90.0}]
        )
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        rotates = _find_items(result, "CenterAndRotate")
        centers = _find_items(result, "Platesolving.Center, NINA.Sequencer")
        self.assertEqual(len(rotates), 1)
        self.assertEqual(centers, [])

    def test_rotator_less_mosaic_panes_center_without_rotate(self):
        """A rotator-less rig must never see CenterAndRotate.

        `plan_mosaic` stamps `position_angle_deg=0` on every pane (a record
        of the north-aligned grid, not a rotation request), and validation
        treats 0 exactly like omitting the field — so emission has to apply
        the SAME rule (Pointing.requests_rotation). It used to key off
        `is not None`, which made every pane of every mosaic on a
        rotator-less rig emit the rotator-needing CenterAndRotate item.
        """
        from nina_planner.mosaic import plan_mosaic
        from nina_planner.plan_utils import validate_position_angle

        profile = _profile()
        profile = profile.model_copy(
            update={
                "equipment": profile.equipment.model_copy(update={"has_rotator": False})
            }
        )
        pointings = plan_mosaic(
            center_ra_hours=5.0,
            center_dec_deg=10.0,
            cols=2,
            rows=2,
            step_width_deg=0.5,
            step_height_deg=0.5,
            pa_deg=0.0,
        )
        plan = self._plan(pointings=pointings)
        # Validation accepts every pane's explicitly-stamped 0 with no
        # rotator — and emission must agree rather than rotate anyway.
        validate_position_angle(plan, profile)

        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=profile
        )
        rotates = _find_items(result, "CenterAndRotate")
        centers = _find_items(result, "Platesolving.Center, NINA.Sequencer")
        self.assertEqual(rotates, [])
        self.assertEqual(len(centers), 1)

    def test_lights_contains_acquisition_starting_and_finished_events(self):
        """Lights bracket acquisition with [light]-tagged events; tag not in name."""
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        events = _find_items(result, "SendEventInstruction")
        messages = [e["Message"] for e in events]
        # Light events carry the same kind tag as calibration events, so the
        # night loop matches the positive form rather than a missing bracket.
        self.assertIn(
            "ACQUISITION-STARTING: [light] M31 - core _plan-test123_", messages
        )
        self.assertIn(
            "ACQUISITION-FINISHED: [light] M31 - core _plan-test123_", messages
        )
        # The tag stays out of the target name — $$TARGETNAME$$ would put it
        # in the file path and split the folder.
        self.assertEqual(
            _deepsky_targets(result)[0]["Target"]["TargetName"],
            "M31 - core _plan-test123_",
        )

    def test_lights_mosaic_pane_event_carries_pointing_token(self):
        """A mosaic pane's events carry its per-pane pointing token."""
        plan = self._plan(
            pointings=[
                {"label": "core", "ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ]
        )
        result = build_sequence_lights(
            plan,
            equipment=ObservatoryEquipment(),
            profile=_profile(),
            pointing_index=2,
        )
        messages = [e["Message"] for e in _find_items(result, "SendEventInstruction")]
        self.assertIn("ACQUISITION-FINISHED: [light] M31 _plan-test123-2_", messages)

    def test_single_step_sequence_brackets_its_one_step(self):
        """A one-entry load is bracketed by RUN-STARTING and RUN-FINISHED.

        The bracket stays out of the Target area, which holds exactly the
        step; the Start area leads with the equipment connect, then the event.
        """
        from sequence_helpers import build_sequence_lights

        result = build_sequence_lights(
            self._plan(), equipment=ObservatoryEquipment(), profile=_profile()
        )
        start, target, _end = _items(result)
        start_items = start["Items"]["$values"]
        self.assertIn("ConnectAllEquipment", start_items[0]["$type"])
        self.assertEqual(start_items[1]["Message"], "RUN-STARTING: 1 step")
        self.assertEqual(len(target["Items"]["$values"]), 1)
        self.assertIn("RUN-FINISHED: 1 step complete", _event_messages(result))

    def test_lights_connects_all_equipment(self):
        """The lights target container carries ConnectAllEquipment."""
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        dsos = _deepsky_targets(result)
        self.assertEqual(len(dsos), 1)
        items = dsos[0]["Items"]["$values"]
        self.assertIn("ConnectAllEquipment", items[1]["$type"])

    def test_lights_image_object_uses_meridian_flip_trigger(self):
        """Image Object carries at least one MeridianFlipTrigger."""
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        flips = _find_items(result, "MeridianFlipTrigger")
        self.assertGreaterEqual(len(flips), 1)

    def test_lights_image_object_includes_all_autofocus_triggers(self):
        """Image Object carries all four autofocus triggers exactly once."""
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        af_filter = _find_items(result, "AutofocusAfterFilterChange, NINA.Sequencer")
        af_exposures = _find_items(result, "AutofocusAfterExposures, NINA.Sequencer")
        af_temp = _find_items(
            result, "AutofocusAfterTemperatureChangeTrigger, NINA.Sequencer"
        )
        af_hfr = _find_items(result, "AutofocusAfterHFRIncreaseTrigger, NINA.Sequencer")
        self.assertEqual(len(af_filter), 1)
        self.assertEqual(len(af_exposures), 1)
        self.assertEqual(len(af_temp), 1)
        self.assertEqual(len(af_hfr), 1)

    def test_lights_image_object_includes_center_after_drift_trigger(self):
        """The drift trigger's cadence and limit come from the plan's guiding."""
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        drift = _find_items(result, "CenterAfterDriftTrigger")
        self.assertEqual(len(drift), 1)
        self.assertEqual(
            drift[0]["AfterExposures"], plan.guiding.check_drift_every_n_exposures
        )
        self.assertEqual(drift[0]["DistanceArcMinutes"], plan.guiding.max_drift_arcmin)

    def test_lights_respects_plan_constraints(self):
        """Plan constraints flow into the horizon and altitude wait offsets."""
        plan = self._plan(
            constraints={
                "min_altitude": 45.0,
                "horizon_offset_degrees": 5.0,
            }
        )
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        waits = _find_items(result, "WaitUntilAboveHorizon")
        alts = _find_items(result, "WaitForAltitude")
        self.assertTrue(any(w["Data"]["Offset"] == 5.0 for w in waits))
        self.assertTrue(any(a["Data"]["Offset"] == 45.0 for a in alts))

    def test_lights_exposure_group_counts_down_through_an_array(self):
        """A group is bounded twice: by its batch count and by its cell.

        The loop condition restarts with the container, so an interrupted
        ``Image Object`` would shoot every group from the top again — the
        array is what remembers what is still owed.
        """
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        # declare → initialize → one cell, straight ahead of Image Object,
        # so the reads inside the safetynet resolve against all three.
        head = _lights_head(result)
        self.assertEqual(
            [_kind(i) for i in head][-3:],
            ["SetVariable", "InitializeArray", "PutArray"],
        )
        declare, initialize, cell = head[-3:]
        self.assertEqual(declare["Identifier"], "n")
        self.assertEqual(declare["OriginalDefinition"], "0")
        # Parent must come LAST (enforced by the leaf rule in nodes._add_refs):
        # the name is only stored by the setter's Parent-null branch, and the
        # node must still end up attached for N.I.N.A.'s start-time validation.
        keys = list(declare)
        self.assertLess(keys.index("Identifier"), keys.index("Parent"))
        self.assertEqual(keys[-1], "Parent")
        # the array name is an expression that must evaluate to a string
        self.assertEqual(initialize["NameExpr"]["Expression"], "'count'")
        self.assertEqual(
            (cell["IExpr"]["Expression"], cell["VExpr"]["Expression"]), ("0", "3")
        )

        # the group loops on its count AND on `n > 0`: a spent cell skips it
        (group,) = _countdown_groups(result)
        conditions = group["Conditions"]["$values"]
        loop = next(c for c in conditions if "Iterations" in c)
        while_ = next(c for c in conditions if "PredicateExpr" in c)
        self.assertEqual(loop["Iterations"], 3)
        self.assertEqual(while_["PredicateExpr"]["Expression"], "n > 0")

        # with the filter switch and the exposure behind it…
        switches = _find_items(group, "FilterWheel.SwitchFilter, NINA.Sequencer")
        self.assertEqual([s["Filter"]["_name"] for s in switches], ["L"])
        takes = _find_items(group, "Imaging.TakeExposure, NINA.Sequencer")
        self.assertEqual(
            [(t["ExposureTime"], t["ImageType"]) for t in takes], [(60.0, "LIGHT")]
        )
        # …and the countdown step: read the cell before the group (its first
        # condition check needs a value), then expose, decrement, re-read.
        self.assertEqual(
            [
                r["VExpr"]["Expression"]
                for r in _find_items(result, "SequencerPlus.GetArray")
            ],
            ["n", "n"],
        )
        self.assertEqual(len(_find_items(group, "SequencerPlus.GetArray")), 1)
        decrement = _find_items(group, "SequencerPlus.PutArray")
        self.assertEqual(len(decrement), 1)
        self.assertEqual(
            (decrement[0]["IExpr"]["Expression"], decrement[0]["VExpr"]["Expression"]),
            ("0", "n-1"),
        )

        # dither -> the native DitherAfterExposures trigger on the group
        dithers = _find_items(group, "Guider.DitherAfterExposures, NINA.Sequencer")
        self.assertEqual(len(dithers), 1)
        self.assertEqual(
            dithers[0]["AfterExposures"], plan.guiding.dither_every_n_exposures
        )

    def test_lights_plan_that_never_dithers_emits_no_trigger(self):
        """``dither_every_n_exposures: 0`` means never: no trigger at all.

        The plan accepts 0, and the group must then carry no
        ``DitherAfterExposures`` node rather than one counting to zero.
        """
        plan = self._plan(guiding={"dither_every_n_exposures": 0})
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        (group,) = _countdown_groups(result)
        self.assertEqual(
            _find_items(group, "Guider.DitherAfterExposures, NINA.Sequencer"), []
        )

    def test_sequencer_plus_nodes_all_keep_their_parent(self):
        """Every plugin node keeps its ``Parent`` — including ``SetVariable``.

        Two failure modes pin this (full story in ``nodes._add_refs``):
        without ``Parent``, ``SetVariable.Validate()`` short-circuits with
        ``Issues`` still null and N.I.N.A.'s start-time
        ``issues.AddRange(v.Issues)`` throws, aborting the start; and
        ``GetArray`` resolves its result variable with
        ``Symbol.FindSymbol(name, Parent)``, so a bare ``GetArray`` lets the
        countdown silently never advance (``LoopWhile(n > 0)`` false →
        groups skipped → zero exposures).
        """
        plan = self._plan()
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        plugin = _find_items(result, "NINA.Plugin.SequencerPlus.")
        self.assertTrue(plugin, "expected Sequencer+ nodes in a lights payload")
        without = sorted({_kind(n) for n in plugin if not n.get("Parent")})
        self.assertEqual(without, [], "plugin nodes missing a Parent reference")
        # Ordering rule (nodes._add_refs): leaves carry Parent LAST — own
        # properties must be applied before Parent, or Symbol.Identifier's
        # Parent-sensitive setter mis-stores the name (the 2026-11-15 bug:
        # `n` never defined -> every lights failure).
        for n in plugin:
            self.assertEqual(
                list(n)[-1], "Parent", f"{_kind(n)} must carry Parent last"
            )
        # Containers deliberately keep Parent BEFORE Items: their children
        # attach against a complete upward chain (Symbol reads it).
        (group,) = _countdown_groups(result)
        gkeys = list(group)
        self.assertLess(gkeys.index("Parent"), gkeys.index("Items"))
        # Core nodes too — they always carried theirs.
        takes = _find_items(result, "Imaging.TakeExposure, NINA.Sequencer")
        self.assertTrue(takes)
        self.assertTrue(all(t.get("Parent") for t in takes))

    def test_lights_countdown_cells_match_the_round_robin_groups(self):
        """Cells come from the same round-robin pass as the groups.

        ``batch_size > 1`` splits one frame's exposures across several
        groups, so cell ``i`` is what group ``i`` reads.
        """
        plan = self._plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 5},
                {"filter_name": "R", "exposure_time_seconds": 30.0, "total_count": 5},
            ],
            batch_size=2,
        )
        profile = _profile().model_copy(
            update={
                "filters": [
                    FilterInfo(name="L", position=3),
                    FilterInfo(name="Dark", position=4),
                    FilterInfo(name="R", position=5),
                ]
            }
        )
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=profile
        )
        # L2 R2 L2 R2 L1 R1 → six groups, six cells, in that order
        head = _lights_head(result)
        self.assertEqual(
            [_kind(i) for i in head][-8:],
            ["SetVariable", "InitializeArray"] + ["PutArray"] * 6,
        )
        cells = [i for i in head if _kind(i) == "PutArray"]
        self.assertEqual(
            [(c["IExpr"]["Expression"], c["VExpr"]["Expression"]) for c in cells],
            [("0", "2"), ("1", "2"), ("2", "2"), ("3", "2"), ("4", "1"), ("5", "1")],
        )
        groups = _countdown_groups(result)
        self.assertEqual(len(groups), 6)
        self.assertEqual(
            [
                next(
                    c["Iterations"]
                    for c in g["Conditions"]["$values"]
                    if "Iterations" in c
                )
                for g in groups
            ],
            [2, 2, 2, 2, 1, 1],
        )

    def test_lights_safetynet_wraps_with_park_scope_when_mount_can_park(self):
        """A parkable mount gets one FindHome ahead of SetTracking, plus park."""
        plan = self._plan()
        mount = MountDevice(connected=True, name="m", can_park=True, can_find_home=True)
        eq = ObservatoryEquipment(mount=mount)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())
        parks = _find_items(result, "ParkScope")
        homes = _find_items(result, "FindHome, NINA.Sequencer")
        self.assertGreaterEqual(len(parks), 1)
        # Home is extra, not a park fallback: exactly one, in Image Object and
        # ahead of set_tracking(0) so the rate is normalized after it.
        self.assertEqual(len(homes), 1)
        obj = _find_named(result, "Image Object")[0]
        telescope = [
            i["$type"].split(",")[0].split(".")[-1]
            for i in _find_items(obj, "Telescope.")
        ]
        self.assertIn("FindHome", telescope)
        self.assertIn("SetTracking", telescope)
        self.assertLess(telescope.index("FindHome"), telescope.index("SetTracking"))

    def test_lights_home_omitted_when_mount_cannot_find_home(self):
        """A mount that cannot find home gets no FindHome but still parks."""
        plan = self._plan()
        mount = MountDevice(
            connected=True, name="m", can_park=True, can_find_home=False
        )
        eq = ObservatoryEquipment(mount=mount)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())
        homes = _find_items(result, "FindHome, NINA.Sequencer")
        parks = _find_items(result, "ParkScope")
        self.assertEqual(homes, [])
        self.assertGreaterEqual(len(parks), 1)

    def test_lights_safetynet_emits_no_park_when_mount_cannot_park(self):
        """No park for a mount that cannot park — load_sequence rejects it.

        ``Find home`` is independent of that guard: it is gated on
        ``can_find_home`` alone, so it still appears here.
        """
        plan = self._plan()
        mount = MountDevice(
            connected=True,
            name="m",
            can_park=False,
            can_find_home=True,
        )
        eq = ObservatoryEquipment(mount=mount)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())
        parks = _find_items(result, "ParkScope")
        homes = _find_items(result, "FindHome, NINA.Sequencer")
        self.assertEqual(parks, [])
        self.assertEqual(len(homes), 1)

    def test_lights_safetynet_with_no_mount_emits_no_park(self):
        """No mount means no ParkScope and no FindHome at all."""
        plan = self._plan()
        eq = ObservatoryEquipment(mount=None)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())
        parks = _find_items(result, "ParkScope")
        homes = _find_items(result, "FindHome, NINA.Sequencer")
        self.assertEqual(parks, [])
        self.assertEqual(homes, [])

    def test_lights_with_cooler_emits_cool_camera_instruction(self):
        """A plan with the cooler on cools the camera to its setpoint."""
        plan = self._plan(cooler={"on": True, "setpoint_celsius": -15.0})
        camera = CameraDevice(
            connected=True,
            name="cam",
            can_set_temperature=True,
            temperature=20.0,
        )
        eq = ObservatoryEquipment(camera=camera)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())
        cools = _find_items(result, "CoolCamera")
        self.assertEqual(len(cools), 1)
        self.assertEqual(cools[0]["Temperature"], -15.0)

    def test_lights_cooler_off_with_has_cooler_emits_warm_camera(self):
        """A disabled cooler warms the camera instead of cooling it."""
        plan = self._plan(cooler={"on": False, "setpoint_celsius": -15.0})
        camera = CameraDevice(connected=True, name="cam", can_set_temperature=True)
        eq = ObservatoryEquipment(camera=camera)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())
        warms = _find_items(result, "WarmCamera")
        cools = _find_items(result, "CoolCamera")
        self.assertGreaterEqual(len(warms), 1)
        self.assertEqual(cools, [])

    def test_lights_without_cooler_omits_camera_temperature_instructions(self):
        """A camera with no cooler gets neither warm nor cool instructions."""
        plan = self._plan()
        camera = CameraDevice(connected=True, name="cam", can_set_temperature=False)
        eq = ObservatoryEquipment(camera=camera)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())
        warms = _find_items(result, "WarmCamera")
        cools = _find_items(result, "CoolCamera")
        self.assertEqual(warms, [])
        self.assertEqual(cools, [])

    def test_lights_parks_when_object_is_not_in_view(self):
        """Wait For Object folds the visibility check into one container.

        In view: an End set naming that container skips the wait and park.
        Out of view: it parks the mount and waits for the target to rise.
        """
        plan = self._plan(
            constraints={"min_altitude": 45.0, "horizon_offset_degrees": 5.0}
        )
        mount = MountDevice(connected=True, name="m", can_park=True)
        eq = ObservatoryEquipment(mount=mount)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())

        found = _find_named(result, "Wait For Object")
        self.assertEqual(len(found), 1, "exactly one wait-for-object container")
        obj_wait = found[0]

        items = obj_wait["Items"]["$values"]
        self.assertEqual(
            len(items), 4, "guard then park then horizon wait then altitude wait"
        )
        guard = items[0]
        conditions = guard["Conditions"]["$values"]
        kinds = [c["$type"].split(",")[0].split(".")[-1] for c in conditions]
        self.assertEqual(kinds, ["AboveHorizonCondition", "AltitudeCondition"])
        self.assertEqual(conditions[0]["Data"]["Offset"], 5.0)
        self.assertEqual(conditions[1]["Data"]["Offset"], 45.0)

        # in view -> end the Wait For Object container before park and waits run
        ends = _find_items(guard, "EndInstructionSet")
        self.assertEqual([e["InstructionSetName"] for e in ends], ["Wait For Object"])
        # out of view -> fall through to the capability-driven park
        self.assertTrue(_find_items(items[1], "ParkScope"))
        self.assertEqual(_find_items(items[1], "FindHome, NINA.Sequencer"), [])

        # and it runs after dusk, right before imaging
        dsos = _deepsky_targets(result)
        self.assertEqual(len(dsos), 1)
        dso_items = dsos[0]["Items"]["$values"]
        names = [i.get("Name") for i in dso_items]
        self.assertLess(
            names.index("Wait For Dusk"),
            names.index("Wait For Object"),
            "wait for dusk first, then wait for object",
        )
        self.assertLess(
            names.index("Wait For Object"),
            names.index("Image Object"),
            "wait for object before image object",
        )

    def test_lights_wait_for_object_omits_park_when_mount_cannot_park(self):
        """Wait For Object omits park and home for an unparkable mount."""
        plan = self._plan()
        mount = MountDevice(
            connected=True, name="m", can_park=False, can_find_home=True
        )
        eq = ObservatoryEquipment(mount=mount)
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())

        obj_wait = _find_named(result, "Wait For Object")[0]
        self.assertEqual(_find_items(obj_wait, "ParkScope"), [])
        self.assertEqual(_find_items(obj_wait, "FindHome, NINA.Sequencer"), [])

    def test_lights_waits_for_dusk_and_object_do_not_block_on_safety_monitor(self):
        """Only Image Object gates on safe acquisition; the waits do not.

        Wait For Dusk and Wait For Object never gate on the safety monitor
        nor hold on Wait-until-safe while the scope is parked.
        """
        plan = self._plan()
        eq = ObservatoryEquipment(
            mount=MountDevice(connected=True, name="m", can_park=True)
        )
        result = build_sequence_lights(plan, equipment=eq, profile=_profile())

        # Wait For Sunset is replaced by Wait For Dusk in light sequences
        self.assertEqual(_find_named(result, "Wait For Sunset"), [])

        dusk = _find_named(result, "Wait For Dusk")
        self.assertEqual(len(dusk), 1)
        self.assertEqual(_find_items(dusk[0], "WaitUntilSafe"), [])
        self.assertEqual(_find_items(dusk[0], "SafetyMonitorCondition"), [])
        # Wait For Dusk parks the scope if not dusk yet, then waits until dusk
        self.assertEqual(len(_find_items(dusk[0], "ParkScope")), 1)
        self.assertEqual(len(_find_items(dusk[0], "WaitForTime")), 1)
        dusk_conds = _find_items(dusk[0], "TimeCondition")
        self.assertEqual(len(dusk_conds), 1)
        self.assertIn("DuskProvider", dusk_conds[0]["SelectedProvider"]["$type"])

        obj_wait = _find_named(result, "Wait For Object")
        self.assertEqual(len(obj_wait), 1)
        self.assertEqual(_find_items(obj_wait[0], "WaitUntilSafe"), [])
        self.assertEqual(_find_items(obj_wait[0], "SafetyMonitorCondition"), [])
        self.assertEqual(len(_find_items(obj_wait[0], "ParkScope")), 1)

        # Wait For Object carries the meridian gate so it skips rather than waits
        # once the target has passed the meridian
        time_conds = _find_items(obj_wait[0], "TimeCondition")
        self.assertEqual(len(time_conds), 2, "meridian and dawn conditions")
        self.assertEqual(len(_find_items(obj_wait[0], "MeridianProvider")), 1)
        self.assertGreaterEqual(len(_find_items(result, "DawnProvider")), 1)

        # Image Object still gates on safe to protect the unparked scope
        img = _find_named(result, "Image Object")
        self.assertEqual(len(img), 1)
        self.assertGreaterEqual(len(_find_items(img[0], "SafetyMonitorCondition")), 1)
        self.assertGreaterEqual(len(_find_items(img[0], "WaitUntilSafe")), 1)

    def test_end_area_waits_three_minutes_then_parks_and_warms(self):
        """The End area waits one 3-minute On Safe pass, then parks and warms.

        Bounded matters: a teardown sequence completes within that one pass
        (immediately when the enclosure is already closed) instead of idling
        until sunrise, so "nothing running" stays an unambiguous state.
        """
        from nina_planner.sequence import sequence_end

        mount = MountDevice(connected=True, name="m", can_park=True)
        camera = CameraDevice(connected=True, name="cam", can_set_temperature=True)
        end = sequence_end(ObservatoryEquipment(mount=mount, camera=camera))

        # The wait lives in a nested container; the End area itself has none.
        self.assertEqual(end["Conditions"]["$values"], [], "End must not wait")

        park = _items(end)
        self.assertEqual(len(park), 1, "the End area is one park container")
        self.assertEqual(park[0]["Name"], "Park Telescope")
        self.assertIn("SequentialContainer", park[0]["$type"])

        containers = _find_items(end, "SequentialContainer")
        self.assertEqual(len(containers), 2, "park + its waiting container")
        wait = next(c for c in containers if c["Name"] == "On Safe")
        wait_types = [c["$type"] for c in wait["Conditions"]["$values"]]
        self.assertEqual(len(wait_types), 2, "safety gate + bounded loop")
        self.assertTrue(
            any("SafetyMonitorCondition" in t for t in wait_types), "gated on safe"
        )
        self.assertTrue(
            any("LoopCondition" in t for t in wait_types), "bounded, not forever"
        )
        loop = next(
            c for c in wait["Conditions"]["$values"] if "LoopCondition" in c["$type"]
        )
        self.assertEqual(loop["Iterations"], 1, "a single pass")
        self.assertEqual(loop["CompletedIterations"], 0)
        waits = _find_items(wait, "WaitForTimeSpan")
        self.assertEqual([w["Time"] for w in waits], [3 * 60], "one 3-minute pass")

        # Neither container carries a safety condition of its own — the
        # single gate lives inside the wait container — and the park warms
        # only after waiting, announcing, connecting. The park
        # re-connects here (the Start area also connects) so it is
        # self-contained even if the run never connected.
        self.assertEqual(len(_find_items(end, "SafetyMonitorCondition")), 1)
        order = [item.get("$type", "") for item in park[0]["Items"]["$values"]]
        self.assertEqual(
            len(order), 6, "wait, park-starting, connect, park, warm, park-finished"
        )
        self.assertIn("SequentialContainer", order[0])
        self.assertIn("SendEventInstruction", order[1])
        self.assertIn("ConnectAllEquipment", order[2])
        self.assertIn("ParkScope", order[3])
        self.assertIn("WarmCamera", order[4])
        self.assertIn("SendEventInstruction", order[5])
        park_messages = [
            item["Message"]
            for item in park[0]["Items"]["$values"]
            if "SendEventInstruction" in item.get("$type", "")
        ]
        self.assertEqual(park_messages, ["PARK-STARTING", "PARK-FINISHED"])
        self.assertEqual(
            [i["Message"] for i in wait["Items"]["$values"] if "Message" in i],
            ["PREPARK-DELAY: 3 min"],
            "the wait announces itself",
        )

    def test_end_area_parks_only_when_mount_can_park(self):
        """Park is the only closing maneuver: exactly one ParkScope or none.

        ``can_park=True`` gets exactly one ParkScope; anything else gets
        nothing — there is no ``Find home`` fallback, so an unparkable mount
        is caught at load time instead.
        """
        from nina_planner.sequence import sequence_end

        can_park = MountDevice(connected=True, name="m", can_park=True)
        unparkable = MountDevice(
            connected=True, name="m", can_park=False, can_find_home=True
        )

        parked = sequence_end(ObservatoryEquipment(mount=can_park))
        self.assertEqual(len(_find_items(parked, "ParkScope")), 1)
        self.assertEqual(_find_items(parked, "FindHome, NINA.Sequencer"), [])

        nothing = sequence_end(ObservatoryEquipment(mount=unparkable))
        self.assertEqual(_find_items(nothing, "ParkScope"), [])
        self.assertEqual(_find_items(nothing, "FindHome, NINA.Sequencer"), [])

        bare = sequence_end(ObservatoryEquipment(mount=None))
        self.assertEqual(_find_items(bare, "ParkScope"), [])
        self.assertEqual(_find_items(bare, "FindHome, NINA.Sequencer"), [])

    def test_end_area_warms_only_when_camera_has_cooler(self):
        """The End area warms only a camera that can set its temperature."""
        from nina_planner.sequence import sequence_end

        cooler = CameraDevice(connected=True, name="cam", can_set_temperature=True)
        no_cooler = CameraDevice(connected=True, name="cam", can_set_temperature=False)

        self.assertTrue(
            _find_items(sequence_end(ObservatoryEquipment(camera=cooler)), "WarmCamera")
        )
        self.assertEqual(
            _find_items(
                sequence_end(ObservatoryEquipment(camera=no_cooler)), "WarmCamera"
            ),
            [],
        )

    def test_darks_uses_dark_image_type(self):
        """Dark exposures take ImageType DARK inside SmartExposure."""
        from sequence_helpers import build_sequence_darks

        plan = self._plan()
        result = build_sequence_darks(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        smart = _find_items(result, "Imaging.SmartExposure, NINA.Sequencer")
        self.assertEqual(len(smart), 1)
        # SmartExposure stores ImageType inside its instructions
        takes = _find_items(smart[0], "Imaging.TakeExposure, NINA.Sequencer")
        self.assertTrue(all(t["ImageType"] == "DARK" for t in takes))

    def test_dark_payload_passes_calibration_settings_to_every_group(self):
        """Every dark group carries the reference settings in its exposure."""
        from nina_planner.sequence import target_payload_darks

        plan = self._plan(
            dark_frames=[
                {"exposure_time_seconds": 60.0, "total_count": 1},
                {"exposure_time_seconds": 120.0, "total_count": 2},
            ]
        )
        result = target_payload_darks(
            plan,
            equipment=ObservatoryEquipment(),
            profile=_profile(),
            gain=100,
            offset=25,
            binning=2,
        )

        takes = _find_items(result, "Imaging.TakeExposure, NINA.Sequencer")
        self.assertEqual(len(takes), 2)
        self.assertTrue(all(take["Gain"] == 100 for take in takes))
        self.assertTrue(all(take["Offset"] == 25 for take in takes))
        self.assertTrue(
            all(take["Binning"]["X"] == take["Binning"]["Y"] == 2 for take in takes)
        )

    def test_darks_announce_no_exposing_events(self):
        """Darks emit no EXPOSING-* bracket — only the step stays bracketed.

        The group names itself for the N.I.N.A. UI instead; lights stopped
        emitting those with the countdown, and a bracket one step family
        emits while the other does not is worse than none.
        """
        from sequence_helpers import build_sequence_darks

        for bias in (False, True):
            result = build_sequence_darks(
                self._plan(),
                equipment=ObservatoryEquipment(),
                profile=_profile(),
                bias=bias,
            )
            messages = _event_messages(result)
            self.assertEqual([m for m in messages if m.startswith("EXPOSING")], [])
            self.assertTrue(
                [m for m in messages if m.startswith("ACQUISITION-STARTING")],
                "the step still announces itself",
            )

    def test_darks_emit_one_group_per_plan_entry_in_list_order(self):
        """No round-robin for darks/bias: one group per plan entry, in order.

        Every plan entry becomes its own group with its own count;
        ``batch_size`` is deliberately ignored here — there is nothing to
        batch or interleave — so the default of 5 must not leak in and split
        these entries the way it does lights. Every count below EXCEEDS that
        batch size on purpose: at counts ≤ 5 a round-robin emits one entry
        per count and looks identical to the correct behaviour, so this test
        would pass with the very regression it exists to catch.
        """
        from sequence_helpers import build_sequence_darks

        plan = self._plan(
            dark_frames=[
                {"exposure_time_seconds": 60.0, "total_count": 7},
                {"exposure_time_seconds": 120.0, "total_count": 8},
            ],
            bias_frames=[{"total_count": 6}, {"total_count": 9}],
        )
        self.assertEqual(plan.batch_size, 5)
        for bias, expected in (
            (False, [(7, 60.0), (8, 120.0)]),
            # a bias has no exposure_time_seconds: the camera's shutter
            # decides, so the group reads 0
            (True, [(6, 0), (9, 0)]),
        ):
            result = build_sequence_darks(
                plan,
                equipment=ObservatoryEquipment(),
                profile=_profile(),
                bias=bias,
            )
            groups = _find_items(result, "Imaging.SmartExposure, NINA.Sequencer")
            got = [
                (
                    g["Conditions"]["$values"][0]["Iterations"],
                    _find_items(g, "Imaging.TakeExposure, NINA.Sequencer")[0][
                        "ExposureTime"
                    ],
                )
                for g in groups
            ]
            self.assertEqual(got, expected, "bias" if bias else "darks")

    def test_darks_groups_carry_the_lights_group_name(self):
        """Each dark/bias entry wears the same container name lights use.

        So the N.I.N.A. UI reads both step families alike.
        """
        from sequence_helpers import build_sequence_darks

        plan = self._plan(
            dark_frames=[
                {"exposure_time_seconds": 60.0, "total_count": 2},
                {"exposure_time_seconds": 120.0, "total_count": 3},
            ],
            bias_frames=[{"total_count": 4}],
        )
        lights = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        self.assertTrue(_find_named(lights, "Exposure Group"), "lights use it")
        for bias, expected in ((False, 2), (True, 1)):
            result = build_sequence_darks(
                plan,
                equipment=ObservatoryEquipment(),
                profile=_profile(),
                bias=bias,
            )
            groups = _find_named(result, "Exposure Group")
            self.assertEqual(len(groups), expected, "bias" if bias else "darks")
            for group in groups:
                # The wrapper carries no condition of its own: the count
                # stays on the SmartExposure inside, which keeps the name
                # the state summary looks up first
                # (sequence_state._exposure_group).
                self.assertEqual(group["Conditions"]["$values"], [])
                (smart,) = _find_items(group, "Imaging.SmartExposure, NINA.Sequencer")
                self.assertEqual(smart["Name"], "Smart Exposure")

    def test_darks_with_bias_flag_uses_bias_image_type(self):
        """The bias flag switches SmartExposure's ImageType to BIAS."""
        from sequence_helpers import build_sequence_darks

        plan = self._plan()
        result = build_sequence_darks(
            plan, equipment=ObservatoryEquipment(), profile=_profile(), bias=True
        )
        smart = _find_items(result, "Imaging.SmartExposure, NINA.Sequencer")
        self.assertEqual(len(smart), 1)
        takes = _find_items(smart[0], "Imaging.TakeExposure, NINA.Sequencer")
        self.assertTrue(all(t["ImageType"] == "BIAS" for t in takes))

    def test_darks_switch_to_the_profiles_dark_filter(self):
        """The Dark filter's position comes from the profile, not a hardcode."""
        from sequence_helpers import build_sequence_darks

        plan = self._plan()
        for bias in (False, True):
            result = build_sequence_darks(
                plan, equipment=ObservatoryEquipment(), profile=_profile(), bias=bias
            )
            switches = _find_items(result, "FilterWheel.SwitchFilter, NINA.Sequencer")
            self.assertTrue(switches, "darks switch the wheel to the Dark filter")
            self.assertEqual(
                [s["Filter"]["_name"] for s in switches], ["Dark"] * len(switches)
            )
            self.assertEqual(
                [s["Filter"]["_position"] for s in switches], [4] * len(switches)
            )

    def test_darks_cover_variant_wraps_exposures_in_the_cover(self):
        """The cover method closes, exposes with the wheel untouched, reopens.

        It needs no ``Dark`` filter slot.
        """
        from sequence_helpers import build_sequence_darks

        plan = self._plan()
        no_dark_slot = _profile().model_copy(
            update={"filters": [FilterInfo(name="L", position=3)]}
        )
        for bias in (False, True):
            result = build_sequence_darks(
                plan,
                equipment=ObservatoryEquipment(),
                profile=no_dark_slot,
                bias=bias,
                variant="cover",
            )
            covers = _find_items(result, "FlatDevice.")
            self.assertEqual(
                [c["$type"].split(",")[0].split(".")[-1] for c in covers],
                ["CloseCover", "OpenCover"],
                "close, then expose, then reopen — in document order",
            )
            # The wheel stays where it was — but SmartExposure still needs
            # its Items[0] SwitchFilter child, so it carries Filter=null
            # (N.I.N.A. skips it) instead of being absent, which would throw
            # out of Validate() and abort the run (live-proven 2026-11-16).
            switches = _find_items(result, "FilterWheel.SwitchFilter, NINA.Sequencer")
            self.assertTrue(switches, "SmartExposure always carries its switch child")
            self.assertTrue(
                all(s["Filter"] is None for s in switches),
                "null filter = wheel untouched",
            )
            smart = _find_items(result, "Imaging.SmartExposure, NINA.Sequencer")
            self.assertTrue(smart)
            takes = _find_items(smart[0], "Imaging.TakeExposure, NINA.Sequencer")
            expected = "BIAS" if bias else "DARK"
            self.assertTrue(all(t["ImageType"] == expected for t in takes))

    def test_darks_shutter_variant_exposes_without_filter_wheel_or_cover(self):
        """The shutter method exposes with no cover and no wheel movement.

        It relies on the camera's shutter and needs no ``Dark`` filter slot.
        """
        from sequence_helpers import build_sequence_darks

        plan = self._plan()
        no_dark_slot = _profile().model_copy(
            update={"filters": [FilterInfo(name="L", position=3)]}
        )
        for bias in (False, True):
            result = build_sequence_darks(
                plan,
                equipment=ObservatoryEquipment(),
                profile=no_dark_slot,
                bias=bias,
                variant="shutter",
            )
            # No cover operations
            self.assertEqual(_find_items(result, "FlatDevice."), [])
            # The wheel stays where it was — expressed as a Filter=null
            # SwitchFilter child (skipped by N.I.N.A.), never as an absent
            # child, which would abort the run (see the cover test above).
            switches = _find_items(result, "FilterWheel.SwitchFilter, NINA.Sequencer")
            self.assertTrue(switches, "SmartExposure always carries its switch child")
            self.assertTrue(
                all(s["Filter"] is None for s in switches),
                "null filter = wheel untouched",
            )
            smart = _find_items(result, "Imaging.SmartExposure, NINA.Sequencer")
            self.assertTrue(smart)
            takes = _find_items(smart[0], "Imaging.TakeExposure, NINA.Sequencer")
            expected = "BIAS" if bias else "DARK"
            self.assertTrue(all(t["ImageType"] == expected for t in takes))

    def test_darks_reject_an_unknown_variant(self):
        """An unknown darks variant raises ValueError naming that variant."""
        from sequence_helpers import build_sequence_darks

        with self.assertRaises(ValueError) as ctx:
            build_sequence_darks(
                self._plan(),
                equipment=ObservatoryEquipment(),
                profile=_profile(),
                variant="lens",
            )
        self.assertIn("lens", str(ctx.exception))

    def test_darks_start_area_parks_scope_when_mount_can_park(self):
        """A darks sequence with a parkable mount emits at least one park."""
        from sequence_helpers import build_sequence_darks

        plan = self._plan()
        mount = MountDevice(connected=True, name="m", can_park=True)
        eq = ObservatoryEquipment(mount=mount)
        result = build_sequence_darks(plan, equipment=eq, profile=_profile())
        parks = _find_items(result, "ParkScope")
        self.assertGreaterEqual(len(parks), 1)

    def test_flats_dawn_uses_sunrise_wait_and_dawn_azimuth(self):
        """Dawn flats skip daytime with a sunset wait, then wait for dawn."""
        from sequence_helpers import build_sequence_flats

        plan = self._plan()
        result = build_sequence_flats(
            plan,
            equipment=ObservatoryEquipment(),
            profile=_profile(),
            dusk=False,
        )
        # Dawn flats skip the daytime with a Wait For Sunset container, then
        # Wait For Time waits for dawn (DawnProvider), not sunset.
        dawn = _find_items(result, "DawnProvider")
        sunset = _find_items(result, "SunsetProvider")
        self.assertGreaterEqual(len(dawn), 1)
        self.assertGreaterEqual(len(sunset), 1)

    def test_flats_dusk_uses_sunset_wait_and_dusk_azimuth(self):
        """Dusk flats wait for sunset and never reference dawn."""
        from sequence_helpers import build_sequence_flats

        plan = self._plan()
        result = build_sequence_flats(
            plan,
            equipment=ObservatoryEquipment(),
            profile=_profile(),
            dusk=True,
        )
        sunset = _find_items(result, "SunsetProvider")
        dawn = _find_items(result, "DawnProvider")
        self.assertGreaterEqual(len(sunset), 1)
        self.assertEqual(dawn, [])

    def test_flats_waits_do_not_block_on_safety_monitor(self):
        """Only Image Flats gates on safe acquisition, not the flat waits.

        Wait For Sunset and Wait For Dawn never gate on the safety monitor
        nor hold on Wait-until-safe while the scope is parked.
        """
        from sequence_helpers import build_sequence_flats

        plan = self._plan()
        mount = MountDevice(connected=True, name="m", can_park=True)
        eq = ObservatoryEquipment(mount=mount)

        # Dusk flats
        dusk_res = build_sequence_flats(
            plan, equipment=eq, profile=_profile(), dusk=True
        )
        dusk_sunset = _find_named(dusk_res, "Wait For Sunset")
        self.assertEqual(len(dusk_sunset), 1)
        self.assertEqual(_find_items(dusk_sunset[0], "WaitUntilSafe"), [])
        self.assertEqual(_find_items(dusk_sunset[0], "SafetyMonitorCondition"), [])
        self.assertEqual(len(_find_items(dusk_sunset[0], "ParkScope")), 1)

        dusk_img = _find_named(dusk_res, "Image Flats")
        self.assertEqual(len(dusk_img), 1)
        self.assertGreaterEqual(len(_find_items(dusk_img[0], "WaitUntilSafe")), 1)

        # Dawn flats
        dawn_res = build_sequence_flats(
            plan, equipment=eq, profile=_profile(), dusk=False
        )
        dawn_sunset = _find_named(dawn_res, "Wait For Sunset")
        self.assertEqual(len(dawn_sunset), 1)
        self.assertEqual(_find_items(dawn_sunset[0], "WaitUntilSafe"), [])
        self.assertEqual(_find_items(dawn_sunset[0], "SafetyMonitorCondition"), [])
        self.assertEqual(len(_find_items(dawn_sunset[0], "ParkScope")), 1)

        dawn_wait = _find_named(dawn_res, "Wait For Dawn")
        self.assertEqual(len(dawn_wait), 1)
        self.assertEqual(_find_items(dawn_wait[0], "WaitUntilSafe"), [])
        self.assertEqual(_find_items(dawn_wait[0], "SafetyMonitorCondition"), [])
        self.assertEqual(len(_find_items(dawn_wait[0], "ParkScope")), 1)

        dawn_img = _find_named(dawn_res, "Image Flats")
        self.assertEqual(len(dawn_img), 1)
        self.assertGreaterEqual(len(_find_items(dawn_img[0], "WaitUntilSafe")), 1)

    def test_flats_shoot_order_reverses_at_dusk(self):
        """Dawn flats shoot in plan list order; dusk flats reverse it.

        Narrowband/darker filters shoot first while twilight is brightest,
        broadband last as it darkens.
        """
        from sequence_helpers import build_sequence_flats

        from nina_planner.models.profile import FilterInfo

        plan = self._plan(
            flat_frames=[
                {"filter_name": "L", "total_count": 10},
                {"filter_name": "R", "total_count": 10},
                {"filter_name": "G", "total_count": 10},
                {"filter_name": "B", "total_count": 10},
                {"filter_name": "Ha", "total_count": 10},
            ]
        )
        eq = ObservatoryEquipment()
        profile = _profile()
        profile.filters = [
            FilterInfo(name=n, position=i)
            for i, n in enumerate(["L", "R", "G", "B", "Ha", "Dark"])
        ]

        # Dawn: exact list order (L -> R -> G -> B -> Ha)
        dawn_res = build_sequence_flats(plan, equipment=eq, profile=profile, dusk=False)
        dawn_switches = _find_items(dawn_res, "SwitchFilter")
        dawn_order = [s["Filter"]["_name"] for s in dawn_switches]
        self.assertEqual(dawn_order, ["L", "R", "G", "B", "Ha"])

        # Dusk: reversed list order (Ha -> B -> G -> R -> L)
        dusk_res = build_sequence_flats(plan, equipment=eq, profile=profile, dusk=True)
        dusk_switches = _find_items(dusk_res, "SwitchFilter")
        dusk_order = [s["Filter"]["_name"] for s in dusk_switches]
        self.assertEqual(dusk_order, ["Ha", "B", "G", "R", "L"])

    def test_flats_emit_one_group_per_plan_entry_in_shoot_order(self):
        """One SkyFlat per plan entry, in shoot order — no round-robin.

        List order at dawn, reversed at dusk; ``plan.batch_size`` is
        ignored, since batching is a lights concern.
        """
        from sequence_helpers import build_sequence_flats

        plan = self._plan(
            flat_frames=[
                {"filter_name": "L", "total_count": 4},
                {"filter_name": "Ha", "total_count": 7},
            ]
        )
        self.assertEqual(plan.batch_size, 5)
        profile = _profile()
        profile.filters = [
            FilterInfo(name=n, position=i) for i, n in enumerate(["L", "Ha", "Dark"])
        ]
        for dusk, expected in (
            (False, [("L", 4), ("Ha", 7)]),
            (True, [("Ha", 7), ("L", 4)]),
        ):
            result = build_sequence_flats(
                plan,
                equipment=ObservatoryEquipment(),
                profile=profile,
                dusk=dusk,
            )
            groups = _find_items(result, "FlatDevice.SkyFlat")
            got = [
                (
                    _find_items(g, "FilterWheel.SwitchFilter")[0]["Filter"]["_name"],
                    _find_items(g, "Conditions.LoopCondition")[0]["Iterations"],
                )
                for g in groups
            ]
            self.assertEqual(got, expected, "dusk" if dusk else "dawn")


class CoordinateHelpersTest(unittest.TestCase):
    """The radec/coord helpers, covered through ``sequence_deepsky``.

    They aren't directly imported elsewhere, so the tests go through the
    public entry point that uses them.
    """

    def test_negative_declination_sets_negative_flag(self):
        """A negative declination sets NegativeDec and keeps its magnitude."""
        plan = ObservationPlan(
            plan_id="plan-test123",
            target="Test",
            pointings=[{"ra_hours": 5.0, "dec_deg": -10.0}],
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        dso = _deepsky_targets(result)[0]
        coords = dso["Target"]["InputCoordinates"]
        self.assertTrue(coords["NegativeDec"])
        self.assertEqual(coords["DecDegrees"], 10)
        self.assertEqual(coords["RAHours"], 5)

    def test_fractional_minutes_and_seconds_extracted(self):
        """Fractional hours and degrees split into exact minutes and seconds."""
        plan = ObservationPlan(
            plan_id="plan-test123",
            target="Test",
            pointings=[{"ra_hours": 5.575, "dec_deg": 10.0125}],
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        result = build_sequence_lights(
            plan, equipment=ObservatoryEquipment(), profile=_profile()
        )
        coords = _deepsky_targets(result)[0]["Target"]["InputCoordinates"]
        # 0.575 hours = 34.5 minutes → 34 minutes, 30 seconds
        self.assertEqual(coords["RAMinutes"], 34)
        self.assertEqual(coords["RASeconds"], 30)
        # 0.0125 degrees = 0.75 minutes → 0 minutes, 45 seconds
        self.assertEqual(coords["DecMinutes"], 0)
        self.assertEqual(coords["DecSeconds"], 45)


class RoundRobinEdgeCasesTest(unittest.TestCase):
    """Edge cases for ``_round_robin``: empty, oversized, uneven counts."""

    def test_empty_exposures_returns_empty(self):
        """No exposures means no entries, whatever the batch size."""
        from nina_planner.sequence import _round_robin

        self.assertEqual(_round_robin([], batch_size=0), [])
        self.assertEqual(_round_robin([], batch_size=2), [])

    def test_batch_size_larger_than_count_emits_single_entry(self):
        """A batch larger than the count yields one full-count entry each."""
        from nina_planner.sequence import _round_robin

        exps = [_Exp("L", 60.0, 2), _Exp("R", 60.0, 2)]
        self.assertEqual(
            _round_robin(exps, batch_size=10),
            [(2, 60.0, "L"), (2, 60.0, "R")],
        )

    def test_uneven_counts_across_filters(self):
        """An exhausted filter drops out while the other keeps batching."""
        from nina_planner.sequence import _round_robin

        exps = [_Exp("L", 60.0, 5), _Exp("R", 60.0, 2)]
        # batch_size=2, R exhausts at iter 1; L continues with 2 + 1
        self.assertEqual(
            _round_robin(exps, batch_size=2),
            [
                (2, 60.0, "L"),
                (2, 60.0, "R"),
                (2, 60.0, "L"),
                (1, 60.0, "L"),
            ],
        )


class BuildSequenceManyTest(unittest.TestCase):
    """A list of payloads becomes one sequence under a single Target area.

    Payloads land in order, under an End area that always parks — and an
    empty payload list is exactly the park.
    """

    @staticmethod
    def _end_types(result: dict) -> list[str]:
        """``$type`` of every teardown step inside the End park container.

        The End area holds a single ``Park Telescope`` container, whose
        children do the parking.
        """
        end = _items(result)[2]["Items"]["$values"]
        if [i.get("Name") for i in end] != ["Park Telescope"]:
            raise AssertionError(f"End area must be the park, got {end}")
        return [i["$type"] for i in end[0]["Items"]["$values"]]

    def test_flattens_payloads_into_one_target_area_in_order(self):
        """Payloads land in one Target area in order; Start and End wrap them."""
        from nina_planner.sequence import (
            build_sequence_many,
            target_payload_darks,
            target_payload_lights,
        )

        equipment = _park_equipment()
        plan = _plan()
        payloads = [
            target_payload_lights(plan, equipment, _profile()),
            target_payload_darks(plan, equipment, _profile()),
            target_payload_darks(plan, equipment, _profile(), bias=True),
        ]

        result = build_sequence_many(equipment, payloads)

        areas = [item["Name"] for item in result["Items"]["$values"]]
        self.assertEqual(areas, ["Start Sequence", "Target Sequence", "End Sequence"])
        steps = _items(result)[1]["Items"]["$values"]
        self.assertEqual(len(steps), 3, "steps in list order, nothing merged")
        self.assertIn("DeepSkyObjectContainer", steps[0]["$type"])
        self.assertIn(
            "_plan-test123_", steps[0]["Target"]["TargetName"], "lights step first"
        )
        self.assertIn("DeepSkyObjectContainer", steps[1]["$type"])
        self.assertIn("DeepSkyObjectContainer", steps[2]["$type"])
        # Calibration containers are plan-level and named by kind.
        self.assertEqual(steps[1]["Name"], "Dark Sequence")
        self.assertEqual(steps[2]["Name"], "Bias Sequence")

        end_types = self._end_types(result)
        self.assertTrue(any("ParkScope" in t for t in end_types), "End parks")
        self.assertTrue(any("WarmCamera" in t for t in end_types), "End warms")

    def test_still_parks_when_a_payload_is_empty(self):
        """An empty payload contributes no steps, but End still parks."""
        from nina_planner.sequence import build_sequence_many

        equipment = _park_equipment()
        result = build_sequence_many(equipment, [[]])
        self.assertEqual(_items(result)[1]["Items"]["$values"], [])
        end_types = self._end_types(result)
        self.assertTrue(any("ParkScope" in t for t in end_types))

    def test_run_is_bracketed_by_starting_and_finished_events(self):
        """RUN-STARTING follows the connect; RUN-FINISHED heads the End area.

        The End area is the only place N.I.N.A. reaches when nothing in the
        run is left, so it is the trustworthy end-of-run signal.
        """
        from nina_planner.sequence import (
            build_sequence_many,
            target_payload_darks,
            target_payload_lights,
        )

        equipment = _park_equipment()
        plan = _plan()
        payloads = [
            target_payload_lights(plan, equipment, _profile()),
            target_payload_darks(plan, equipment, _profile()),
            target_payload_darks(plan, equipment, _profile(), bias=True),
        ]

        result = build_sequence_many(equipment, payloads)

        start, target, end = _items(result)
        start_items = start["Items"]["$values"]
        self.assertIn("ConnectAllEquipment", start_items[0]["$type"])
        self.assertEqual(start_items[1]["Message"], "RUN-STARTING: 3 steps")
        park = end["Items"]["$values"]
        self.assertEqual([i["Name"] for i in park], ["Park Telescope"])
        self.assertEqual(
            park[0]["Items"]["$values"][0]["Message"],
            "RUN-FINISHED: 3 steps complete",
        )
        # The bracket wraps the run rather than joining it: the Target area
        # still holds exactly the steps, with no event to parse out of them.
        self.assertEqual(len(target["Items"]["$values"]), 3)
        self.assertEqual(
            [m for m in _event_messages(target) if m.startswith("RUN-")], []
        )
        # RUN-FINISHED precedes the bounded wait and the park.
        self.assertIn("SendEventInstruction", park[0]["Items"]["$values"][0]["$type"])

    def test_step_count_counts_only_entries_that_produced_steps(self):
        """The step count ignores payload entries that produced no steps."""
        from nina_planner.sequence import (
            build_sequence_many,
            target_payload_lights,
        )

        equipment = _park_equipment()
        payloads = [
            [],  # e.g. an entry already complete in `remaining` mode
            target_payload_lights(_plan(), equipment, _profile()),
        ]

        messages = _event_messages(build_sequence_many(equipment, payloads))

        self.assertIn("RUN-STARTING: 1 step", messages)
        self.assertIn("RUN-FINISHED: 1 step complete", messages)

    def test_park_and_empty_entries_emit_no_run_events(self):
        """A park must never read as a finished run.

        The agent would re-plan immediately after being told to close down.
        """
        from nina_planner.sequence import build_sequence_many

        equipment = _park_equipment()
        for result in (
            build_sequence_many(equipment, []),
            build_sequence_many(equipment, [[]]),
        ):
            self.assertEqual(
                [m for m in _event_messages(result) if m.startswith("RUN-")],
                [],
                "park-equivalent sequences must not bracket a run",
            )

    def test_darks_target_area_holds_the_container_directly(self):
        """Darks hold their container directly — no second Target area.

        The payload form is a plain list, so the wrapper is gone.
        """
        from sequence_helpers import build_sequence_darks

        result = build_sequence_darks(_plan(), _park_equipment(), _profile())
        children = _items(result)[1]["Items"]["$values"]
        self.assertEqual(len(children), 1)
        self.assertIn("DeepSkyObjectContainer", children[0]["$type"])


class FullModeInventoryTest(unittest.IsolatedAsyncioTestCase):
    """Full-mode advisories use collision-aware project/request inventory."""

    async def test_ambiguous_pane_does_not_produce_already_complete_note(self):
        """A collision is not a completion claim, but an owned pane is."""
        from nina_planner.tools.sequence import _full_mode_note

        mosaic_id = "plan-sequence123"
        collision_id = f"{mosaic_id}-1"
        plan = _plan(
            plan_id=mosaic_id,
            pointings=[
                {"ra_hours": 5.0, "dec_deg": 10.0},
                {"ra_hours": 5.5, "dec_deg": 10.5},
            ],
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
        )
        inventory = {mosaic_id: 2, collision_id: 1}
        now = datetime(2026, 10, 22, tzinfo=UTC)
        ambiguous = {
            "image_type": "LIGHT",
            "file_path": f"/landing/_{collision_id}_/frame.fits.fz",
            "duration": "60.0",
            "filter_name": "L",
            "exposure_start_utc": "2026-10-22T00:00:00Z",
        }
        owned = {
            **ambiguous,
            "file_path": f"/landing/_{mosaic_id}-2_/frame.fits.fz",
        }

        with patch(
            "nina_planner.tools.sequence.metadata.read_metadata",
            new=AsyncMock(return_value=[ambiguous]),
        ):
            ambiguous_note = await _full_mode_note(plan, "light", 1, 1, now, inventory)
        with patch(
            "nina_planner.tools.sequence.metadata.read_metadata",
            new=AsyncMock(return_value=[owned]),
        ):
            owned_note = await _full_mode_note(plan, "light", 2, 1, now, inventory)

        self.assertEqual(ambiguous_note, "")
        self.assertIn("already complete", owned_note)


if __name__ == "__main__":
    unittest.main()
