"""Tests for nina_planner.imaging: CSV reads, drive mapping, weather rows."""

import csv
import os
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest.mock import patch

from nina_planner.imaging import (
    _detected_stars_count,
    _parsed_plan_tokens,
    _read_imaging_csv_detailed,
    _resolve_image_path,
    canonical_file_identity,
    deduplicate_imaging_rows,
    read_imaging_csv,
    windows_to_local,
)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


class ReadImagingCsvTest(unittest.TestCase):
    """read_imaging_csv over a temp imaging root: rows, drops, path bases."""

    def setUp(self):
        """Create a temporary imaging root with one dated LIGHT folder."""
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.light_dir = self.root / "2026-09-21" / "LIGHT"
        self.light_dir.mkdir(parents=True)

    def tearDown(self):
        """Remove the temporary imaging root."""
        self._tmp.cleanup()

    def _write_images(self, rows: list[list[str]], header: list[str] | None = None):
        if header is None:
            header = ["ImageType", "Duration", "FilterName"]
        _write_csv(self.light_dir / "ImageMetaData.csv", header, rows)

    def test_missing_root_raises_instead_of_returning_empty(self):
        """A nonexistent root raises instead of masquerading as no frames."""
        # A nonexistent root (unmounted drive, wrong NINA_DRIVE_MOUNT, stale
        # profile path) must raise, not masquerade as "no frames yet" — which
        # would make callers re-acquire the whole plan.
        missing = self.root / "does-not-exist"
        with self.assertRaises(FileNotFoundError) as ctx:
            read_imaging_csv(root=missing, image_type="light")
        self.assertIn("imaging root does not exist", str(ctx.exception))

    def test_returns_rows_with_frametype(self):
        """Rows carry frame_type, duration and filter_name, not NINA's date."""
        self._write_images([["LIGHT", "60.0", "LP"]])

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(len(rows), 1)
        self.assertNotIn("date", rows[0])
        self.assertEqual(rows[0]["frame_type"], "LIGHT")
        self.assertEqual(rows[0]["duration"], "60.0")
        self.assertEqual(rows[0]["filter_name"], "LP")

    def test_hidden_snapshot_copy_not_read(self):
        """A share's .snapshot copy of the CSV never doubles the rows."""
        # A share's .snapshot/.Trashes copy of the CSV must never be read
        # alongside the live one — its rows would double-count the session.
        self._write_images([["LIGHT", "60.0", "LP"]])
        _write_csv(
            self.root / ".snapshot" / "2026-09-21" / "LIGHT" / "ImageMetaData.csv",
            ["ImageType", "Duration", "FilterName"],
            [["LIGHT", "60.0", "LP"]],
        )
        _write_csv(
            self.root / "node_modules" / "2026-09-21" / "LIGHT" / "ImageMetaData.csv",
            ["ImageType", "Duration", "FilterName"],
            [["LIGHT", "60.0", "LP"]],
        )

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(len(rows), 1)  # only the visible CSV was read

    def test_injects_into_all_image_rows(self):
        """All rows of the CSV come back, one entry per image."""
        self._write_images(
            [
                ["LIGHT", "60.0", "L"],
                ["LIGHT", "60.0", "L"],
            ]
        )

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(len(rows), 2)

    def test_canonical_identity_resolves_equivalent_paths_and_symlinks(self):
        """Path aliases resolve to one host identity; distinct dirs do not."""
        first_dir = self.root / "capture"
        first_dir.mkdir()
        image = first_dir / "frame.fits"
        image.write_text("fits")
        alias_dir = self.root / "alias"
        alias_dir.symlink_to(first_dir, target_is_directory=True)

        self.assertEqual(
            canonical_file_identity(str(image)),
            canonical_file_identity(str(alias_dir / "frame.fits")),
        )
        self.assertEqual(
            canonical_file_identity(str(first_dir / "." / "frame.fits")),
            canonical_file_identity(str(image)),
        )
        other_dir = self.root / "other"
        other_dir.mkdir()
        other = other_dir / "frame.fits"
        other.write_text("fits")
        self.assertNotEqual(
            canonical_file_identity(str(image)), canonical_file_identity(str(other))
        )

    def test_duplicate_rows_collapse_across_csvs_and_types_before_filtering(self):
        """The type-filtered reader sees cross-CSV duplicate conflicts."""
        frame = self.root / "shared.fits"
        frame.write_text("fits")
        first_dir = self.root / "2026-09-20" / "LIGHT"
        second_dir = self.root / "2026-09-21" / "DARK"
        _write_csv(
            first_dir / "ImageMetaData.csv",
            ["ImageType", "Duration", "FilterName", "FilePath"],
            [["LIGHT", "60.0", "LP", str(frame)]],
        )
        _write_csv(
            second_dir / "ImageMetaData.csv",
            ["ImageType", "Duration", "FilterName", "FilePath"],
            [["DARK", "60.0", "", str(frame)]],
        )

        rows = read_imaging_csv(self.root, "light")
        detailed_rows, dropped, diagnostics = _read_imaging_csv_detailed(
            self.root, "light", report_dropped=True
        )

        self.assertEqual(rows, [])
        self.assertEqual(detailed_rows, [])
        self.assertEqual(dropped, [])
        self.assertEqual(len(diagnostics), 1)
        self.assertIn("image_type", diagnostics[0]["conflicting_fields"])
        self.assertIn(str(frame), diagnostics[0]["message"])

    def test_identical_duplicate_metadata_collapses_and_conflicts_are_reported(self):
        """Identical canonical-path rows keep first; matching conflicts exclude."""
        first = {
            "image_type": "DARK",
            "duration": "60.0",
            "filter_name": "",
            "exposure_start_utc": "2026-09-20T21:00:00Z",
            "file_path": str(self.root / "darks" / "frame.fits"),
        }
        equivalent = {
            **first,
            "duration": "60",
            "exposure_start_utc": "2026-09-20T21:00:00+00:00",
            "file_path": str(self.root / "darks" / "." / "frame.fits"),
        }
        unique, diagnostics = deduplicate_imaging_rows([first, equivalent])
        self.assertEqual(unique, [first])
        self.assertEqual(diagnostics, [])

        conflicting = {**equivalent, "duration": "300.0"}
        unique, diagnostics = deduplicate_imaging_rows([first, conflicting])
        self.assertEqual(unique, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["duration"])
        self.assertEqual(diagnostics[0]["source_path"], first["file_path"])

    def test_quality_and_plan_token_disagreements_are_conflicts(self):
        """Quality and parsed ownership metadata are conflict-sensitive."""
        plan_dir = self.root / "_plan-abc123_"
        plan_dir.mkdir()
        image = plan_dir / "frame.fits"
        image.write_text("fits")
        other_dir = self.root / "_plan-other123_"
        other_dir.symlink_to(plan_dir, target_is_directory=True)
        first = {
            "image_type": "LIGHT",
            "duration": "60.0",
            "hfr": "1.0",
            "file_path": str(image),
        }
        quality_conflict = {**first, "hfr": "2.0"}
        rows, diagnostics = deduplicate_imaging_rows([first, quality_conflict])
        self.assertEqual(rows, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["hfr"])

        token_conflict = {
            **first,
            "file_path": str(other_dir / image.name),
        }
        rows, diagnostics = deduplicate_imaging_rows([first, token_conflict])
        self.assertEqual(rows, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["plan_tokens"])

    def test_gain_and_temperature_disagreements_exclude_duplicate_rows(self):
        """Calibration-setting conflicts are detected on duplicate paths."""
        path = str(self.root / "frame.fits")
        for field, first_value, second_value in (
            ("gain", "100", "200"),
            ("camera_temp", "-10.0", "-9.0"),
        ):
            with self.subTest(field=field):
                first = {
                    "image_type": "LIGHT",
                    "duration": "60.0",
                    "file_path": path,
                    "binning": "1x1",
                    field: first_value,
                }
                second = {**first, "binning": "1X1", field: second_value}

                unique, diagnostics = deduplicate_imaging_rows([first, second])

                self.assertEqual(unique, [])
                self.assertEqual(diagnostics[0]["conflicting_fields"], [field])

    def test_binning_fingerprints_are_canonical(self):
        """Equivalent binning spellings deduplicate to one metadata row."""
        path = str(self.root / "frame.fits")
        first = {
            "image_type": "LIGHT",
            "duration": "60.0",
            "file_path": path,
            "binning": "1x1",
            "gain": "100",
        }
        equivalent = {**first, "binning": "1X1", "gain": "100.0"}

        unique, diagnostics = deduplicate_imaging_rows([first, equivalent])

        self.assertEqual(unique, [first])
        self.assertEqual(diagnostics, [])

    def test_missing_file_row_dropped(self):
        """A row whose FITS file is gone is dropped; live rows survive."""
        mount = self.root / "mnt"
        img_dir = mount / "NINA" / "2026-09-21" / "LIGHT"
        img_dir.mkdir(parents=True)
        present = "2026-09-21_00-00-00_Clear__60.00s_0000.fits"
        (img_dir / present).write_text("fits")
        _write_csv(
            img_dir / "ImageMetaData.csv",
            ["ImageType", "Duration", "FilterName", "FilePath"],
            [
                ["LIGHT", "60.0", "LP", str(img_dir / present)],
                ["LIGHT", "60.0", "LP", str(img_dir / "missing.fits")],
            ],
        )

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["duration"], "60.0")
        self.assertTrue(rows[0]["file_path"].startswith(str(mount)))

    def test_report_dropped_returns_dropped_rows_for_classification(self):
        """report_dropped returns gone rows with a path for the BAD_ probe."""
        # Default contract unchanged (plain list); report_dropped adds the
        # dropped rows with a best-effort path so a caller can classify WHY
        # the file is gone — e.g. probe for N.I.N.A.'s BAD_ reject rename,
        # which the CSV record itself can no longer reveal (it names the
        # pre-rename file).
        img_dir = self.root / "NINA" / "2026-09-21" / "LIGHT"
        img_dir.mkdir(parents=True)
        present = img_dir / "2026-09-21_00-00-00_L__60.00s_0000.fits"
        present.write_text("fits")
        missing = img_dir / "2026-09-21_00-01-00_L__60.00s_0001.fits"
        (img_dir / f"BAD_{missing.name}").write_text("fits")  # rejected twin
        _write_csv(
            img_dir / "ImageMetaData.csv",
            ["ImageType", "Duration", "FilterName", "FilePath"],
            [
                ["LIGHT", "60.0", "LP", str(present)],
                ["LIGHT", "60.0", "LP", str(missing)],
            ],
        )

        rows, dropped = read_imaging_csv(
            root=self.root, image_type="light", report_dropped=True
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(len(dropped), 1)
        # The returned path is the raw record's path, usable as-is for the
        # BAD_ probe even though the file itself is gone.
        dropped_path = Path(dropped[0]["file_path"])
        self.assertEqual(dropped_path, missing)
        self.assertTrue(dropped_path.with_name(f"BAD_{dropped_path.name}").is_file())
        self.assertEqual(dropped[0]["image_type"], "LIGHT")
        self.assertEqual(dropped[0]["duration"], "60.0")

        # Default call still returns the plain list callers expect.
        default = read_imaging_csv(root=self.root, image_type="light")
        self.assertIsInstance(default, list)
        self.assertEqual(len(default), 1)

    def test_relative_path_resolved_against_csv_sibling(self):
        """A relative FilePath resolves against the CSV's own folder, not CWD."""
        # Regression: a relative FilePath like "foo.fits" previously checked
        # against process CWD, so it was silently dropped unless the MCP
        # server happened to be launched from the imaging root.
        fits_name = "2026-09-21_00-00-00_Clear__60.00s_0000.fits"
        (self.light_dir / fits_name).write_text("fits")
        self._write_images(
            [["LIGHT", "60.0", "LP", fits_name]],
            header=["ImageType", "Duration", "FilterName", "FilePath"],
        )

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["file_path"], str(self.light_dir / fits_name))

    def test_relative_path_resolved_against_date_folder(self):
        """Paths like "LIGHT/foo.fits" resolve against the date folder."""
        # NINA sometimes writes paths like "LIGHT/foo.fits" relative to the
        # 2026-09-21/ folder (one tier above the metadata file's parent).
        fits_name = "2026-09-21_00-00-00_Clear__60.00s_0000.fits"
        (self.light_dir / fits_name).write_text("fits")
        self._write_images(
            [["LIGHT", "60.0", "LP", f"LIGHT/{fits_name}"]],
            header=["ImageType", "Duration", "FilterName", "FilePath"],
        )

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["file_path"], str(self.light_dir / fits_name))

    def test_relative_path_resolved_against_imaging_root(self):
        """Paths like "2026-09-21/LIGHT/foo.fits" resolve against the root."""
        # Or NINA may write paths from the imaging root, e.g.
        # "2026-09-21/LIGHT/foo.fits".
        fits_name = "2026-09-21_00-00-00_Clear__60.00s_0000.fits"
        (self.light_dir / fits_name).write_text("fits")
        relative = f"2026-09-21/LIGHT/{fits_name}"
        self._write_images(
            [["LIGHT", "60.0", "LP", relative]],
            header=["ImageType", "Duration", "FilterName", "FilePath"],
        )

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["file_path"], str(self.light_dir / fits_name))

    def test_relative_path_with_no_match_dropped(self):
        """A relative path matching no declared base is dropped, not CWD."""
        # Relative path that doesn't resolve under any declared base is
        # dropped — same as the prior behavior of returning None and gating
        # at the caller. CWD is no longer probed.
        self._write_images(
            [["LIGHT", "60.0", "LP", "LIGHT/missing.fits"]],
            header=["ImageType", "Duration", "FilterName", "FilePath"],
        )

        rows = read_imaging_csv(root=self.root, image_type="light")

        self.assertEqual(rows, [])


