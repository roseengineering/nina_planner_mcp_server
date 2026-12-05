"""Tests for the nina-purge CLI (nina_planner/purge.py).

Reuses test_archive.ArchiveBase: same tmp project + landing root + dest
fixture, with `run_archive` driving the real archive CLI to build real
manifests (end-to-end fidelity for preserved/released) and `run_purge`
driving purge with stdout captured. Every test patches
``purge_mod._sequence_is_running`` to an idle AsyncMock so no test ever
touches the live N.I.N.A. API; individual tests flip it to RUNNING or to
an unreachable error to pin the gate.

The scenarios mirror the design rule
``prunable(F) <=> preserved(F) AND all claiming plans released``:
unarchived frames held, --all waiver releases, re-opened (archived but
incomplete-now) plans held until their plan file moves out, pooled
calibration held by an unarchived plan, BAD_ twins ride, junk/-diverted
own-token frames ride once archived, orphans behave, the quarantine hides
frames from attribution, and --apply never touches the archive
destination (the rclone staging leg is gone).
PurgePlanFileTest covers the plan-file leg: the archive gates (folder +
byte-identical plan.json) run before any frame is deleted, ``--purge``
removes the original plan JSON only after its frames are gone, and every
refusal keeps frames and file intact.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shutil
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from test_archive import ArchiveBase, _plan

from nina_planner import archive as archive_mod
from nina_planner import metadata as metadata_mod
from nina_planner import progress as progress_mod
from nina_planner import purge as purge_mod
from nina_planner.models.plan import ObservationPlan
from nina_planner.tools import plans as plans_mod

_RECLAIM_CALIBRATION = (
    "--purge-calibration",
    "--calibration-retention-days",
    "1",
)
RETAIN_CALIBRATION = ("--no-purge-calibration",)
_FIXED_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class PurgeBase(ArchiveBase):
    """ArchiveBase + purge CLI runner + sequence-state mock."""

    def setUp(self):
        """Patch the sequence-state probe to an idle AsyncMock for every test."""
        super().setUp()
        self.seq_mock = mock.AsyncMock(return_value=False)
        patcher = mock.patch.object(
            purge_mod, "_sequence_is_running", new=self.seq_mock
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    # -------------------------------------------------------------- runs

    def run_archive(self, *extra: str) -> int:
        """Drive the real archive CLI with output captured, returning its exit code."""
        argv = [
            "--dest",
            str(self.dest),
            "--imaging-root",
            str(self.root),
            "--project-dir",
            str(self.proj),
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return archive_mod.main(argv)

    def run_purge(self, *extra: str) -> tuple[int, str, str]:
        """Run the purge CLI with output captured, returning (code, out, err)."""
        argv = [
            "--dest",
            str(self.dest),
            "--imaging-root",
            str(self.root),
            "--project-dir",
            str(self.proj),
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(purge_mod, "_now", return_value=_FIXED_NOW),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = purge_mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    # ----------------------------------------------------------- helpers

    @property
    def quarantine(self) -> Path:
        """The quarantine directory inside the imaging root."""
        return self.root / ".quarantine"

    @property
    def purge_index(self) -> Path:
        """The append-only purge index JSONL file inside the root."""
        return self.root / "purge-index.jsonl"

    def index_records(self) -> list[dict]:
        """Parse the purge index into record dicts; empty when absent."""
        if not self.purge_index.exists():
            return []
        return [
            json.loads(line)
            for line in self.purge_index.read_text().splitlines()
            if line.strip()
        ]

    def root_dirs(self) -> list[str]:
        """Sorted visible directory names under the imaging root."""
        return sorted(
            p.name
            for p in self.root.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )

    def seed_plan_b(self) -> ObservationPlan:
        """An incomplete, unarchived plan whose window claims A's darks.

        B's three lights anchor its calibration session at 2026-09-21T02:00Z,
        inside every window around A's same-night calibration, so B's
        type/exposure matchers claim A's darks/bias/flats — the pooled
        calibration case the rule must protect.
        """
        plan = _plan(plan_id="plan-bbb456", target="M33")
        self.write_plan(plan, name="m33.json")
        token_dir = self.root / "M33_plan-bbb456_"
        rows = []
        for i in range(3):
            name = f"2026-09-20_22-00-00_L__60.00s_{i:04d}.fits"
            path = token_dir / "2026-09-20" / "LIGHT" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fits-bytes:" + name.encode())
            rows.append(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(path),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T02:00:00Z",
                    "HFR": "1.5",
                    "DetectedStars": "120",
                }
            )
        csv_dir = token_dir / "2026-09-20" / "LIGHT"
        import csv as csv_mod

        with (csv_dir / "ImageMetaData.csv").open(
            "w", newline="", encoding="utf-8"
        ) as handle:
            writer = csv_mod.DictWriter(handle, fieldnames=sorted(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return plan


class PurgeInventoryContextTest(PurgeBase):
    """Purge applies and reliably scopes its collision-aware token inventory."""

    def _seed_collision(self):
        mosaic_id = "plan-purge123"
        collision_id = f"{mosaic_id}-1"
        mosaic = _plan(
            plan_id=mosaic_id,
            target="Mosaic",
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27},
                {"ra_hours": 0.72, "dec_deg": 41.28},
            ],
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
        )
        collision = _plan(plan_id=collision_id, target="Collision")
        self.write_plan(mosaic, "mosaic.json")
        self.write_plan(collision, "collision.json")
        path = self.root / f"Mosaic _{collision_id}_" / "2026-09-20" / "LIGHT"
        path.mkdir(parents=True)
        frame = path / "ambiguous.fits.fz"
        frame.write_bytes(b"ambiguous")
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(frame),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T01:00:00Z",
                }
            ],
        )
        return mosaic_id, collision_id

    def test_collision_inventory_is_used_and_context_resets_after_success(self):
        """Both colliding plans see the shared inventory without owning token."""
        mosaic_id, collision_id = self._seed_collision()
        selected_by_plan: dict[str, list[dict]] = {}
        inventories: list[dict[str, int] | None] = []
        real_select = archive_mod._select_frames

        def inspect_selection(plan, rows, now):
            inventories.append(archive_mod._TOKEN_INVENTORY.get())
            selected = real_select(plan, rows, now)
            selected_by_plan[plan._base_plan_id()] = selected["light"]
            return selected

        with mock.patch.object(
            purge_mod, "_select_frames", side_effect=inspect_selection
        ):
            self.run_purge()

        expected = {mosaic_id: 2, collision_id: 1}
        self.assertEqual(inventories, [expected, expected])
        self.assertEqual(selected_by_plan[mosaic_id], [])
        self.assertEqual(selected_by_plan[collision_id], [])
        self.assertIsNone(archive_mod._TOKEN_INVENTORY.get())

    def test_context_resets_when_frame_selection_raises(self):
        """The archive ContextVar is restored even when selection raises."""
        self._seed_collision()
        with mock.patch.object(
            purge_mod, "_select_frames", side_effect=RuntimeError("selection failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "selection failed"):
                self.run_purge()
        self.assertIsNone(archive_mod._TOKEN_INVENTORY.get())


class PurgeDuplicateMetadataTest(PurgeBase):
    """Duplicate CSV occurrences must not release an incomplete archive."""

    def test_duplicate_paths_do_not_make_purge_treat_plan_as_complete(self):
        """Purge rechecks unique captures instead of trusting row occurrences."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}],
            bias_frames=[{"total_count": 1}],
        )
        self.seed_full(
            plan=plan, light_count=1, flat_count=1, dark_count=1, bias_count=1
        )
        dark_row = self.csv_rows()["DARK"][0]
        self.write_metadata("DARK", [dark_row, dict(dark_row)])
        self.assertEqual(self.run_archive("--all"), 0)

        # Model a v2 archive receipt claiming natural completion, so purge's
        # independent live-progress recheck must catch the duplicate-count bug.
        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        manifest_path = self.dest / folder / archive_mod._MANIFEST_NAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["complete"] = True
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1)
        self.assertIn("HOLD", out)
        self.assertIn("archived, incomplete now (DARK 1/2)", out)
        self.assertNotIn("PRUNE", out)
        self.assertTrue((self.root / self.token_dir).is_dir())


# --------------------------------------------------------- archive-done


class PurgeArchiveDoneTest(PurgeBase):
    """Release is archive-done: lights + calibration, independent of age."""

    def test_window_expired_done_plan_is_released(self):
        """Out-of-window calibration archives and then prunes, not holds."""
        plan = self.seed_full()
        # Matching calibration 30+ days past the light anchor: outside the
        # 7-day window, still a done plan for archival.
        for image_type, timestamp in (
            ("FLAT", "2026-10-25T02:00:00Z"),
            ("DARK", "2026-10-25T03:00:00Z"),
            ("BIAS", "2026-10-25T03:30:00Z"),
        ):
            rows = self.csv_rows()[image_type]
            for row in rows:
                row["ExposureStartUTC"] = timestamp
            self.write_metadata(image_type, rows)

        self.assertEqual(self.run_archive(), 0)

        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        manifest = json.loads(
            (self.dest / folder / archive_mod._MANIFEST_NAME).read_text()
        )
        self.assertTrue(manifest["complete"])
        self.assertTrue(manifest["calibration_expired"])

        code, out, _err = self.run_purge(*RETAIN_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("HOLD", out)
        self.assertIn("reclamation disabled with --no-purge-calibration", out)
        self.assertNotIn("archived, incomplete now", out)

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertIn("preserved; all claims released", out)

        code, out, _err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("nothing was deleted", out)
        self.assertEqual(self.root_dirs(), [])
        self.assertTrue((self.quarantine / "M31_plan-abc123_").is_dir())

    def test_never_shot_plan_does_not_claim_pool_frames(self):
        """A never-shot plan makes no claims, so a done plan still releases."""
        self.seed_full()
        for image_type in ("FLAT", "DARK", "BIAS"):
            rows = self.csv_rows()[image_type]
            for row in rows:
                old = Path(row["FilePath"])
                shared = (
                    self.root
                    / "POOL_plan-shared999_"
                    / "2026-09-20"
                    / image_type
                    / old.name
                )
                shared.parent.mkdir(parents=True, exist_ok=True)
                old.rename(shared)
                row["FilePath"] = str(shared)
            self.write_metadata(image_type, rows)
        # Its groups match the pool frames, but it never shot a light.
        plan_c = _plan(plan_id="plan-ccc789", target="NGC7000")
        self.write_plan(plan_c, name="ngc7000.json")

        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertIn("POOL_plan-shared999_", out)
        self.assertIn("HOLD", out)
        self.assertNotIn("archived, incomplete now", out)
        pool_line = next(
            line for line in out.splitlines() if "POOL_plan-shared999_" in line
        )
        self.assertNotIn("ngc7000", pool_line)
        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)
        self.assertEqual(code, 0, out)
        self.assertIn("POOL_plan-shared999_", out)
        self.assertIn("preserved; all claims released", out)

    def test_in_window_pool_surplus_archives_and_releases(self):
        """In-window surplus beyond the group total is preserved, not stranded."""
        now = _FIXED_NOW.replace(microsecond=0)
        captured_at = now - timedelta(hours=1)
        stamp = captured_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        date = captured_at.date().isoformat()
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}],
            bias_frames=[{"total_count": 1}],
        )
        self.write_plan(plan)
        light = self.frame("LIGHT", f"{date}_L__60.00s_0001.fits", date=date)
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(light),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": stamp,
                }
            ],
            date=date,
        )
        # A shared pool with FIVE in-window darks for a two-dark group.
        self.token_dir = "POOL_plan-shared999_"
        dark_paths = [
            self.frame("DARK", f"{date}_dark_60.00s_{index:04d}.fits", date=date)
            for index in range(5)
        ]
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(path),
                    "Duration": "60.0",
                    "ExposureStartUTC": stamp,
                }
                for path in dark_paths
            ],
            date=date,
        )
        for image_type, extra in (
            ("FLAT", {"FilterName": "L", "Duration": "2.0"}),
            ("BIAS", {"Duration": "0.0"}),
        ):
            path = self.frame(
                image_type, f"{date}_{image_type.lower()}.fits", date=date
            )
            self.write_metadata(
                image_type,
                [
                    {
                        "ImageType": image_type,
                        "FilePath": str(path),
                        "ExposureStartUTC": stamp,
                        **extra,
                    }
                ],
                date=date,
            )

        self.assertEqual(self.run_archive(), 0)

        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        base = self.dest / folder
        archived_darks = [
            path for path in (base / "darks").iterdir() if path.suffix == ".fits"
        ]
        self.assertEqual(len(archived_darks), 5)
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertEqual(manifest["counts"]["dark"]["expected"], 2)
        self.assertEqual(manifest["counts"]["dark"]["archived"], 5)

        code, out, _err = self.run_purge(
            "--purge-calibration", "--calibration-retention-days", "1"
        )

        self.assertEqual(code, 0, out)
        self.assertIn("POOL_plan-shared999_", out)
        self.assertIn("preserved; all claims released", out)
        self.assertIn("HOLD", out)
        self.assertIn("within 1-day retention", out)


# ------------------------------------------------------------ dry run


