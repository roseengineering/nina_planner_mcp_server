"""Tests for the nina-archive CLI (nina_planner/archive.py).

The fixture mirrors tests/test_plans_audit.py: a tmp project dir with plan
JSON files plus a tmp landing root holding real frame files and real
ImageMetaData.csv rows, so the CLI runs end-to-end (no NINA needed — every
test passes --imaging-root).

The default plan expects 20 light / 10 flat / 10 dark / 10 bias; seed_full
writes a complete, self-consistent capture set so the plan passes the
completeness gate, and per-type knobs remove pieces for the skip tests.
ArchiveJunkTest covers the ``junk/`` diversion: own-token frames no plan
ships into a type folder (degenerate captures and real-but-uncredited
ones) must land in the manifest so nina-purge never reads them as
"not preserved".
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from nina_planner import archive as archive_mod
from nina_planner.models.plan import ObservationPlan
from nina_planner.models.profile import (
    EquipmentConfig,
    ObservatoryProfile,
    OpticalTrainInfo,
    SiteLocationInfo,
)

_TOKEN = "M31 _plan-abc123_"


def _plan(**overrides):
    data = {
        "plan_id": "plan-abc123",
        "target": "M31",
        "intent": "Galaxy portrait",
        "pointings": [{"ra_hours": 0.71, "dec_deg": 41.27, "label": "M31 core"}],
        "calibration_window_days": 7,
        "light_frames": [
            {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 20}
        ],
        "flat_frames": [{"filter_name": "L", "total_count": 10}],
        "dark_frames": [{"exposure_time_seconds": 60.0, "total_count": 10}],
        "bias_frames": [{"total_count": 10}],
    }
    data.update(overrides)
    return ObservationPlan(**data)


class ArchiveBase(unittest.TestCase):
    """Tmp project dir + landing root + explicit-plan CLI invocation."""

    def setUp(self):
        """Create the tmp project, landing root, and archive destination."""
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.proj = base / "project"
        self.root = base / "landing"
        self.dest = base / "archive-out"
        self.proj.mkdir()
        self.root.mkdir()
        # Landing-directory name (the plan-id token N.I.N.A. stamps into
        # $$TARGETNAME$$). Subclasses pinning a blank-id plan override this
        # with the plan's DERIVED id so seeded frames attribute to it.
        self.token_dir = "M31_plan-abc123_"

    # -------------------------------------------------------- fixtures

    def write_plan(self, plan: ObservationPlan, name: str = "m31.json") -> Path:
        """Write a plan JSON into the project dir and return its path."""
        path = self.proj / name
        path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        return path

    def frame(self, image_type: str, name: str, *, date: str = "2026-09-20") -> Path:
        """Write a fake frame file under the token dir, returning its path."""
        directory = self.root / self.token_dir / date / image_type
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_bytes(b"fits-bytes:" + name.encode())
        return path

    def csv_rows(self) -> dict[str, list[dict[str, str]]]:
        """All rows currently recorded in any ImageMetaData.csv under root."""
        out: dict[str, list[dict[str, str]]] = {}
        for csv_path in sorted(self.root.rglob("ImageMetaData.csv")):
            with csv_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            out.setdefault(csv_path.parent.name, []).extend(rows)
        return out

    def write_metadata(
        self, image_type: str, rows: list[dict[str, str]], *, date: str = "2026-09-20"
    ) -> None:
        """Write an ImageMetaData.csv for one type under the token dir."""
        directory = self.root / self.token_dir / date / image_type
        directory.mkdir(parents=True, exist_ok=True)
        fieldnames = sorted({k for row in rows for k in row})
        with (directory / "ImageMetaData.csv").open(
            "w", newline="", encoding="utf-8"
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def write_weather(
        self, image_type: str, rows: list[dict[str, str]], *, date: str = "2026-09-20"
    ) -> None:
        """Write a WeatherData.csv for one type under the token dir."""
        directory = self.root / self.token_dir / date / image_type
        directory.mkdir(parents=True, exist_ok=True)
        fieldnames = sorted({k for row in rows for k in row})
        with (directory / "WeatherData.csv").open(
            "w", newline="", encoding="utf-8"
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    def seed_full(
        self,
        *,
        plan: ObservationPlan | None = None,
        light_count: int = 20,
        flat_count: int = 10,
        dark_count: int = 10,
        bias_count: int = 10,
        write_light_files: int | None = None,
        prefix: str = "2026-09-20_21-00-00",
    ) -> ObservationPlan:
        """Write plan + a complete capture set (frames on disk + CSV rows)."""
        plan = plan or _plan()
        self.write_plan(plan)
        light_files = (
            write_light_files if write_light_files is not None else light_count
        )

        light_rows = []
        for i in range(light_count):
            name = f"{prefix}_L__60.00s_{i:04d}.fits"
            if i < light_files:
                self.frame("LIGHT", name)
            light_rows.append(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(
                        self.root / self.token_dir / "2026-09-20" / "LIGHT" / name
                    ),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T01:00:00Z",
                    "HFR": "1.5",
                    "DetectedStars": "120",
                }
            )
        if light_rows:
            self.write_metadata("LIGHT", light_rows)

        flat_rows = []
        for i in range(flat_count):
            name = f"{prefix}_L_flat_{i:04d}.fits"
            self.frame("FLAT", name)
            flat_rows.append(
                {
                    "ImageType": "FLAT",
                    "FilePath": str(
                        self.root / self.token_dir / "2026-09-20" / "FLAT" / name
                    ),
                    "FilterName": "L",
                    "Duration": "2.0",
                    "ExposureStartUTC": "2026-09-21T02:00:00Z",
                }
            )
        if flat_rows:
            self.write_metadata("FLAT", flat_rows)

        dark_rows = []
        for i in range(dark_count):
            name = f"{prefix}_dark_60.00s_{i:04d}.fits"
            self.frame("DARK", name)
            dark_rows.append(
                {
                    "ImageType": "DARK",
                    "FilePath": str(
                        self.root / self.token_dir / "2026-09-20" / "DARK" / name
                    ),
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T03:00:00Z",
                }
            )
        if dark_rows:
            self.write_metadata("DARK", dark_rows)

        bias_rows = []
        for i in range(bias_count):
            name = f"{prefix}_bias_{i:04d}.fits"
            self.frame("BIAS", name)
            bias_rows.append(
                {
                    "ImageType": "BIAS",
                    "FilePath": str(
                        self.root / self.token_dir / "2026-09-20" / "BIAS" / name
                    ),
                    "Duration": "0.0",
                    "ExposureStartUTC": "2026-09-21T03:30:00Z",
                }
            )
        if bias_rows:
            self.write_metadata("BIAS", bias_rows)
        return plan

    # -------------------------------------------------------------- run

    def run_cli(self, *extra: str) -> tuple[int, str, str]:
        """Run the archive CLI with output captured, returning (code, out, err)."""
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
            code = archive_mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def folders(self) -> list[str]:
        """Sorted visible archive folder names under dest (empty if absent)."""
        if not self.dest.exists():
            return []
        return sorted(
            p.name
            for p in self.dest.iterdir()
            if not p.name.startswith(".") and p.is_dir()
        )

    def index_lines(self) -> list[str]:
        """Non-empty lines of the append-only archive index (none if absent)."""
        index = self.dest / archive_mod._INDEX_NAME
        if not index.exists():
            return []
        return [line for line in index.read_text().splitlines() if line.strip()]

    @staticmethod
    def path_snapshot(path: Path):
        """Byte-preserving snapshot of one file or a directory tree."""
        if not path.exists():
            return None
        if path.is_file():
            return path.read_bytes()
        return {
            child.relative_to(path).as_posix(): (
                child.is_dir(),
                child.read_bytes() if child.is_file() else None,
            )
            for child in sorted(path.rglob("*"))
        }


class ArchiveHappyPathTest(ArchiveBase):
    """A complete plan archives with structure, sidecars, and manifest."""

    def test_explicit_external_selection_uses_unselected_project_collision(self):
        """Inventory includes the project, while only the named plan archives."""
        mosaic_id = "plan-archive123"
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
        self.write_plan(
            _plan(plan_id=collision_id, target="Collision"), "collision.json"
        )
        external_dir = self.proj.parent / "external"
        external_dir.mkdir()
        external_plan = external_dir / "selected.json"
        external_plan.write_text(mosaic.model_dump_json(indent=2), encoding="utf-8")

        pane_one = self.root / f"Mosaic _{collision_id}_" / "2026-09-20" / "LIGHT"
        pane_two = self.root / f"Mosaic _{mosaic_id}-2_" / "2026-09-20" / "LIGHT"
        pane_one.mkdir(parents=True)
        pane_two.mkdir(parents=True)
        ambiguous_frame = pane_one / "ambiguous.fits.fz"
        owned_frame = pane_two / "owned.fits.fz"
        ambiguous_frame.write_bytes(b"ambiguous")
        owned_frame.write_bytes(b"owned")
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(ambiguous_frame),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T01:00:00Z",
                },
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(owned_frame),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T01:00:00Z",
                },
            ],
        )

        code, _out, err = self.run_cli("--all", str(external_plan))

        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.folders()), 1, "explicit scope archives one plan")
        manifest_path = self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["plan_id"], mosaic_id)
        self.assertEqual(
            [entry["source"] for entry in manifest["files"]], [str(owned_frame)]
        )

    def test_complete_plan_archived_with_structure_and_sidecars(self):
        """A complete plan archives every credited frame with sidecars and manifest."""
        plan = self.seed_full()
        plan_file = self.proj / "m31.json"

        code, out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        folder = archive_mod._folder_name(plan_file, plan)
        self.assertEqual(self.folders(), [folder])
        base = self.dest / folder
        # plan.json is a verbatim copy of the plan file.
        self.assertEqual(
            json.loads((base / "plan.json").read_text()),
            json.loads(plan_file.read_text()),
        )
        # Frame counts by type: everything the plan is credited.
        for image_type, expected in (
            ("LIGHT", 20),
            ("FLAT", 10),
            ("DARK", 10),
            ("BIAS", 10),
        ):
            files = [
                p
                for p in (base / archive_mod._FOLDER_NAMES[image_type]).iterdir()
                if p.suffix in (".fits", ".fz")
            ]
            self.assertEqual(len(files), expected, image_type)
            # Sidecar CSV sits next to its frames.
            self.assertTrue(
                (
                    base / archive_mod._FOLDER_NAMES[image_type] / "ImageMetaData.csv"
                ).is_file()
            )
        # Frames are COPIED: originals still on disk.
        originals = [p for p in self.root.rglob("*.fits") if p.is_file()]
        self.assertEqual(len(originals), 50)
        # manifest.json carries identity, counts, and an empty warning list.
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertEqual(manifest["plan_id"], "plan-abc123")
        self.assertEqual(manifest["target"], "M31")
        self.assertTrue(manifest["complete"])
        self.assertEqual(
            manifest["archive_integrity"],
            {
                "status": "verified",
                "selected_source_count": 50,
                "copied_source_count": 50,
                "unverified_source_count": 0,
            },
        )
        self.assertIn("50 distinct source(s) selected, 50 copied+verified", out)
        self.assertEqual(manifest["eligibility"]["policy"], "shared_calibration_pool")
        self.assertFalse(manifest["eligibility"]["override_applied"])
        self.assertIsNone(manifest["eligibility"]["override_flag"])
        [pointing] = manifest["eligibility"]["pointings"]
        self.assertEqual(pointing["pointing_index"], 1)
        self.assertEqual(pointing["label"], "M31 core")
        dark = next(g for g in pointing["groups"] if g["frame_type"] == "dark")
        self.assertEqual(
            {
                key: dark[key]
                for key in ("expected", "acquired", "deficit", "remaining")
            },
            {"expected": 10, "acquired": 10, "deficit": 0, "remaining": 0},
        )
        self.assertEqual(dark["verdict"], "complete")
        self.assertEqual(dark["own_token_acquired"], 10)
        self.assertEqual(dark["shared_pool_acquired"], 0)
        self.assertEqual(dark["unknown_source_acquired"], 0)
        self.assertEqual(manifest["counts"]["light"]["expected"], 20)
        self.assertEqual(manifest["counts"]["light"]["archived"], 20)
        self.assertEqual(manifest["counts"]["flat"]["archived"], 10)
        self.assertEqual(manifest["file_count"], 50)
        self.assertEqual(manifest["warnings"], [])
        # Disk report: nothing anomalous, nothing deliberately skipped.
        self.assertEqual(
            manifest["disk"],
            {"rejected": [], "gone": [], "not_selected": [], "junk": []},
        )
        # archive_path column joins CSV rows to archived files.
        with (base / "lights" / "ImageMetaData.csv").open(newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 20)
        self.assertTrue(rows[0]["archive_path"].startswith("lights/"))
        self.assertTrue((base / rows[0]["archive_path"]).is_file())
        # Append-only index has exactly one entry.
        self.assertEqual(len(self.index_lines()), 1)
        self.assertEqual(json.loads(self.index_lines()[0])["plan_id"], "plan-abc123")
        # Staging dirs never survive a successful run.
        self.assertFalse(any(p.name.startswith(".") for p in self.dest.iterdir()))

    def test_weather_joined_per_folder_into_light_imagemetadata(self):
        """Weather joins per folder into lights only; darks keep no columns."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 2}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.write_plan(plan)

        # Date 1: 1 light frame (ExposureNumber 0) with cloud_cover=12
        f1 = self.frame("LIGHT", "f1.fits", date="2026-09-20")
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(f1),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-20T21:00:00Z",
                }
            ],
            date="2026-09-20",
        )
        self.write_weather(
            "LIGHT",
            [
                {
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-20T21:00:00Z",
                    "CloudCover": "12",
                    "Temperature": "16.5",
                    "DewPoint": "10.0",
                }
            ],
            date="2026-09-20",
        )

        # Date 2: 1 light frame (ExposureNumber 0) with cloud_cover=78
        f2 = self.frame("LIGHT", "f2.fits", date="2026-09-21")
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(f2),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-21T21:00:00Z",
                }
            ],
            date="2026-09-21",
        )
        self.write_weather(
            "LIGHT",
            [
                {
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-21T21:00:00Z",
                    "CloudCover": "78",
                    "Temperature": "11.2",
                    "DewPoint": "9.5",
                }
            ],
            date="2026-09-21",
        )

        # Calibration
        f_flat = self.frame("FLAT", "flat.fits", date="2026-09-20")
        self.write_metadata(
            "FLAT",
            [
                {
                    "ImageType": "FLAT",
                    "FilePath": str(f_flat),
                    "FilterName": "L",
                    "Duration": "2.0",
                    "ExposureStartUTC": "2026-09-20T22:00:00Z",
                }
            ],
            date="2026-09-20",
        )
        f_dark = self.frame("DARK", "dark.fits", date="2026-09-20")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(f_dark),
                    "Duration": "60.0",
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-20T23:00:00Z",
                }
            ],
            date="2026-09-20",
        )
        # Even if DARK has WeatherData.csv, it must NOT be joined
        self.write_weather(
            "DARK",
            [
                {
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-20T23:00:00Z",
                    "CloudCover": "99",
                }
            ],
            date="2026-09-20",
        )
        f_bias = self.frame("BIAS", "bias.fits", date="2026-09-20")
        self.write_metadata(
            "BIAS",
            [
                {
                    "ImageType": "BIAS",
                    "FilePath": str(f_bias),
                    "Duration": "0.0",
                    "ExposureStartUTC": "2026-09-20T23:30:00Z",
                }
            ],
            date="2026-09-20",
        )

        code, _out, err = self.run_cli()
        self.assertEqual(code, 0, err)

        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        base = self.dest / folder

        # LIGHT sidecar has joined weather per source folder
        with (base / "lights" / "ImageMetaData.csv").open(newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 2)
        row1 = next(r for r in rows if "f1.fits" in r["file_path"])
        row2 = next(r for r in rows if "f2.fits" in r["file_path"])
        self.assertEqual(row1["cloud_cover"], "12")
        self.assertEqual(row1["temperature"], "16.5")
        self.assertEqual(row1["dew_point"], "10.0")
        self.assertEqual(row2["cloud_cover"], "78")
        self.assertEqual(row2["temperature"], "11.2")
        self.assertEqual(row2["dew_point"], "9.5")

        # DARK sidecar must NOT have weather columns
        with (base / "darks" / "ImageMetaData.csv").open(newline="") as handle:
            dark_rows = list(csv.DictReader(handle))
        self.assertNotIn("cloud_cover", dark_rows[0])

    def test_no_weather_flag_skips_weather_join(self):
        """The --no-weather flag skips the join: no cloud_cover column."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.write_plan(plan)
        f1 = self.frame("LIGHT", "f1.fits")
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(f1),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-20T21:00:00Z",
                }
            ],
        )
        self.write_weather(
            "LIGHT",
            [
                {
                    "ExposureNumber": "0",
                    "ExposureStartUTC": "2026-09-20T21:00:00Z",
                    "CloudCover": "12",
                }
            ],
        )
        f_flat = self.frame("FLAT", "flat.fits")
        self.write_metadata(
            "FLAT",
            [
                {
                    "ImageType": "FLAT",
                    "FilePath": str(f_flat),
                    "FilterName": "L",
                    "Duration": "2.0",
                    "ExposureStartUTC": "2026-09-20T22:00:00Z",
                }
            ],
        )
        f_dark = self.frame("DARK", "dark.fits")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(f_dark),
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-20T23:00:00Z",
                }
            ],
        )
        f_bias = self.frame("BIAS", "bias.fits")
        self.write_metadata(
            "BIAS",
            [
                {
                    "ImageType": "BIAS",
                    "FilePath": str(f_bias),
                    "Duration": "0.0",
                    "ExposureStartUTC": "2026-09-20T23:30:00Z",
                }
            ],
        )

        code, _out, err = self.run_cli("--no-weather")
        self.assertEqual(code, 0, err)

        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        base = self.dest / folder

        with (base / "lights" / "ImageMetaData.csv").open(newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertNotIn("cloud_cover", rows[0])

    def test_frame_bytes_survive_copy_verified_by_checksum(self):
        """Copied frames match their sources byte-for-byte under --checksum."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 3}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 2}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}],
            bias_frames=[{"total_count": 2}],
        )
        self.seed_full(
            plan=plan,
            light_count=3,
            flat_count=2,
            dark_count=2,
            bias_count=2,
        )

        code, _out, err = self.run_cli("--checksum")

        self.assertEqual(code, 0, err)
        folder = self.folders()[0]
        base = self.dest / folder
        for image_type in ("LIGHT", "FLAT", "DARK", "BIAS"):
            for dst in (base / archive_mod._FOLDER_NAMES[image_type]).iterdir():
                if dst.suffix != ".fits":
                    continue
                matches = [p for p in self.root.rglob(dst.name) if p.is_file()]
                self.assertEqual(len(matches), 1, dst.name)
                src = matches[0]
                self.assertEqual(
                    hashlib.sha256(src.read_bytes()).hexdigest(),
                    hashlib.sha256(dst.read_bytes()).hexdigest(),
                )