class DuplicateFingerprintTest(unittest.TestCase):
    """Duplicate fingerprints: complete plan tokens and exact star counts.

    Duplicate rows are grouped by canonical file identity, so every alias path
    below points (through a symlinked directory) at one real frame.
    """

    def setUp(self):
        """Create a temporary root with one real frame for alias symlinks."""
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.capture = self.root / "capture"
        self.frame = self.capture / "frame.fits"
        self.capture.mkdir(parents=True)
        self.frame.write_text("fits")

    def tearDown(self):
        """Remove the temporary root."""
        self._tmp.cleanup()

    def _alias(self, name: str) -> str:
        """Create a symlinked directory ``name`` under the root; return a path."""
        link = self.root / name
        link.symlink_to(self.capture, target_is_directory=True)
        return str(link / self.frame.name)

    def _row(self, file_path: str, **extra: str) -> dict[str, str]:
        base = {"image_type": "LIGHT", "duration": "60.0", "file_path": file_path}
        base.update(extra)
        return base

    def _tokens(self, file_path: str) -> tuple[str, ...]:
        """Parse tokens below the temp root.

        ``tempfile`` generates names containing underscores, which the
        fingerprint parser reads as delimiters; a random ``_ab12_`` segment
        in the temporary directory would otherwise become a phantom token.
        """
        relative = Path(file_path).relative_to(self.root)
        return _parsed_plan_tokens("/" + relative.as_posix())

    def test_custom_id_alias_conflict_excludes_rows(self):
        """_M31.center_ vs _2026plan_ on one canonical file is a conflict."""
        # Both IDs are schema-valid but fail the legacy alphabetic/hyphen
        # heuristic; they must still fingerprint as different plan tokens.
        first = self._row(self._alias("_M31.center_"))
        second = self._row(self._alias("_2026plan_"))

        unique, diagnostics = deduplicate_imaging_rows([first, second])

        self.assertEqual(unique, [])
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["plan_tokens"])
        self.assertEqual(
            diagnostics[0]["identity"], canonical_file_identity(first["file_path"])
        )

    def test_wrapper_and_order_forms_of_one_token_set_do_not_conflict(self):
        """One token set in different wrappers or path order is not a conflict."""
        (self.root / "_M31.center_").symlink_to(self.capture, target_is_directory=True)
        (self.root / "_2026plan_").symlink_to(self.capture, target_is_directory=True)
        for name in ("_M31.center_", "_2026plan_", "[M31.center]", "(2026plan)"):
            (self.capture / name).symlink_to(self.capture, target_is_directory=True)
        first = self._row(str(self.root / "_M31.center_" / "_2026plan_" / "frame.fits"))
        second = self._row(
            str(self.root / "_2026plan_" / "[M31.center]" / "frame.fits")
        )

        self.assertEqual(self._tokens(first["file_path"]), ("2026plan", "M31.center"))
        self.assertEqual(self._tokens(second["file_path"]), ("2026plan", "M31.center"))
        unique, diagnostics = deduplicate_imaging_rows([first, second])

        self.assertEqual(len(unique), 1)
        self.assertEqual(diagnostics, [])

    def test_shared_delimiter_aliases_extract_both_tokens_and_do_not_conflict(self):
        """One shared delimiter yields one token set in either path order."""
        # Two tokens may share one delimiter; the wrapper characters are
        # zero-width, so both adjacent tokens are captured and flipping their
        # directory order cannot change the fingerprint.
        forward = self._alias("_M31.center_2026plan_")
        reverse = self._alias("_2026plan_M31.center_")

        self.assertEqual(self._tokens(forward), ("2026plan", "M31.center"))
        self.assertEqual(self._tokens(reverse), ("2026plan", "M31.center"))

        unique, diagnostics = deduplicate_imaging_rows(
            [self._row(forward), self._row(reverse)]
        )

        self.assertEqual(len(unique), 1)
        self.assertEqual(diagnostics, [])

    def test_leading_punctuation_ids_are_tokens_and_conflict(self):
        """Schema-valid IDs starting with '.' are extracted and conflict."""
        # The legacy shape heuristic required a leading alphanumeric; the
        # duplicate fingerprint uses the full schema alphabet, so these are
        # real, distinct plan tokens on one canonical file.
        first = self._row(self._alias("_.foo_"))
        second = self._row(self._alias("_.bar_"))

        self.assertEqual(self._tokens(first["file_path"]), (".foo",))
        self.assertEqual(self._tokens(second["file_path"]), (".bar",))
        unique, diagnostics = deduplicate_imaging_rows([first, second])

        self.assertEqual(unique, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["plan_tokens"])

    def test_leading_hyphen_id_is_a_token_and_conflicts(self):
        """An ID starting with '-' is extracted and conflicts with a dotted ID."""
        first = self._row(self._alias("_-foo_"))
        second = self._row(self._alias("_.bar_"))

        self.assertEqual(self._tokens(first["file_path"]), ("-foo",))
        self.assertEqual(self._tokens(second["file_path"]), (".bar",))
        unique, diagnostics = deduplicate_imaging_rows([first, second])

        self.assertEqual(unique, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["plan_tokens"])

    def test_multiple_conflicting_fields_exclude_rows_sorted(self):
        """Every disagreeing field is reported, sorted, for one identity."""
        first = self._row(
            self._alias("_M31.center_"), duration="60.0", detected_stars="100"
        )
        second = self._row(
            self._alias("_2026plan_"), duration="120.0", detected_stars="250"
        )

        unique, diagnostics = deduplicate_imaging_rows([first, second])

        self.assertEqual(unique, [])
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(
            diagnostics[0]["conflicting_fields"],
            ["detected_stars", "duration", "plan_tokens"],
        )

    def test_token_prefix_and_pane_tokens_remain_distinct(self):
        """A token prefix never matches a longer token; panes stay separate."""
        unique, diagnostics = deduplicate_imaging_rows(
            [
                self._row(self._alias("_2026plan_")),
                self._row(self._alias("_2026planning_")),
            ]
        )
        self.assertEqual(unique, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["plan_tokens"])

        unique, diagnostics = deduplicate_imaging_rows(
            [
                self._row(self._alias("_M31.center-1_")),
                self._row(self._alias("_M31.center-2_")),
            ]
        )
        self.assertEqual(unique, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["plan_tokens"])

    def test_equivalent_integral_counts_collapse_without_conflict(self):
        """Equivalent spellings 100, 100.0 and 1e2 are the same exact count."""
        for value in ("100", "100.0", "1e2", " 100 ", 100):
            with self.subTest(value=value):
                self.assertEqual(_detected_stars_count(value), 100)

        path = str(self.frame)
        unique, diagnostics = deduplicate_imaging_rows(
            [
                self._row(path, detected_stars="100"),
                self._row(path, detected_stars="100.0"),
                self._row(path, detected_stars="1e2"),
            ]
        )

        self.assertEqual(len(unique), 1)
        self.assertEqual(diagnostics, [])

    def test_adjacent_large_integer_counts_conflict(self):
        """Counts beyond float precision stay distinguishable."""
        low = "9007199254740992"
        high = "9007199254740993"
        self.assertEqual(_detected_stars_count(low), 9007199254740992)
        self.assertEqual(_detected_stars_count(high), 9007199254740993)

        path = str(self.frame)
        unique, diagnostics = deduplicate_imaging_rows(
            [
                self._row(path, detected_stars=low),
                self._row(path, detected_stars=high),
            ]
        )

        self.assertEqual(unique, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["detected_stars"])

    def test_star_count_magnitude_boundary(self):
        """19-digit counts fit the bound; 20-digit and 1e19 do not."""
        self.assertEqual(
            _detected_stars_count("9999999999999999999"), 9999999999999999999
        )
        self.assertEqual(_detected_stars_count("1e18"), 10**18)
        self.assertIsNone(_detected_stars_count("1" + "0" * 19))
        self.assertIsNone(_detected_stars_count("1e19"))

    def test_zero_star_spellings_are_one_exact_count(self):
        """Every zero spelling parses to 0 and fingerprints identically."""
        for value in ("0", "0.0", "0e19", "-0"):
            with self.subTest(value=value):
                self.assertEqual(_detected_stars_count(value), 0)

        path = str(self.frame)
        unique, diagnostics = deduplicate_imaging_rows(
            [
                self._row(path, detected_stars="0"),
                self._row(path, detected_stars="0e19"),
            ]
        )
        self.assertEqual(len(unique), 1)
        self.assertEqual(diagnostics, [])

    def test_huge_star_counts_rejected_without_materializing(self):
        """Absurd exponents and thousands-of-digits literals are not counts."""
        # A finite Decimal can still be astronomically large. Rejecting it by
        # magnitude avoids materializing a huge int/str or raising, while a
        # real 16-digit count stays exact (see the adjacent-integer test).
        huge = ("1e5000", "1" + "0" * 5000, "1e100000000")
        for label, value in enumerate(huge):
            with self.subTest(huge=label):
                self.assertIsNone(_detected_stars_count(value))

    def test_huge_star_counts_dedup_without_raising(self):
        """Identical huge values collapse; huge vs normal is a star conflict."""
        path = str(self.frame)
        huge = ("1e5000", "1" + "0" * 5000, "1e100000000")
        for label, value in enumerate(huge):
            with self.subTest(huge=label):
                unique, diagnostics = deduplicate_imaging_rows(
                    [
                        self._row(path, detected_stars=value),
                        self._row(path, detected_stars=value),
                    ]
                )
                self.assertEqual(len(unique), 1)
                self.assertEqual(diagnostics, [])

                unique, diagnostics = deduplicate_imaging_rows(
                    [
                        self._row(path, detected_stars=value),
                        self._row(path, detected_stars="100"),
                    ]
                )
                self.assertEqual(unique, [])
                self.assertEqual(
                    diagnostics[0]["conflicting_fields"], ["detected_stars"]
                )

    def test_invalid_counts_rejected_and_fingerprinted_conservatively(self):
        """Fractional, non-finite, negative and malformed values are not counts."""
        for value in (
            "100.5",
            "NaN",
            "Infinity",
            "-Infinity",
            "abc",
            "-5",
            "",
            None,
            "   ",
        ):
            with self.subTest(value=value):
                self.assertIsNone(_detected_stars_count(value))

        path = str(self.frame)
        unique, diagnostics = deduplicate_imaging_rows(
            [
                self._row(path, detected_stars="100"),
                self._row(path, detected_stars="100.5"),
            ]
        )
        self.assertEqual(unique, [])
        self.assertEqual(diagnostics[0]["conflicting_fields"], ["detected_stars"])

        # Malformed values never raise, and identical malformed values collapse.
        unique, diagnostics = deduplicate_imaging_rows(
            [
                self._row(path, detected_stars="abc"),
                self._row(path, detected_stars="abc"),
            ]
        )
        self.assertEqual(len(unique), 1)
        self.assertEqual(diagnostics, [])

        # Missing and blank keep one empty fingerprint, as before.
        unique, diagnostics = deduplicate_imaging_rows(
            [self._row(path), self._row(path, detected_stars="")]
        )
        self.assertEqual(len(unique), 1)
        self.assertEqual(diagnostics, [])