class PurgeDryRunTest(PurgeBase):
    """Dry-run verdicts: what purge reports without touching a file."""

    def test_dry_run_prunable_exits_zero_and_writes_nothing(self):
        """A prunable dry run exits 0 and writes nothing."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertIn("M31_plan-abc123_", out)
        self.assertIn("preserved; all claims released", out)
        self.assertFalse(self.quarantine.exists())
        self.assertFalse(self.purge_index.exists())
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])

    def test_unarchived_frames_held_not_preserved(self):
        """Unarchived frames hold the directory until nina-archive runs."""
        self.seed_full()

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1)
        self.assertIn("HOLD", out)
        self.assertIn("not preserved — run nina-archive first", out)
        self.assertIn("nothing to do (dry run)", out)

    def test_unrecorded_only_dir_held(self):
        """A directory of frames no manifest recorded is held, not pruned."""
        stray = self.root / "mystery_dir"
        stray.mkdir()
        (stray / "unrecorded.fits").write_bytes(b"no row ever saw this")

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1)
        self.assertIn("HOLD", out)
        self.assertIn("no recorded frames", out)

    def test_unrelated_json_ignored(self):
        """An unrelated JSON file in the project is reported and ignored."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        (self.proj / "notes.json").write_text('{"foo": 1}', encoding="utf-8")

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("unrelated JSON file(s) ignored", out)
        self.assertIn("PRUNE", out)

    def test_broken_plan_aborts_before_any_mutation(self):
        """A malformed plan file aborts --apply before anything is moved."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        (self.proj / "bad.json").write_text('{"pointings": "oops"}', encoding="utf-8")

        code, _out, err = self.run_purge("--apply")

        self.assertEqual(code, 1)
        self.assertIn("bad.json", err)
        self.assertIn("purge refuses to guess", err)
        self.assertFalse(self.quarantine.exists())
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])

    def test_dest_inside_root_refused(self):
        """A --dest inside the imaging root is refused to avoid double-counting."""
        code, _out, err = self.run_purge("--dest", str(self.root / "inner"))

        self.assertEqual(code, 1)
        self.assertIn("inside the imaging root", err)
        self.assertIn("double-count", err)


# -------------------------------------------------------------- apply


class PurgeApplyTest(PurgeBase):
    """The apply leg: quarantine moves, index records, and its gates."""

    def test_symlinked_quarantine_root_refuses_to_move_frames(self):
        """A pre-existing .quarantine symlink must not carry frames out of root."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        outside = self.root.parent / "outside-quarantine"
        outside.mkdir()
        self.quarantine.symlink_to(outside, target_is_directory=True)

        code, _out, err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("quarantine root is not a real directory", err)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])

    def test_apply_quarantines_moves_and_indexes(self):
        """The apply leg moves the prunable dir to quarantine and indexes it."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("📦", out)
        self.assertIn("nothing was deleted", out)
        self.assertIn("📌", out)
        self.assertIn("m31.json", out)  # plan-file hint names the owner
        self.assertEqual(self.root_dirs(), [])  # moved out of the root
        moved = self.quarantine / "M31_plan-abc123_"
        self.assertTrue(moved.is_dir())
        self.assertTrue((moved / "2026-09-20" / "LIGHT").is_dir())
        records = self.index_records()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["action"], "quarantine")
        self.assertEqual(rec["dir"], "M31_plan-abc123_")
        self.assertEqual(rec["frames"], 50)
        self.assertEqual(rec["rejects"], 0)
        self.assertEqual(rec["unrecorded"], 0)
        self.assertGreater(rec["bytes"], 0)
        self.assertIn("plan-abc123", rec["claimants"])
        self.assertIsInstance(rec["generation"]["token"], str)
        self.assertEqual(len(rec["generation"]["token"]), 32)

    def test_stale_record_does_not_authorize_a_reused_basename(self):
        """A new directory with an old basename must not inherit its record."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        # Simulate the quarantine tree being removed out of band, then a
        # different directory reusing the same name (new inode).
        shutil.rmtree(self.quarantine / "M31_plan-abc123_")
        replacement = self.quarantine / "M31_plan-abc123_"
        replacement.mkdir()
        (replacement / "new-frame.fits").write_bytes(b"x")

        code, out, err = self.run_purge("--purge")

        self.assertEqual(code, 1)
        self.assertIn("generation marker missing", out + err)
        self.assertTrue(replacement.is_dir())
        self.assertTrue((replacement / "new-frame.fits").exists())

    def test_missing_generation_marker_holds_the_quarantined_tree(self):
        """A recorded child whose marker vanished is never purged."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        moved = self.quarantine / "M31_plan-abc123_"
        (moved / ".nina-purge-generation.json").unlink()

        code, out, err = self.run_purge("--purge")

        self.assertEqual(code, 1)
        self.assertIn("generation marker missing", out + err)
        self.assertTrue(moved.is_dir())

    def test_changed_generation_token_holds_the_quarantined_tree(self):
        """A marker token that no longer matches its record is never purged."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        moved = self.quarantine / "M31_plan-abc123_"
        (moved / ".nina-purge-generation.json").write_text(
            json.dumps({"generation": "not-the-recorded-token"}), encoding="utf-8"
        )

        code, out, err = self.run_purge("--purge")

        self.assertEqual(code, 1)
        self.assertIn("generation changed", out + err)
        self.assertTrue(moved.is_dir())

    def test_copied_marker_does_not_authorize_a_copied_tree(self):
        """A copied tree carries the token but not the original inode."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        moved = self.quarantine / "M31_plan-abc123_"
        clone = self.quarantine / "clone"
        shutil.copytree(moved, clone)
        shutil.rmtree(moved)
        clone.rename(moved)

        code, out, err = self.run_purge("--purge")

        self.assertEqual(code, 1)
        self.assertIn("generation changed", out + err)
        self.assertTrue(moved.is_dir())

    def test_quarantined_dir_invisible_on_next_run(self):
        """A quarantined directory is invisible to later runs (dot-dir pruned)."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1)  # nothing left to do
        self.assertNotIn("M31_plan-abc123_", out)  # dot-dir pruned everywhere
        self.assertIn("0 prunable, 0 held", out)
        self.assertIn("nothing to do", out)

    def test_quarantine_collision_gets_suffix(self):
        """An occupied quarantine target gets a ~1 suffix instead of merging."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        (self.quarantine / "M31_plan-abc123_").mkdir(parents=True)

        code, _out, _err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0)
        self.assertFalse((self.root / "M31_plan-abc123_").exists())
        self.assertTrue(
            (self.quarantine / "M31_plan-abc123_~1" / "2026-09-20").is_dir()
        )

    def test_sequence_running_refuses_apply(self):
        """An apply run refuses while N.I.N.A. reports a RUNNING sequence."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.seq_mock.return_value = True

        code, _out, err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("RUNNING", err)
        self.assertIn("stop it before purging", err)
        self.assertFalse(self.quarantine.exists())
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])

    def test_sequence_running_blocks_purge(self):
        """A RUNNING sequence blocks deletion from an existing quarantine."""
        self.seed_full()
        child = self.quarantine / "legacy-light"
        child.mkdir(parents=True)
        self.purge_index.write_text(
            json.dumps(
                {
                    "action": "quarantine",
                    "dir": "legacy-light",
                    "quarantine": ".quarantine/legacy-light",
                    "claimants": [],
                    "pooled_calibration_counts": {},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.seq_mock.return_value = True

        code, _out, err = self.run_purge("--purge")

        self.assertEqual(code, 1)
        self.assertIn("RUNNING", err)
        self.assertIn("stop it before purging", err)
        self.assertTrue(child.is_dir())

    def test_sequence_running_blocks_combined_apply_purge(self):
        """A RUNNING sequence blocks both phases of combined flags."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.seq_mock.return_value = True

        code, _out, err = self.run_purge("--apply", "--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("RUNNING", err)
        self.assertFalse(self.quarantine.exists())
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])

    def test_nina_unreachable_proceeds_with_warning(self):
        """An unreachable sequence probe warns and the purge proceeds as idle."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.seq_mock.side_effect = RuntimeError("connection refused")

        code, out, _err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("unreachable", out)
        self.assertIn("proceeding as if idle", out)
        self.assertTrue(self.quarantine.is_dir())

    def test_purge_deletes_quarantine_for_real(self):
        """The purge leg deletes the quarantine and plan file; a re-run is a no-op."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        code, out, _err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("purged", out)
        self.assertFalse(self.quarantine.exists())
        self.assertIn("removed plan file", out)  # plan JSON rides out last
        self.assertFalse((self.proj / "m31.json").exists())
        actions = [r["action"] for r in self.index_records()]
        self.assertEqual(actions, ["quarantine", "purge", "plan-file"])
        self.assertTrue(self.index_records()[-1]["plan_file_deleted"])

        code, out, _err = self.run_purge("--purge")
        self.assertEqual(code, 0)  # idempotent: nothing left is success
        self.assertIn("nothing to purge", out)

    def test_purge_without_quarantine_is_idempotent(self):
        """A purge with nothing quarantined exits 0 as a no-op."""
        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 0)
        self.assertIn("nothing to purge", out)
        self.assertIn("nothing to do", out)


# ------------------------------------------------------- release rules


class PurgeReleaseTest(PurgeBase):
    """Release rules: what holds a preserved directory and what frees it."""

    def test_invalid_new_archive_integrity_receipt_holds_sources(self):
        """Purge never releases files from a committed folder with a bad receipt."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        folder = self.dest / archive_mod._folder_name(self.proj / "m31.json", _plan())
        manifest_path = folder / archive_mod._MANIFEST_NAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["archive_integrity"]["unverified_source_count"] = 1
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        code, out, err = self.run_purge("--apply")

        self.assertEqual(code, 1)
        self.assertIn("invalid archive integrity", err)
        self.assertIn("HOLD", out)
        self.assertNotIn("PRUNE", out)
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])
        self.assertFalse(self.quarantine.exists())

    def test_reopened_plan_held_then_released_by_moving_plan_file(self):
        """Archived complete, then frames lost → held; plan file out → prunable."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        light_dir = self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT"
        for fits in sorted(light_dir.glob("*.fits"))[:5]:
            fits.unlink()

        code, out, _err = self.run_purge()
        self.assertEqual(code, 1)
        self.assertIn("HOLD", out)
        self.assertIn("archived, incomplete now (LIGHT 15/20)", out)
        self.assertIn("already gone", out)

        (self.proj / "m31.json").unlink()
        code, out, _err = self.run_purge()
        self.assertEqual(code, 1, out)
        self.assertIn("within 365-day retention", out)
        self.assertIn("HOLD", out)

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)
        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)  # orphan + preserved → prunable
        self.assertIn("all claims released", out)

    def test_pooled_calibration_held_by_unarchived_plan_until_waived(self):
        """A's dir held while B (claiming A's darks) is unarchived; --all releases."""
        self.seed_full()
        self.seed_plan_b()
        self.assertEqual(self.run_archive(), 0)  # A archived, B skipped (incomplete)

        code, out, _err = self.run_purge()
        self.assertEqual(code, 1)
        self.assertIn("HOLD", out)
        # A's dir: darks preserved, but claimed by unreleased B
        self.assertIn("m33.json", out)
        self.assertIn("plan-bbb456: not archived", out)
        self.assertIn("claimed by m33.json [plan-bbb456: not archived]", out)
        # B's own dir: nothing archived yet
        self.assertIn("M33_plan-bbb456_", out)

        self.assertEqual(self.run_archive("--all"), 0)  # waive B

        code, out, _err = self.run_purge()
        self.assertEqual(code, 0, out)
        self.assertIn("1 prunable, 1 held", out)
        self.assertIn("within 365-day retention", out)

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)
        self.assertEqual(code, 0, out)
        self.assertIn("2 prunable, 0 held", out)
        self.assertIn("PRUNE", out)

    def test_orphan_not_preserved_held(self):
        """An unarchived dir whose plan file vanished is held as not preserved."""
        self.seed_full()
        (self.proj / "m31.json").unlink()  # no plan claims the frames

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1)
        self.assertIn("HOLD", out)
        self.assertIn("not preserved", out)

    def test_bad_reject_twin_rides_with_prunable_dir(self):
        # Surplus light so a reject still leaves acquired >= expected.
        """A BAD_ reject twin rides into quarantine with its prunable dir."""
        self.seed_full(light_count=21)
        light_dir = self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT"
        victim = sorted(light_dir.glob("*.fits"))[5]
        victim.rename(victim.with_name(f"BAD_{victim.name}"))
        self.assertEqual(self.run_archive(), 0)  # 20/20 after the row drops

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)
        self.assertEqual(code, 0, out)
        self.assertIn("1 BAD_ reject twin(s)", out)
        self.assertIn("BAD_ reject twin(s) ride with their directories", out)
        self.assertIn("PRUNE", out)

        code, out, _err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)
        self.assertEqual(code, 0, out)
        rec = self.index_records()[0]
        self.assertEqual(rec["rejects"], 1)
        self.assertEqual(rec["frames"], 50)
        self.assertTrue(
            (
                self.quarantine
                / "M31_plan-abc123_"
                / "2026-09-20"
                / "LIGHT"
                / f"BAD_{victim.name}"
            ).is_file()
        )

    def test_outside_root_frames_reported_never_pruned(self):
        """A frame recorded outside the root is reported but never pruned."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        # One row whose recorded path escaped the root.
        outside = self.root.parent / "outside.fits"
        outside.write_bytes(b"elsewhere")
        import csv as csv_mod

        csv_path = (
            self.root
            / "M31_plan-abc123_"
            / "2026-09-20"
            / "LIGHT"
            / "ImageMetaData.csv"
        )
        with csv_path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv_mod.DictReader(handle))
            fieldnames = list(rows[0])
        rows.append(
            {
                **{k: "" for k in fieldnames},
                "ImageType": "LIGHT",
                "FilePath": str(outside),
                "FilterName": "L",
                "Duration": "60.0",
                "ExposureStartUTC": "2026-09-21T01:30:00Z",
            }
        )
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv_mod.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertIn("outside the imaging root", out)
        self.assertIn("never pruned", out)
        # Inside-root frames still prunable → overall verdict unaffected.
        self.assertEqual(code, 0, out)


# ------------------------------------------ plan-file removal (--purge)


