"""Tests for deterministic plan-token inventory loading."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nina_planner.models.plan import ObservationPlan
from nina_planner.plan_utils import load_plan_token_inventory


def _payload(plan_id: str, pointing_count: int = 1) -> dict:
    return {
        "plan_id": plan_id,
        "target": "M31",
        "pointings": [
            {"ra_hours": 0.71, "dec_deg": 41.27} for _ in range(pointing_count)
        ],
        "light_frames": [
            {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
        ],
        "flat_frames": [{"filter_name": "L", "total_count": 1}],
        "dark_frames": [{"exposure_time_seconds": 60.0, "total_count": 1}],
        "bias_frames": [{"total_count": 1}],
    }


def _write_plan(path: Path, plan_id: str, pointing_count: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_payload(plan_id, pointing_count)), encoding="utf-8")
    return path


class LoadPlanTokenInventoryTest(unittest.IsolatedAsyncioTestCase):
    """Verify source ordering, filtering, and loader error boundaries."""

    async def test_discovery_order_and_duplicate_ids_are_first_wins(self):
        """Shallow project plans precede archived duplicates deterministically."""
        with tempfile.TemporaryDirectory() as temp_dir:
            project = Path(temp_dir)
            _write_plan(project / "a.json", "plan-duplicate", 2)
            _write_plan(project / "z.json", "plan-z", 1)
            _write_plan(project / "archive" / "0.json", "plan-duplicate", 5)
            _write_plan(project / "archive" / "1.json", "plan-archived", 3)

            inventory = await load_plan_token_inventory(project)

        self.assertEqual(list(inventory), ["plan-duplicate", "plan-z", "plan-archived"])
        self.assertEqual(inventory["plan-duplicate"], 2)

    async def test_explicit_plans_and_files_precede_project_discovery(self):
        """Loaded plans and named files win IDs and external parents are not scanned."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            outside = root / "outside"
            inside_file = _write_plan(project / "inside.json", "plan-inside", 2)
            _write_plan(project / "collision.json", "plan-collision", 1)
            external_file = _write_plan(outside / "external.json", "plan-external", 4)
            _write_plan(outside / "unrequested.json", "plan-unrequested", 1)
            loaded = ObservationPlan.model_validate(_payload("plan-collision", 3))

            inventory = await load_plan_token_inventory(
                project,
                extra_plans=[loaded],
                extra_plan_files=[inside_file, external_file],
            )

        self.assertEqual(
            inventory,
            {
                "plan-collision": 3,
                "plan-inside": 2,
                "plan-external": 4,
            },
        )

    async def test_excluded_destination_tree_is_not_discovered(self):
        """Excluded plan trees are pruned before os.walk enters them."""
        with tempfile.TemporaryDirectory() as temp_dir:
            project = Path(temp_dir)
            destination = project / "archive"
            _write_plan(project / "live.json", "plan-live", 1)
            _write_plan(destination / "copy.json", "plan-archived", 2)

            real_scandir = os.scandir
            excluded_root = destination.resolve()

            def guarded_scandir(path):
                resolved = Path(path).resolve()
                if resolved == excluded_root or excluded_root in resolved.parents:
                    raise AssertionError(f"walk entered excluded path: {path}")
                return real_scandir(path)

            with patch(
                "nina_planner.plan_utils.os.scandir", side_effect=guarded_scandir
            ):
                inventory = await load_plan_token_inventory(
                    project, exclude_paths=[destination]
                )

        self.assertEqual(inventory, {"plan-live": 1})

    async def test_invalid_discovered_files_are_skipped(self):
        """An unrelated malformed project file does not block inventory loading."""
        with tempfile.TemporaryDirectory() as temp_dir:
            project = Path(temp_dir)
            _write_plan(project / "good.json", "plan-good", 2)
            (project / "invalid.json").write_text("{not json", encoding="utf-8")

            inventory = await load_plan_token_inventory(project)

        self.assertEqual(inventory, {"plan-good": 2})

    async def test_invalid_explicit_file_keeps_its_load_error(self):
        """Explicit files retain load_plan's normal exception behavior."""
        with tempfile.TemporaryDirectory() as temp_dir:
            invalid = Path(temp_dir) / "invalid.json"
            invalid.write_text("{not json", encoding="utf-8")

            with self.assertRaises(json.JSONDecodeError):
                await load_plan_token_inventory(
                    Path(temp_dir) / "project", extra_plan_files=[invalid]
                )

    async def test_project_enumeration_failure_propagates(self):
        """A failed project scan never returns a partial/current-plan inventory."""
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch(
                "nina_planner.plan_utils.plan_files",
                side_effect=OSError("project scan failed"),
            ):
                with self.assertRaisesRegex(OSError, "project scan failed"):
                    await load_plan_token_inventory(Path(temp_dir))

    async def test_os_walk_traversal_error_propagates(self):
        """A scandir failure during the actual os.walk scan fails closed."""
        with tempfile.TemporaryDirectory() as temp_dir:
            project = Path(temp_dir)
            _write_plan(project / "visible.json", "plan-visible")

            with patch(
                "nina_planner.plan_utils.os.scandir",
                side_effect=PermissionError("directory traversal denied"),
            ):
                with self.assertRaisesRegex(
                    PermissionError, "directory traversal denied"
                ):
                    await load_plan_token_inventory(project)


if __name__ == "__main__":
    unittest.main()