class ImagingReaderShapeTest(unittest.TestCase):
    """Public reader return shapes stay list / (rows, dropped)."""

    def test_public_reader_shapes_unchanged(self):
        """Default reads a list; report_dropped reads a two-item tuple."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            light_dir = root / "2026-09-21" / "LIGHT"
            light_dir.mkdir(parents=True)
            image = light_dir / "frame.fits"
            image.write_text("fits")
            _write_csv(
                light_dir / "ImageMetaData.csv",
                ["ImageType", "Duration", "FilterName", "FilePath"],
                [["LIGHT", "60.0", "LP", str(image)]],
            )

            default = read_imaging_csv(root, "light")
            self.assertIsInstance(default, list)
            self.assertEqual(len(default), 1)

            reported = read_imaging_csv(root, "light", report_dropped=True)
            self.assertIsInstance(reported, tuple)
            self.assertEqual(len(reported), 2)
            rows, dropped = reported
            self.assertIsInstance(rows, list)
            self.assertIsInstance(dropped, list)
            self.assertEqual(len(rows), 1)

            detailed = _read_imaging_csv_detailed(root, "light", report_dropped=True)
            self.assertEqual(len(detailed), 3)


class RealNinaSampleTest(unittest.TestCase):
    """End-to-end fixture tests against a captured NINA ImageMetaData.csv.

    The fixture at tests/fixtures/nina-sample/2026-09-20/LIGHT/ mirrors the
    directory layout NINA writes under the configured imaging save root.
    The CSV contains 60 real exposure rows, all using absolute Windows
    paths in the FilePath column (``C:/Users/<user>/Documents/N.I.N.A/...``).

    A temporary drive mount supplies placeholder images so results never
    depend on the user's real imaging directory or the host platform.
    """

    SAMPLES_DIR = (
        Path(__file__).resolve().parent
        / "fixtures"
        / "nina-sample"
        / "2026-09-20"
        / "LIGHT"
    )

    def test_read_imaging_csv_handles_real_nina_shapes(self):
        """All 60 captured rows map into the temp mount and verify as files."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("nina_planner.imaging.sys.platform", "linux"),
            patch.dict(os.environ, {"NINA_DRIVE_MOUNT": tmp}),
        ):
            # Exercise drive mapping using real files on the host filesystem.
            # The captured absolute Windows paths must never reach real images.
            with (self.SAMPLES_DIR / "ImageMetaData.csv").open(
                encoding="utf-8-sig", newline=""
            ) as f:
                samples = list(csv.DictReader(f))
            self.assertEqual(len(samples), 60)
            for sample in samples:
                image = windows_to_local(sample["FilePath"])
                image.parent.mkdir(parents=True, exist_ok=True)
                image.touch()

            rows = read_imaging_csv(
                root=self.SAMPLES_DIR.parent.parent, image_type="light"
            )
            self.assertEqual(len(rows), 60)
            for row in rows:
                image = Path(row["file_path"])
                self.assertTrue(image.is_relative_to(Path(tmp)))
                self.assertEqual(image.suffix, ".fits")
                self.assertTrue(image.is_file())
                image.unlink()

            self.assertEqual(
                read_imaging_csv(
                    root=self.SAMPLES_DIR.parent.parent, image_type="light"
                ),
                [],
            )

    def test_resolver_transforms_real_nina_absolute_path(self):
        """The resolver rewrites a real N.I.N.A. C:/ path onto the mount."""
        # Pure paths model POSIX semantics without requiring a POSIX host.
        with (
            patch("nina_planner.imaging.sys.platform", "linux"),
            patch("nina_planner.imaging.Path", PurePosixPath),
            patch.dict(os.environ, {"NINA_DRIVE_MOUNT": "/mnt/c"}),
        ):
            self.assertEqual(
                _resolve_image_path(
                    "C:/Users/george/Documents/N.I.N.A/2026-09-20/LIGHT/"
                    "2026-09-20_21-59-36_Clear__60.00s_0000.fits"
                ),
                "/mnt/c/Users/george/Documents/N.I.N.A/2026-09-20/LIGHT/"
                "2026-09-20_21-59-36_Clear__60.00s_0000.fits",
            )