class PurgeJunkTest(PurgeBase):
    """The ``junk/`` invariant: junk holds until archived, then prunes.

    Regression for the deadlock where two 0.00003s Smart Exposure darks
    sat in ImageMetaData.csv, matched no exposure group (so archive
    deliberately skipped them), never appeared in any manifest's
    ``files[]`` — and therefore made ``preserved(F)`` false, so nina-purge
    held a finished plan's directory for ever with "not preserved — run
    nina-archive first".
    """

    def seed_junk_dark(self) -> Path:
        """Seed the capture set plus a degenerate dark no group can credit."""
        self.seed_full()
        name = "2026-09-21_05-00-00_dark_60.00s_junk.fits"
        # Keep the JUNK source in its own top-level directory so ordinary
        # pooled calibration in seed_full cannot mask the exception.
        self.token_dir = "Junk_plan-abc123_"
        path = self.frame("DARK", name, date="2026-09-21")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(path),
                    "Duration": "0.00003",
                    "ExposureStartUTC": "2026-09-21T05:00:00Z",
                }
            ],
            date="2026-09-21",
        )
        return path

    def test_junk_holds_directory_until_archived_then_prunes(self):
        """Unarchived junk holds the dir; once archived the same dir prunes."""
        junk = self.seed_junk_dark()

        code, out, _err = self.run_purge()

        # Unarchived, junk included: held, exactly like any unarchived frame.
        self.assertEqual(code, 1)
        self.assertIn("HOLD", out)
        self.assertIn("not preserved — run nina-archive first", out)

        # After archiving, the junk row IS in the manifest (under junk/),
        # so the very same directory reads prunable.
        self.assertEqual(self.run_archive(), 0)
        manifest = json.loads(
            (self.dest / "m31__plan-abc123" / "manifest.json").read_text()
        )
        self.assertIn(str(junk), [f["source"] for f in manifest["files"]])
        self.assertEqual(manifest["disk"]["junk"][0]["source"], str(junk))

        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        junk_line = next(
            line for line in out.splitlines() if "Junk_plan-abc123_" in line
        )
        self.assertIn("PRUNE", junk_line)
        self.assertIn("preserved; all claims released", junk_line)
        self.assertNotIn("not preserved", junk_line)
        self.assertNotIn("not preserved", out)
        self.assertIn("HOLD", out)  # unrelated pooled library stays by default

    def test_full_chain_quarantines_then_purges_the_junk_frame(self):
        """The junk frame rides into quarantine and out again with its dir."""
        junk = self.seed_junk_dark()
        self.assertEqual(self.run_archive(), 0)

        self.assertEqual(self.run_purge("--apply")[0], 0)
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])
        # The junk frame rode along with the directory into quarantine —
        # it was never a reason to keep the directory.
        self.assertTrue(
            any(p.name == junk.name for p in self.quarantine.rglob(junk.name))
        )

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 0, out)
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])
        self.assertFalse(self.quarantine.exists())
        self.assertFalse(any(self.root.rglob(junk.name)))
        self.assertTrue((self.proj / "m31.json").exists())


