# Module Specification: `nina_planner/progress.py`

[⬆️ Up to Core Package](./README.md) · [⬆️ Up to Atlas Index](../../README.md) · [➡️ `completion.py`](./completion.md) · [➡️ `imaging.py`](./imaging.md) · [➡️ `plan_utils.py`](./plan_utils.md)

---

> **Snapshot note (2026-12-04).** This module spec was missing from the atlas and is
> reconstructed from the current source. Line numbers are current at that date;
> per-function ranges elsewhere in the atlas may be older.

## 1. Module Overview

- **File Path:** `.opencode/local/mcps/nina_planner/nina_planner/progress.py`
- **Line Count:** 1,366 lines (`1-1365`)
- **Architectural Layer:** Layer 3 — Domain Services (frame attribution, matching and progress accounting)
- **Purpose:** Turn `ImageMetaData.csv` rows into per-pointing, per-group acquisition counts. It owns the attribution-token grammar, the per-frame-type matching rules, calibration-window arithmetic, first-fit allocation across overlapping groups, quality filtering, and the light/calibration verdicts consumed by `load_sequence`, `audit_plans`, `archive` and `purge`.

## 2. Public Interfaces

| Interface | Signature | Anchor |
|---|---|---|
| `classify_plan_token` | `(path, plan_id, pointing_count=1, *, inventory=None, pointing_index=None) -> CalibrationSource` | `221-285` |
| `plan_token_inventory` | `(plans) -> dict[str, int]` | `179-190` |
| `light_calibration_reference` | `(plan, rows, *, inventory=None) -> LightCalibrationReference` | `517-605` |
| `frame_group_constraints` | `(image_type, group) -> tuple[str \| None, float \| None]` | `735-769` |
| `allocate_group_rows` | `(plan, rows, image_type, *, pointing_index=1, max_age_days=None, session_start=None, inventory=None, prefer=None, max_hfr=None, min_detected_stars=None, max_guiding_rms_arcsec=None, max_hfr_st_dev=None, reference_rows=None) -> list[list[dict]]` | `818-902` |
| `filter_metadata_rows` | `(plan, rows, image_type, *, pointing_index=1, max_age_days=None, now=None, inventory=None) -> list[dict]` | `1006-1090` |
| `plan_progress` | `(plan, rows, *, pointing_index=1, max_hfr=None, min_detected_stars=None, max_guiding_rms_arcsec=None, max_hfr_st_dev=None, now=None, inventory=None) -> dict[str, list[dict]]` | `1093-1268` |
| `group_verdict` | `(item) -> Literal["complete", "incomplete", "expired_with_deficit"]` | `1271-1297` |
| `progress_verdict` | `(progress) -> dict` | `1300-1324` |
| `plan_with_remaining` | `(plan, progress) -> ObservationPlan` | `1327-1365` |

## 3. Core Contracts

- **Attribution:** file attribution uses `_PLAN_TOKEN_RE` (`49-53`) plus a collision-aware inventory — **not** `ATTRIBUTION_RE`, which `sequence_state.py` uses for live target names. Accepted wrappers: `_id_`, `[id]`, `(id)`; the first token character must be alphanumeric.
- **Matching:** LIGHT = token + exact filter + duration differing from the group exposure by **strictly less than 0.05 s** + quality gates. FLAT = type + usable path + exact filter + calibration window (exposure/gain/offset/binning/temperature ignored). DARK = type + path + the same < 0.05 s exposure match + window + light-derived gain/offset/binning + **measured `CameraTemp` only** (1.0 °C default, `NINA_DARK_TEMP_TOLERANCE_C`). BIAS = type + path + window.
- **Allocation:** `allocate_group_rows` claims at most `total_count` rows per group by canonical source identity and removes them from the pool later groups see. `matched` itself is the full pre-claim match list; `plan_progress` reports `len(matched)` as `acquired_count` (a match count that may exceed the quota), while `remaining_count`/`deficit_count` use the unique claim.
- **Surplus:** lights-only, plan-true — unique matching frames beyond the **sum** of light group totals, assigned to the earliest groups with unclaimed extras. Rows a later overlapping group can still claim are not surplus.
- **Calibration window:** anchored to the earliest attributed light `ExposureStartUTC`, symmetric, default 7 days. A closed window zeroes `remaining_count` but leaves `deficit_count` positive (`expired_with_deficit`).
- **Quality:** enabled thresholds fail closed on missing, zero, non-finite or unparseable metrics; with no thresholds every attributed row counts.

## 4. Consumers

`tools/sequence.py` (`group_verdict`, `light_calibration_reference`, `plan_progress`, `plan_with_remaining`), `completion.py` (`allocate_group_rows`, `plan_progress`), `tools/plans.py` (`plan_progress`, `group_verdict`, `progress_verdict`, `is_junk_row`, `path_has_id`), `archive.py` (`filter_metadata_rows`, `plan_progress`, `progress_verdict`), `purge.py` (`_exposure_instant`, `plan_done`), and `scripts/gen_sequence.py`.

## 5. Tests

`tests/test_progress.py` (attribution, matching, dark references, quality, windows, first-fit allocation, surplus) and `tests/test_completion.py` (archive-done policy). See the test-suite reference for current counts.