class WindowsToLocalTest(unittest.TestCase):
    """windows_to_local drive-mount mapping across platforms and env vars."""

    def setUp(self):
        """Run on a POSIX-like host with no NINA_DRIVE_MOUNT set."""
        self.enterContext(patch("nina_planner.imaging.sys.platform", "linux"))
        self.enterContext(patch("nina_planner.imaging.Path", PurePosixPath))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("NINA_DRIVE_MOUNT", None)

    def test_drive_letter_replaced(self):
        """An explicit mount replaces the drive letter of the path."""
        self.assertEqual(
            windows_to_local(r"C:\Users\me\N.I.N.A", "/mnt/c"),
            PurePosixPath("/mnt/c/Users/me/N.I.N.A"),
        )

    def test_default_mount_from_drive(self):
        """With no argument, /mnt/<drive> is derived from the drive letter."""
        self.assertEqual(
            windows_to_local(r"C:\Users\me\N.I.N.A"),
            PurePosixPath("/mnt/c/Users/me/N.I.N.A"),
        )

    def test_env_mount_when_no_arg(self):
        """NINA_DRIVE_MOUNT supplies the mount when no argument is given."""
        os.environ["NINA_DRIVE_MOUNT"] = "/mnt/windows"
        self.assertEqual(
            windows_to_local(r"C:\Users\me\N.I.N.A"),
            PurePosixPath("/mnt/windows/Users/me/N.I.N.A"),
        )

    def test_no_drive_passthrough(self):
        """A path with no drive letter passes through unchanged."""
        self.assertEqual(
            windows_to_local(r"\share\N.I.N.A", "/mnt"),
            PurePosixPath(r"\share\N.I.N.A"),
        )

    def test_windows_ignores_mount_overrides(self):
        """On win32 the original Windows path is returned, mount ignored."""
        with (
            patch("nina_planner.imaging.sys.platform", "win32"),
            patch("nina_planner.imaging.Path", PureWindowsPath),
            patch.dict(os.environ, {"NINA_DRIVE_MOUNT": "/mnt/windows"}),
        ):
            for mount in (None, "/mnt/c"):
                with self.subTest(mount=mount):
                    self.assertEqual(
                        windows_to_local(r"C:\Users\me\N.I.N.A", mount),
                        PureWindowsPath(r"C:\Users\me\N.I.N.A"),
                    )