class PurgeCalibrationPolicyTest(PurgeBase):
    """Default reclamation, opt-out age gates, receipts, and D1 plan cleanup."""

    def _archive_full(self, *, old_calibration: bool = True) -> None:
        self.seed_full()
        if old_calibration:
            for image_type in ("FLAT", "DARK", "BIAS"):
                self._set_calibration_timestamp(image_type, "2020-01-01T00:00:00Z")
        self.assertEqual(self.run_archive(), 0)

    def _set_calibration_timestamp(self, image_type: str, timestamp: str) -> None:
        rows = self.csv_rows()[image_type]
        for row in rows:
            row["ExposureStartUTC"] = timestamp
        self.write_metadata(image_type, rows)

    def _move_calibration_to_pool(self) -> None:
        for image_type in ("FLAT", "DARK", "BIAS"):
            rows = self.csv_rows()[image_type]
            for row in rows:
                old = Path(row["FilePath"])
                pool_path = (
                    self.root
                    / "POOL_plan-shared999_"
                    / old.parent.parent.name
                    / image_type
                    / old.name
                )
                pool_path.parent.mkdir(parents=True, exist_ok=True)
                old.rename(pool_path)
                row["FilePath"] = str(pool_path)
            self.write_metadata(image_type, rows)

    def _seed_and_archive_junk(self) -> Path:
        self.seed_full()
        self.token_dir = "Junk_plan-abc123_"
        junk = self.frame(
            "DARK", "2026-09-21_05-00-00_dark_60.00s_junk.fits", date="2026-09-21"
        )
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(junk),
                    "Duration": "0.00003",
                    "ExposureStartUTC": "2027-01-01T00:00:00Z",
                }
            ],
            date="2026-09-21",
        )
        self.assertEqual(self.run_archive(), 0)
        return junk

    def test_opt_in_with_unreleased_claimant_still_holds(self):
        """Retention opt-in does not bypass an unreleased pooled claimant."""
        self.seed_full()
        self.seed_plan_b()
        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("HOLD", out)
        self.assertIn("claimed by m33.json [plan-bbb456: not archived]", out)
        self.assertNotIn("within 1-day retention", out)

    def test_old_unpreserved_surplus_is_held_with_opt_in(self):
        """An old calibration source absent from manifests remains held."""
        path = self.frame("DARK", "old-unpreserved-dark.fits")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(path),
                    "Duration": "60.0",
                    "ExposureStartUTC": "2020-01-01T00:00:00Z",
                }
            ],
        )

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("HOLD", out)
        self.assertIn("not preserved — run nina-archive first", out)

    def test_retention_days_alone_enables_reclamation(self):
        """A short retention setting applies without an opt-in flag."""
        self._archive_full()

        code, out, _err = self.run_purge("--calibration-retention-days", "1")

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertIn("preserved; all claims released", out)

    def test_no_purge_calibration_holds_pool_after_all_claimants_release(self):
        """The explicit opt-out retains the future calibration pool."""
        self._archive_full(old_calibration=False)

        code, out, _err = self.run_purge(*RETAIN_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("HOLD", out)
        self.assertIn("reclamation disabled with --no-purge-calibration", out)
        self.assertIn("dark=10 bias=10 flat=10", out)
        self.assertNotIn("preserved; all claims released", out)
        self.assertFalse(self.quarantine.exists())
        self.assertFalse(self.purge_index.exists())

    def test_default_reclaims_old_preserved_released_calibration(self):
        """The default reclaims old, preserved, released calibration."""
        self._archive_full()

        code, out, _err = self.run_purge("--apply")

        self.assertEqual(code, 0, out)
        self.assertIn("quarantined", out)
        self.assertTrue((self.quarantine / "M31_plan-abc123_").is_dir())
        self.assertFalse((self.root / "M31_plan-abc123_").exists())
        self.assertNotIn("HOLD", out)

    def test_default_reclaims_constrained_dark_pool_without_claiming_mismatch(self):
        """Only light-matching darks release the plan's old calibration dir."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.seed_full(
            plan=plan, light_count=1, flat_count=1, dark_count=1, bias_count=1
        )
        light_rows = self.csv_rows()["LIGHT"]
        light_rows[0].update(
            {
                "Gain": "100",
                "Offset": "20",
                "Binning": "1x1",
                "CameraTemp": "-10",
            }
        )
        self.write_metadata("LIGHT", light_rows)

        dark_rows = self.csv_rows()["DARK"]
        dark_rows[0].update(
            {
                "Gain": "100",
                "Offset": "20",
                "Binning": "1x1",
                "CameraTemp": "-10",
                "ExposureStartUTC": "2020-01-01T00:00:00Z",
            }
        )
        mismatch_path = (
            self.root
            / "POOL_plan-shared999_"
            / "2026-09-20"
            / "DARK"
            / "mismatched-dark.fits"
        )
        mismatch_path.parent.mkdir(parents=True, exist_ok=True)
        mismatch_path.write_bytes(b"mismatch")
        dark_rows.append(
            {
                **dark_rows[0],
                "FilePath": str(mismatch_path),
                "Gain": "200",
            }
        )
        self.write_metadata("DARK", dark_rows)
        for image_type in ("FLAT", "BIAS"):
            self._set_calibration_timestamp(image_type, "2020-01-01T00:00:00Z")

        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        target_line = next(
            line for line in out.splitlines() if "M31_plan-abc123_" in line
        )
        self.assertIn("PRUNE", target_line)
        pool_line = next(
            line for line in out.splitlines() if "POOL_plan-shared999_" in line
        )
        self.assertIn("HOLD", pool_line)
        self.assertIn("not preserved", pool_line)

    def test_timestampless_light_reference_survives_archive_to_purge(self):
        """A light with no ExposureStartUTC still supplies the dark reference."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.seed_full(
            plan=plan, light_count=1, flat_count=1, dark_count=1, bias_count=1
        )
        light_rows = self.csv_rows()["LIGHT"]
        light_rows[0].pop("ExposureStartUTC", None)
        light_rows[0].update(
            {
                "Gain": "100",
                "Offset": "20",
                "Binning": "1x1",
                "CameraTemp": "-10",
            }
        )
        self.write_metadata("LIGHT", light_rows)

        dark_rows = self.csv_rows()["DARK"]
        dark_rows[0].update(
            {
                "Gain": "100",
                "Offset": "20",
                "Binning": "1X1",
                "CameraTemp": "-10.5",
                "ExposureStartUTC": "2020-01-01T00:00:00Z",
            }
        )
        self.write_metadata("DARK", dark_rows)
        for image_type in ("FLAT", "BIAS"):
            self._set_calibration_timestamp(image_type, "2020-01-01T00:00:00Z")

        self.assertEqual(self.run_archive(), 0)
        base = self.dest / self.folders()[0]
        self.assertEqual(len(list((base / "darks").glob("*.fits"))), 1)

        code, out, _err = self.run_purge("--apply")

        self.assertEqual(code, 0, out)
        self.assertTrue((self.quarantine / "M31_plan-abc123_").is_dir())

    def test_no_purge_calibration_retains_old_calibration(self):
        """The opt-out holds the same old preserved calibration in place."""
        self._archive_full()

        code, out, _err = self.run_purge("--apply", *RETAIN_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("reclamation disabled with --no-purge-calibration", out)
        self.assertTrue((self.root / "M31_plan-abc123_").is_dir())
        self.assertFalse(self.quarantine.exists())

    def test_default_holds_calibration_within_retention(self):
        """Recent preserved calibration remains held under the 365-day gate."""
        self._archive_full(old_calibration=False)

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1, out)
        self.assertIn("within 365-day retention", out)
        self.assertIn("HOLD", out)
        self.assertNotIn("PRUNE", out)

    def test_explicit_purge_calibration_still_works(self):
        """The legacy explicit positive flag remains accepted."""
        self._archive_full()

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertIn("preserved; all claims released", out)

    def test_unpreserved_pool_frames_stay_held_with_opt_in(self):
        """The retention opt-in never substitutes for an archive copy."""
        self.seed_full()

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("HOLD", out)
        self.assertIn("not preserved — run nina-archive first", out)

    def test_released_claimant_broken_by_archive_still_holds(self):
        """A stale archived plan keeps its selected frames held despite age."""
        self._archive_full()
        archived_plan = self.dest / "m31__plan-abc123" / "plan.json"
        archived_plan.write_text('{"stale": true}', encoding="utf-8")

        code, out, err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("archive is stale, re-run nina-archive --force first", err)
        self.assertIn("HOLD", out)

    def test_missing_timestamp_never_expires(self):
        """A blank ExposureStartUTC stays held after the age opt-in."""
        self._archive_full()
        self._set_calibration_timestamp("DARK", "")
        (self.proj / "m31.json").unlink()

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("no usable ExposureStartUTC", out)
        self.assertIn("HOLD", out)

    def test_malformed_and_future_timestamps_never_expire(self):
        """Malformed and future UTC starts cannot pass the retention cutoff."""
        self._archive_full()
        self._set_calibration_timestamp("FLAT", "not-a-date")
        (self.proj / "m31.json").unlink()

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("no usable ExposureStartUTC", out)
        self.assertIn("HOLD", out)

        self._set_calibration_timestamp("FLAT", "2027-01-01T00:00:00Z")
        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1, out)
        self.assertIn("within 1-day retention", out)
        self.assertIn("HOLD", out)

    def test_retention_boundary_is_inclusive(self):
        """A timestamp exactly on the cutoff is expired."""
        row = {
            "image_type": "DARK",
            "exposure_start_utc": (_FIXED_NOW - timedelta(days=1)).isoformat(),
        }

        status, instant = purge_mod._calibration_retention(
            row,
            now=_FIXED_NOW,
            opt_in=True,
            days=1,
            junk_sources=set(),
        )

        self.assertEqual(status, "expired")
        self.assertEqual(instant, (_FIXED_NOW - timedelta(days=1)).replace(tzinfo=None))

    def test_negative_or_zero_retention_days_exits_two(self):
        """The CLI rejects zero and negative retention days with usage status."""
        for days in ("0", "-1"):
            with self.subTest(days=days):
                code, _out, _err = self.run_purge("--calibration-retention-days", days)
                self.assertEqual(code, 2)

    def test_junk_manifest_entry_exempts_age_gate(self):
        """A trusted JUNK manifest source has no calibration age gate."""
        junk = self._seed_and_archive_junk()

        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        self.assertIn("Junk_plan-abc123_", out)
        self.assertIn("PRUNE", out)
        self.assertNotIn(str(junk), out)

    def test_junk_and_calibration_conflict_is_conservative(self):
        """Ordinary calibration wins when manifests disagree about one source."""
        junk = self._seed_and_archive_junk()
        ordinary = self.dest / "ordinary"
        ordinary.mkdir()
        (ordinary / "manifest.json").write_text(
            json.dumps(
                {
                    "plan_id": "plan-ordinary999",
                    "complete": True,
                    "files": [{"source": str(junk), "type": "DARK"}],
                }
            ),
            encoding="utf-8",
        )

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)  # other light directory remains actionable
        self.assertIn("Junk_plan-abc123_", out)
        self.assertIn("HOLD", out)
        self.assertIn("pooled darks within 1-day retention", out)

    def test_mixed_light_and_calibration_holds_whole_directory(self):
        """One held pooled source holds its mixed top-level directory."""
        self._archive_full(old_calibration=False)

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1, out)
        self.assertIn("M31_plan-abc123_", out)
        self.assertIn("HOLD", out)
        self.assertIn("within 365-day retention", out)

    def test_lights_only_directory_still_prunes(self):
        """A separate light-only top-level directory remains prune-eligible."""
        self.seed_full()
        self._move_calibration_to_pool()
        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        light_line = next(
            line for line in out.splitlines() if "M31_plan-abc123_" in line
        )
        self.assertIn("PRUNE", light_line)
        self.assertIn("HOLD", out)  # the separate pool directory is retained

    def test_report_only_writes_nothing(self):
        """Report-only predicts old calibration reclamation but writes nothing."""
        self._archive_full()

        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertFalse(self.quarantine.exists())
        self.assertFalse(self.purge_index.exists())

    def test_default_apply_writes_retention_receipt_opt_in_true(self):
        """Default apply records its enabled age decision in the receipt."""
        self._archive_full()

        code, out, _err = self.run_purge("--apply")

        self.assertEqual(code, 0, out)
        [record] = self.index_records()
        self.assertEqual(
            record["image_type_counts"],
            {"LIGHT": 20, "DARK": 10, "BIAS": 10, "FLAT": 10},
        )
        self.assertEqual(
            record["pooled_calibration_counts"],
            {"DARK": 10, "BIAS": 10, "FLAT": 10},
        )
        self.assertTrue(record["calibration_retention"]["opt_in"])
        receipt = record["retention_receipt"]
        self.assertTrue(receipt["opt_in"])
        self.assertEqual(receipt["days"], 365)
        self.assertEqual(receipt["expired"], 30)
        self.assertEqual(receipt["within_retention"], 0)
        self.assertEqual(receipt["timestamp_unknown"], 0)
        self.assertEqual(receipt["junk_exempt"], 0)

    def test_no_purge_records_opt_in_false_for_non_calibration_quarantine(self):
        """The opt-out is recorded even when only the light directory moves."""
        self.seed_full()
        self._move_calibration_to_pool()
        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge("--apply", *RETAIN_CALIBRATION)

        self.assertEqual(code, 0, out)
        records = self.index_records()
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["calibration_retention"]["opt_in"])
        self.assertNotIn("retention_receipt", records[0])

    def test_legacy_quarantine_without_receipt_is_kept(self):
        """A calibration-bearing legacy quarantine fails closed without proof."""
        self.seed_full()
        child = self.quarantine / "legacy"
        child.mkdir(parents=True)
        dark = child / "legacy-dark.fits"
        dark.write_bytes(b"legacy calibration")
        (child / "ImageMetaData.csv").write_text(
            "ImageType,FilePath,Duration,ExposureStartUTC\n"
            f"DARK,{dark},60.0,2020-01-01T00:00:00Z\n",
            encoding="utf-8",
        )
        self.purge_index.write_text(
            json.dumps(
                {
                    "action": "quarantine",
                    "dir": "legacy",
                    "quarantine": ".quarantine/legacy",
                    "claimants": [],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        index_record = self.index_records()[0]
        self.assertNotIn("pooled_calibration_counts", index_record)
        self.assertNotIn("retention_receipt", index_record)

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 1, out)
        self.assertIn("kept in quarantine", out)
        self.assertTrue(child.is_dir())
        self.assertTrue(dark.is_file())

    def test_combined_apply_purge_uses_default_reclamation(self):
        """Combined flags quarantine then purge under the default age gate."""
        self._archive_full()

        code, out, _err = self.run_purge("--apply", "--purge")

        self.assertEqual(code, 0, out)
        self.assertIn("purged 1 quarantined item(s)", out)
        self.assertIn("removed plan file", out)
        self.assertFalse(self.quarantine.exists())
        self.assertFalse((self.proj / "m31.json").exists())
        actions = [record["action"] for record in self.index_records()]
        self.assertEqual(actions, ["quarantine", "purge", "plan-file"])

    def test_plan_file_removed_while_calibration_retained(self):
        """Retained shared calibration does not pin the plan file (D1)."""
        self.seed_full()
        self._move_calibration_to_pool()
        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge("--apply")

        self.assertEqual(code, 0, out)
        self.assertTrue((self.root / "POOL_plan-shared999_").is_dir())
        self.assertTrue((self.proj / "m31.json").is_file())

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 0, out)
        self.assertIn("removed plan file", out)
        self.assertFalse((self.proj / "m31.json").exists())
        self.assertTrue((self.root / "POOL_plan-shared999_").is_dir())


class PurgeManifestTrustTest(PurgeBase):
    """Only verified JUNK classifications grant calibration exemptions."""

    def _seed_dark_source(self) -> Path:
        path = self.frame("DARK", "trust-boundary-dark.fits")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(path),
                    "Duration": "60.0",
                    "ExposureStartUTC": "2020-01-01T00:00:00Z",
                }
            ],
        )
        return path

    def _write_manifest(
        self,
        folder_name: str,
        *,
        plan_id: str,
        source: Path,
        image_type: str,
        verified: bool = False,
        complete: bool = True,
    ) -> None:
        folder = self.dest / folder_name
        folder.mkdir(parents=True)
        entry = {"type": image_type, "source": str(source)}
        manifest = {
            "version": 2,
            "plan_id": plan_id,
            "complete": complete,
            "files": [entry],
        }
        if verified:
            relative = f"{image_type.lower()}/{source.name}"
            archived = folder / relative
            archived.parent.mkdir(parents=True)
            archived.write_bytes(source.read_bytes())
            entry.update({"path": relative, "bytes": archived.stat().st_size})
            manifest.update(
                {
                    "file_count": 1,
                    "archive_integrity": {
                        "status": "verified",
                        "selected_source_count": 1,
                        "copied_source_count": 1,
                        "unverified_source_count": 0,
                    },
                }
            )
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def _mutate_manifest_entry(self, folder_name: str, **changes) -> dict:
        path = self.dest / folder_name / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["files"][0].update(changes)
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return manifest

    def test_integrity_rejects_missing_type(self):
        """A verified manifest cannot omit a file's frame type."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "missing-type",
            plan_id="plan-missingtype",
            source=dark,
            image_type="DARK",
            verified=True,
        )
        manifest = json.loads(
            (self.dest / "missing-type" / "manifest.json").read_text(encoding="utf-8")
        )
        manifest["files"][0].pop("type")
        (self.dest / "missing-type" / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )

        issue = purge_mod._archive_integrity_issue(self.dest / "missing-type", manifest)

        self.assertIn("type is missing or unsupported", issue)

    def test_integrity_rejects_unsupported_type(self):
        """A verified file type outside the archive folders is rejected."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "unsupported-type",
            plan_id="plan-unsupported",
            source=dark,
            image_type="DARK",
            verified=True,
        )
        manifest = self._mutate_manifest_entry("unsupported-type", type="DARKFLAT")

        issue = purge_mod._archive_integrity_issue(
            self.dest / "unsupported-type", manifest
        )

        self.assertIn("type is missing or unsupported", issue)

    def test_integrity_rejects_type_folder_mismatch(self):
        """A real DARK copied under darks cannot be relabelled as JUNK."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "mismatched-type",
            plan_id="plan-mismatch",
            source=dark,
            image_type="DARK",
            verified=True,
        )
        manifest = self._mutate_manifest_entry("mismatched-type", type="JUNK")

        issue = purge_mod._archive_integrity_issue(
            self.dest / "mismatched-type", manifest
        )
        self.assertIn("path is not under junk/", issue)

        code, out, err = self.run_purge()

        self.assertEqual(code, 1, out)
        self.assertIn("invalid archive integrity", err)
        self.assertIn("HOLD", out)
        self.assertIn("not preserved — run nina-archive first", out)
        self.assertNotIn("PRUNE", out)

    def test_integrity_accepts_junk_under_junk_folder(self):
        """A verified JUNK source under junk/ passes and receives exemption."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "proper-junk",
            plan_id="plan-properjunk",
            source=dark,
            image_type="JUNK",
            verified=True,
        )
        manifest = json.loads(
            (self.dest / "proper-junk" / "manifest.json").read_text(encoding="utf-8")
        )

        self.assertIsNone(
            purge_mod._archive_integrity_issue(self.dest / "proper-junk", manifest)
        )
        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertNotIn("HOLD", out)

    def test_rejected_integrity_receipt_does_not_preserve_sources(self):
        """An invalid receipt contributes neither preservation nor JUNK trust."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "invalid-receipt",
            plan_id="plan-invalidreceipt",
            source=dark,
            image_type="DARK",
            verified=True,
        )
        self._mutate_manifest_entry("invalid-receipt", type="UNKNOWN")

        by_plan, preserved, _junk, _ordinary, _warnings = purge_mod._read_manifests(
            self.dest
        )
        self.assertEqual(by_plan, {})
        self.assertNotIn(str(dark), preserved)

        code, out, err = self.run_purge()

        self.assertEqual(code, 1, out)
        self.assertIn("invalid archive integrity", err)
        self.assertIn("not preserved — run nina-archive first", out)
        self.assertIn("HOLD", out)

    def test_manifest_path_traversal_rejected(self):
        """A JUNK entry cannot escape junk/ with parent path components."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "traversal",
            plan_id="plan-traversal",
            source=dark,
            image_type="JUNK",
            verified=True,
        )
        manifest = self._mutate_manifest_entry(
            "traversal", path=f"junk/../darks/{dark.name}"
        )

        issue = purge_mod._archive_integrity_issue(self.dest / "traversal", manifest)
        self.assertIn("not a safe relative path", issue)
        by_plan, preserved, _junk, _ordinary, _warnings = purge_mod._read_manifests(
            self.dest
        )
        self.assertEqual(by_plan, {})
        self.assertNotIn(str(dark), preserved)

        code, out, err = self.run_purge()

        self.assertEqual(code, 1, out)
        self.assertIn("invalid archive integrity", err)
        self.assertIn("HOLD", out)
        self.assertIn("not preserved — run nina-archive first", out)

    def test_manifest_absolute_path_rejected(self):
        """An absolute archive path cannot satisfy the verified receipt."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "absolute-path",
            plan_id="plan-absolutepath",
            source=dark,
            image_type="JUNK",
            verified=True,
        )
        manifest = self._mutate_manifest_entry(
            "absolute-path",
            path=str((self.dest / "absolute-path" / "junk" / dark.name).resolve()),
        )

        issue = purge_mod._archive_integrity_issue(
            self.dest / "absolute-path", manifest
        )

        self.assertIn("not a safe relative path", issue)

    def test_manifest_lowercase_type_rejected(self):
        """Integrity receipts require exact archive type keys."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "lowercase-type",
            plan_id="plan-lowercase",
            source=dark,
            image_type="DARK",
            verified=True,
        )
        manifest = self._mutate_manifest_entry("lowercase-type", type="dark")

        issue = purge_mod._archive_integrity_issue(
            self.dest / "lowercase-type", manifest
        )

        self.assertIn("type is missing or unsupported", issue)

    def test_legacy_manifest_junk_does_not_grant_age_exemption(self):
        """A legacy JUNK label preserves but cannot release a dark source."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "legacy-junk",
            plan_id="plan-legacyjunk",
            source=dark,
            image_type="JUNK",
        )

        code, out, _err = self.run_purge("--calibration-retention-days", "3650")

        self.assertEqual(code, 1, out)
        self.assertIn("HOLD", out)
        self.assertIn("pooled darks within 3650-day retention", out)
        self.assertNotIn("PRUNE", out)

    def test_verified_manifest_junk_grants_age_exemption(self):
        """A verified JUNK receipt makes a dark source prune without opt-in."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "verified-junk",
            plan_id="plan-verifiedjunk",
            source=dark,
            image_type="JUNK",
            verified=True,
        )

        code, out, _err = self.run_purge()

        self.assertEqual(code, 0, out)
        self.assertIn("PRUNE", out)
        self.assertIn("preserved; all claims released", out)
        self.assertNotIn("HOLD", out)

    def test_duplicate_plan_id_manifests_conflict_is_conservative(self):
        """Duplicate manifests accumulate JUNK and ordinary types before merge."""
        dark = self._seed_dark_source()
        self._write_manifest(
            "a-junk",
            plan_id="plan-duplicate",
            source=dark,
            image_type="JUNK",
            verified=True,
            complete=False,
        )
        self._write_manifest(
            "b-ordinary",
            plan_id="plan-duplicate",
            source=dark,
            image_type="DARK",
        )

        by_plan, preserved, junk_sources, ordinary_calibration, warnings = (
            purge_mod._read_manifests(self.dest)
        )
        self.assertIn(str(dark), preserved)
        self.assertIn(str(dark), junk_sources)
        self.assertIn(str(dark), ordinary_calibration)
        self.assertEqual(by_plan["plan-duplicate"]["files"][0]["type"], "JUNK")
        self.assertEqual(warnings, [])

        code, out, _err = self.run_purge("--calibration-retention-days", "3650")

        self.assertEqual(code, 1, out)
        self.assertIn("HOLD", out)
        self.assertIn("pooled darks within 3650-day retention", out)
        self.assertNotIn("PRUNE", out)