class ArchiveGateTest(ArchiveBase):
    """The completeness gate: incomplete plans skip unless --all waives."""

    def test_incomplete_plan_skipped_without_all_flag(self):
        # 12 of 20 lights on disk -> remaining 8 -> not complete.
        """A plan short of its light total is skipped with a 12/20 reason."""
        self.seed_full(light_count=20, write_light_files=12)

        code, out, err = self.run_cli()

        self.assertEqual(code, 1)  # nothing archivable
        self.assertEqual(self.folders(), [])
        self.assertIn("incomplete", out)
        self.assertIn("12/20", out)  # LIGHT acquired/expected in the reason

    def test_force_does_not_bypass_incomplete_gate(self):
        """--force rebuilds an archive only after acquisition eligibility passes."""
        self.seed_full(light_count=20, write_light_files=12)

        code, out, err = self.run_cli("--force", "--explain-progress")

        self.assertEqual(code, 1, err)
        self.assertIn("decision=skip_incomplete", out)
        self.assertEqual(self.folders(), [])

    def test_incomplete_gate_precedes_existing_destination_in_dry_run(self):
        """An incomplete plan skips before existing-folder/force decisions."""
        plan = self.seed_full(light_count=20, write_light_files=12)
        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        final = self.dest / folder
        final.mkdir(parents=True)
        (final / "marker.txt").write_text("existing", encoding="utf-8")
        before = (final / "marker.txt").read_bytes()

        code, out, err = self.run_cli("--dry-run", "--force", "--explain-progress")

        self.assertEqual(code, 1, err)
        self.assertIn("decision=skip_incomplete", out)
        self.assertNotIn("rebuild_with_force", out)
        self.assertEqual((final / "marker.txt").read_bytes(), before)
        self.assertEqual(self.index_lines(), [])

    def test_all_flag_forces_incomplete_plan_with_warning(self):
        """The --all flag forces an incomplete plan in, flagged incomplete."""
        self.seed_full(light_count=20, write_light_files=12)

        code, out, _err = self.run_cli("--all")

        self.assertEqual(code, 0)
        self.assertEqual(len(self.folders()), 1)
        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        self.assertFalse(manifest["complete"])
        self.assertTrue(manifest["eligibility"]["override_applied"])
        self.assertEqual(manifest["eligibility"]["override_flag"], "--all")
        self.assertTrue(any("incomplete" in w for w in manifest["warnings"]))
        self.assertTrue(
            any("LIGHT: 12 archived of 20" in w for w in manifest["warnings"])
        )
        self.assertIn("stage_with_all_override", out)

    def test_duplicate_metadata_path_counts_and_archives_once(self):
        """Repeated rows for one dark source cannot fill a two-frame group."""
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

        code, out, err = self.run_cli("--explain-progress")

        self.assertEqual(code, 1, err)
        self.assertIn("DARK group 1: expected=2 acquired=1", out)
        self.assertIn("decision=skip_incomplete", out)
        self.assertEqual(self.folders(), [])

        code, out, err = self.run_cli("--all", "--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=stage_with_all_override", out)
        base = self.dest / self.folders()[0]
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertEqual(manifest["counts"]["dark"]["acquired"], 1)
        self.assertEqual(manifest["counts"]["dark"]["archived"], 1)
        self.assertEqual(len([path for path in (base / "darks").glob("*.fits")]), 1)
        self.assertEqual(manifest["archive_integrity"]["selected_source_count"], 4)
        self.assertEqual(manifest["archive_integrity"]["copied_source_count"], 4)
        self.assertEqual(
            len([item for item in manifest["files"] if item["type"] == "DARK"]),
            1,
        )

    def test_never_shot_plan_never_archives(self):
        """An unshot plan reports never shot, and --all refuses with no frames."""
        self.write_plan(_plan())  # no CSV, no frames at all

        # Default: the completion gate reports it distinctly from a deficit.
        code, out, _err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertEqual(self.folders(), [])
        self.assertIn("never shot", out)
        self.assertIn("no light frames attributed", out)
        self.assertIn("LIGHT 0/20", out)

        # --all cannot conjure frames: explicit "no frames" error, no folder.
        code, _out, err = self.run_cli("--all")
        self.assertEqual(code, 1)
        self.assertIn("no frames on disk match this plan", err)
        self.assertEqual(self.folders(), [])

    def test_calibration_deficit_without_pool_is_not_done(self):
        # Lights are complete, but NO calibration was ever shot: the
        # plan-level groups are short from the shared pool too, so the plan
        # is not done (age is irrelevant — the frames simply do not exist).
        # The closed window shows up as a warning, never as the verdict.
        """A true calibration deficit keeps the plan out, with or without a window."""
        self.seed_full(light_count=20, flat_count=0, dark_count=0, bias_count=0)

        code, out, err = self.run_cli()

        self.assertEqual(code, 1, err)  # nothing archivable
        self.assertEqual(self.folders(), [])
        self.assertIn("incomplete", out)
        self.assertIn("DARK 0/10", out)  # the deficit, named
        self.assertIn("DARK 0/10 (incomplete)", out)  # plan-level, not per pane

        # --all still archives it, honestly flagged.
        code, out, err = self.run_cli("--all")
        self.assertEqual(code, 0, err)
        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        self.assertFalse(manifest["complete"])
        self.assertFalse(manifest["done"])
        self.assertTrue(any("incomplete" in w for w in manifest["warnings"]))
        incomplete_warning = next(
            warning
            for warning in manifest["warnings"]
            if warning.startswith("archived with --all while incomplete:")
        )
        self.assertIn(
            "DARK group 1 deficit=10 (incomplete; window expired)",
            incomplete_warning,
        )
        self.assertNotIn("remaining counts were nonzero", incomplete_warning)

    def test_all_warning_uses_plan_level_calibration_deficits(self):
        """The --all warning names plan-level calibration, never per-pane copies."""
        plan = _plan(
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27, "label": "M31 West"},
                {"ra_hours": 0.72, "dec_deg": 41.28, "label": "M31 East"},
            ],
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 2}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.write_plan(plan)
        now = datetime.now(UTC).replace(microsecond=0)
        light_rows = []
        for index, captured_at in (
            (1, now - timedelta(days=1)),
            (2, now - timedelta(days=30)),
        ):
            self.token_dir = f"M31_plan-abc123-{index}_"
            date = captured_at.date().isoformat()
            name = f"{date}_L__60.00s_pane{index}.fits"
            path = self.frame("LIGHT", name, date=date)
            light_rows.append(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(path),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": captured_at.isoformat(),
                }
            )
            self.write_metadata("LIGHT", [light_rows[-1]], date=date)

        code, _out, err = self.run_cli("--all")

        self.assertEqual(code, 0, err)
        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        incomplete_warning = next(
            warning
            for warning in manifest["warnings"]
            if warning.startswith("archived with --all while incomplete:")
        )
        # Calibration is reported once, plan-level: no per-pane duplicates.
        self.assertIn("FLAT group 1 deficit=1 (incomplete)", incomplete_warning)
        self.assertIn("DARK group 1 deficit=1 (incomplete)", incomplete_warning)
        self.assertIn("BIAS group 1 deficit=1 (incomplete)", incomplete_warning)
        self.assertNotIn("P1 DARK", incomplete_warning)
        self.assertNotIn("P2 DARK", incomplete_warning)
        # One pane's window is still open, so no group claims an expired one.
        self.assertNotIn("window expired", incomplete_warning)
        # Lights stay per pointing and do not gate calibration.
        self.assertIn("P1 LIGHT group 1 deficit=1 (incomplete)", incomplete_warning)
        self.assertIn("P2 LIGHT group 1 deficit=1 (incomplete)", incomplete_warning)
        self.assertNotIn("remaining", incomplete_warning)

    def test_dry_run_writes_nothing(self):
        """A dry run reports what it would archive and writes nothing."""
        self.seed_full()

        code, out, _err = self.run_cli("--dry-run")

        self.assertEqual(code, 0)
        self.assertIn("would archive", out)
        self.assertIn("nothing written", out)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.index_lines(), [])

    def test_all_dry_run_reports_override_without_staging(self):
        """--all dry-run previews the override but writes no archive."""
        self.seed_full(light_count=20, write_light_files=12)

        code, out, err = self.run_cli("--all", "--dry-run", "--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=stage_with_all_override", out)
        self.assertIn("natural completion=incomplete", out)
        self.assertIn("distinct source(s) selected for copy", out)
        self.assertIn("nothing written", out)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.index_lines(), [])

    def test_pathless_calibration_rows_do_not_satisfy_or_archive(self):
        """Pathless calibration metadata cannot credit a group or be staged."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.seed_full(
            plan=plan, light_count=1, flat_count=0, dark_count=0, bias_count=0
        )
        self.write_metadata(
            "FLAT",
            [
                {
                    "ImageType": "FLAT",
                    "FilePath": "",
                    "FilterName": "L",
                    "Duration": "2.0",
                    "ExposureStartUTC": "2026-09-21T02:00:00Z",
                }
            ],
        )
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": "",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T03:00:00Z",
                }
            ],
        )
        self.write_metadata(
            "BIAS",
            [
                {
                    "ImageType": "BIAS",
                    "FilePath": "",
                    "Duration": "0.0",
                    "ExposureStartUTC": "2026-09-21T03:30:00Z",
                }
            ],
        )

        code, out, err = self.run_cli("--explain-progress")

        self.assertEqual(code, 1, err)
        self.assertIn("decision=skip_incomplete", out)
        self.assertIn("FLAT group 1: expected=1 acquired=0", out)
        self.assertIn("DARK group 1: expected=1 acquired=0", out)
        self.assertIn("BIAS group 1: expected=1 acquired=0", out)
        self.assertEqual(self.folders(), [])


class ArchiveEligibilityExplanationTest(ArchiveBase):
    """The CLI report exposes the same detailed progress used for the gate."""

    def test_archive_matches_and_records_light_derived_dark_reference(self):
        """Only matching darks ship, and eligibility explains their settings."""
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
            {"Gain": "100", "Offset": "20", "Binning": "1X1", "CameraTemp": "-10"}
        )
        self.write_metadata("LIGHT", light_rows)

        dark_rows = self.csv_rows()["DARK"]
        dark_rows[0].update(
            {"Gain": "100", "Offset": "20", "Binning": "1x1", "CameraTemp": "-10.5"}
        )
        mismatch = (
            self.root / "POOL_plan-shared999_" / "2026-09-20" / "DARK" / "wrong.fits"
        )
        mismatch.parent.mkdir(parents=True, exist_ok=True)
        mismatch.write_bytes(b"mismatched dark")
        dark_rows.append(
            {
                **dark_rows[0],
                "FilePath": str(mismatch),
                "Gain": "200",
            }
        )
        self.write_metadata("DARK", dark_rows)

        code, _out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        base = self.dest / self.folders()[0]
        archived_darks = list((base / "darks").glob("*.fits"))
        self.assertEqual(len(archived_darks), 1)
        self.assertNotEqual(archived_darks[0].name, mismatch.name)
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        eligibility = manifest["eligibility"]
        dark_group = next(
            group
            for group in eligibility["calibration"]
            if group["frame_type"] == "DARK"
        )
        expected_reference = {
            "gains": [100],
            "offsets": [20],
            "binnings": ["1x1"],
            "temperatures": [-10.0],
            "temperature_tolerance_c": 1.0,
            "preferred_gain": 100,
            "preferred_offset": 20,
            "preferred_binning": "1x1",
            "preferred_temperature": -10.0,
        }
        self.assertEqual(dark_group["reference"], expected_reference)
        pointing_dark = next(
            group
            for group in eligibility["pointings"][0]["groups"]
            if group["frame_type"] == "dark"
        )
        self.assertEqual(pointing_dark["reference"], expected_reference)

    def test_shared_pool_credit_is_explained_and_stages_by_default(self):
        """Matching pool rows satisfy calibration groups with zero owned rows."""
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

        code, out, err = self.run_cli("--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("natural completion=complete", out)
        self.assertIn("decision=stage", out)
        self.assertIn("own_token_acquired=0 shared_pool_acquired=1", out)
        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        base = self.dest / self.folders()[0]
        shared_darks = list((base / "darks").glob("*.fits"))
        self.assertEqual(len(shared_darks), 1)
        dark_entry = next(
            entry for entry in manifest["files"] if entry["type"] == "DARK"
        )
        self.assertIn("POOL_plan-shared999_", dark_entry["source"])
        self.assertEqual(manifest["archive_integrity"]["selected_source_count"], 4)
        self.assertEqual(manifest["archive_integrity"]["copied_source_count"], 4)
        self.assertIn("4 distinct source(s) selected, 4 copied+verified", out)
        for group in manifest["eligibility"]["pointings"][0]["groups"]:
            if group["frame_type"] != "light":
                self.assertEqual(group["own_token_acquired"], 0)
                self.assertEqual(group["shared_pool_acquired"], 1)
                self.assertEqual(group["unknown_source_acquired"], 0)

    def test_mosaic_calibration_is_plan_level_not_per_pane(self):
        """A later pane's expired diagnostic cannot block plan-level calibration."""
        plan = _plan(
            pointings=[
                {"ra_hours": 0.71, "dec_deg": 41.27, "label": "M31 West"},
                {"ra_hours": 0.72, "dec_deg": 41.28, "label": "M31 East"},
            ],
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.write_plan(plan)
        light_rows = []
        for index, date, timestamp in (
            (1, "2026-09-20", "2026-09-20T21:00:00Z"),
            (2, "2026-10-25", "2026-10-25T21:00:00Z"),
        ):
            name = f"{date}_L__60.00s_pane{index}.fits"
            path = self.root / f"M31_plan-abc123-{index}_" / date / "LIGHT" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"light")
            light_rows.append(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(path),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": timestamp,
                }
            )
        self.write_metadata("LIGHT", light_rows)

        calibration_rows = []
        for image_type, name, duration, filter_name, timestamp in (
            ("FLAT", "flat.fits", "2.0", "L", "2026-09-20T22:00:00Z"),
            ("DARK", "dark_60.00s.fits", "60.0", "", "2026-09-20T23:00:00Z"),
            ("BIAS", "bias.fits", "0.0", "", "2026-09-20T23:30:00Z"),
        ):
            path = self.root / "POOL_plan-shared999_" / "2026-09-20" / image_type / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"calibration")
            row = {
                "ImageType": image_type,
                "FilePath": str(path),
                "Duration": duration,
                "ExposureStartUTC": timestamp,
            }
            if filter_name:
                row["FilterName"] = filter_name
            calibration_rows.append(row)
        for image_type in ("FLAT", "DARK", "BIAS"):
            self.write_metadata(
                image_type,
                [row for row in calibration_rows if row["ImageType"] == image_type],
            )

        code, out, err = self.run_cli("--explain-progress")

        # Plan-level calibration is satisfied from pane 1's window: no --all.
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.folders()), 1)
        self.assertIn("done=true", out)
        self.assertIn("decision=stage", out)
        self.assertIn("pointing 1 'M31 West': natural completion=complete", out)
        self.assertIn("pointing 2 'M31 East': natural completion=complete", out)
        diagnostic_lines = [
            line for line in out.splitlines() if "diagnostic (not a gate)" in line
        ]
        self.assertTrue(diagnostic_lines)
        self.assertTrue(
            any("verdict=expired_with_deficit" in line for line in diagnostic_lines)
        )
        self.assertFalse(
            any("[blocks archive gate]" in line for line in diagnostic_lines)
        )

        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        self.assertTrue(manifest["complete"])
        self.assertTrue(manifest["done"])
        self.assertFalse(manifest["eligibility"]["override_applied"])
        eligibility = manifest["eligibility"]
        self.assertTrue(eligibility["done"])
        self.assertTrue(eligibility["calibration_complete"])
        self.assertTrue(
            all(g["verdict"] == "complete" for g in eligibility["calibration"])
        )
        self.assertEqual(len(eligibility["pointings"]), 2)
        # Per-pane window diagnostics survive for humans; they never gate.
        self.assertFalse(eligibility["pointings"][1]["window_open"])
        self.assertFalse(eligibility["pointings"][1]["calibration_diagnostic_complete"])
        self.assertEqual(
            eligibility["pointings"][1]["groups"][2]["verdict"],
            "expired_with_deficit",
        )
        self.assertFalse(eligibility["pointings"][1]["groups"][2]["blocks_gate"])

    def test_explain_progress_shows_window_and_done_verdict(self):
        """--explain-progress carries done, plan-level calibration, and the window."""
        self.seed_full()

        code, out, err = self.run_cli("--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("natural completion=complete", out)
        self.assertIn("done=true", out)
        self.assertIn("decision=stage", out)
        self.assertIn(
            "calibration FLAT group 1: expected=10 acquired=10 "
            "in_window=10 out_of_window=0",
            out,
        )
        self.assertIn("verdict=complete", out)
        self.assertIn(
            "window: days=7 any_open=false calibration_expired=false "
            "out_of_window_credited=0",
            out,
        )
        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        self.assertTrue(manifest["done"])
        self.assertFalse(manifest["calibration_expired"])
        self.assertFalse(manifest["eligibility"]["window"]["calibration_expired"])
        self.assertEqual(manifest["version"], 3)


class ArchiveDoneSweepTest(ArchiveBase):
    """The default sweep archives every done plan and partitions the rest."""

    def test_default_run_archives_done_plans_and_reports_not_done(self):
        """Done plans archive; deficits and never-shot plans are named apart."""
        # A is done, with its calibration living under another plan's token.
        self.seed_full(plan=_plan())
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

        # B is short of lights (12 of 20); its calibration is shared too.
        self.token_dir = "M33_plan-bbb456_"
        plan_b = _plan(plan_id="plan-bbb456", target="M33")
        self.write_plan(plan_b, name="m33.json")
        b_rows = []
        for index in range(12):
            name = f"2026-10-25_07-00-00_L__60.00s_{index:04d}.fits"
            path = self.frame("LIGHT", name, date="2026-10-25")
            b_rows.append(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(path),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-10-25T07:00:00Z",
                }
            )
        self.write_metadata("LIGHT", b_rows, date="2026-10-25")

        # C was never shot.
        self.token_dir = "NGC7000_plan-ccc789_"
        plan_c = _plan(plan_id="plan-ccc789", target="NGC7000")
        self.write_plan(plan_c, name="ngc7000.json")

        code, out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.folders()), 1)
        self.assertIn("not done m33.json: incomplete", out)
        self.assertIn("P1 LIGHT 12/20 (incomplete)", out)
        self.assertIn(
            "never shot ngc7000.json: no light frames attributed (LIGHT 0/20)",
            out,
        )
        self.assertIn(
            "📊 archive summary: 1 staged, 0 upgraded, 0 already archived, "
            "1 not done, 1 never shot, 0 error(s)",
            out,
        )
        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        self.assertEqual(manifest["plan_id"], "plan-abc123")
        self.assertTrue(manifest["complete"])
        for group in manifest["eligibility"]["calibration"]:
            self.assertEqual(group["own_token_acquired"], 0)
            self.assertEqual(group["shared_pool_acquired"], 10)

    def test_out_of_window_calibration_archives_into_type_folders(self):
        """Age-independent credit ships old matching frames into type folders."""
        plan = self.seed_full()
        for image_type, timestamp in (
            ("FLAT", "2026-10-25T02:00:00Z"),
            ("DARK", "2026-10-25T03:00:00Z"),
            ("BIAS", "2026-10-25T03:30:00Z"),
        ):
            rows = self.csv_rows()[image_type]
            for row in rows:
                row["ExposureStartUTC"] = timestamp
            self.write_metadata(image_type, rows)

        code, out, err = self.run_cli(
            "--explain-progress",
            "--report-json",
            str(self.dest.parent / "expired-report.json"),
        )

        self.assertEqual(code, 0, err)
        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        self.assertEqual(self.folders(), [folder])
        base = self.dest / folder
        for image_type in ("FLAT", "DARK", "BIAS"):
            frames = [
                p
                for p in (base / archive_mod._FOLDER_NAMES[image_type]).iterdir()
                if p.suffix == ".fits"
            ]
            self.assertEqual(len(frames), 10, image_type)
        self.assertFalse((base / "junk").exists())
        self.assertIn("decision=stage", out)
        self.assertNotIn("--all supplied", out)
        self.assertIn("⚠ m31.json: calibration window expired", out)

        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertTrue(manifest["complete"])
        self.assertTrue(manifest["calibration_expired"])
        for image_type in ("flat", "dark", "bias"):
            self.assertEqual(manifest["counts"][image_type]["archived"], 10)
            self.assertEqual(
                manifest["counts"][image_type]["out_of_window_acquired"], 10
            )
        eligibility = manifest["eligibility"]
        self.assertFalse(eligibility["override_applied"])
        self.assertTrue(eligibility["window"]["calibration_expired"])
        self.assertEqual(eligibility["window"]["out_of_window_credited"], 30)
        self.assertTrue(
            any(
                warning.startswith("calibration window expired:")
                and "DARK 10" in warning
                for warning in manifest["warnings"]
            ),
            manifest["warnings"],
        )
        first_report = json.loads(
            (self.dest.parent / "expired-report.json").read_text(encoding="utf-8")
        )
        self.assertGreaterEqual(first_report["summary"]["calibration_expired"], 1)

        # An already-archived rerun stages nothing, so it reports 0 even
        # though the plan's window is still expired.
        code, _out, err = self.run_cli(
            "--report-json", str(self.dest.parent / "rerun-report.json")
        )
        self.assertEqual(code, 0, err)
        rerun = json.loads(
            (self.dest.parent / "rerun-report.json").read_text(encoding="utf-8")
        )
        self.assertEqual(rerun["summary"]["already_archived"], 1)
        self.assertEqual(rerun["summary"]["calibration_expired"], 0)

    def test_true_calibration_deficit_is_skipped_and_named(self):
        """No matching calibration anywhere: not done, with the deficit named."""
        self.seed_full(flat_count=0, dark_count=0, bias_count=0)

        code, out, err = self.run_cli()

        self.assertEqual(code, 1, err)
        self.assertEqual(self.folders(), [])
        self.assertIn("not done m31.json: incomplete (", out)
        self.assertIn("DARK 0/10 (incomplete)", out)
        self.assertNotIn("🌑 never shot", out)

    def test_never_shot_is_reported_distinctly(self):
        """A plan with no attributed lights is never shot, not merely short."""
        self.write_plan(_plan())

        code, out, _err = self.run_cli()

        self.assertEqual(code, 1)
        self.assertIn(
            "never shot m31.json: no light frames attributed (LIGHT 0/20)", out
        )
        self.assertNotIn("⏭  not done", out)
        self.assertEqual(self.folders(), [])

    def test_token_lights_matching_no_group_archive_with_all(self):
        """A token light matching no group is not "never shot": --all ships it."""
        plan = _plan()
        self.write_plan(plan)
        # The frame carries the plan's token — so the plan WAS shot — but its
        # filter matches no configured light group. Group counts stay 0/20.
        path = self.frame("LIGHT", "2026-09-20_21-00-00_R__60.00s_0000.fits")
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(path),
                    "FilterName": "R",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T01:00:00Z",
                }
            ],
        )

        # Default gate: not done (the group is short), never "never shot".
        code, out, _err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertEqual(self.folders(), [])
        self.assertIn("not done m31.json: incomplete", out)
        self.assertIn("LIGHT 0/20", out)
        self.assertNotIn("🌑 never shot", out)

        # --all archives the attributed light: token-only selection is a
        # superset of per-group credit, so the real frame is not stranded.
        code, out, err = self.run_cli("--all")
        self.assertEqual(code, 0, err)
        self.assertNotIn("no frames on disk match this plan", err)
        [folder_name] = self.folders()
        base = self.dest / folder_name
        self.assertEqual(
            [p.name for p in (base / "lights").glob("*.fits")], [path.name]
        )
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertFalse(manifest["complete"])
        self.assertFalse(manifest["done"])
        self.assertFalse(manifest["eligibility"]["never_shot"])
        self.assertEqual(manifest["counts"]["light"]["acquired"], 0)
        self.assertEqual(manifest["counts"]["light"]["archived"], 1)
        incomplete_warning = next(
            warning
            for warning in manifest["warnings"]
            if warning.startswith("archived with --all while incomplete:")
        )
        self.assertIn("P1 LIGHT group 1 deficit=20 (incomplete)", incomplete_warning)

    def test_never_shot_calibration_groups_do_not_block_gate(self):
        """A never-shot plan's calibration groups are not the blocker."""
        self.write_plan(_plan())

        code, out, _err = self.run_cli("--explain-progress")

        self.assertEqual(code, 1)
        self.assertIn("never shot m31.json", out)
        self.assertIn("calibration=n/a (never shot)", out)
        calibration_lines = [
            line for line in out.splitlines() if line.startswith("  calibration ")
        ]
        self.assertTrue(calibration_lines)
        self.assertFalse(
            any("[blocks archive gate]" in line for line in calibration_lines)
        )

    def test_never_shot_with_pool_all_still_refuses(self):
        """--all cannot stage a calibration-only folder for a never-shot plan."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 1}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.write_plan(plan)
        # A populated shared pool the plan could match — but never shot.
        self.token_dir = "POOL_plan-shared999_"
        for image_type, extra in (
            ("FLAT", {"FilterName": "L", "Duration": "2.0"}),
            ("DARK", {"Duration": "60.0"}),
            ("BIAS", {"Duration": "0.0"}),
        ):
            name = f"2026-09-21_00-00-00_{image_type.lower()}.fits"
            path = self.frame(image_type, name)
            self.write_metadata(
                image_type,
                [
                    {
                        "ImageType": image_type,
                        "FilePath": str(path),
                        "ExposureStartUTC": "2026-09-21T00:00:00Z",
                        **extra,
                    }
                ],
            )

        code, _out, err = self.run_cli("--all")

        self.assertEqual(code, 1)
        self.assertIn("no frames on disk match this plan", err)
        self.assertEqual(self.folders(), [])

    def test_never_shot_plan_does_not_hold_done_plan_surplus(self):
        """A never-shot plan claims nothing, so a done plan still junks its surplus."""
        plan_a = self.seed_full()
        # A's calibration lives in the shared pool (another token).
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
        # A's own-token surplus flat no A group asks for: it must reach junk/.
        self.token_dir = "M31_plan-abc123_"
        surplus = self.frame(
            "FLAT", "2026-09-21_00-00-00_R_flat.fits", date="2026-09-21"
        )
        self.write_metadata(
            "FLAT",
            [
                {
                    "ImageType": "FLAT",
                    "FilePath": str(surplus),
                    "FilterName": "R",
                    "Duration": "2.0",
                    "ExposureStartUTC": "2026-09-21T02:00:00Z",
                }
            ],
            date="2026-09-21",
        )
        # A never-shot plan whose flat group matches that surplus: it must not
        # select (and so must not shield) the frame.
        self.token_dir = "NGC7000_plan-ccc789_"
        plan_c = _plan(
            plan_id="plan-ccc789",
            target="NGC7000",
            flat_frames=[{"filter_name": "R", "total_count": 1}],
        )
        self.write_plan(plan_c, name="ngc7000.json")

        code, out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.folders()), 1)
        self.assertIn("never shot ngc7000.json", out)
        base = self.dest / archive_mod._folder_name(self.proj / "m31.json", plan_a)
        self.assertIn(surplus.name, {p.name for p in (base / "junk").iterdir()})
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        entry = [
            item for item in manifest["files"] if item["path"] == f"junk/{surplus.name}"
        ]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["reason"], "uncredited")
        for group in manifest["eligibility"]["calibration"]:
            self.assertEqual(group["own_token_acquired"], 0)
            self.assertEqual(group["shared_pool_acquired"], 10)

    def test_report_json_written_with_expected_schema(self):
        """--report-json writes the documented per-plan report atomically."""
        self.seed_full()
        self.token_dir = "M33_plan-bbb456_"
        plan_b = _plan(plan_id="plan-bbb456", target="M33")
        self.write_plan(plan_b, name="m33.json")
        b_rows = []
        for index in range(12):
            name = f"2026-10-25_07-00-00_L__60.00s_{index:04d}.fits"
            path = self.frame("LIGHT", name, date="2026-10-25")
            b_rows.append(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(path),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-10-25T07:00:00Z",
                }
            )
        self.write_metadata("LIGHT", b_rows, date="2026-10-25")
        report_path = self.dest.parent / "archive-report.json"

        code, _out, err = self.run_cli("--report-json", str(report_path))

        self.assertEqual(code, 0, err)
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["tool"], "nina-archive")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["dest"], str(self.dest))
        self.assertEqual(payload["imaging_root"], str(self.root))
        self.assertFalse(payload["dry_run"])
        self.assertTrue(
            datetime.fromisoformat(payload["generated_at"]).tzinfo is not None
        )
        archived = next(
            entry for entry in payload["plans"] if entry["plan_id"] == "plan-abc123"
        )
        self.assertEqual(archived["outcome"], "archived")
        self.assertTrue(archived["done"])
        self.assertTrue(archived["lights_complete"])
        self.assertTrue(archived["calibration_complete"])
        self.assertFalse(archived["never_shot"])
        self.assertFalse(archived["calibration_expired"])
        self.assertEqual(archived["deficits"], [])
        self.assertEqual(archived["file_count"], 50)
        self.assertGreater(archived["total_bytes"], 0)
        self.assertIsNone(archived["error"])
        self.assertEqual(
            set(archived["window"]),
            {
                "calibration_window_days",
                "anchors",
                "any_open",
                "expired_with_deficit",
                "calibration_expired",
                "out_of_window_credited",
            },
        )
        not_done = next(
            entry for entry in payload["plans"] if entry["plan_id"] == "plan-bbb456"
        )
        self.assertEqual(not_done["outcome"], "not_done")
        self.assertFalse(not_done["done"])
        self.assertEqual(
            [
                (d["frame_type"], d["acquired"], d["expected"])
                for d in not_done["deficits"]
            ],
            [("light", 12, 20)],
        )
        self.assertEqual(
            payload["summary"],
            {
                "archived": 1,
                "upgraded": 0,
                "would_archive": 0,
                "would_upgrade": 0,
                "already_archived": 0,
                "not_done": 1,
                "never_shot": 0,
                "calibration_expired": 0,
                "errors": 0,
                "ignored": 0,
            },
        )
        # Atomic: no temp sibling survives.
        self.assertEqual(list(report_path.parent.glob(f".{report_path.name}.*")), [])

        # A write failure is a warning, never an exit-code change.
        code, _out, err = self.run_cli(
            "--report-json", str(self.dest.parent / "missing" / "report.json")
        )
        self.assertEqual(code, 0, err)
        self.assertIn("could not write --report-json", err)


class ArchiveUpgradeTest(ArchiveBase):
    """Existing folders: idempotent when complete, rebuilt when stale."""

    def test_previously_all_archived_incomplete_plan_is_rebuilt_when_done(self):
        """A complete-now plan auto-upgrades a folder archived incomplete."""
        self.seed_full(write_light_files=12)

        code, _out, err = self.run_cli("--all")
        self.assertEqual(code, 0, err)
        [folder_name] = self.folders()
        folder = self.dest / folder_name
        before = json.loads((folder / archive_mod._MANIFEST_NAME).read_text())
        self.assertFalse(before["complete"])
        self.assertTrue(
            any(
                warning.startswith("archived with --all while incomplete:")
                for warning in before["warnings"]
            )
        )
        self.assertEqual(len(self.index_lines()), 1)

        # The remaining light files land on disk: the plan is now done.
        for row in self.csv_rows()["LIGHT"]:
            path = Path(row["FilePath"])
            if not path.is_file():
                path.write_bytes(b"fits-bytes:" + path.name.encode())

        code, out, err = self.run_cli("--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=rebuild_upgrade", out)
        manifest = json.loads((folder / archive_mod._MANIFEST_NAME).read_text())
        self.assertTrue(manifest["complete"])
        self.assertTrue(manifest["done"])
        self.assertFalse(manifest["eligibility"]["override_applied"])
        self.assertFalse(
            any(
                warning.startswith("archived with --all while incomplete:")
                for warning in manifest["warnings"]
            ),
            manifest["warnings"],
        )
        self.assertEqual(len(self.index_lines()), 2)
        self.assertIn("upgraded", out)
        last = json.loads(self.index_lines()[-1])
        self.assertTrue(last["done"])
        self.assertFalse(last["calibration_expired"])
        self.assertFalse(list(self.dest.glob(".*.replaced")))

    def test_complete_manifest_stays_idempotent(self):
        """A complete folder is never rewritten, and no index record is added."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        [folder_name] = self.folders()
        folder = self.dest / folder_name
        before = self.path_snapshot(folder)
        index = self.dest / archive_mod._INDEX_NAME
        before_index = index.read_bytes()

        code, out, err = self.run_cli("--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=already_archived", out)
        self.assertEqual(self.path_snapshot(folder), before)
        self.assertEqual(index.read_bytes(), before_index)
        self.assertEqual(len(self.index_lines()), 1)

    def test_unreadable_manifest_is_rebuilt(self):
        """A folder whose manifest cannot be trusted is rebuilt, not skipped."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        [folder_name] = self.folders()
        folder = self.dest / folder_name
        (folder / archive_mod._MANIFEST_NAME).write_text("{not json", encoding="utf-8")

        code, out, err = self.run_cli("--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=rebuild_upgrade", out)
        manifest = json.loads((folder / archive_mod._MANIFEST_NAME).read_text())
        self.assertTrue(manifest["complete"])
        self.assertEqual(len(self.index_lines()), 2)

    def test_all_does_not_rebuild_an_incomplete_archive(self):
        """--all on a still-not-done plan leaves its incomplete folder alone."""
        self.seed_full(write_light_files=12)
        self.assertEqual(self.run_cli("--all")[0], 0)
        [folder_name] = self.folders()
        folder = self.dest / folder_name
        before = self.path_snapshot(folder)
        index = self.dest / archive_mod._INDEX_NAME
        before_index = index.read_bytes()

        code, out, err = self.run_cli("--all", "--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=already_archived", out)
        self.assertEqual(self.path_snapshot(folder), before)
        self.assertEqual(index.read_bytes(), before_index)

    def test_force_rebuilds_a_done_archive(self):
        """--force rebuilds a done archive and appends a new index record."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        self.assertEqual(len(self.index_lines()), 1)

        code, out, err = self.run_cli("--force", "--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=rebuild_with_force", out)
        self.assertEqual(len(self.index_lines()), 2)

    def test_force_upgrades_a_previously_incomplete_folder(self):
        """Real --force over a now-done plan reports and commits an upgrade."""
        self.seed_full(write_light_files=12)
        self.assertEqual(self.run_cli("--all")[0], 0)
        [folder_name] = self.folders()
        folder = self.dest / folder_name
        self.assertEqual(len(self.index_lines()), 1)

        for row in self.csv_rows()["LIGHT"]:
            path = Path(row["FilePath"])
            if not path.is_file():
                path.write_bytes(b"fits-bytes:" + path.name.encode())

        code, out, err = self.run_cli("--force", "--explain-progress")

        self.assertEqual(code, 0, err)
        self.assertIn("decision=rebuild_with_force", out)
        self.assertIn("🆙 upgraded", out)
        manifest = json.loads((folder / archive_mod._MANIFEST_NAME).read_text())
        self.assertTrue(manifest["complete"])
        self.assertTrue(manifest["done"])
        self.assertFalse(manifest["eligibility"]["override_applied"])
        self.assertEqual(len(self.index_lines()), 2)
        self.assertTrue(json.loads(self.index_lines()[-1])["done"])
        self.assertFalse(list(self.dest.glob(".*.replaced")))

    def test_already_archived_line_names_the_folder(self):
        """The idempotent summary line points at the existing archive folder."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        [folder_name] = self.folders()

        code, out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        self.assertIn(f"✅ already  m31.json → {folder_name}/", out)

    def test_force_all_on_still_not_done_plan_reports_archived(self):
        """--all --force on a still-not-done plan is a rebuild, not an upgrade."""
        self.seed_full(write_light_files=12)
        self.assertEqual(self.run_cli("--all")[0], 0)
        [folder_name] = self.folders()
        folder = self.dest / folder_name
        report_path = self.dest.parent / "force-report.json"

        code, out, err = self.run_cli(
            "--all", "--force", "--explain-progress", "--report-json", str(report_path)
        )

        self.assertEqual(code, 0, err)
        self.assertIn("decision=rebuild_with_force", out.replace("\n", " "))
        self.assertNotIn("🆙 upgraded", out)
        manifest = json.loads((folder / archive_mod._MANIFEST_NAME).read_text())
        self.assertFalse(manifest["complete"])
        self.assertFalse(manifest["done"])
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        entry = next(
            plan for plan in payload["plans"] if plan["plan_id"] == "plan-abc123"
        )
        self.assertEqual(entry["outcome"], "archived")
        self.assertEqual(payload["summary"]["upgraded"], 0)
        self.assertEqual(payload["summary"]["archived"], 1)

    def test_dry_run_force_on_incomplete_folder_reports_would_upgrade(self):
        """A dry-run --force over an incomplete archive predicts an upgrade."""
        self.seed_full(write_light_files=12)
        self.assertEqual(self.run_cli("--all")[0], 0)
        [folder_name] = self.folders()
        folder = self.dest / folder_name
        before = self.path_snapshot(folder)
        for row in self.csv_rows()["LIGHT"]:
            path = Path(row["FilePath"])
            if not path.is_file():
                path.write_bytes(b"fits-bytes:" + path.name.encode())
        report_path = self.dest.parent / "dry-run-report.json"

        code, out, err = self.run_cli(
            "--dry-run",
            "--force",
            "--report-json",
            str(report_path),
        )

        self.assertEqual(code, 0, err)
        self.assertIn("would upgrade", out)
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        entry = next(
            plan for plan in payload["plans"] if plan["plan_id"] == "plan-abc123"
        )
        self.assertEqual(entry["outcome"], "would_upgrade")
        self.assertEqual(payload["summary"]["would_upgrade"], 1)
        self.assertEqual(payload["summary"]["would_archive"], 0)
        self.assertEqual(self.path_snapshot(folder), before)
        self.assertEqual(len(self.index_lines()), 1)


class ArchiveIdempotencyTest(ArchiveBase):
    """Re-runs: existing folders skip unless --force rebuilds them."""

    def test_second_run_skips_existing_folder_unless_forced(self):
        """A second run skips the existing folder; --force rebuilds and re-indexes."""
        self.seed_full()

        code1, _out1, _err1 = self.run_cli()
        code2, out2, _err2 = self.run_cli()
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        self.assertIn("already archived", out2)
        self.assertEqual(len(self.index_lines()), 1)

        # --force rebuilds and logs a second index entry.
        code3, _out3, _err3 = self.run_cli("--force")
        self.assertEqual(code3, 0)
        self.assertEqual(len(self.index_lines()), 2)

    def test_dry_run_predicts_recovery_states_without_mutating(self):
        """Dry-run labels all recovery states and preserves every destination byte."""
        self.seed_full()
        captured_at = datetime.now(UTC).replace(microsecond=0).isoformat()
        for image_type, rows in self.csv_rows().items():
            for row in rows:
                row["ExposureStartUTC"] = captured_at
            self.write_metadata(image_type, rows)
        self.assertEqual(self.run_cli()[0], 0)
        folder = self.folders()[0]
        final = self.dest / folder
        previous = self.dest / f".{folder}.replaced"
        index = self.dest / archive_mod._INDEX_NAME

        def assert_dry_decision(expected: str, *, force: bool) -> None:
            before_final = self.path_snapshot(final)
            before_previous = self.path_snapshot(previous)
            before_index = index.read_bytes()
            options = ["--dry-run", "--explain-progress"]
            if force:
                options.append("--force")
            code, out, err = self.run_cli(*options)
            self.assertEqual(code, 0, err)
            self.assertIn(f"decision={expected}", out)
            self.assertEqual(self.path_snapshot(final), before_final)
            self.assertEqual(self.path_snapshot(previous), before_previous)
            self.assertEqual(index.read_bytes(), before_index)

        # Final only.
        assert_dry_decision("already_archived", force=False)
        assert_dry_decision("rebuild_with_force", force=True)

        # Replaced only: live recovery would restore it, but dry-run is read-only.
        final.rename(previous)
        assert_dry_decision("already_archived", force=False)
        assert_dry_decision("rebuild_with_force", force=True)

        # Both: the final is authoritative; recovery would remove the sibling.
        previous.rename(final)
        previous.mkdir()
        (previous / "stale.txt").write_text("stale backup", encoding="utf-8")
        assert_dry_decision("already_archived", force=False)
        assert_dry_decision("rebuild_with_force", force=True)

        # Neither: --force does not change a staging decision for an absent archive.
        shutil.rmtree(final)
        shutil.rmtree(previous)
        assert_dry_decision("stage", force=False)
        assert_dry_decision("stage", force=True)

    def test_failed_forced_rebuild_keeps_previous_archive(self):
        """A forced rebuild whose commit rename fails leaves the old archive intact."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        [folder] = [p for p in self.dest.iterdir() if (p / "plan.json").exists()]
        before = sorted(p.name for p in folder.rglob("*"))

        real_rename = Path.rename

        def failing_rename(path, target):
            if path.name.endswith(".partial"):
                raise OSError("disk full")
            return real_rename(path, target)

        with mock.patch.object(Path, "rename", failing_rename):
            code, _out, _err = self.run_cli("--force")

        self.assertEqual(code, 1)
        self.assertEqual(sorted(p.name for p in folder.rglob("*")), before)
        self.assertEqual(list(self.dest.glob(".*.replaced")), [])

    def test_copy_exception_after_source_check_preserves_forced_archive(self):
        """A post-check copy failure preserves the old forced archive."""
        self.seed_full()
        self.assertEqual(self.run_cli("--all")[0], 0)
        folder = self.dest / self.folders()[0]
        before_archive = self.path_snapshot(folder)
        index = self.dest / archive_mod._INDEX_NAME
        before_index = index.read_bytes()
        failed_sources: list[Path] = []

        def fail_after_existence_check(src, _dst, *, checksum):
            self.assertTrue(Path(src).is_file())
            failed_sources.append(Path(src))
            raise OSError("copy failed after source check")

        with mock.patch.object(
            archive_mod, "_copy_file", side_effect=fail_after_existence_check
        ):
            code, _out, err = self.run_cli("--all", "--force")

        self.assertEqual(code, 1)
        self.assertEqual(len(failed_sources), 1)
        self.assertIn(str(failed_sources[0]), err)
        self.assertIn("copy failed after source check", err)
        self.assertEqual(self.path_snapshot(folder), before_archive)
        self.assertEqual(index.read_bytes(), before_index)
        self.assertFalse((self.dest / f".{folder.name}.partial").exists())
        self.assertFalse((self.dest / f".{folder.name}.replaced").exists())

    def test_stranded_replaced_restored_before_skip_decision(self):
        """A .replaced left by an interrupted swap is restored, then skipped."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        [folder] = [p for p in self.dest.iterdir() if (p / "plan.json").exists()]
        before = sorted(p.name for p in folder.rglob("*"))
        # Simulate a run killed between `final.rename(previous)` and the
        # staging rename: only .replaced survives, final is gone.
        folder.rename(self.dest / f".{folder.name}.replaced")

        code, out, _err = self.run_cli()

        self.assertEqual(code, 0)
        self.assertIn("already archived", out)
        self.assertTrue(folder.exists())
        self.assertEqual(sorted(p.name for p in folder.rglob("*")), before)
        self.assertEqual(list(self.dest.glob(".*.replaced")), [])

    def test_stranded_replaced_survives_failed_forced_rebuild(self):
        """A stranded .replaced is restored first, so a failed rebuild keeps it."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        [folder] = [p for p in self.dest.iterdir() if (p / "plan.json").exists()]
        before = sorted(p.name for p in folder.rglob("*"))
        folder.rename(self.dest / f".{folder.name}.replaced")

        real_rename = Path.rename

        def failing_rename(path, target):
            if path.name.endswith(".partial"):
                raise OSError("disk full")
            return real_rename(path, target)

        with mock.patch.object(Path, "rename", failing_rename):
            code, _out, _err = self.run_cli("--force")

        self.assertEqual(code, 1)
        self.assertTrue(folder.exists())
        self.assertEqual(sorted(p.name for p in folder.rglob("*")), before)
        self.assertEqual(list(self.dest.glob(".*.replaced")), [])

    def test_stale_replaced_cleaned_when_final_is_live(self):
        """With final present a leftover .replaced is stale data and goes."""
        self.seed_full()
        self.assertEqual(self.run_cli()[0], 0)
        [folder] = [p for p in self.dest.iterdir() if (p / "plan.json").exists()]
        stale = self.dest / f".{folder.name}.replaced"
        stale.mkdir()
        (stale / "leftover.txt").write_text("stale", encoding="utf-8")

        code, _out, _err = self.run_cli()

        self.assertEqual(code, 0)
        self.assertTrue(folder.exists())
        self.assertFalse(stale.exists())

    def test_dest_inside_project_not_rediscovered(self):
        # --dest inside the project dir: archived plan.json copies must not
        # be discovered as fresh plans on the next run.
        """An in-project dest never rediscovers its own archived plan.json copies."""
        self.seed_full()
        inner_dest = self.proj / "archive"
        argv = [
            "--dest",
            str(inner_dest),
            "--imaging-root",
            str(self.root),
            "--project-dir",
            str(self.proj),
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code1 = archive_mod.main(argv)
            code2 = archive_mod.main(argv)
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        # Exactly one archive folder (not one + a re-archive of plan.json).
        folders = [p for p in inner_dest.iterdir() if not p.name.startswith(".")]
        plan_folders = [p for p in folders if (p / "plan.json").exists()]
        self.assertEqual(len(plan_folders), 1)
        self.assertIn("already archived", out.getvalue())


class ArchiveAttributionTest(ArchiveBase):
    """Attribution: only rows under the plan's token get archived."""

    def test_plan_token_in_filename_only_archives_matching_rows(self):
        # A light row whose path lacks the plan token: recorded on disk but
        # never attributed -> must not be archived.
        """A row lacking the plan token is recorded on disk but never archived."""
        plan = self.seed_full(
            # Calibration must exist in the shared pool for the plan to be
            # done; 5/5 here keeps the lights' attribution assertion the
            # only thing under test.
            plan=_plan(
                flat_frames=[{"filter_name": "L", "total_count": 5}],
                dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 5}],
                bias_frames=[{"total_count": 5}],
            ),
            light_count=20,
            write_light_files=20,
            flat_count=5,
            dark_count=5,
            bias_count=5,
        )
        stray = self.root / "STRAY" / "2026-09-20" / "LIGHT" / "stray.fits"
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_bytes(b"stray")
        # Append the stray row to the existing LIGHT CSV, reusing its exact
        # header so DictReader maps columns positionally (a fresh 5-column
        # writer would silently misalign against the sorted-union header).
        light_csv = (
            self.root
            / "M31_plan-abc123_"
            / "2026-09-20"
            / "LIGHT"
            / "ImageMetaData.csv"
        )
        with light_csv.open(newline="") as handle:
            header = next(csv.reader(handle))
        with light_csv.open("a", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=header)
            writer.writerow(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(stray),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-09-21T01:00:00Z",
                }
            )

        code, _out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        base = self.dest / archive_mod._folder_name(self.proj / "m31.json", plan)
        archived_names = {p.name for p in (base / "lights").iterdir()}
        self.assertNotIn("stray.fits", archived_names)
        self.assertEqual(len([n for n in archived_names if n.endswith(".fits")]), 20)

    def test_dark_outside_window_ships_to_junk_not_dark(self):
        # The plan already has its 10 darks in-window; a dark shot 30 days
        # later is SURPLUS, not "outside the window": age no longer withholds
        # credit, but the group claims only what it needs, so the extra frame
        # is uncredited. It is still this plan's OWN live frame, so it ships
        # to junk/ rather than sitting in disk.not_selected and holding the
        # landing directory in nina-purge for ever.
        """A surplus own dark ships to junk/, not darks/ or not_selected."""
        plan = self.seed_full()
        late = self.root / "M31_plan-abc123_" / "2026-10-25" / "DARK"
        late.mkdir(parents=True, exist_ok=True)
        late_file = late / "2026-10-25_03-00-00_dark_60.00s_late.fits"
        late_file.write_bytes(b"late")
        # 10 in-window darks already written by seed_full; append the late
        # row to the late folder's CSV.
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(late_file),
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-10-25T07:00:00Z",
                }
            ],
            date="2026-10-25",
        )

        code, _out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        base = self.dest / archive_mod._folder_name(self.proj / "m31.json", plan)
        dark_names = {p.name for p in (base / "darks").iterdir()}
        self.assertNotIn(late_file.name, dark_names)
        self.assertEqual(len([n for n in dark_names if n.endswith(".fits")]), 10)
        # ...but it IS in the folder, under junk/ with its reason.
        self.assertIn(late_file.name, {p.name for p in (base / "junk").iterdir()})
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        # counts.dark counts type-folder frames only: an uncredited frame
        # must not inflate `archived` above what darks/ actually holds.
        self.assertEqual(manifest["counts"]["dark"]["archived"], 10)
        entry = [f for f in manifest["files"] if f["path"] == f"junk/{late_file.name}"]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["type"], "JUNK")
        self.assertEqual(entry[0]["frame_type"], "DARK")
        self.assertEqual(entry[0]["reason"], "uncredited")
        self.assertEqual(entry[0]["source"], str(late_file))
        # The disk section records the diversion, so nothing is merely
        # "skipped" any more — the whole point of the junk/ invariant.
        self.assertEqual(manifest["disk"]["junk"][0]["source"], str(late_file))
        self.assertEqual(manifest["disk"]["junk"][0]["reason"], "uncredited")
        self.assertEqual(manifest["disk"]["not_selected"], [])
        self.assertEqual(manifest["disk"]["rejected"], [])
        self.assertEqual(manifest["disk"]["gone"], [])
        # file_count counts everything in the folder, junk/ included.
        self.assertEqual(manifest["file_count"], 51)
        # The JUNK sidecar names why each row is there.
        with (base / "junk" / "ImageMetaData.csv").open(newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["junk_reason"], "uncredited")
        self.assertEqual(rows[0]["archive_path"], f"junk/{late_file.name}")
        self.assertTrue((base / rows[0]["archive_path"]).is_file())


