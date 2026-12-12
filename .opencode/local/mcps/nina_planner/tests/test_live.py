"""Live integration tests against a running NINA instance."""

import asyncio
import json
import time
import unittest
from pathlib import Path

import pytest
from conftest import requires_windows_interop, windows_interop_available

from nina_planner.models.request import SequenceRequest
from nina_planner.server import (
    get_events,
    get_logs,
    get_nina_status,
    get_plan_progress,
    get_sequence_state,
    get_site_profile,
    load_sequence,
    start_nina,
    stop_nina,
    stop_sequence,
)
from nina_planner.tools.equipment import connect_equipment, get_site_equipment_status

_FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _is_running(state) -> bool:
    if isinstance(state, dict) and "running" in state:
        return bool(state["running"])
    if isinstance(state, dict):
        if state.get("Status") == "RUNNING":
            return True
        return any(_is_running(v) for v in state.values())
    if isinstance(state, list):
        return any(_is_running(item) for item in state)
    return False


def _wait_for_sequence_running(expected: bool, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    state = None
    while time.monotonic() < deadline:
        state = asyncio.run(get_sequence_state())
        if _is_running(state) is expected:
            return state
        time.sleep(0.25)
    raise AssertionError(
        f"sequence did not become {'running' if expected else 'stopped'} "
        f"within {timeout}s; last state: {state!r}"
    )


def _wait_for_nina_status(*, running: bool, timeout: float = 120.0):
    deadline = time.monotonic() + timeout
    status = None
    while time.monotonic() < deadline:
        status = asyncio.run(get_nina_status())
        if status["running"] is running:
            return status
        time.sleep(0.5)
    raise AssertionError(
        "NINA did not reach the expected status "
        f"(running={running}) within {timeout}s; last status: {status!r}"
    )


@pytest.mark.live
class LiveNinaTest(unittest.TestCase):
    """REST API tests that require a reachable NINA instance."""

    @classmethod
    def setUpClass(cls):
        """Start NINA when this host can, else skip the whole class."""
        status = asyncio.run(get_nina_status())
        if status["running"]:
            # NINA is up, so the REST-only tests can run even when Windows
            # interop is unavailable (a remote NINA is simply not visible as a
            # local process; the REST API is authoritative).
            pass
        elif windows_interop_available():
            if not status["running"]:
                asyncio.run(start_nina())
        else:
            # Nothing can be tested: NINA is down and this host has no Windows
            # interop to launch it (e.g. a Mac driving a remote endpoint). Skip
            # instead of erroring so the interop tests do not take the class down.
            raise unittest.SkipTest(
                "NINA is not running (REST API unresponsive) and Windows interop "
                "is unavailable to launch it (no cmd.exe/tasklist.exe on PATH)."
            )
        _wait_for_nina_status(running=True)
        connect_result = asyncio.run(connect_equipment())
        status = asyncio.run(get_site_equipment_status())
        failures = []
        if connect_result.error:
            failures.append(f"connect error: {connect_result.error}")
        if connect_result.failed:
            failures.append(
                "connect failed devices: " + ", ".join(connect_result.failed)
            )
        if not connect_result.all_connected:
            failures.append("connect outcome unverified: all_connected=False")
        if status.error:
            failures.append(f"equipment status read failed: {status.error}")
        if status.mount is None:
            failures.append("mount state unreported: mount=None")
        elif not status.mount.connected:
            failures.append("mount is disconnected: connected=False")
        if failures:
            raise unittest.SkipTest(
                "Live NINA equipment setup failed: " + "; ".join(failures)
            )

    def test_get_nina_status(self):
        """get_nina_status reports running and lifecycle control."""
        result = asyncio.run(get_nina_status())
        self.assertIsInstance(result, dict)
        self.assertIn("running", result)
        self.assertIn("lifecycle_control_available", result)

    # @pytest.mark.skip
    @requires_windows_interop
    def test_zz_stop_and_restart_nina(self):
        """Stopping and restarting NINA through the lifecycle API."""
        initial_status = asyncio.run(get_nina_status())
        if not initial_status["running"]:
            self.skipTest("NINA must already be running and reachable for this test")

        try:
            result = asyncio.run(stop_nina())
            self.assertTrue(result["stopped"], result["summary"])
            _wait_for_nina_status(running=False)

            result = asyncio.run(start_nina())
            self.assertIn("launched NINA", result["summary"])
            _wait_for_nina_status(running=True)
        finally:
            status = asyncio.run(get_nina_status())
            if not status["running"]:
                asyncio.run(start_nina())
            _wait_for_nina_status(running=True)

    def test_get_site_equipment_status(self):
        """Equipment status carries the mount and camera sections."""
        result = asyncio.run(get_site_equipment_status())
        result_dict = result.model_dump()
        self.assertIn("mount", result_dict)
        self.assertIn("camera", result_dict)

    def test_get_site_profile(self):
        """Site profile carries profile_name and site."""
        result = asyncio.run(get_site_profile())
        result_dict = result.model_dump()
        self.assertIn("profile_name", result_dict)
        self.assertIn("site", result_dict)

    def test_get_sequence_state(self):
        """Sequence state comes back as a dict or a list."""
        result = asyncio.run(get_sequence_state())
        self.assertIsInstance(result, (dict, list))

    def test_sequence_summary_invariants(self):
        """A loaded sequence reports one step with a plan id and exposure."""
        plan_path = str(_FIXTURES_DIR / "veil.json")
        asyncio.run(
            load_sequence(
                [SequenceRequest(plan=plan_path, action="light", mode="full")]
            )
        )
        summary = asyncio.run(get_sequence_state())
        self.assertEqual(summary["step_count"], 1)
        for step in summary["steps"]:
            self.assertIsNotNone(step["plan_id"])
            self.assertGreater(step["exposure"]["total"], 0)
        asyncio.run(stop_sequence())

    def test_get_events(self):
        """get_events returns a list for a recent window."""
        result = asyncio.run(get_events(since=60))
        self.assertIsInstance(result, list)

    def test_get_logs(self):
        """get_logs returns a list for a recent window."""
        result = asyncio.run(get_logs(since=60))
        self.assertIsInstance(result, list)

    def test_stop_sequence(self):
        """stop_sequence answers with a string summary."""
        result = asyncio.run(stop_sequence())
        self.assertIsInstance(result, str)

    def test_run_light_sequence(self):
        """Loading a light sequence reports success and a state payload."""
        plan_path = str(_FIXTURES_DIR / "veil.json")
        result = asyncio.run(
            load_sequence(
                [SequenceRequest(plan=plan_path, action="light", mode="full")]
            )
        )
        self.assertIn("Sequence loaded", result)
        state = asyncio.run(get_sequence_state())
        self.assertIsInstance(state, (dict, list))
        asyncio.run(stop_sequence())

    def test_run_dark_sequence(self):
        """Loading a dark sequence reports success and a state payload."""
        plan_path = str(_FIXTURES_DIR / "veil.json")
        result = asyncio.run(
            load_sequence([SequenceRequest(plan=plan_path, action="dark", mode="full")])
        )
        self.assertIn("Sequence loaded", result)
        state = asyncio.run(get_sequence_state())
        self.assertIsInstance(state, (dict, list))
        asyncio.run(stop_sequence())

    def test_run_bias_sequence(self):
        """Loading a bias sequence reports success and a state payload."""
        plan_path = str(_FIXTURES_DIR / "veil.json")
        result = asyncio.run(
            load_sequence([SequenceRequest(plan=plan_path, action="bias", mode="full")])
        )
        self.assertIn("Sequence loaded", result)
        state = asyncio.run(get_sequence_state())
        self.assertIsInstance(state, (dict, list))
        asyncio.run(stop_sequence())

    def test_run_dawn_flat_sequence(self):
        """Loading a dawn-flat sequence reports success and state."""
        plan_path = str(_FIXTURES_DIR / "veil.json")
        result = asyncio.run(
            load_sequence(
                [
                    SequenceRequest(
                        plan=plan_path, action="flat", variant="dawn", mode="full"
                    )
                ]
            )
        )
        self.assertIn("Sequence loaded", result)
        state = asyncio.run(get_sequence_state())
        self.assertIsInstance(state, (dict, list))
        asyncio.run(stop_sequence())

    def test_run_dusk_flat_sequence(self):
        """Loading a dusk-flat sequence reports success and state."""
        plan_path = str(_FIXTURES_DIR / "veil.json")
        result = asyncio.run(
            load_sequence(
                [
                    SequenceRequest(
                        plan=plan_path, action="flat", variant="dusk", mode="full"
                    )
                ]
            )
        )
        self.assertIn("Sequence loaded", result)
        state = asyncio.run(get_sequence_state())
        self.assertIsInstance(state, (dict, list))
        asyncio.run(stop_sequence())

    def test_get_plan_progress(self):
        """Veil fixture progress names the target and all four frame types."""
        plan_path = str(_FIXTURES_DIR / "veil.json")
        result = asyncio.run(get_plan_progress(file_path=plan_path))
        self.assertIsInstance(result, dict)
        self.assertIn("plan_id", result)
        self.assertIn("pointing_count", result)
        self.assertIn("target", result)
        self.assertIn("pointings", result)
        self.assertEqual(result["target"], "Veil Nebula")
        self.assertIsInstance(result["pointings"], list)
        first = result["pointings"][0]
        self.assertIn("pointing_index", first)
        self.assertIsInstance(first["frame_types"], dict)
        for frame_type in ("light", "flat", "dark", "bias"):
            self.assertIn(frame_type, first["frame_types"])

    def test_enter_teardown(self):
        """An empty load builds the park teardown, not a target sequence."""
        result = asyncio.run(load_sequence())
        self.assertIn("`park` sequence loaded", result)
        # The summary only counts Target Sequence items, and a park lives in
        # End Sequence_Container — so step_count is legitimately 0 for it.
        # Assert the shape the summary really has, then find the park node in
        # the raw payload to prove the teardown sequence is what got loaded.
        state = asyncio.run(get_sequence_state())
        self.assertIsInstance(state, dict)
        self.assertFalse(state["running"])
        raw = asyncio.run(get_sequence_state(detail="raw"))
        self.assertIn("Park Telescope_Container", json.dumps(raw))
        asyncio.run(stop_sequence())