class PurgeReceiptTest(PurgeBase):
    """Retention receipts fail closed unless complete and count-consistent."""

    @staticmethod
    def _record() -> dict:
        return {
            "pooled_calibration_counts": {"DARK": 2},
            "retention_receipt": {
                "opt_in": True,
                "days": 30,
                "cutoff_utc": "2026-01-01T00:00:00",
                "expired": 2,
                "within_retention": 0,
                "timestamp_unknown": 0,
                "junk_exempt": 0,
            },
        }

    def test_receipt_rejects_missing_receipt(self):
        """A missing receipt cannot authorize deleting a calibration child."""
        record = self._record()
        record.pop("retention_receipt")

        self.assertIn("no retention receipt", purge_mod._receipt_issue(record))

    def test_receipt_rejects_missing_days_or_cutoff(self):
        """Both retention window components are mandatory receipt fields."""
        for key in ("days", "cutoff_utc"):
            with self.subTest(key=key):
                record = self._record()
                record["retention_receipt"].pop(key)

                issue = purge_mod._receipt_issue(record)

                self.assertIsNotNone(issue)
                self.assertIn("incomplete", issue)

    def test_receipt_rejects_zero_expired(self):
        """A receipt without any age-qualified pool frame is not releasable."""
        record = self._record()
        record["retention_receipt"]["expired"] = 0

        issue = purge_mod._receipt_issue(record)

        self.assertIsNotNone(issue)

    def test_receipt_rejects_count_sum_mismatch(self):
        """Receipt age counts must agree with the recorded pool size."""
        record = self._record()
        record["retention_receipt"]["expired"] = 1

        issue = purge_mod._receipt_issue(record)

        self.assertIsNotNone(issue)
        self.assertIn("does not match", issue)

    def test_receipt_rejects_non_calibration_type_key(self):
        """Only DARK, BIAS, and FLAT keys are valid pooled counts."""
        record = self._record()
        record["pooled_calibration_counts"] = {"LIGHT": 2}

        issue = purge_mod._receipt_issue(record)

        self.assertIsNotNone(issue)
        self.assertIn("incomplete", issue)

    def test_receipt_rejects_whitespace_only_cutoff(self):
        """A whitespace-only cutoff is incomplete, not a usable receipt."""
        record = self._record()
        record["retention_receipt"]["cutoff_utc"] = " \t "

        issue = purge_mod._receipt_issue(record)

        self.assertIsNotNone(issue)
        self.assertIn("incomplete", issue)

    def test_receipt_rejects_non_bool_counters(self):
        """Boolean values are not accepted as integer receipt counters."""
        record = self._record()
        record["retention_receipt"]["expired"] = True

        issue = purge_mod._receipt_issue(record)

        self.assertIsNotNone(issue)
        self.assertIn("incomplete", issue)

    def test_receipt_rejects_nonzero_within_retention(self):
        """Any within-window frame keeps a calibration-bearing child."""
        record = self._record()
        record["retention_receipt"]["expired"] = 1
        record["retention_receipt"]["within_retention"] = 1

        issue = purge_mod._receipt_issue(record)

        self.assertEqual(issue, "calibration retained by policy")

    def test_receipt_rejects_nonzero_timestamp_unknown(self):
        """An unknown timestamp prevents the receipt from authorizing purge."""
        record = self._record()
        record["retention_receipt"]["expired"] = 1
        record["retention_receipt"]["timestamp_unknown"] = 1

        issue = purge_mod._receipt_issue(record)

        self.assertEqual(issue, "calibration retained by policy")

    def test_opt_out_receipt_keeps_calibration_quarantine_child(self):
        """A legacy opt-out receipt remains held under default-on reclamation."""
        self.seed_full()
        child = self.quarantine / "opt-out-receipt"
        child.mkdir(parents=True)
        dark = child / "dark.fits"
        dark.write_bytes(b"dark calibration")
        record = {
            "action": "quarantine",
            "dir": child.name,
            "quarantine": ".quarantine/opt-out-receipt",
            "claimants": [],
            "generation": purge_mod._write_quarantine_generation(child),
            **self._record(),
        }
        record["retention_receipt"]["opt_in"] = False
        self.purge_index.write_text(json.dumps(record) + "\n", encoding="utf-8")

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 1, out)
        self.assertIn("calibration retained by policy", out)
        self.assertIn("kept in quarantine", out)
        self.assertTrue(child.is_dir())
        self.assertTrue(dark.is_file())

    def test_receipt_rejects_non_dict_pooled_counts(self):
        """Pooled frame counts must be an image-type mapping."""
        record = self._record()
        record["pooled_calibration_counts"] = []

        issue = purge_mod._receipt_issue(record)

        self.assertIsNotNone(issue)
        self.assertIn("incomplete", issue)

    def test_receipt_accepts_complete_consistent_receipt(self):
        """A complete opt-in receipt with matching expired counts is valid."""
        self.assertIsNone(purge_mod._receipt_issue(self._record()))

    def test_zero_count_record_still_purges(self):
        """A canonical empty calibration histogram identifies a light-only child."""
        self.seed_full()
        child = self.quarantine / "light-only"
        child.mkdir(parents=True)
        (child / "light.fits").write_bytes(b"light")
        self.purge_index.write_text(
            json.dumps(
                {
                    "action": "quarantine",
                    "dir": child.name,
                    "quarantine": ".quarantine/light-only",
                    "claimants": [],
                    "pooled_calibration_counts": {},
                    "generation": purge_mod._write_quarantine_generation(child),
                }
            )
            + "\n",
            encoding="utf-8",
        )

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 0, out)
        self.assertIn("purged 1 quarantined item(s)", out)
        self.assertFalse(child.exists())

    def test_invalid_receipts_keep_quarantine_children_end_to_end(self):
        """Every rejected receipt keeps its calibration-bearing child on disk."""
        self.seed_full()
        child = self.quarantine / "receipt-child"
        child.mkdir(parents=True)
        (child / "dark.fits").write_bytes(b"dark calibration")
        generation = purge_mod._write_quarantine_generation(child)
        base = self._record()
        invalid: list[tuple[str, dict]] = []

        no_receipt = dict(base)
        no_receipt.pop("retention_receipt")
        invalid.append(("missing receipt", no_receipt))
        for key in ("days", "cutoff_utc"):
            incomplete = self._record()
            incomplete["retention_receipt"].pop(key)
            invalid.append((f"missing {key}", incomplete))
        zero_expired = self._record()
        zero_expired["retention_receipt"]["expired"] = 0
        invalid.append(("zero expired", zero_expired))
        mismatch = self._record()
        mismatch["retention_receipt"]["expired"] = 1
        invalid.append(("count sum mismatch", mismatch))
        non_calibration = self._record()
        non_calibration["pooled_calibration_counts"] = {"LIGHT": 2}
        invalid.append(("non-calibration key", non_calibration))

        for label, receipt_data in invalid:
            with self.subTest(label=label):
                record = {
                    "action": "quarantine",
                    "dir": child.name,
                    "quarantine": ".quarantine/receipt-child",
                    "claimants": [],
                    "generation": generation,
                    **receipt_data,
                }
                self.purge_index.write_text(json.dumps(record) + "\n", encoding="utf-8")

                code, out, _err = self.run_purge("--purge")

                self.assertEqual(code, 1, out)
                self.assertIn("kept in quarantine", out)
                self.assertTrue(child.is_dir(), label)
                self.assertTrue((child / "dark.fits").is_file(), label)

        valid_record = {
            "action": "quarantine",
            "dir": child.name,
            "quarantine": ".quarantine/receipt-child",
            "claimants": [],
            "generation": generation,
            **self._record(),
        }
        self.purge_index.write_text(json.dumps(valid_record) + "\n", encoding="utf-8")

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 0, out)
        self.assertIn("purged 1 quarantined item(s)", out)
        self.assertFalse(child.exists())

    def test_malformed_quarantine_records_are_kept(self):
        """Malformed claimant, path, or positive-count fields fail closed."""
        self.seed_full()
        cases = (
            ("bad-claimants", {"claimants": "plan-abc123"}),
            ("bad-quarantine", {"quarantine": 42}),
            (
                "bad-zero-count",
                {
                    "pooled_calibration_counts": {"DARK": 0},
                    "retention_receipt": self._record()["retention_receipt"],
                },
            ),
            (
                "bad-negative-count",
                {
                    "pooled_calibration_counts": {"DARK": -1},
                    "retention_receipt": self._record()["retention_receipt"],
                },
            ),
        )
        for name, changes in cases:
            child = self.quarantine / name
            child.mkdir(parents=True)
            (child / "dark.fits").write_bytes(b"dark calibration")
            record = {
                "action": "quarantine",
                "dir": name,
                "quarantine": f".quarantine/{name}",
                "claimants": [],
                "pooled_calibration_counts": {},
                "generation": purge_mod._write_quarantine_generation(child),
                **changes,
            }

            self.purge_index.write_text(json.dumps(record) + "\n", encoding="utf-8")

            code, out, _err = self.run_purge("--purge")

            self.assertEqual(code, 1, out)
            self.assertIn("malformed quarantine record — restore and re-classify", out)
            self.assertTrue(child.is_dir(), child.name)
            self.assertTrue((child / "dark.fits").is_file(), child.name)
            shutil.rmtree(child)