class ArchiveJunkTest(ArchiveBase):
    """Own-token frames no plan ships into a type folder → ``junk/``.

    The invariant under test: every live own-token row ends up in
    ``manifest.files[]`` (type folder or ``junk/``), so ``nina-purge``'s
    ``preserved(F)`` can never be false for one of this plan's own frames —
    the deadlock where two 0.00003s Smart Exposure darks held a finished
    plan's landing directory for ever.
    """

    def seed_junk_dark(
        self, *, duration: str = "0.00003", exposure: str = "60.00"
    ) -> Path:
        """A dark of this plan's token that no group can credit."""
        name = f"2026-09-21_05-00-00_dark_{exposure}_junk.fits"
        path = self.frame("DARK", name, date="2026-09-21")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(path),
                    "Duration": duration,
                    "ExposureStartUTC": "2026-09-21T05:00:00Z",
                }
            ],
            date="2026-09-21",
        )
        return path

    def manifest(self, plan_file: Path, plan: ObservationPlan) -> dict:
        """Load the manifest dict for a plan's archive folder."""
        base = self.dest / archive_mod._folder_name(plan_file, plan)
        return json.loads((base / archive_mod._MANIFEST_NAME).read_text())

    def junk_names(self, plan_file: Path, plan: ObservationPlan) -> set[str]:
        """junk/ contents — empty set when the folder was never created."""
        junk = self.dest / archive_mod._folder_name(plan_file, plan) / "junk"
        return {p.name for p in junk.iterdir()} if junk.is_dir() else set()

    def test_degenerate_dark_ships_to_junk(self):
        """A degenerate dark lands in junk/ without inflating darks counts."""
        plan = self.seed_full()
        junk = self.seed_junk_dark()

        code, out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        base = self.dest / archive_mod._folder_name(self.proj / "m31.json", plan)
        # The type folder still holds exactly the credited set...
        self.assertEqual(
            len([p for p in (base / "darks").iterdir() if p.suffix == ".fits"]), 10
        )
        # ...and the degenerate frame is in the folder, under junk/.
        self.assertEqual(
            [p.name for p in (base / "junk").iterdir() if p.suffix == ".fits"],
            [junk.name],
        )
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        # A worthless frame must not inflate the per-type archived count.
        self.assertEqual(manifest["counts"]["dark"]["archived"], 10)
        entry = [f for f in manifest["files"] if f["path"] == f"junk/{junk.name}"]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["type"], "JUNK")
        self.assertEqual(entry[0]["frame_type"], "DARK")
        self.assertEqual(entry[0]["reason"], "degenerate")
        self.assertEqual(manifest["disk"]["junk"][0]["reason"], "degenerate")
        self.assertEqual(manifest["disk"]["not_selected"], [])
        self.assertEqual(manifest["file_count"], 51)
        self.assertTrue(any("degenerate" in w for w in manifest["warnings"]))
        # The console says where it went, too.
        self.assertIn("junk/", out)
        self.assertIn("🗑", out)

    def test_degenerate_light_ships_to_junk_not_light(self):
        # Lights are selected on their token ALONE, so without the
        # degenerate filter this 0.00s frame would ship inside lights/ —
        # exactly where a stacking pipeline would pick it up.
        """A degenerate light stays out of lights/, where a stacker would grab it."""
        plan = self.seed_full()
        name = "2026-09-21_05-00-00_L__0.00s_junk.fits"
        junk = self.frame("LIGHT", name, date="2026-09-21")
        self.write_metadata(
            "LIGHT",
            [
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(junk),
                    "FilterName": "L",
                    "Duration": "0.0",
                    "ExposureStartUTC": "2026-09-21T05:00:00Z",
                }
            ],
            date="2026-09-21",
        )

        code, _out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        base = self.dest / archive_mod._folder_name(self.proj / "m31.json", plan)
        light_names = {
            p.name for p in (base / "lights").iterdir() if p.suffix == ".fits"
        }
        self.assertEqual(len(light_names), 20)
        self.assertNotIn(junk.name, light_names)
        self.assertEqual(
            [p.name for p in (base / "junk").iterdir() if p.suffix == ".fits"],
            [junk.name],
        )
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertEqual(manifest["counts"]["light"]["archived"], 20)
        entry = [f for f in manifest["files"] if f["path"] == f"junk/{junk.name}"]
        self.assertEqual(entry[0]["frame_type"], "LIGHT")
        self.assertEqual(entry[0]["reason"], "degenerate")
        self.assertEqual(manifest["disk"]["not_selected"], [])

    def test_real_dark_no_group_credits_ships_to_junk_as_uncredited(self):
        # In-window, perfectly real 120s dark — but no group asked for a
        # 120s dark, so it is not selected. Real data, not degenerate:
        # diverted to junk/ with reason "uncredited", never "degenerate".
        """A real dark no group credits ships to junk/ as uncredited."""
        plan = self.seed_full()
        name = "2026-09-21_05-00-00_dark_120.00s.fits"
        path = self.frame("DARK", name, date="2026-09-21")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(path),
                    "Duration": "120.0",
                    "ExposureStartUTC": "2026-09-21T05:00:00Z",
                }
            ],
            date="2026-09-21",
        )

        code, _out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        manifest = self.manifest(self.proj / "m31.json", plan)
        entry = [f for f in manifest["files"] if f["path"] == f"junk/{name}"]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["reason"], "uncredited")
        self.assertEqual(manifest["disk"]["junk"][0]["reason"], "uncredited")
        self.assertEqual(manifest["disk"]["not_selected"], [])

    def test_shared_pool_calibration_archives_both_plans(self):
        # A's late dark (30 days after A's lights) is outside A's window but
        # inside B's. Calibration is a shared, age-independent pool now, so B
        # (lights 3/3 + calibration from the pool) is DONE and archives on the
        # very first run. B's darks/ holds the late dark; A leaves it in
        # disk.not_selected because another plan ships it — one copy, no dup.
        """A plan done from the shared pool archives, and its frame ships once."""
        plan_a = self.seed_full()
        late_dir = self.root / "M31_plan-abc123_" / "2026-10-25" / "DARK"
        late_dir.mkdir(parents=True, exist_ok=True)
        late = late_dir / "2026-10-25_03-00-00_dark_60.00s_late.fits"
        late.write_bytes(b"late")
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(late),
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-10-25T07:00:00Z",
                }
            ],
            date="2026-10-25",
        )

        plan_b = _plan(
            plan_id="plan-bbb456",
            target="M33",
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 3}
            ],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 5}],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        self.write_plan(plan_b, name="m33.json")
        # B's lights anchor its window on the late dark's night, so B's
        # selection (computed for EVERY loaded plan, complete or not)
        # claims that dark and A must leave it alone.
        b_rows = []
        for i in range(3):
            name = f"2026-10-25_07-00-00_L__60.00s_{i:04d}.fits"
            path = self.root / "M33_plan-bbb456_" / "2026-10-25" / "LIGHT" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fits-bytes:" + name.encode())
            b_rows.append(
                {
                    "ImageType": "LIGHT",
                    "FilePath": str(path),
                    "FilterName": "L",
                    "Duration": "60.0",
                    "ExposureStartUTC": "2026-10-25T07:00:00Z",
                }
            )
        # write_metadata always writes under A's token dir, so B's sidecar
        # goes by hand under B's.
        import csv as csv_mod

        b_csv = self.root / "M33_plan-bbb456_" / "2026-10-25" / "LIGHT"
        with (b_csv / "ImageMetaData.csv").open(
            "w", newline="", encoding="utf-8"
        ) as handle:
            writer = csv_mod.DictWriter(handle, fieldnames=sorted(b_rows[0]))
            writer.writeheader()
            writer.writerows(b_rows)

        code, _out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.folders()), 2)  # B is done from the shared pool
        base = self.dest / archive_mod._folder_name(self.proj / "m31.json", plan_a)
        self.assertNotIn(late.name, self.junk_names(self.proj / "m31.json", plan_a))
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertEqual(
            [d["source"] for d in manifest["disk"]["not_selected"]], [str(late)]
        )
        self.assertEqual(manifest["disk"]["junk"], [])

        b_base = self.dest / archive_mod._folder_name(self.proj / "m33.json", plan_b)
        b_manifest = json.loads((b_base / archive_mod._MANIFEST_NAME).read_text())
        self.assertTrue(b_manifest["complete"], b_manifest["warnings"])
        self.assertIn(late.name, {p.name for p in (b_base / "darks").iterdir()})
        self.assertNotIn(late.name, self.junk_names(self.proj / "m31.json", plan_a))