class ImagingDefensivePathsTest(unittest.TestCase):
    """Malformed input and platform branches in imaging.py."""

    def test_resolve_image_path_returns_none_when_file_path_none(self):
        """A None file path resolves to None rather than raising."""
        from nina_planner.imaging import _resolve_image_path

        self.assertIsNone(_resolve_image_path(None))

    def test_resolve_image_path_returns_none_when_file_path_empty(self):
        """An empty file path resolves to None rather than raising."""
        from nina_planner.imaging import _resolve_image_path

        self.assertIsNone(_resolve_image_path(""))

    def test_read_imaging_csv_skips_rows_with_mismatched_image_type(self):
        """Only rows matching the requested image_type come back."""
        from nina_planner.imaging import read_imaging_csv

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            light_dir = tmp_path / "2026-09-21" / "LIGHT"
            light_dir.mkdir(parents=True)

            # CSV has LIGHT, FLAT, and DARK rows mixed.
            with open(light_dir / "ImageMetaData.csv", "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["ImageType", "Duration", "FilterName"])
                writer.writerow(["LIGHT", "60.0", "L"])
                writer.writerow(["FLAT", "5.0", "L"])
                writer.writerow(["DARK", "60.0", ""])
                writer.writerow(["LIGHT", "120.0", "R"])

            rows = read_imaging_csv(root=tmp_path, image_type="light")
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(r["frame_type"] == "LIGHT" for r in rows))

    def test_read_weather_rows_missing_file_returns_empty_dict(self):
        """A missing WeatherData.csv reads as no weather, not an error."""
        from nina_planner.imaging import read_weather_rows

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(read_weather_rows(Path(tmp)), {})

    def test_read_weather_rows_returns_snake_cased_dict_by_exposure_number(self):
        """Weather rows come back keyed by exposure number, snake_cased."""
        from nina_planner.imaging import read_weather_rows

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with open(tmp_path / "WeatherData.csv", "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(
                    ["ExposureNumber", "ExposureStartUTC", "CloudCover", "DewPoint"]
                )
                writer.writerow(["0", "2026-09-20T21:00:00Z", "15", "10.2"])
                writer.writerow(["1", "2026-09-20T21:01:00Z", "25", "10.5"])

            wx = read_weather_rows(tmp_path)
            self.assertEqual(len(wx), 2)
            self.assertIn("0", wx)
            self.assertIn("1", wx)
            self.assertEqual(wx["0"]["cloud_cover"], "15")
            self.assertEqual(wx["0"]["dew_point"], "10.2")
            self.assertEqual(wx["1"]["cloud_cover"], "25")

    def test_read_weather_rows_unreadable_file_returns_empty_dict(self):
        """An undecodable WeatherData.csv degrades to no weather, never raises."""
        from nina_planner.imaging import read_weather_rows

        # A file that exists but cannot be decoded (a truncated/renamed
        # non-UTF-8 file on a share) degrades to "no weather", never raises:
        # callers are archiving frames and must not abort on a sidecar.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "WeatherData.csv").write_bytes(b"\xff\xfe\x00\x80 junk")
            self.assertEqual(read_weather_rows(tmp_path), {})


if __name__ == "__main__":
    unittest.main()