class PurgePlanFileTest(PurgeBase):
    """The plan-file leg: gates first, frames, then the original JSON.

    Mirrors the feature contract: ``--purge`` removes a completed plan's
    original plan JSON only AFTER its frames are gone and the archive
    folder ``<dest>/<stem>__<plan-id>/plan.json`` is byte-identical to
    it (the durable copy); any refusal leaves frames and file intact and
    exits 1, while a re-run finishes the job.
    """

    def archive_plan_path(self) -> Path:
        """Path of the plan's durable copy inside the archive folder."""
        return self.dest / "m31__plan-abc123" / "plan.json"

    def plan_file_records(self) -> list[dict]:
        """Index records whose action is plan-file."""
        return [r for r in self.index_records() if r["action"] == "plan-file"]

    def audit(self) -> dict:
        """Run audit_plans against the tmp project with the root patched in."""

        async def _resolve():
            return self.root

        with mock.patch.object(metadata_mod, "resolve_imaging_root", _resolve):
            return asyncio.run(plans_mod.audit_plans(project_dir=str(self.proj)))

    def _copy_quarantine_metadata_visible(self, child: Path) -> None:
        """Expose metadata rows again while their recorded sources stay quarantined."""
        for metadata_path in child.rglob("ImageMetaData.csv"):
            target = self.root / "visible-metadata" / metadata_path.relative_to(child)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(metadata_path, target)

    def _seed_quarantined_plan_with_visible_metadata(
        self,
    ) -> tuple[Path, Path, dict]:
        """Quarantine a plan tree and expose its rows for the next purge pass."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)
        child = self.quarantine / "M31_plan-abc123_"
        self._copy_quarantine_metadata_visible(child)
        records = self.index_records()
        [record] = records
        self.assertEqual(record["action"], "quarantine")
        return self.proj / "m31.json", child, record

    def _seed_malformed_claimant_quarantine(self) -> tuple[Path, Path]:
        """Archive and quarantine a plan's lights, then corrupt its claim list."""
        plan_file, child, record = self._seed_quarantined_plan_with_visible_metadata()
        record["claimants"] = [1, 2]
        self.purge_index.write_text(json.dumps(record) + "\n", encoding="utf-8")
        return plan_file, child

    def test_malformed_claimants_keeps_plan_file(self):
        """Untrustworthy quarantine claims suppress the destructive plan sweep."""
        plan_file, child = self._seed_malformed_claimant_quarantine()

        code, out, err = self.run_purge("--purge")

        self.assertEqual(code, 1)
        self.assertIn("malformed quarantine record", out)
        self.assertIn("plan files kept:", out + err)
        self.assertTrue(child.is_dir())
        self.assertTrue(plan_file.is_file())

    def test_indeterminate_quarantine_keeps_plan_file_in_report_mode(self):
        """Report mode also refuses to preview retiring files under uncertainty."""
        plan_file, child = self._seed_malformed_claimant_quarantine()

        code, out, err = self.run_purge()

        self.assertEqual(code, 1)
        self.assertIn("plan files kept:", out + err)
        self.assertNotIn("would remove plan file", out)
        self.assertTrue(child.is_dir())
        self.assertTrue(plan_file.is_file())

    def test_receipt_failure_marks_quarantine_indeterminate(self):
        """A bad receipt blocks plan retirement even with valid claimant ids."""
        plan_file, child, record = self._seed_quarantined_plan_with_visible_metadata()
        self.assertEqual(record["claimants"], ["plan-abc123"])
        receipt = record["retention_receipt"]
        receipt["expired"] -= 1
        receipt["within_retention"] += 1
        self.purge_index.write_text(json.dumps(record) + "\n", encoding="utf-8")

        code, out, err = self.run_purge("--purge")

        self.assertEqual(code, 1)
        self.assertIn("calibration retained by policy", out)
        self.assertIn("plan files kept:", out + err)
        self.assertTrue(child.is_dir())
        self.assertTrue(plan_file.is_file())

    def test_malformed_quarantine_path_marks_indeterminate(self):
        """Unresolvable quarantine paths keep children and suppress plan sweeps."""
        plan_file, child, record = self._seed_quarantined_plan_with_visible_metadata()

        for quarantine_value in (42, "not-a-child"):
            with self.subTest(quarantine=quarantine_value):
                record["quarantine"] = quarantine_value
                self.purge_index.write_text(json.dumps(record) + "\n", encoding="utf-8")

                code, out, err = self.run_purge("--purge")

                self.assertEqual(code, 1)
                self.assertIn("malformed quarantine record", out)
                self.assertIn("plan files kept:", out + err)
                self.assertTrue(child.is_dir())
                self.assertTrue(plan_file.is_file())

    def test_known_unreleased_claimants_are_not_indeterminate(self):
        """A known but unreleased claimant does not block unrelated plan cleanup."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        shutil.rmtree(self.root / "M31_plan-abc123_")
        self.seed_plan_b()
        child = self.quarantine / "M33_plan-bbb456_"
        shutil.move(
            str(self.root / "M33_plan-bbb456_"),
            str(child),
        )
        self._copy_quarantine_metadata_visible(child)
        self.purge_index.write_text(
            json.dumps(
                {
                    "action": "quarantine",
                    "dir": child.name,
                    "quarantine": ".quarantine/M33_plan-bbb456_",
                    "claimants": ["plan-bbb456"],
                    "pooled_calibration_counts": {},
                    "generation": purge_mod._write_quarantine_generation(child),
                }
            )
            + "\n",
            encoding="utf-8",
        )

        code, out, err = self.run_purge("--purge")

        self.assertEqual(code, 1, out)
        self.assertIn("no archive folder", out)
        self.assertNotIn("plan files kept:", out + err)
        self.assertFalse((self.proj / "m31.json").exists())
        self.assertTrue((self.proj / "m33.json").is_file())
        self.assertTrue(child.is_dir())

    # ----------------------------------------------------------- happy path

    def test_purge_removes_plan_file_after_frames(self):
        """The purge removes the original plan JSON only after its frames are gone."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        archived_bytes = self.archive_plan_path().read_bytes()
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        code, out, _err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("removed plan file", out)
        self.assertIn(str(self.proj / "m31.json"), out)
        self.assertFalse((self.proj / "m31.json").exists())  # original gone
        self.assertEqual(self.root_dirs(), [])  # frames gone
        self.assertFalse(self.quarantine.exists())
        # The archived plan.json — the copy to restore from — is untouched.
        self.assertEqual(self.archive_plan_path().read_bytes(), archived_bytes)
        records = self.plan_file_records()
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["plan_file_deleted"])
        self.assertEqual(records[0]["plan_id"], "plan-abc123")

    def test_dry_run_reports_would_remove_plan_file(self):
        """A dry run announces the plan-file removal but deletes nothing."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)

        code, out, _err = self.run_purge(*_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertIn("would remove plan file", out)
        self.assertIn(str(self.proj / "m31.json"), out)
        self.assertTrue((self.proj / "m31.json").is_file())  # nothing deleted
        self.assertEqual(self.root_dirs(), ["M31_plan-abc123_"])
        self.assertFalse(self.purge_index.exists())  # a dry run writes nothing

    def test_report_keeps_unarchived_plan_file(self):
        """Without an archive folder the report keeps the plan file and exits 1."""
        self.seed_full()

        code, out, _err = self.run_purge()

        self.assertEqual(code, 1)
        self.assertIn("kept plan file", out)
        self.assertIn("no archive folder", out)
        self.assertTrue((self.proj / "m31.json").is_file())

    def test_re_run_after_full_purge_is_clean_success(self):
        """Re-running a finished purge is a clean, warning-free success."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)
        self.assertEqual(self.run_purge("--purge", *_RECLAIM_CALIBRATION)[0], 0)

        code, out, err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0)
        self.assertIn("nothing to purge", out)
        self.assertNotIn("✗", out + err)
        self.assertNotIn("⚠", err)

    # ------------------------------------------------------------- refusals

    def test_plan_edited_after_archive_refused(self):
        """A plan edited after archiving refuses the sweep, keeping everything."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)
        plan_path = self.proj / "m31.json"
        data = json.loads(plan_path.read_text(encoding="utf-8"))
        data["light_frames"][0]["total_count"] = 21
        plan_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

        code, out, err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("archive is stale, re-run nina-archive --force first", out + err)
        self.assertIn("kept in quarantine", out)  # frames intact
        self.assertIn("plan files kept:", out + err)
        self.assertTrue((self.proj / "m31.json").is_file())
        self.assertTrue((self.quarantine / "M31_plan-abc123_").is_dir())
        self.assertFalse((self.root / "M31_plan-abc123_").exists())
        self.assertEqual(self.plan_file_records(), [])

    def test_archive_folder_missing_refused(self):
        """A missing archive folder refuses the sweep and keeps frames and file."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)
        shutil.rmtree(self.dest / "m31__plan-abc123")

        code, out, _err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("kept in quarantine", out)
        self.assertIn("no archive folder", out)
        self.assertIn("kept plan file", out)
        self.assertTrue((self.quarantine / "M31_plan-abc123_").is_dir())
        self.assertTrue((self.proj / "m31.json").is_file())

    def test_archive_plan_json_missing_refused(self):
        """A missing archived plan.json refuses the sweep with a clear reason."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)
        self.archive_plan_path().unlink()

        code, out, _err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("kept in quarantine", out)
        self.assertIn("no plan.json in archive folder", out)
        self.assertIn("kept plan file", out)
        self.assertTrue((self.quarantine / "M31_plan-abc123_").is_dir())
        self.assertTrue((self.proj / "m31.json").is_file())

    def test_frame_deletion_failure_keeps_plan_file(self):
        """A failed frame deletion keeps the plan file so a re-run can finish."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        def _boom(path, *args, **kwargs):
            raise OSError("disk said no")

        with mock.patch.object(purge_mod.shutil, "rmtree", side_effect=_boom):
            code, out, err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("plan files kept", err)  # kept so a re-run can finish
        self.assertIn("re-run nina-purge --purge", err)
        self.assertTrue((self.proj / "m31.json").is_file())
        self.assertTrue((self.quarantine / "M31_plan-abc123_").is_dir())

        code, out, _err = self.run_purge(
            "--purge", *_RECLAIM_CALIBRATION
        )  # re-run finishes the job
        self.assertEqual(code, 0, out)
        self.assertIn("removed plan file", out)
        self.assertFalse((self.proj / "m31.json").exists())
        self.assertFalse(self.quarantine.exists())

    def test_tombstone_rollback_failure_keeps_plan_file(self):
        """If deletion and rollback both fail, the plan file is not swept."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        real_rename = os.rename
        calls = {"n": 0}

        def _flaky_rename(src, dst, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return real_rename(src, dst, *args, **kwargs)
            raise OSError("rollback denied")

        def _boom(path, *args, **kwargs):
            raise OSError("disk said no")

        with (
            mock.patch.object(purge_mod.shutil, "rmtree", side_effect=_boom),
            mock.patch.object(purge_mod.os, "rename", side_effect=_flaky_rename),
        ):
            code, _out, err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("plan files kept", err)
        self.assertTrue((self.proj / "m31.json").is_file())

    def test_plan_file_removal_failure_fails_the_run(self):
        # The frames are gone and the gates passed, but the original JSON
        # itself cannot be unlinked: the run reports it, records the failed
        # removal in the index, and exits 1 so the next run retries.
        """A failed plan-file unlink is recorded and exits 1 for a retry."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        real_unlink = Path.unlink

        def _boom(path, *args, **kwargs):
            if path.name == "m31.json":
                raise OSError("read-only filesystem")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", _boom):
            code, out, err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertIn("cannot remove plan file", err)
        self.assertNotIn("removed plan file", out)
        self.assertTrue((self.proj / "m31.json").is_file())
        records = self.plan_file_records()
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["plan_file_deleted"])
        self.assertIn("read-only filesystem", records[0]["reason"])

    # ------------------------------------------------------- same-folder edge

    def test_only_byte_identical_plan_files_are_removed(self):
        """Two plan files map to one archive folder: only matching ones go."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)
        self.assertEqual(
            self.run_purge("--purge", *_RECLAIM_CALIBRATION)[0], 0
        )  # m31.json removed
        archived = self.archive_plan_path().read_bytes()
        # Back to two files in the project: one byte-identical to the
        # archive, one edited after it — both map to m31__plan-abc123/.
        (self.proj / "m31.json").write_bytes(archived)
        stale = json.loads(archived)
        stale["light_frames"][0]["total_count"] = 99
        (self.proj / "m31__plan-abc123.json").write_text(
            json.dumps(stale, indent=2), encoding="utf-8"
        )

        code, out, err = self.run_purge("--purge", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 1)
        self.assertFalse((self.proj / "m31.json").exists())  # identical → removed
        self.assertTrue((self.proj / "m31__plan-abc123.json").is_file())  # stale → kept
        self.assertIn("removed plan file", out)
        self.assertIn("kept plan file", out)
        self.assertIn("archive is stale, re-run nina-archive --force first", out + err)
        by_file = {
            r["plan_file"]: r["plan_file_deleted"] for r in self.plan_file_records()
        }
        self.assertTrue(by_file[str(self.proj / "m31.json")])
        self.assertFalse(by_file[str(self.proj / "m31__plan-abc123.json")])

    # ------------------------------------------------------------- audit

    def test_audit_plans_does_not_list_purged_plan(self):
        """After a purge the plan stops reading as never-shot in the audit."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(self.run_purge("--apply", *_RECLAIM_CALIBRATION)[0], 0)

        # The bug this feature fixes: after --apply the leftover plan file
        # reads as never-shot / left-to-do — its rows went with the frames.
        mid = self.audit()
        self.assertEqual([e["plan_id"] for e in mid["never_shot"]], ["plan-abc123"])
        self.assertTrue(any(e["reason"] == "NEVER_SHOT" for e in mid["left_to_do"]))
        self.assertFalse(mid["all_saved"])

        self.assertEqual(self.run_purge("--purge", *_RECLAIM_CALIBRATION)[0], 0)

        after = self.audit()
        self.assertEqual(after["never_shot"], [])
        self.assertEqual(after["left_to_do"], [])
        self.assertTrue(after["all_saved"])


# ------------------------------------------------- removed rclone/staging leg


class PurgeNoStagingLegTest(PurgeBase):
    """The removed rclone/staging leg: gone flags and a read-only dest."""

    def test_removed_cloud_flags_are_rejected(self):
        """The removed --verify-remote and --prune-dest flags exit with usage 2."""
        for flag in (["--verify-remote", "remote:arch"], ["--prune-dest"]):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    self.run_purge(*flag)
                self.assertEqual(caught.exception.code, 2)

    def test_apply_never_modifies_the_archive_dest(self):
        """The apply leg never writes into the archive destination."""
        self.seed_full()
        self.assertEqual(self.run_archive(), 0)
        before = sorted(str(p) for p in self.dest.rglob("*"))

        code, out, _err = self.run_purge("--apply", *_RECLAIM_CALIBRATION)

        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(str(p) for p in self.dest.rglob("*")), before)
        self.assertFalse((self.dest / ".cloud-verified.json").exists())
        self.assertFalse((self.dest / "purge-index.jsonl").exists())