class ArchiveErrorPathTest(ArchiveBase):
    """Error paths: refused commits, vanished frames, and CLI failures."""

    def test_all_selected_frames_missing_refuses_empty_archive_and_cleans_staging(
        self,
    ):
        # read_imaging_csv drops rows whose files are already gone, so a
        # selected row pointing at a vanished file is only reachable when
        # the file disappears between the metadata read and the copy
        # (TOCTOU) — drive _archive_one directly with a stale row to pin it.
        # Individual misses are skipped (next test), but a selection where
        # NOTHING could be copied must not commit an empty archive, and
        # staging must not survive the refusal.
        """A selection where nothing copied refuses the archive and cleans staging."""
        plan = self.seed_full()
        plan_file = self.proj / "m31.json"
        stale = {
            "light": [
                {
                    "file_path": str(
                        self.root / "M31_plan-abc123_" / "gone" / "LIGHT" / "x.fits"
                    )
                }
            ],
            "flat": [],
            "dark": [],
            "bias": [],
        }
        with self.assertRaisesRegex(archive_mod.ArchiveError, "vanished before copy"):
            archive_mod._archive_one(
                plan_file,
                plan,
                stale,
                dest=self.dest,
                complete=True,
                counts={
                    "light": {"expected": 20, "acquired": 20, "archived": 1},
                    "flat": {"expected": 10, "acquired": 10, "archived": 0},
                    "dark": {"expected": 10, "acquired": 10, "archived": 0},
                    "bias": {"expected": 10, "acquired": 10, "archived": 0},
                },
                disk={"rejected": [], "gone": [], "not_selected": [], "junk": []},
                divert=[],
                imaging_root=self.root,
                write_metadata=True,
                checksum=False,
            )
        # Nothing committed, no staging left behind, no index entry.
        self.assertEqual(self.folders(), [])
        self.assertFalse(any(p.name.startswith(".") for p in self.dest.iterdir()))
        self.assertEqual(self.index_lines(), [])

    def test_frame_vanishing_before_copy_fails_without_committing(self):
        # A file that disappears between the metadata read and the copy must
        # fail the plan transaction: neither a final folder nor an index
        # record can claim the selected set was fully copied.
        """A vanished selected frame fails the archive and cleans staging."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 3}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 2}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}],
            bias_frames=[{"total_count": 2}],
        )
        self.seed_full(
            plan=plan, light_count=3, flat_count=2, dark_count=2, bias_count=2
        )
        vanished = str(
            self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT" / "vanished.fits"
        )
        original = archive_mod._select_frames

        def inject(plan_arg, rows_arg, now_arg, *, report=None):
            selected = original(plan_arg, rows_arg, now_arg, report=report)
            selected["light"].append({"file_path": vanished})
            return selected

        with mock.patch.object(archive_mod, "_select_frames", side_effect=inject):
            code, out, err = self.run_cli()

        self.assertEqual(code, 1)
        self.assertIn(vanished, err)
        self.assertEqual(self.folders(), [])
        self.assertEqual(self.index_lines(), [])
        self.assertFalse(any(p.name.endswith(".partial") for p in self.dest.iterdir()))

    def test_vanished_dark_fails_even_with_all_and_cleans_staging(self):
        """The acquisition override never bypasses a vanished dark source."""
        plan = _plan(
            light_frames=[
                {"filter_name": "L", "exposure_time_seconds": 60.0, "total_count": 3}
            ],
            flat_frames=[{"filter_name": "L", "total_count": 2}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 2}],
            bias_frames=[{"total_count": 2}],
        )
        self.seed_full(
            plan=plan,
            light_count=3,
            write_light_files=2,
            flat_count=2,
            dark_count=2,
            bias_count=2,
        )
        vanished = str(
            self.root
            / "M31_plan-abc123_"
            / "2026-09-20"
            / "DARK"
            / "vanished_dark.fits"
        )
        original = archive_mod._select_frames

        def inject(plan_arg, rows_arg, now_arg, *, report=None):
            selected = original(plan_arg, rows_arg, now_arg, report=report)
            selected["dark"].append({"file_path": vanished})
            return selected

        with mock.patch.object(archive_mod, "_select_frames", side_effect=inject):
            code, _out, err = self.run_cli("--all")

        self.assertEqual(code, 1)
        self.assertIn(vanished, err)
        self.assertIn("vanished before copy", err)
        self.assertEqual(self.folders(), [])
        self.assertEqual(self.index_lines(), [])
        self.assertFalse(any(p.name.endswith(".partial") for p in self.dest.iterdir()))

    def test_bad_renamed_reject_never_aborts_credits_or_ships(self):
        # NINA rejects a frame by renaming it BAD_<name> while the CSV row
        # keeps the pre-rename name. read_imaging_csv drops that row (the
        # recorded file no longer exists), so the reject is never credited
        # and never selected — which is what keeps it out of the copy loop
        # entirely: no "recorded frame missing on disk" abort, no BAD_ file
        # in the archive.
        """A BAD_ reject row is dropped: no abort, no credit, no shipped file."""
        self.seed_full()
        light_dir = self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT"
        victim = sorted(light_dir.glob("*.fits"))[0]
        rejected = light_dir / f"BAD_{victim.name}"
        victim.rename(rejected)

        # Gate: 19 of 20 lights credited -> incomplete -> skipped, no abort.
        code, out, err = self.run_cli()
        self.assertEqual(code, 1, err)
        self.assertIn("LIGHT 19/20", out)
        self.assertEqual(self.folders(), [])

        # --all ships the 19 good frames; the reject stays behind.
        code, _out, err = self.run_cli("--all")
        self.assertEqual(code, 0, err)
        base = self.dest / self.folders()[0]
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertFalse(manifest["complete"])
        # Never selected, so it is not a "missing" entry either.
        self.assertEqual(manifest["missing"], [])
        shipped = [p.name for p in (base / "lights").iterdir() if p.suffix == ".fits"]
        self.assertEqual(len(shipped), 19)
        self.assertTrue(all(not name.startswith("BAD_") for name in shipped))
        self.assertEqual(manifest["counts"]["light"]["archived"], 19)
        # The disk section classifies the dropped row as a reject: its
        # pre-rename source, the BAD_ twin that proved it, nothing gone,
        # nothing else skipped. (And the console says so — 💽 line.)
        self.assertIn("rejected (BAD_)", _out)
        disk = manifest["disk"]
        self.assertEqual(len(disk["rejected"]), 1)
        self.assertEqual(disk["rejected"][0]["type"], "LIGHT")
        self.assertEqual(disk["rejected"][0]["source"], str(victim))
        self.assertEqual(disk["rejected"][0]["found"], f"BAD_{victim.name}")
        self.assertEqual(disk["gone"], [])
        self.assertEqual(disk["not_selected"], [])
        # Copy, never move: even the rejected original is untouched.
        self.assertTrue(rejected.is_file())

    def test_recorded_but_gone_file_reported_with_warning(self):
        # A recorded frame whose file simply vanished (no BAD_ twin) is
        # dropped by the reader exactly like a reject, but classified
        # differently: disk.gone + a manifest warning + the 💽 console line.
        # The gate still reads the shortfall honestly (19/20).
        """A recorded-but-gone file is disk.gone with a warning, not copy-missing."""
        self.seed_full()
        light_dir = self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT"
        victim = sorted(light_dir.glob("*.fits"))[0]
        victim.unlink()

        code, out, err = self.run_cli()
        self.assertEqual(code, 1, err)
        self.assertIn("LIGHT 19/20", out)
        self.assertEqual(self.folders(), [])

        code, out, err = self.run_cli("--all")
        self.assertEqual(code, 0, err)
        self.assertIn("recorded-but-gone", out)  # the 💽 line
        base = self.dest / self.folders()[0]
        manifest = json.loads((base / archive_mod._MANIFEST_NAME).read_text())
        self.assertEqual(
            manifest["disk"]["gone"],
            [{"type": "LIGHT", "source": str(victim)}],
        )
        self.assertEqual(manifest["disk"]["rejected"], [])
        self.assertTrue(any("gone" in w for w in manifest["warnings"]))
        # Distinct from copy-time `missing`: nothing failed DURING the copy —
        # this file was already gone when the CSV was read.
        self.assertEqual(manifest["missing"], [])

    def test_copy_failure_is_wrapped_as_archive_error(self):
        # An OSError mid-copy must not crash the whole run: it surfaces as
        # ArchiveError, which the CLI records per plan and exits 1.
        """An OSError mid-copy surfaces as ArchiveError, not a crash."""
        plan = self.seed_full(light_count=2, flat_count=1, dark_count=1, bias_count=1)
        plan_file = self.proj / "m31.json"
        light = next(
            (self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT").glob("*.fits")
        )
        selected = {
            "light": [{"file_path": str(light)}],
            "flat": [],
            "dark": [],
            "bias": [],
        }

        with mock.patch(
            "nina_planner.archive.shutil.copy2", side_effect=OSError("disk full")
        ):
            with self.assertRaisesRegex(archive_mod.ArchiveError, "disk full"):
                archive_mod._archive_one(
                    plan_file,
                    plan,
                    selected,
                    dest=self.dest,
                    complete=True,
                    counts={
                        "light": {"expected": 2, "acquired": 2, "archived": 1},
                        "flat": {"expected": 1, "acquired": 1, "archived": 0},
                        "dark": {"expected": 1, "acquired": 1, "archived": 0},
                        "bias": {"expected": 1, "acquired": 1, "archived": 0},
                    },
                    disk={"rejected": [], "gone": [], "not_selected": [], "junk": []},
                    divert=[],
                    imaging_root=self.root,
                    write_metadata=False,
                    checksum=False,
                )
        self.assertFalse(any(p.name.startswith(".") for p in self.dest.iterdir()))
        self.assertEqual(self.folders(), [])

    def test_conflicting_duplicate_is_reported_not_counted_as_gone(self):
        """Conflicting rows are excluded, diagnosed, and never listed as missing."""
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
        dark_row = self.csv_rows()["DARK"][0]
        conflicting = dict(dark_row, Duration="61.0")
        self.write_metadata("DARK", [dark_row, conflicting])

        code, _out, err = self.run_cli("--all")

        self.assertEqual(code, 0, err)
        self.assertIn("metadata conflict", err)
        self.assertIn(str(dark_row["FilePath"]), err)
        self.assertIn("duration", err)
        manifest = json.loads(
            (self.dest / self.folders()[0] / archive_mod._MANIFEST_NAME).read_text()
        )
        self.assertEqual(manifest["counts"]["dark"]["acquired"], 0)
        self.assertEqual(manifest["disk"]["gone"], [])
        self.assertEqual(manifest["missing"], [])

    def test_missing_imaging_root_is_an_error_not_empty_archive(self):
        """A missing --imaging-root errors without creating the dest."""
        self.seed_full()
        argv = [
            "--dest",
            str(self.dest),
            "--imaging-root",
            str(self.proj / "no-such-root"),
            "--project-dir",
            str(self.proj),
        ]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = archive_mod.main(argv)
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err.getvalue())
        self.assertFalse(self.dest.exists())

    def test_dest_inside_imaging_root_refused(self):
        """A --dest inside the imaging root is refused (double-count)."""
        self.seed_full()
        argv = [
            "--dest",
            str(self.root / "archive"),  # inside the imaging root
            "--imaging-root",
            str(self.root),
            "--project-dir",
            str(self.proj),
        ]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = archive_mod.main(argv)
        self.assertEqual(code, 1)
        self.assertIn("double-count", err.getvalue())
        self.assertFalse((self.root / "archive").exists())

    def test_explicit_missing_plan_path_is_an_error(self):
        """Naming a plan path that does not exist is an error, exit 1."""
        self.seed_full()
        code, _out, err = self.run_cli(str(self.proj / "ghost.json"))
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_unrelated_json_in_project_is_ignored_silently(self):
        """Unrelated JSON in the project is counted and ignored, not an error."""
        self.seed_full()
        (self.proj / "smb_opencode.json").write_text(
            json.dumps({"model": "x", "provider": "y"}), encoding="utf-8"
        )

        code, out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        self.assertIn("1 unrelated JSON file(s) ignored", out)
        self.assertEqual(len(self.folders()), 1)


class ArchiveDetailTest(ArchiveBase):
    """Branches of archive.py that the end-to-end runs never reach.

    Direct calls where a fixture alone cannot produce the state (a short
    copy, a vanished junk frame), and CLI runs with the argument shapes the
    happy path does not use (relative paths, no --imaging-root).
    """

    _COUNTS = {
        "light": {"expected": 2, "acquired": 2, "archived": 1},
        "flat": {"expected": 1, "acquired": 1, "archived": 0},
        "dark": {"expected": 1, "acquired": 1, "archived": 0},
        "bias": {"expected": 1, "acquired": 1, "archived": 0},
    }
    _DISK = {"rejected": [], "gone": [], "not_selected": [], "junk": []}

    def seed_small(self) -> ObservationPlan:
        """A plan whose totals match what seed_full writes (2/1/1/1).

        The completeness gate skips anything short of its own totals, so a
        CLI run that must actually archive needs the two to agree.
        """
        plan = _plan(
            light_frames=[
                {
                    "filter_name": "L",
                    "exposure_time_seconds": 60.0,
                    "total_count": 2,
                }
            ],
            flat_frames=[{"filter_name": "L", "total_count": 1}],
            dark_frames=[{"exposure_time_seconds": 60.0, "total_count": 1}],
            bias_frames=[{"total_count": 1}],
        )
        return self.seed_full(
            plan=plan, light_count=2, flat_count=1, dark_count=1, bias_count=1
        )

    def _archive_one(self, plan, selected, *, divert=(), write_metadata=False):
        return archive_mod._archive_one(
            self.proj / "m31.json",
            plan,
            selected,
            dest=self.dest,
            complete=True,
            counts=dict(self._COUNTS),
            disk=dict(self._DISK),
            divert=list(divert),
            imaging_root=self.root,
            write_metadata=write_metadata,
            checksum=False,
        )

    # ------------------------------------------------------- small helpers

    def test_unreadable_json_is_not_plan_shaped(self):
        """Unreadable and unparseable JSON never look like plan files."""
        ghost = self.proj / "ghost.json"  # never written → OSError
        junk = self.proj / "smb_opencode.json"
        junk.write_text("{not json", encoding="utf-8")
        self.assertFalse(archive_mod._looks_like_plan_file(ghost))
        self.assertFalse(archive_mod._looks_like_plan_file(junk))

    def test_merge_weather_keeps_rows_without_a_file_path(self):
        # A row with no path has no folder to read weather from: it must
        # ride through untouched rather than raise or be dropped.
        """A row without a path rides through the weather merge untouched."""
        row = {"image_type": "LIGHT", "duration": "60.0"}
        self.assertEqual(archive_mod._merge_weather([row]), [row])
        self.assertEqual(archive_mod._merge_weather([]), [])

    def test_write_metadata_csv_of_no_rows_writes_nothing(self):
        """Writing a sidecar for zero rows creates no file."""
        target = self.dest / "ImageMetaData.csv"
        archive_mod._write_image_metadata_csv(target, [], {})
        self.assertFalse(target.exists())

    def test_copy_file_detects_a_short_copy(self):
        """A truncated copy is caught by the post-copy size check."""
        src = self.proj / "src.fits"
        src.write_bytes(b"0123456789")
        dst = self.dest / "dst.fits"

        def truncated_copy(_src, target):
            Path(target).write_bytes(b"01234")

        with mock.patch(
            "nina_planner.archive.shutil.copy2", side_effect=truncated_copy
        ):
            with self.assertRaisesRegex(
                archive_mod.ArchiveError, "size mismatch after copy"
            ):
                archive_mod._copy_file(src, dst, checksum=False)

    def test_copy_file_detects_a_checksum_mismatch(self):
        # Same byte count, different bytes: only the checksum catches it.
        """A same-size corrupt copy is caught only by --checksum verification."""
        src = self.proj / "src.fits"
        src.write_bytes(b"0123456789")
        dst = self.dest / "dst.fits"

        def corrupt_copy(_src, target):
            Path(target).write_bytes(b"012345678X")

        with mock.patch("nina_planner.archive.shutil.copy2", side_effect=corrupt_copy):
            with self.assertRaisesRegex(
                archive_mod.ArchiveError, "checksum mismatch after copy"
            ):
                archive_mod._copy_file(src, dst, checksum=True)

    # ------------------------------------------------------- archive runs

    def test_stale_staging_dir_is_cleared_before_archiving(self):
        # An interrupted earlier run leaves dest/.<folder>.partial behind;
        # the next run must start that folder from scratch, not merge into
        # whatever half-copy survived.
        """A stale .partial staging dir is cleared, never merged into."""
        plan = self.seed_small()
        folder = archive_mod._folder_name(self.proj / "m31.json", plan)
        stale = self.dest / f".{folder}.partial"
        stale.mkdir(parents=True)
        (stale / "half-copied.fits").write_bytes(b"partial")

        code, out, err = self.run_cli()

        self.assertEqual(code, 0, err)
        self.assertFalse(stale.exists())
        self.assertTrue((self.dest / folder).is_dir())
        self.assertEqual(list((self.dest / folder).glob("*.partial")), [])

    def test_same_filename_from_two_date_folders_keeps_both(self):
        """Same-named frames from two dates both ship, one with a _dup name."""
        plan = self.seed_full(light_count=2, flat_count=1, dark_count=1, bias_count=1)
        first = self.frame("LIGHT", "same.fits", date="2026-09-20")
        second = self.frame("LIGHT", "same.fits", date="2026-09-21")
        selected = {
            "light": [{"file_path": str(first)}, {"file_path": str(second)}],
            "flat": [],
            "dark": [],
            "bias": [],
        }

        self._archive_one(plan, selected)

        lights = {
            p.name
            for p in (
                self.dest
                / archive_mod._folder_name(self.proj / "m31.json", plan)
                / "lights"
            ).iterdir()
        }
        self.assertIn("same.fits", lights)
        self.assertEqual(len(lights), 2)
        self.assertTrue(any(name.startswith("same_dup") for name in lights), lights)

    def test_vanishing_junk_frame_fails_and_cleans_staging(self):
        """A diverted source that vanished also aborts the whole plan."""
        plan = self.seed_full(light_count=2, flat_count=1, dark_count=1, bias_count=1)
        light = next(
            (self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT").glob("*.fits")
        )
        gone = str(
            self.root / "M31_plan-abc123_" / "2026-09-21" / "DARK" / "vanished.fits"
        )
        selected = {
            "light": [{"file_path": str(light)}],
            "flat": [],
            "dark": [],
            "bias": [],
        }

        with self.assertRaisesRegex(archive_mod.ArchiveError, gone):
            self._archive_one(
                plan, selected, divert=[({"file_path": gone}, "degenerate")]
            )

        self.assertEqual(self.folders(), [])
        self.assertEqual(self.index_lines(), [])
        self.assertFalse(any(p.name.endswith(".partial") for p in self.dest.iterdir()))

    def test_duplicate_filenames_inside_junk_are_renamed(self):
        """Duplicate junk filenames are renamed with a _dup suffix, both kept."""
        plan = self.seed_full(light_count=2, flat_count=1, dark_count=1, bias_count=1)
        light = next(
            (self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT").glob("*.fits")
        )
        first = self.frame("DARK", "same.fits", date="2026-09-20")
        second = self.frame("DARK", "same.fits", date="2026-09-21")
        selected = {
            "light": [{"file_path": str(light)}],
            "flat": [],
            "dark": [],
            "bias": [],
        }

        self._archive_one(
            plan,
            selected,
            divert=[
                ({"file_path": str(first)}, "degenerate"),
                ({"file_path": str(second)}, "degenerate"),
            ],
        )

        junk = (
            self.dest / archive_mod._folder_name(self.proj / "m31.json", plan) / "junk"
        )
        names = {p.name for p in junk.iterdir()}
        self.assertIn("same.fits", names)
        self.assertEqual(len(names), 2)
        self.assertTrue(any(n.startswith("same_dup") for n in names), names)

    # ------------------------------------------------------------ CLI runs

    def test_unresolvable_imaging_root_is_an_error_not_a_crash(self):
        # No --imaging-root: the root comes from N.I.N.A.'s profile, and a
        # dead NINA must be reported as such (with the --imaging-root
        # escape hatch named) rather than raising out of main().
        """A dead NINA profile is reported with --imaging-root, not raised."""
        self.seed_full(light_count=2, flat_count=1, dark_count=1, bias_count=1)
        argv = ["--dest", str(self.dest), "--project-dir", str(self.proj)]
        err = io.StringIO()
        with (
            mock.patch(
                "nina_planner.metadata.resolve_imaging_root_and_profile",
                side_effect=RuntimeError("NINA is down"),
            ),
            contextlib.redirect_stderr(err),
        ):
            code = archive_mod.main(argv)
        self.assertEqual(code, 1)
        self.assertIn("cannot resolve the imaging root", err.getvalue())
        self.assertIn("NINA is down", err.getvalue())
        self.assertIn("--imaging-root", err.getvalue())

    def test_relative_dest_project_dir_and_plan_path(self):
        # Relative arguments must not depend on where the process was
        # started from: --dest roots at the cwd, --project-dir at
        # PROJECT_DIR, and a named plan at the resolved project dir.
        """Relative --dest, --project-dir, and plan paths resolve at their roots."""
        self.seed_small()
        argv = [
            "--dest",
            self.dest.name,  # relative → cwd (the tmp base)
            "--project-dir",
            self.proj.name,  # relative → config.PROJECT_DIR
            "--imaging-root",
            str(self.root),
            (self.proj / "m31.json").name,  # relative → project dir
        ]
        out = io.StringIO()
        with (
            mock.patch("nina_planner.archive.config.PROJECT_DIR", self.dest.parent),
            contextlib.chdir(self.dest.parent),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = archive_mod.main(argv)
        self.assertEqual(code, 0, out.getvalue())
        self.assertTrue(self.dest.is_dir())
        self.assertEqual(len(self.folders()), 1)

    def test_missing_metadata_csv_is_reported_not_raised(self):
        """A missing ImageMetaData.csv is reported on stderr, not raised."""
        self.seed_full(light_count=2, flat_count=1, dark_count=1, bias_count=1)
        argv = [
            "--dest",
            str(self.dest),
            "--imaging-root",
            str(self.root),
            "--project-dir",
            str(self.proj),
        ]
        err = io.StringIO()
        with (
            mock.patch(
                "nina_planner.archive._read_imaging_csv_detailed",
                side_effect=FileNotFoundError("ImageMetaData.csv is missing"),
            ),
            contextlib.redirect_stderr(err),
        ):
            code = archive_mod.main(argv)
        self.assertEqual(code, 1)
        self.assertIn("ImageMetaData.csv is missing", err.getvalue())

    def test_explicit_broken_plan_is_an_error(self):
        # Naming a file IS the request to archive it: a load failure counts
        # (discovery mode would ignore it as unrelated JSON).
        """Naming a broken plan file is an error, not silently ignored."""
        self.seed_full(light_count=2, flat_count=1, dark_count=1, bias_count=1)
        (self.proj / "broken.json").write_text("{not json", encoding="utf-8")

        code, _out, err = self.run_cli("broken.json")

        self.assertEqual(code, 1)
        self.assertIn("broken.json", err)

    def test_dry_run_totals_junk_and_notes_disk_anomalies(self):
        # The dry-run report is the only place the divert byte total and
        # the rejected/gone annotation are computed.
        """The dry-run report totals junk bytes and notes disk anomalies."""
        self.seed_full(light_count=3, flat_count=2, dark_count=2, bias_count=2)
        junk = self.frame(
            "DARK", "2026-09-21_05-00-00_dark_junk.fits", date="2026-09-21"
        )
        self.write_metadata(
            "DARK",
            [
                {
                    "ImageType": "DARK",
                    "FilePath": str(junk),
                    "Duration": "0.00003",
                    "ExposureStartUTC": "2026-09-21T05:00:00Z",
                }
            ],
            date="2026-09-21",
        )
        victim = sorted(
            (self.root / "M31_plan-abc123_" / "2026-09-20" / "LIGHT").glob("*.fits")
        )[0]
        victim.unlink()  # recorded-but-gone: a disk anomaly

        code, out, err = self.run_cli("--dry-run", "--all")

        self.assertEqual(code, 0, err)
        self.assertIn("would archive", out)
        self.assertIn("1 junk", out)
        self.assertIn("gone on disk", out)
        self.assertEqual(self.folders(), [])  # nothing written

    def test_archive_error_is_collected_per_plan(self):
        """An ArchiveError is collected per plan and reported, exit 1."""
        self.seed_small()
        with mock.patch(
            "nina_planner.archive._archive_one",
            side_effect=archive_mod.ArchiveError("copy exploded"),
        ):
            code, _out, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("m31.json", err)
        self.assertIn("copy exploded", err)
        self.assertEqual(self.folders(), [])

    def test_module_entry_point_exits_with_main_status(self):
        """Running as __main__ exits 0 after archiving to the destination."""
        import runpy
        import sys
        import warnings

        self.seed_small()
        argv = [
            "nina-archive",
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
                runpy.run_module("nina_planner.archive", run_name="__main__")
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("archived to", out.getvalue())


class FolderNameTest(unittest.TestCase):
    """The folder name derived from a plan file stem and plan id."""

    def test_folder_name_is_stem_plus_plan_id(self):
        """The folder name is the plan file stem plus the plan id."""
        plan = _plan()
        name = archive_mod._folder_name(Path("plans/m31_galaxy_20261003.json"), plan)
        self.assertEqual(name, "m31_galaxy_20261003__plan-abc123")

    def test_folder_name_not_double_suffixed(self):
        # A stem already carrying the id (e.g. written that way) stays as-is.
        """A stem already carrying the plan id is not suffixed twice."""
        plan = _plan()
        name = archive_mod._folder_name(Path("m31__plan-abc123.json"), plan)
        self.assertEqual(name, "m31__plan-abc123")

    def test_sanitize_applied(self):
        """Unsafe characters are sanitized while the plan id survives."""
        plan = _plan(plan_id="plan-abc123")
        name = archive_mod._folder_name(Path("we/ird:name.json"), plan)
        self.assertNotIn(":", name)
        self.assertIn("plan-abc123", name)

    def test_folder_name_rejects_names_that_resolve_outside_dest(self):
        """``dest / "."`` IS dest — never a folder to build (or rmtree).

        The plan-id charset admits ``"."``/``".."`` and
        ``sanitize_filename`` strips path SEPARATORS only, so a plan_id
        that equals (or sits inside) the plan file's stem lets
        ``_folder_name`` return ``"."``/``".."`` wholesale: the archive
        commit would then ``shutil.rmtree(dest)`` under ``--force`` — the
        whole archive — while ``".."`` is even worse (dest's parent).
        Both are refused at the source.
        """
        for plan_file, plan_id in (
            (Path(".."), ".."),  # stem ".." equals the plan_id -> name ".."
            (Path(".."), "."),  # plan_id "." sits inside the stem -> ".."
        ):
            with self.subTest(plan_id=plan_id):
                plan = _plan(plan_id=plan_id)
                with self.assertRaises(archive_mod.ArchiveError) as ctx:
                    archive_mod._folder_name(plan_file, plan)
                self.assertIn("archive destination", str(ctx.exception))

    def test_dest_child_refuses_the_destination_and_its_parent(self):
        """The join feeding ``shutil.rmtree(final)`` is guarded directly.

        ``_folder_name`` rejects these names at the source, but the
        destructive use happens at the join — so whatever produces a
        folder name, ``dest`` itself (or anything above it) must never be
        an archive target.
        """
        dest = Path("/archive")
        with self.assertRaises(archive_mod.ArchiveError):
            archive_mod._dest_child(dest, ".")
        with self.assertRaises(archive_mod.ArchiveError):
            archive_mod._dest_child(dest, "..")
        # An ordinary folder name joins as a strict child.
        self.assertEqual(
            archive_mod._dest_child(dest, "m31__plan-abc123"),
            dest / "m31__plan-abc123",
        )


class ArchiveCalibrationLayoutTest(ArchiveBase):
    """The per-run calibration-pattern advisory and its report field."""

    _TARGET = r"$$TARGETNAME$$\$$IMAGETYPE$$\$$DATETIME$$_$$FILTER$$"
    _POOL = (
        r"$$IMAGETYPE$$_$$DATEMINUS12$$\$$DATETIME$$_$$TARGETNAME$$_"
        r"$$FILTER$$_$$EXPOSURETIME$$s_$$FRAMENR$$"
    )

    def _profile(self, **overrides) -> ObservatoryProfile:
        values = {
            "profile_name": "TestProfile",
            "profile_id": "abc-123",
            "site": SiteLocationInfo(),
            "optics": OpticalTrainInfo(),
            "filters": [],
            "image_save_path": str(self.root),
            "file_pattern": self._TARGET,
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

    def run_cli_with_profile(
        self, profile: ObservatoryProfile, *extra: str
    ) -> tuple[int, str, str]:
        """Run without ``--imaging-root``, stubbing the profile lookup."""
        argv = [
            "--dest",
            str(self.dest),
            "--project-dir",
            str(self.proj),
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch(
            "nina_planner.archive.metadata.resolve_cli_root_and_profile",
            new=mock.AsyncMock(return_value=(self.root, profile)),
        ):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = archive_mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_plan_scoped_calibration_prints_the_advisory(self):
        """Blank per-type patterns inherit $$TARGETNAME$$ and warn once."""
        self.seed_full()

        code, out, err = self.run_cli_with_profile(self._profile(), "--dry-run")

        self.assertEqual(code, 0, err)
        self.assertIn("Calibration layout", out)
        self.assertIn("DARK, BIAS and FLAT → $$TARGETNAME$$ (plan-owned folder)", out)
        self.assertIn(self._POOL, out)
        self.assertIn("Existing frames keep their recorded paths", out)

    def test_pool_layout_prints_no_advisory(self):
        """The recommended per-night/per-type roots are silent."""
        self.seed_full()
        profile = self._profile(
            file_pattern_dark=self._POOL,
            file_pattern_bias=self._POOL,
            file_pattern_flat=self._POOL,
        )

        code, out, err = self.run_cli_with_profile(profile, "--dry-run")

        self.assertEqual(code, 0, err)
        self.assertNotIn("Calibration layout", out)

    def test_report_json_carries_the_layout(self):
        """--report-json exposes the assessment for the agent to relay."""
        self.seed_full()
        report = self.dest.parent / "layout-report.json"

        code, _out, err = self.run_cli_with_profile(
            self._profile(), "--dry-run", "--report-json", str(report)
        )

        self.assertEqual(code, 0, err)
        payload = json.loads(report.read_text(encoding="utf-8"))
        layout = payload["calibration_layout"]
        self.assertTrue(layout["assessed"])
        self.assertEqual(layout["status"], "inside_plan")
        self.assertTrue(layout["recommended"])
        self.assertEqual(layout["types"]["dark"]["top_level"], "$$TARGETNAME$$")

    def test_imaging_root_skips_the_profile_advisory(self):
        """Offline archive has no profile, so the field is null and silent."""
        self.seed_full()
        report = self.dest.parent / "offline-report.json"

        code, out, err = self.run_cli("--dry-run", "--report-json", str(report))

        self.assertEqual(code, 0, err)
        self.assertNotIn("Calibration layout", out)
        payload = json.loads(report.read_text(encoding="utf-8"))
        self.assertIsNone(payload["calibration_layout"])


class MainAsyncTest(unittest.IsolatedAsyncioTestCase):
    """The async run() contract that main() wraps."""

    async def test_run_returns_exit_code_without_raising(self):
        # run() takes parsed args and returns an int exit code (main() is
        # the asyncio wrapper) — pin that contract, using an empty project
        # dir so the answer does not depend on NINA or local plans.
        """The async run() returns an exit code instead of raising."""
        parser = archive_mod._build_parser()
        args = parser.parse_args(
            ["--dry-run", "--dest", "unused-dest", "--project-dir", "."]
        )
        self.assertFalse(args.all)
        self.assertFalse(args.force)
        self.assertFalse(args.checksum)
        self.assertTrue(args.dry_run)
        self.assertEqual(args.dest, "unused-dest")

        import inspect

        self.assertTrue(inspect.iscoroutinefunction(archive_mod.run))
        with tempfile.TemporaryDirectory() as tmp:
            args.project_dir = tmp  # empty: no plan files anywhere
            out_dir = Path(tmp) / "out"
            args.dest = str(out_dir)
            code = await archive_mod.run(args)
            self.assertEqual(code, 1)  # "no plan files found" — no exception
            self.assertFalse(out_dir.exists())


class ArchiveDefaultsTest(unittest.TestCase):
    """``nina-archive`` and ``nina-purge`` must default to the same ``--dest``.

    Purge only credits frames whose archive folder it can find under
    ``--dest``, so archiving into one destination and purging against
    another reports *every* frame as not preserved — the failure mode that
    used to be reachable because the CLI defaulted to ``archive`` while the
    shipped configs named ``.archive/`` as ``NINA_ARCHIVE_DEST``. The
    hidden name is the one to keep: plan discovery and every attribution
    walk prune dot-directories, so archived ``plan.json`` and
    ``ImageMetaData.csv`` copies can never be read back as live ones.
    """

    def test_archive_and_purge_share_the_hidden_default_dest(self):
        """Both CLIs default --dest to the hidden .archive directory."""
        from nina_planner import purge as purge_mod

        archive_dest = archive_mod._build_parser().parse_args([]).dest
        purge_dest = purge_mod._build_parser().parse_args([]).dest
        self.assertEqual(archive_dest, ".archive")
        self.assertEqual(archive_dest, purge_dest)
        self.assertTrue(archive_dest.startswith("."))


if __name__ == "__main__":
    unittest.main()