class PurgeDetailTest(PurgeBase):
    """Branches the end-to-end purge runs never reach.

    Helper-level cases where the fixture cannot produce the state (a
    vanished manifest, a corrupt index line, an unlink that fails) and CLI
    argument shapes the happy path does not use (relative paths, no
    --imaging-root).
    """

    # ------------------------------------------------------------ helpers

    def test_calibration_retention_exempts_light_and_junk(self):
        """Non-calibration frames and manifest-listed junk bypass retention."""
        light = {
            "image_type": "LIGHT",
            "file_path": "/root/light.fits",
            "exposure_start_utc": "2020-01-01T00:00:00Z",
        }
        junk = {
            "image_type": "DARK",
            "file_path": "/root/junk.fits",
            "exposure_start_utc": "2020-01-01T00:00:00Z",
        }
        junk_type = {
            "image_type": "JUNK",
            "file_path": "/root/junk-type.fits",
            "exposure_start_utc": "2020-01-01T00:00:00Z",
        }

        self.assertEqual(
            purge_mod._calibration_retention(
                light,
                now=_FIXED_NOW,
                opt_in=True,
                days=1,
                junk_sources=set(),
            ),
            ("exempt", None),
        )
        self.assertEqual(
            purge_mod._calibration_retention(
                junk,
                now=_FIXED_NOW,
                opt_in=True,
                days=1,
                junk_sources={"/root/junk.fits"},
            ),
            ("exempt", None),
        )
        self.assertEqual(
            purge_mod._calibration_retention(
                junk_type,
                now=_FIXED_NOW,
                opt_in=True,
                days=1,
                junk_sources=set(),
            ),
            ("exempt", None),
        )

    def test_calibration_retention_unknown_for_blank_or_malformed_timestamp(self):
        """Missing or unparsable UTC exposure starts remain unknown."""
        for timestamp in ("", "not-a-date"):
            with self.subTest(timestamp=timestamp):
                status, instant = purge_mod._calibration_retention(
                    {
                        "image_type": "FLAT",
                        "exposure_start_utc": timestamp,
                    },
                    now=_FIXED_NOW,
                    opt_in=True,
                    days=1,
                    junk_sources=set(),
                )
                self.assertEqual((status, instant), ("unknown", None))

    def test_calibration_retention_within_without_opt_in_regardless_of_age(self):
        """Without opt-in even a very old calibration timestamp is retained."""
        status, instant = purge_mod._calibration_retention(
            {
                "image_type": "BIAS",
                "exposure_start_utc": "2000-01-01T00:00:00Z",
            },
            now=_FIXED_NOW,
            opt_in=False,
            days=1,
            junk_sources=set(),
        )

        self.assertEqual(status, "within")
        self.assertEqual(instant, datetime(2000, 1, 1))

    def test_calibration_retention_expires_at_inclusive_cutoff(self):
        """The helper treats a timestamp exactly at the cutoff as expired."""
        boundary = _FIXED_NOW - timedelta(days=30)
        status, instant = purge_mod._calibration_retention(
            {
                "image_type": "DARK",
                "exposure_start_utc": boundary.isoformat(),
            },
            now=_FIXED_NOW,
            opt_in=True,
            days=30,
            junk_sources=set(),
        )

        self.assertEqual(status, "expired")
        self.assertEqual(instant, boundary.replace(tzinfo=None))

    def test_calibration_retention_timestamp_parsing_matches_progress(self):
        """Naive UTC and offset timestamps follow progress parser semantics."""
        for timestamp in (
            "2026-09-20T21:00:00",
            "2026-09-20T21:00:00-04:00",
        ):
            row = {
                "image_type": "DARK",
                "exposure_start_utc": timestamp,
            }
            status, instant = purge_mod._calibration_retention(
                row,
                now=_FIXED_NOW,
                opt_in=True,
                days=1,
                junk_sources=set(),
            )
            self.assertEqual(instant, progress_mod._exposure_instant(row))
            self.assertEqual(status, "expired")

    def test_retained_calibration_sources_returns_only_unknown_or_within(self):
        """The retained-source helper keeps only unexpired calibration paths."""
        rows = [
            {
                "image_type": "DARK",
                "file_path": "/root/within.fits",
                "exposure_start_utc": "2026-11-30T12:00:00Z",
            },
            {
                "image_type": "FLAT",
                "file_path": "/root/unknown.fits",
                "exposure_start_utc": "",
            },
            {
                "image_type": "BIAS",
                "file_path": "/root/expired.fits",
                "exposure_start_utc": "2020-01-01T00:00:00Z",
            },
            {
                "image_type": "DARK",
                "file_path": "/root/junk.fits",
                "exposure_start_utc": "2020-01-01T00:00:00Z",
            },
        ]

        retained = purge_mod._retained_calibration_sources(
            rows,
            {"/root/junk.fits"},
            now=_FIXED_NOW,
            opt_in=True,
            days=30,
        )

        self.assertEqual(retained, {"/root/within.fits", "/root/unknown.fits"})

    def test_unique_join_truncates_past_the_limit(self):
        """Reasons join with '; ', deduped, then truncated past the limit."""
        self.assertEqual(purge_mod._unique_join(["a", "b"]), "a; b")
        # Duplicates collapse first: the limit counts distinct reasons.
        self.assertEqual(
            purge_mod._unique_join(["a", "b", "a", "c", "d", "e"]),
            "a; b; c; +2 more",
        )

    def test_plan_file_gate_refuses_a_plan_inside_dest(self):
        """The plan-file gate refuses a plan file that sits inside --dest."""
        plan_file = self.dest / "m31.json"  # the archived copy itself
        _folder, ok, stale, reason = purge_mod._plan_file_gate(
            plan_file, _plan(), self.dest
        )
        self.assertFalse(ok)
        self.assertFalse(stale)
        self.assertIn("inside --dest", reason)

    def test_plan_file_gate_reports_an_unreadable_comparison(self):
        # The project's plan file is unreadable (here: a directory where a
        # file should be) — the refusal must name the comparison, not raise.
        """An unreadable plan file yields a refusal, not an exception."""
        plan = _plan()
        plan_file = self.proj / "m31.json"
        plan_file.mkdir()
        archived = self.dest / purge_mod._folder_name(plan_file, plan) / "plan.json"
        archived.parent.mkdir(parents=True)
        archived.write_text("{}", encoding="utf-8")

        _folder, ok, stale, reason = purge_mod._plan_file_gate(
            plan_file, plan, self.dest
        )

        self.assertFalse(ok)
        self.assertFalse(stale)
        self.assertIn("cannot compare against the archive", reason)

    def test_resolve_root_rejects_a_missing_imaging_root(self):
        """A --imaging-root path that does not exist raises PurgeError."""
        args = purge_mod._build_parser().parse_args(
            ["--imaging-root", str(self.proj / "no-such-root")]
        )
        with self.assertRaisesRegex(purge_mod.PurgeError, "does not exist"):
            asyncio.run(purge_mod._resolve_root(args))

    def test_resolve_root_reports_a_profile_failure(self):
        """A profile failure is wrapped in PurgeError naming --imaging-root."""
        args = purge_mod._build_parser().parse_args([])
        with mock.patch.object(
            metadata_mod,
            "resolve_imaging_root",
            side_effect=RuntimeError("NINA is down"),
        ):
            with self.assertRaises(purge_mod.PurgeError) as ctx:
                asyncio.run(purge_mod._resolve_root(args))
        message = str(ctx.exception)
        self.assertIn("cannot resolve the imaging root", message)
        self.assertIn("NINA is down", message)
        self.assertIn("--imaging-root", message)

    def test_read_manifests_skips_folders_without_a_usable_manifest(self):
        """Unusable manifests are skipped, each producing one warning."""
        (self.dest / "no-manifest").mkdir(parents=True)
        broken = self.dest / "broken"
        broken.mkdir()
        (broken / "manifest.json").write_text("{oops", encoding="utf-8")
        nameless = self.dest / "nameless"
        nameless.mkdir()
        (nameless / "manifest.json").write_text(
            json.dumps({"complete": True}), encoding="utf-8"
        )

        by_plan, preserved, junk_sources, ordinary_calibration, warnings = (
            purge_mod._read_manifests(self.dest)
        )

        self.assertEqual(by_plan, {})
        self.assertEqual(preserved, set())
        self.assertEqual(junk_sources, set())
        self.assertEqual(ordinary_calibration, set())
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("unreadable manifest" in w for w in warnings), warnings)
        self.assertTrue(any("no plan_id" in w for w in warnings), warnings)

    def test_read_manifests_accepts_legacy_and_additive_eligibility(self):
        """Old v2 manifests and v2 manifests with eligibility remain readable."""
        legacy = self.dest / "legacy"
        legacy.mkdir(parents=True)
        (legacy / "manifest.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "plan_id": "plan-legacy123",
                    "complete": True,
                    "files": [
                        {"source": str(self.root / "legacy.fits"), "type": "JUNK"}
                    ],
                }
            ),
            encoding="utf-8",
        )
        current = self.dest / "current"
        current.mkdir(parents=True)
        eligibility = {
            "complete": False,
            "override_applied": True,
            "override_flag": "--all",
            "policy": "shared_calibration_pool",
            "pointings": [],
        }
        current_source = self.root / "current.fits"
        current_copy = current / "lights" / "current.fits"
        current_copy.parent.mkdir()
        current_copy.write_bytes(b"current")
        archive_integrity = {
            "status": "verified",
            "selected_source_count": 1,
            "copied_source_count": 1,
            "unverified_source_count": 0,
        }
        (current / "manifest.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "plan_id": "plan-current123",
                    "complete": False,
                    "eligibility": eligibility,
                    "archive_integrity": archive_integrity,
                    "file_count": 1,
                    "files": [
                        {
                            "type": "LIGHT",
                            "path": "lights/current.fits",
                            "source": str(current_source),
                            "bytes": len(b"current"),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        (
            by_plan,
            preserved,
            junk_sources,
            ordinary_calibration,
            warnings,
        ) = purge_mod._read_manifests(self.dest)

        self.assertEqual(set(by_plan), {"plan-legacy123", "plan-current123"})
        self.assertNotIn("eligibility", by_plan["plan-legacy123"])
        self.assertEqual(by_plan["plan-current123"]["eligibility"], eligibility)
        self.assertEqual(
            by_plan["plan-current123"]["archive_integrity"], archive_integrity
        )
        self.assertEqual(
            preserved, {str(self.root / "legacy.fits"), str(current_source)}
        )
        self.assertEqual(junk_sources, set())
        self.assertEqual(ordinary_calibration, set())
        self.assertEqual(warnings, [])

    def test_read_manifests_ignores_invalid_archive_integrity(self):
        """A new-format receipt with missing staged files preserves nothing."""
        invalid = self.dest / "invalid-integrity"
        invalid.mkdir(parents=True)
        (invalid / "manifest.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "plan_id": "plan-invalid123",
                    "complete": True,
                    "file_count": 1,
                    "archive_integrity": {
                        "status": "verified",
                        "selected_source_count": 1,
                        "copied_source_count": 1,
                        "unverified_source_count": 0,
                    },
                    "files": [
                        {
                            "type": "DARK",
                            "path": "darks/missing.fits",
                            "source": str(self.root / "dark.fits"),
                            "bytes": 5,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        by_plan, preserved, junk_sources, ordinary_calibration, warnings = (
            purge_mod._read_manifests(self.dest)
        )

        self.assertEqual(by_plan, {})
        self.assertEqual(preserved, set())
        self.assertEqual(junk_sources, set())
        self.assertEqual(ordinary_calibration, set())
        self.assertEqual(len(warnings), 1)
        self.assertIn("invalid archive integrity", warnings[0])
        self.assertIn("archived file is missing", warnings[0])

    def test_classify_tolerates_pathless_rows_and_outside_rejects(self):
        """Pathless rows never reach the outside report; vanished frames hold."""
        vanished = self.root / "tok" / "2026-09-20" / "LIGHT" / "gone.fits"
        outside_reject = Path("/elsewhere/BAD_renamed.fits")
        inside_reject = self.root / "tok" / "2026-09-20" / "LIGHT" / "BAD_gone.fits"
        rows = [
            {"image_type": "LIGHT"},  # no file_path: nothing to classify
            {"image_type": "LIGHT", "file_path": str(vanished)},  # stat fails
        ]

        dirs, outside = purge_mod._classify(
            self.root,
            rows,
            [outside_reject, inside_reject],
            {},
            set(),
            set(),
            {},
            {},
            now=_FIXED_NOW,
            purge_calibration=False,
            retention_days=365,
            junk_sources=set(),
            retained=set(),
        )

        # The pathless row never reaches the outside-root report...
        self.assertEqual([o["path"] for o in outside], [str(outside_reject)])
        by_name = {d["dir"]: d for d in dirs}
        # ...and the vanished frame still holds its directory.
        self.assertEqual(by_name["tok"]["verdict"], "hold")
        self.assertEqual(by_name["tok"]["image_type_counts"], {"LIGHT": 1})
        self.assertEqual(by_name["tok"]["pooled_calibration_counts"], {})
        self.assertEqual(by_name["tok"]["held_reason"], by_name["tok"]["reason"])

    def test_quarantine_skips_a_directory_that_vanished(self):
        """A directory that vanished before the move is skipped with a note."""
        entry = {"dir": "ghost", "frames": 0, "rejects": 0, "plan_ids": set()}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertEqual(moved, [])
        self.assertIn("vanished before the move", err.getvalue())

    def test_quarantine_refuses_a_directory_changed_since_classification(self):
        """A path swapped after classification is never bound to the old entry."""
        (self.root / "tok").mkdir()
        entry = {
            "dir": "tok",
            "frames": 1,
            "rejects": 0,
            "plan_ids": set(),
            "image_type_counts": {},
            "pooled_calibration_counts": {},
            "calibration_retention": {},
            "identity": {"device": 0, "inode": 0},
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertEqual(moved, [])
        self.assertIn("changed since classification", err.getvalue())
        self.assertTrue((self.root / "tok").is_dir())

    def test_quarantine_refuses_a_symlinked_quarantine_root(self):
        """A symlinked container is refused before any frame is moved."""
        (self.root / "tok").mkdir()
        outside = self.root.parent / "outside-quarantine"
        outside.mkdir()
        self.quarantine.symlink_to(outside, target_is_directory=True)
        entry = {
            "dir": "tok",
            "frames": 1,
            "rejects": 0,
            "plan_ids": set(),
            "image_type_counts": {},
            "pooled_calibration_counts": {},
            "calibration_retention": {},
            "identity": purge_mod._directory_identity(self.root / "tok"),
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertIsNone(moved)
        self.assertIn("quarantine root is not a real directory", err.getvalue())
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue((self.root / "tok").is_dir())

    def test_quarantine_refuses_an_unrecorded_identity(self):
        """Without a classification identity the old verdict cannot be bound."""
        (self.root / "tok").mkdir()
        entry = {
            "dir": "tok",
            "frames": 1,
            "rejects": 0,
            "plan_ids": set(),
            "image_type_counts": {},
            "pooled_calibration_counts": {},
            "calibration_retention": {},
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertEqual(moved, [])
        self.assertIn("no recorded directory identity", err.getvalue())
        self.assertTrue((self.root / "tok").is_dir())

    def test_quarantine_reports_a_failed_move(self):
        """A failed move is reported to stderr and nothing is moved."""
        (self.root / "tok").mkdir()
        entry = {
            "dir": "tok",
            "frames": 1,
            "rejects": 0,
            "plan_ids": set(),
            "image_type_counts": {},
            "pooled_calibration_counts": {},
            "calibration_retention": {},
            "identity": purge_mod._directory_identity(self.root / "tok"),
        }
        err = io.StringIO()
        with (
            mock.patch(
                "nina_planner.purge.os.rename",
                side_effect=OSError("permission denied"),
            ),
            contextlib.redirect_stderr(err),
        ):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertEqual(moved, [])
        self.assertIn("permission denied", err.getvalue())
        self.assertTrue((self.root / "tok").is_dir())  # nothing moved

    def test_quarantine_warns_about_unrecorded_files_riding_along(self):
        """Unrecorded loose files ride along with a warning."""
        token = self.root / "tok"
        token.mkdir()
        (token / "loose.fits").write_bytes(b"x")
        entry = {
            "dir": "tok",
            "frames": 0,
            "rejects": 0,
            "plan_ids": ["plan-abc123"],
            "image_type_counts": {},
            "pooled_calibration_counts": {},
            "calibration_retention": {},
            "identity": purge_mod._directory_identity(token),
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertEqual(len(moved), 1)
        self.assertIn("unrecorded file(s) rode along", out.getvalue())
        self.assertTrue(self.quarantine.is_dir())

    def test_purge_quarantine_keeps_loose_files(self):
        """Loose quarantine files are kept for manual inspection."""
        self.quarantine.mkdir(parents=True)
        stray = self.quarantine / "stray.fits"
        stray.write_bytes(b"1234")
        _qdir, _claimants, purgeable, skips, _indeterminate = (
            purge_mod._quarantine_gates(self.root, [], {}, {})
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            removed, skipped, failed = purge_mod._purge_quarantine(
                self.root, purgeable, skips
            )
        self.assertEqual((removed, skipped, failed), (0, 1, 0))
        self.assertTrue(stray.is_file())
        self.assertIn("kept in quarantine", out.getvalue())
        self.assertIn("loose file in quarantine — inspect manually", out.getvalue())

    def test_quarantine_refuses_a_symlinked_source(self):
        """A top-level symlink is never moved or stamped through."""
        outside = self.root.parent / "outside-source"
        outside.mkdir()
        (outside / "frame.fits").write_bytes(b"outside")
        link = self.root / "tok"
        link.symlink_to(outside, target_is_directory=True)
        entry = {
            "dir": "tok",
            "frames": 1,
            "rejects": 0,
            "plan_ids": set(),
            "image_type_counts": {},
            "pooled_calibration_counts": {},
            "calibration_retention": {},
            # The identity follows the link, so it would match the target.
            "identity": purge_mod._directory_identity(outside),
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertEqual(moved, [])
        self.assertIn("source is a symlink", err.getvalue())
        self.assertTrue(link.is_symlink())
        self.assertFalse((outside / ".nina-purge-generation.json").exists())

    def test_purge_quarantine_refuses_a_symlinked_root(self):
        """A symlink at .quarantine is a failure even when it targets a file."""
        target = self.root.parent / "not-a-directory"
        target.write_bytes(b"x")
        self.quarantine.symlink_to(target)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = purge_mod._purge_quarantine(self.root, {}, {})
        self.assertEqual(result, (0, 0, 1))
        self.assertIn("quarantine directory is a symlink", err.getvalue())

    def test_purge_quarantine_rejects_a_token_without_a_recorded_inode(self):
        """A token with no device/inode fails closed, not token-only."""
        child = self.quarantine / "tok"
        child.mkdir(parents=True)
        (child / ".nina-purge-generation.json").write_text(
            json.dumps({"generation": "expected"}), encoding="utf-8"
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = purge_mod._purge_quarantine(
                self.root, {"tok": {"token": "expected"}}, {}
            )
        self.assertEqual(result, (0, 0, 1))
        self.assertTrue(child.is_dir())
        self.assertIn("malformed quarantine record", err.getvalue())

    def test_record_without_a_generation_is_kept(self):
        """A legacy basename-only record cannot authorize deletion."""
        child = self.quarantine / "legacy"
        child.mkdir(parents=True)
        (child / "light.fits").write_bytes(b"light")
        self.purge_index.write_text(
            json.dumps(
                {
                    "action": "quarantine",
                    "dir": child.name,
                    "quarantine": ".quarantine/legacy",
                    "claimants": [],
                    "pooled_calibration_counts": {},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 1, out)
        self.assertIn("no quarantine generation", out)
        self.assertTrue(child.is_dir())
        self.assertTrue((child / "light.fits").is_file())

    def test_generation_stat_failure_is_not_token_only(self):
        """An I/O error aborts instead of degrading identity to token-only."""
        child = self.quarantine / "tok"
        child.mkdir(parents=True)
        with mock.patch.object(Path, "stat", side_effect=OSError("permission denied")):
            with self.assertRaises(OSError):
                purge_mod._write_quarantine_generation(child)

    def test_quarantine_leaves_a_tree_unrecorded_when_identity_capture_fails(self):
        """A stat failure leaves the moved tree unrecorded, never purgeable."""
        (self.root / "tok").mkdir()
        entry = {
            "dir": "tok",
            "frames": 1,
            "rejects": 0,
            "plan_ids": set(),
            "image_type_counts": {},
            "pooled_calibration_counts": {},
            "calibration_retention": {},
            "identity": purge_mod._directory_identity(self.root / "tok"),
        }
        err = io.StringIO()
        with (
            mock.patch.object(
                purge_mod,
                "_write_quarantine_generation",
                side_effect=OSError("identity unavailable"),
            ),
            contextlib.redirect_stderr(err),
        ):
            moved = purge_mod._quarantine(self.root, [entry], retained=set())
        self.assertEqual(moved, [])
        self.assertIn("cannot record quarantine generation", err.getvalue())
        self.assertTrue((self.quarantine / "tok").is_dir())
        self.assertFalse(self.purge_index.exists())

    def test_purge_quarantine_rejects_an_empty_generation_record(self):
        """An empty record must not skip identity validation."""
        child = self.quarantine / "tok"
        child.mkdir(parents=True)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = purge_mod._purge_quarantine(self.root, {"tok": {}}, {})
        self.assertEqual(result, (0, 0, 1))
        self.assertTrue(child.is_dir())
        self.assertIn("malformed quarantine record", err.getvalue())

    def test_purge_quarantine_revalidates_generation_identity(self):
        """The delete step rechecks the marker and the recorded inode."""
        child = self.quarantine / "tok"
        child.mkdir(parents=True)
        (child / ".nina-purge-generation.json").write_text(
            json.dumps({"generation": "actual"}), encoding="utf-8"
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            removed, skipped, failed = purge_mod._purge_quarantine(
                self.root, {"tok": {"token": "expected"}}, {}
            )
        self.assertEqual((removed, skipped, failed), (0, 0, 1))
        self.assertTrue(child.is_dir())
        self.assertIn("quarantine generation changed", err.getvalue())

    def test_purge_quarantine_rejects_a_replayed_token_with_a_new_inode(self):
        """A swapped tree can copy the marker token but not the recorded inode."""
        child = self.quarantine / "tok"
        child.mkdir(parents=True)
        (child / ".nina-purge-generation.json").write_text(
            json.dumps({"generation": "copied"}), encoding="utf-8"
        )
        stat = child.stat()
        recorded = {
            "token": "copied",
            "device": stat.st_dev,
            "inode": stat.st_ino + 1,  # a different directory
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            removed, skipped, failed = purge_mod._purge_quarantine(
                self.root, {"tok": recorded}, {}
            )
        self.assertEqual((removed, skipped, failed), (0, 0, 1))
        self.assertTrue(child.is_dir())
        self.assertTrue((child / ".nina-purge-generation.json").is_file())
        self.assertIn("quarantine generation changed", err.getvalue())

    def test_loose_file_in_quarantine_is_kept(self):
        """A loose quarantine file survives the public --purge CLI path."""
        self.seed_full()
        self.quarantine.mkdir(parents=True)
        stray = self.quarantine / "stray.fits"
        stray.write_bytes(b"loose quarantine file")

        code, out, _err = self.run_purge("--purge")

        self.assertEqual(code, 1, out)
        self.assertIn("kept in quarantine", out)
        self.assertIn("loose file in quarantine — inspect manually", out)
        self.assertTrue(stray.is_file())

    def test_quarantine_gates_skip_loose_and_unknown_children(self):
        """The gates keep loose files and children without trustworthy records."""
        self.quarantine.mkdir(parents=True)
        (self.quarantine / "loose.fits").write_bytes(b"x")  # never claimed
        (self.quarantine / "hand-made").mkdir()  # moved in by hand
        (self.quarantine / "claimed").mkdir()
        self.purge_index.write_text(
            "{not json\n"
            + json.dumps(
                {
                    "action": "quarantine",
                    "quarantine": ".quarantine/claimed",
                    "claimants": ["plan-deadbeef"],
                }
            )
            + "\n",
            encoding="utf-8",
        )

        qdir, claimants, purgeable, skips, indeterminate = purge_mod._quarantine_gates(
            self.root, [], {}, {}
        )

        self.assertEqual(qdir, self.quarantine)
        self.assertEqual(claimants["claimed"], {"plan-deadbeef"})
        self.assertNotIn("loose.fits", purgeable)
        self.assertIn(
            "loose file in quarantine — inspect manually", skips["loose.fits"]
        )
        self.assertTrue((self.quarantine / "loose.fits").is_file())
        self.assertIn("hand-made", skips)
        self.assertIn("no quarantine record", skips["hand-made"])
        self.assertIn("claimed", skips)
        self.assertIn("no plan file and no manifest", skips["claimed"])
        self.assertEqual(indeterminate, {"loose.fits", "hand-made", "claimed"})

    def test_malformed_claimant_list_is_indeterminate(self):
        """A claimant list with non-string ids cannot authorize retirement."""
        self.quarantine.mkdir(parents=True)
        child = self.quarantine / "malformed-claimants"
        child.mkdir()
        self.purge_index.write_text(
            json.dumps(
                {
                    "action": "quarantine",
                    "dir": child.name,
                    "quarantine": ".quarantine/malformed-claimants",
                    "claimants": [1, 2],
                    "pooled_calibration_counts": {},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        qdir, claimants, purgeable, skips, indeterminate = purge_mod._quarantine_gates(
            self.root, [], {}, {}
        )

        self.assertEqual(qdir, self.quarantine)
        self.assertEqual(claimants[child.name], set())
        self.assertNotIn(child.name, purgeable)
        self.assertIn("malformed quarantine record", skips[child.name])
        self.assertEqual(indeterminate, {child.name})

    # ------------------------------------------------------ plan-file sweep

    @staticmethod
    def _record(plan_file: Path, **overrides) -> dict:
        record = {
            "file": plan_file,
            "plan_id": "plan-abc123",
            "folder": "m31__plan-abc123",
            "archive_ok": True,
            "stale": False,
            "gate_reason": "",
            "selected": [],
        }
        record.update(overrides)
        return record

    def _sweep(self, record, *, purge: bool, dirs=(), retained=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = purge_mod._sweep_plan_files(
                [record],
                root=self.root,
                dirs=list(dirs),
                held_claimants=set(),
                purge=purge,
                retained=set() if retained is None else retained,
            )
        return result, out.getvalue(), err.getvalue()

    def test_sweep_skips_a_plan_file_that_is_already_gone(self):
        """The sweep skips a plan file that is already gone."""
        record = self._record(self.proj / "ghost.json")
        result, _out, _err = self._sweep(record, purge=True)
        self.assertEqual(result, (0, 0, 0))

    def test_sweep_treats_a_vanished_frame_as_the_state_it_waits_for(self):
        """A vanished selected frame reads as gone, so the plan file is removed."""
        plan_file = self.write_plan(_plan())
        record = self._record(plan_file, selected=[str(self.proj / "gone.fits")])

        result, out, _err = self._sweep(record, purge=True)

        self.assertEqual(result, (1, 0, 0))  # no frames left → file removed
        self.assertIn("removed plan file", out)
        self.assertFalse(plan_file.exists())

    def test_sweep_keeps_the_file_while_frames_are_present_under_purge(self):
        """The sweep keeps the plan file while any selected frame is present."""
        frame = self.frame("LIGHT", "still-here.fits")
        plan_file = self.write_plan(_plan())
        record = self._record(plan_file, selected=[str(frame)])

        result, out, _err = self._sweep(record, purge=True)

        self.assertEqual(result, (0, 1, 0))
        self.assertIn("frames still present", out)
        self.assertTrue(plan_file.exists())

    def test_sweep_keeps_a_frame_that_lives_outside_the_root(self):
        # A frame outside the imaging root can never be proven gone by this
        # run's verdicts, so the plan file stays for the re-run.
        """An outside-root frame can never be proven gone, so the file stays."""
        outside = self.proj / "outside.fits"
        outside.write_bytes(b"x")
        plan_file = self.write_plan(_plan())
        record = self._record(plan_file, selected=[str(outside)])

        result, out, _err = self._sweep(record, purge=False)

        self.assertEqual(result, (0, 1, 0))
        self.assertIn("frames still present", out)
        self.assertTrue(plan_file.exists())

    # --------------------------------------------------------------- CLI

    def test_relative_dest_and_project_dir_with_a_dead_nina(self):
        # Relative --dest roots at the cwd, relative --project-dir at
        # PROJECT_DIR, and a profile failure is reported (not raised) with
        # the --imaging-root escape hatch named.
        """Relative flags resolve per their roots; a dead NINA is reported."""
        argv = ["--dest", self.dest.name, "--project-dir", self.proj.name]
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("nina_planner.purge.config.PROJECT_DIR", self.dest.parent),
            contextlib.chdir(self.dest.parent),
            mock.patch.object(
                metadata_mod,
                "resolve_imaging_root",
                side_effect=RuntimeError("NINA is down"),
            ),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = purge_mod.main(argv)
        self.assertEqual(code, 1)
        self.assertIn("cannot resolve the imaging root", err.getvalue())
        self.assertIn("NINA is down", err.getvalue())

    def test_missing_metadata_csv_is_reported_not_raised(self):
        """A missing ImageMetaData.csv is reported, not raised out of main."""
        with mock.patch(
            "nina_planner.purge.read_imaging_csv",
            side_effect=FileNotFoundError("ImageMetaData.csv is missing"),
        ):
            code, _out, err = self.run_purge()
        self.assertEqual(code, 1)
        self.assertIn("ImageMetaData.csv is missing", err)

    def test_dropped_rows_without_a_path_are_ignored(self):
        # The BAD_ twin scan reads dropped rows; one with no path cannot
        # name a twin and must not be treated as a gone reject either.
        """A dropped row with no path names no BAD_ twin and no gone reject."""
        with mock.patch(
            "nina_planner.purge.read_imaging_csv",
            return_value=([], [{"image_type": "LIGHT"}]),
        ):
            code, out, err = self.run_purge()
        self.assertEqual(code, 1)
        self.assertNotIn("BAD_", out)
        self.assertNotIn("gone", out)

    def test_apply_with_nothing_to_quarantine_says_so(self):
        """An apply run with nothing prunable says so and writes nothing."""
        code, out, _err = self.run_purge("--apply")
        self.assertIn("nothing to quarantine", out)
        self.assertFalse(self.quarantine.exists())

    def test_report_run_previews_quarantine_keeps(self):
        # The report leg prints what --apply → --purge would refuse, so an
        # operator sees the held directories before acting.
        """The report previews the quarantine keeps a later purge would refuse."""
        self.quarantine.mkdir(parents=True)
        (self.quarantine / "hand-made").mkdir()

        code, out, _err = self.run_purge()

        self.assertIn("would keep in quarantine — no quarantine record", out)

    def test_module_entry_point_exits_with_main_status(self):
        """Running the module as __main__ exits with main's status code."""
        import runpy
        import sys
        import warnings

        argv = [
            "nina-purge",
            "--dest",
            str(self.dest),
            "--imaging-root",
            str(self.root),
            "--project-dir",
            str(self.proj),
        ]
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as ctx,
        ):
            # runpy re-executes the already-imported module under __main__;
            # its "found in sys.modules" RuntimeWarning is expected here.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                runpy.run_module("nina_planner.purge", run_name="__main__")
        # An empty project has nothing to act on: the report leg exits 1.
        self.assertEqual(ctx.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
