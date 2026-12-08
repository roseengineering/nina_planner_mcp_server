# Module Specification: `nina_planner/archive.py` (`nina-archive`)

[⬆️ Up to Atlas Index](../../README.md) · [⬆️ CLI Package](./README.md) · [➡️ `purge.py`](./purge.md) · [➡️ `pin_id.py`](./pin_id.md) · [🔗 `progress.py`](../core/progress-accounting.md) · [🔗 `imaging.py`](../core/imaging.md) · [🔗 `metadata.py`](../core/metadata.md) · [🔗 `plan_utils.py`](../core/plan_utils.md)

---

## 1. Module Overview

- **File Path:** `.opencode/local/mcps/nina_planner/nina_planner/archive.py`
- **Line Count:** 2,070 lines (`1-2070`)
- **Console Script Entrypoint:** `nina-archive = "nina_planner.archive:main"` (`pyproject.toml:60`)
- **Architectural Layer:** CLI Archival Engine (`nina_planner` CLI layer; also exports shared selection/completeness helpers consumed by `nina_planner/purge.py`)
- **Purpose & Module Docstring (`archive.py:1-75`):**
  Copies archive-done observation plans—attributed light frames, pooled calibration frames (`FLAT`, `DARK`, `BIAS`), diverted own-token `junk/` frames (`degenerate` and `uncredited`), per-type `ImageMetaData.csv` sidecars (with `WeatherData.csv` joined into light and junk rows), a verbatim `plan.json` copy, and a `manifest.json` (v3) receipt—into a self-contained directory `<dest>/<plan-file-stem>__<plan-id>/` outside the N.I.N.A. imaging root. Originals in the imaging root are always **copied, never moved**. Each archive folder is assembled in a hidden `.<folder>.partial` staging sibling and atomically swapped into place (using `.<folder>.replaced` when replacing an existing folder under `--force` or auto-upgrading a stale incomplete one), and an append-only receipt is written to `<dest>/archive-index.jsonl`.

### 1.1 Inbound Callers
- **CLI Entrypoint:** Invoked as `nina-archive` (`pyproject.toml:60`) or `python -m nina_planner.archive` (`archive.py:1203-1204`).
- **Internal Python Callers:**
  - `nina_planner/purge.py:96-105` imports `_MANIFEST_NAME`, `ArchiveError`, `_folder_name`, `_human_bytes`, `_inside`, `_looks_like_plan_file`, and `_select_frames`.
- **Agent Skills:** Invoked by `.agents/skills/archive-lifecycle/` (run via `uv run --project .opencode/local/mcps/nina_planner`).
- **Automated Test Suite:** `.opencode/local/mcps/nina_planner/tests/test_archive.py` (1,932 lines, 11 test classes).

### 1.2 Outbound Imports
- **Python Standard Library (`archive.py:77-88`):**
  - `from __future__ import annotations` (`77`)
  - `argparse` (`79`), `asyncio` (`80`), `csv` (`81`), `hashlib` (`82`), `json` (`83`), `shutil` (`84`), `sys` (`85`), `from datetime import UTC, datetime` (`86`), `from pathlib import Path` (`87`), `from typing import Any` (`88`)
- **Internal Package Imports (`archive.py:90-110`):**
  - `from . import config, metadata, plan_utils` (`93`)
  - `from .completion import PlanCompletion, plan_done` (`94`)
  - `from .imaging import _read_imaging_csv_detailed, canonical_file_identity, deduplicate_imaging_rows, read_weather_rows` (`95-100`)
  - `from .models.plan import ObservationPlan` (`101`)
  - `from .nina_utils import to_local_display` (`102`)
  - `from .progress import PlanTokenInventory, _calibration_source_counts, classify_plan_token, filter_metadata_rows, group_verdict, is_junk_row, plan_progress` (`103-111`)

### 1.3 Module Constants & Globals (`archive.py:101-115`)

| Constant | Line(s) | Type | Value | Purpose |
|---|---|---|---|---|
| `_ARCHIVE_TYPES` | `101` | `tuple[str, ...]` | `("LIGHT", "FLAT", "DARK", "BIAS")` | Canonical uppercase N.I.N.A. `ImageType` names iterated during selection and copy loops. |
| `_FOLDER_NAMES` | `106-112` | `dict[str, str]` | `{"LIGHT": "lights", "FLAT": "flats", "DARK": "darks", "BIAS": "biases", "JUNK": "junk"}` | Maps uppercase manifest `ImageType` to lowercase plural on-disk directory names required by Siril's case-sensitive preprocessing scripts. |
| `_INDEX_NAME` | `113` | `str` | `"archive-index.jsonl"` | Filename of the append-only JSON Lines log inside `--dest`. |
| `_MANIFEST_NAME` | `114` | `str` | `"manifest.json"` | Filename of the per-folder v3 archive manifest (also imported by `purge.py`). |
| `_PLAN_KEYS` | `115` | `tuple[str, ...]` | `("pointings", "light_frames", "plan_id")` | Top-level JSON keys checked by `_looks_like_plan_file` to distinguish broken observation plans from unrelated JSON files (e.g., OpenCode configs). |

### 1.4 CLI Flags & Arguments (`_build_parser`, `archive.py:842-917`)

| Argument / Flag | `argparse` Configuration | Default | Description |
|---|---|---|---|
| `plans` | `nargs="*"`, `metavar="PLAN.json"` | `[]` (discover all under `--project-dir`) | Explicit plan files to archive; if omitted, discovers all plans under `--project-dir` via `plan_utils.plan_files` (excluding `--dest`). |
| `--dest` | `default=".archive"` | `".archive"` (`./.archive` relative to `cwd`) | Archive destination directory (must resolve outside `--imaging-root`). |
| `--imaging-root` | `default=None` | `None` (queries N.I.N.A. site profile) | N.I.N.A. image save path override so archiving works while N.I.N.A. is offline. |
| `--project-dir` | `default=None` | `None` (`config.PROJECT_DIR`) | Project directory holding plan JSON files. |
| `--all` | `action="store_true"` | `False` | Explicit acquisition override: also archive plans that are **NOT** archive-done (missing lights or a real calibration deficit). Done plans are always archived without it; `--all` never waives copy integrity, never turns top-level `complete` true, and is recorded as `eligibility.override_applied`/`override_flag`. |
| `--force` | `action="store_true"` | `False` | Rebuild archive folders that already exist in `--dest`; does not bypass the not-done gate. |
| `--dry-run` | `action="store_true"` | `False` | Report what would be archived without creating directories or writing files. |
| `--explain-progress` | `action="store_true"` | `False` | Print natural completion and the gate decision, then every pointing/group's expected, acquired, deficit, remaining, verdict, plus the plan-level calibration groups (in-window/out-of-window/source counts) and the calibration-window report. |
| `--report-json` | `default=None`, `metavar="PATH"` | `None` (no report) | Write a machine-readable per-plan archive report atomically (`tool`, `version`, `generated_at`, `dest`, `imaging_root`, `dry_run`, `calibration_layout`, `plans[]`, `summary`). Relative paths resolve against the working directory; a write failure warns and never changes the exit code. |
| `--checksum` | `action="store_true"` | `False` | Compute and verify SHA-256 digests (`_sha256`) of every copied frame in addition to byte-size verification. |
| `--no-image-metadata` | `action="store_true"` | `False` | Skip writing per-type `ImageMetaData.csv` sidecars inside `lights/`, `flats/`, `darks/`, `biases/`, and `junk/`. |
| `--no-weather` | `dest="weather"`, `action="store_false"`, `default=True` | `args.weather = True` | Skip merging `WeatherData.csv` columns into `LIGHT` rows before selection/archival. |

### 1.5 Progress, staging, and upload semantics

- The default gate is the **archive-done** verdict, defined once in
  `nina_planner/completion.py:plan_done` (see
  [`completion.md`](../core/completion.md)) and shared with `nina-purge` and
  `tools/plans.py`:
  - Lights: every pointing's every light group has `acquired >= total`, with no
    quality thresholds passed — a quality-failing or degenerate light still
    counts for acquisition presence.
  - Calibration: every flat/dark/bias group is satisfiable from the shared
    pool (flats by exact filter,
    darks by type+exposure ±0.05 s and the
    plan's attributed light gain/offset/binning/temperature, bias by type),
    **independent of calibration age**. Calibration is plan-level: a frame is
    in-window when inside *any* pointing's ±`calibration_window_days` window
    (union of anchors), in-window frames are preferred, and out-of-window
    matching frames are claimed only to fill a deficit. Every credited frame
    is copied into its type folder, so out-of-window calibration ships to
    `darks/`/`flats/`/`biases/`, never to `junk/`. Selection also copies every
    in-window matching surplus frame, so pooled surplus beyond every group's
    `total_count` is preserved rather than stranded; out-of-window surplus is
    not copied.
  - `never_shot` is reported distinctly and is never done (`--all` cannot
    create a folder from nothing).
  Calibration rows missing a usable path or an `ExposureStartUTC` stamp never
  credit. Per-pane calibration-window diagnostics remain for mosaics but do
  not gate. Dark gain, offset, and binning match exactly; temperature uses
  measured `CameraTemp` only and the unchanged `1.0 °C` tolerance by default
  (`NINA_DARK_TEMP_TOLERANCE_C` overrides it). `CameraTargetTemp` is recorded
  but never used for matching or the setpoint warning. Missing light-reference
  fields are unconstrained, and a missing dark field fails closed when
  constrained. Camera identity is not matched.
  Flats still require FLAT type, a usable `file_path`, exact filter, and the
  applicable calibration window. Flat exposure, gain, offset, and binning remain ignored. Archive-done remains independent of
  calibration age; this matching rule does not add an age gate.
  The plan still specifies only dark exposure and count; the reference is
  derived from its attributed `LIGHT` rows in `ImageMetaData.csv`.
- Progress, selection, shipped/diverted bookkeeping, and disk classifications
  deduplicate by canonical source-file identity. Identical duplicate metadata
  keeps the first stable row; duplicates that disagree on match or attribution
  fields are excluded and diagnosed with their source path and conflicting
  fields. Such conflicts are not missing/gone records.
- Ownership-sensitive reporting uses exact supported plan tokens, with a
  deterministic inventory of project plan IDs and pointing counts, augmented
  by explicitly selected plans (including external selections). Explicit
  selection controls which plans are archived, not which plans resolve
  collisions. Project discovery excludes `--dest` and its descendants. A broad
  `_<base-id>-` prefix is not enough to claim ownership; ambiguous base/pane
  collisions are `unknown`. This does not narrow the shared calibration pool:
  a source can still match another plan's calibration group.
- `--explain-progress` shows natural completion (`complete`, `done`, `lights`,
  `calibration`, `never_shot`) separately from the local decision — `stage`,
  `skip_incomplete`, `stage_with_all_override`, `already_archived`,
  `rebuild_upgrade`, or `rebuild_with_force` — plus the window report
  (`any_open`, `expired_with_deficit`, `calibration_expired`,
  `out_of_window_credited`). It reports every mosaic pointing and lists each
  plan-level calibration group's `in_window`/`out_of_window` counts and
  `own_token_acquired`/`shared_pool_acquired`/`unknown_source_acquired`;
  per-pane calibration lines stay as `diagnostic (not a gate)`. `remaining` is
  not the completion gate.
- New manifests are version 3 and keep all v2 fields. Their additive
  `eligibility` object records `done` (an alias of top-level `complete`),
  `lights_complete`, `calibration_complete`, `never_shot`, the plan-level
  `calibration` groups, the `window` report, whether `--all` actually
  overrode a deficit (`override_applied`/`override_flag`), the
  `shared_calibration_pool` policy, and per-pointing group facts (including
  `blocks_gate`). Top-level `complete` equals `eligibility.done`; `--all` does
  not turn it true.
- `--report-json PATH` writes the per-plan report documented in
  [`completion.md`](../core/completion.md) §4.2
  (`plans[]` entries carry `outcome`, `done`, `lights_complete`,
  `calibration_complete`, `never_shot`, `calibration_expired`, `window`,
  `deficits`, folder/file/byte totals and `error`; `summary` carries the
  partitioned counts including `would_archive`/`would_upgrade` and
  `calibration_expired`). Outcomes are `archived`, `upgraded`, `would_archive`,
  `would_upgrade`, `already_archived`, `not_done`, `never_shot`, `error`;
  ignored JSON is not listed. Report writing never changes the exit code.
- Each committed new manifest adds `archive_integrity` with
  `status: "verified"`, distinct `selected_source_count`,
  `copied_source_count`, and `unverified_source_count: 0`. The counts include
  unique frame sources diverted to `junk/`; the selected and copied identity
  sets must match before commit. The archive-index record carries the same
  receipt. A dry run reports selected-source count only and never claims
  copy verification.
- Shared-pool calibration affects eligibility, not token ownership or
  destination layout: a matching dark from another target is copied into this
  plan's `darks/` folder when it satisfies the plan, and an out-of-window
  matching dark is copied too (with `eligibility.window.calibration_expired`
  true and a warning naming the credit). Dark group eligibility includes its
  light-derived match reference, recorded additively in the manifest without
  a version bump. The `archive_integrity` receipt
  distinguishes that verified copy from `manifest.complete`, which now means
  archive-done.
- A committed manifest also carries additive `archive_integrity` metadata:
  `status: "verified"`, distinct `selected_source_count` and
  `copied_source_count`, and `unverified_source_count: 0`. These counts cover
  unique canonical image sources, including files diverted to `junk/`; the
  archive is not committed if they do not agree. The `archive-index.jsonl`
  record carries the same receipt plus `done` and `calibration_expired`.
- A shared-pool or out-of-window calibration row can make a group complete
  without an own-plan token, but the selected source is still materialized in
  that plan's corresponding type folder. The CLI distinguishes selected
  distinct sources from successfully copied-and-verified sources; dry-run
  reports only the selected count and does not claim copy verification.
- `--all` is the only acquisition override: it archives plans that are NOT
  done (missing lights or a real calibration deficit). It cannot bypass
  selected-file copy failures or an empty selection. The incomplete warning
  lists the real plan-level deficits (`FLAT/DARK/BIAS group N deficit=X`,
  lights per pointing/group). `--force` only rebuilds an existing local
  folder and does not waive the not-done gate.
- A live run recovers `.replaced` before deciding whether an archive exists:
  final-only is existing; replaced-only is restored and existing; both-present
  keeps final and removes the stale sibling; neither-present is absent. Dry-run
  predicts the same states without mutation. The decision order is: not done
  and no `--all` → `skip_incomplete`; `--force` on an existing folder →
  `rebuild_with_force`; existing with `manifest.complete: true` →
  `already_archived`; not done with `--all` → `stage_with_all_override` (or
  `already_archived` when a folder exists and `--force` is absent); existing
  with `manifest.complete: false` and a now-done plan → `rebuild_upgrade`; else
  `stage`. `rebuild_upgrade` is the automatic repair of a folder left by an
  earlier `--all` run: it rebuilds atomically through the `.replaced` swap and
  appends one index record, with no `--force` needed. Dry-run leaves final,
  `.replaced`, and `archive-index.jsonl` byte-for-byte unchanged.
- Missing-at-read-time rows are classified as `disk.rejected` or `disk.gone`.
  A selected file that passes the existence probe but disappears or raises
  during copying aborts that plan, removes staging, and commits neither a
  final folder nor an index record; under `--force`, the previous archive and
  index remain intact. The legacy manifest `missing` field remains readable,
  but current successful archives do not use it to describe omitted files.
- **Calibration-layout advisory:** when the site profile is available (not
  `--imaging-root`) and any loaded plan asks for calibration, the run mirrors
  N.I.N.A.'s per-type fallback (blank `FilePatternDARK`/`BIAS`/`FLAT` uses the
  generic `FilePattern`) and classifies each type's **first path segment**.
  `inside_plan` (`$$TARGETNAME$$`), `mixed_with_lights` (the generic dated
  root), and `single_calibration_root` (an un-dated `DARK`/`FLAT`/`BIAS`/
  `CAL`/`CALIBRATION` root) print one `⚠ Calibration layout` block
  recommending `$$IMAGETYPE$$_$$DATEMINUS12$$\$$DATETIME$$_$$TARGETNAME$$_...`
  so calibration lands in `DARK_2026-12-07/`-style top-level folders outside
  `$$TARGETNAME$$`. The same object is written as `calibration_layout` in
  `--report-json` (`assessed`, `status`, `recommended`,
  `recommended_pattern`, per-type detail, `message`); it is `null` when
  `--imaging-root` bypasses the profile. The advisory is informational and
  never changes the archive gate, exit code, or the profile.
- `nina-archive` stages locally at `--dest`; it does not upload or verify the
  cloud copy. Upload and verification are separate configured commands. A
  cloud sync may include older local archives, so a cloud folder's presence
  alone does not prove that this invocation staged the plan.

Purge reads legacy v2 manifests without `archive_integrity` for compatibility.
When the field is present, it validates the receipt counts, unique source
identities, archive-relative file paths, and recorded sizes before treating the
manifest as preserved or allowing it to release a plan. An invalid receipt is
ignored with a warning, which leaves its source frames held.

### 1.6 Exit Code Contract (`archive.py:949-994`, `1183-1188`, `1194-1200`)

| Exit Code | Condition | Source |
|---:|---|---|
| `0` | No errors occurred (`not errors`) **and** at least one plan was archived (`len(archived) > 0`, or would be under `--dry-run`), upgraded (`rebuild_upgrade`), or skipped as `"already archived at ..."`. Plans legitimately `not_done`/`never_shot` do **not** by themselves turn a successful sweep into `1`. | `run` |
| `1` | Explicit plan file not found (`950`); no plan files found under `--project-dir` (`964`); `--imaging-root` resolution failed (`970`); `--dest` is inside `--imaging-root` (`979`); `read_imaging_csv` raised `FileNotFoundError` (`994`); any per-plan load, folder-name, swap-recovery, zero-frame, or copy error occurred (`errors` non-empty at `1184`); or nothing was archived/upgraded/already archived (e.g., every plan legitimately not done or never shot). | `run` |
| `2` | Invalid CLI arguments (`argparse` usage error). | `_build_parser().parse_args(argv)` |

---

## 2. Classes, Data Models & Exceptions

### `ArchiveError(Exception)` (`archive.py:118-119`)
- **Inheritance:** `builtins.Exception`
- **Docstring:** `"A plan could not be archived; the message is user-facing."`
- **Role:** Raised by:
  - `_folder_name` (`archive.py:187`) when a derived folder name is `""`, `"."`, or `".."`.
  - `_dest_child` (`archive.py:210`) when `dest / folder` resolves to `dest` or outside `dest`.
  - `_copy_file` (`archive.py:536`, `538`) on post-copy byte-size or SHA-256 mismatch.
  - `_archive_one` (`archive.py:715`, `818`) when zero selected frames could be copied (`copied == 0`) or when any unexpected `Exception` occurs during staging/commit (after cleaning up `staging`).
  - `_resolve_root_and_profile` via `metadata.resolve_cli_root_and_profile` when the imaging root cannot be resolved.
  - Also imported and caught by `nina_planner/purge.py` (`purge.py:98`, `839`).

---

## 3. Function & Method Reference

### 3.1 `_human_bytes` (`archive.py:125-131`)

1. **Purpose & Architectural Role**
   Formats an integer byte count into a human-readable binary-unit string (`B`, `KiB`, `MiB`, `GiB`, `TiB`, `PiB`) for console progress and summary messages. Imported and reused by `purge.py` (`purge.py:100`).

2. **Signature, Decorators & Inputs**
   ```python
   def _human_bytes(count: int) -> str:
   ```
   - **Decorators:** None.
   - **Parameters:** `count: int` — Non-negative byte count.

3. **Outputs & Return Semantics**
   - **Returns:** `str` — Integer-formatted string for bytes (`f"{size:.0f} B"`) or 1-decimal-place float string for larger binary units (`f"{size:.1f} KiB"`, etc.).

4. **Step-by-Step Internal Logic**
   1. **Line 126:** Converts `count` to `size = float(count)`.
   2. **Lines 127-130:** Iterates `for unit in ("B", "KiB", "MiB", "GiB", "TiB"):`. If `size < 1024 or unit == "TiB"`, returns `f"{size:.0f} {unit}"` when `unit == "B"` else `f"{size:.1f} {unit}"`; otherwise divides `size /= 1024`.
   3. **Line 131:** Unreachable fallback `return f"{size:.1f} PiB"  # pragma: no cover - unreachable` (since `unit == "TiB"` always returns on the final loop iteration).

5. **Side Effects & I/O**
   - None (pure function).

6. **Error Handling & Edge Cases**
   - `count = 0` returns `"0 B"`. Values $\ge 1024 \text{ TiB}$ return in `TiB` because of `or unit == "TiB"` on line 128.

7. **Complexity & Risk Notes**
   - $O(1)$ time and space (at most 5 loop iterations).

---

### 3.2 `_sha256` (`archive.py:134-139`)

1. **Purpose & Architectural Role**
   Computes the lowercase hexadecimal SHA-256 digest of a file on disk in 1 MiB chunks (`1 << 20` bytes), used by `_copy_file` when `--checksum` is enabled.

2. **Signature, Decorators & Inputs**
   ```python
   def _sha256(path: Path) -> str:
   ```
   - **Decorators:** None.
   - **Parameters:** `path: Path` — File to hash.

3. **Outputs & Return Semantics**
   - **Returns:** `str` — 64-character lowercase hex SHA-256 digest.

4. **Step-by-Step Internal Logic**
   1. **Line 135:** Initializes `digest = hashlib.sha256()`.
   2. **Lines 136-138:** Opens `path.open("rb") as handle:` and iterates `for chunk in iter(lambda: handle.read(1 << 20), b""):`, calling `digest.update(chunk)`.
   3. **Line 139:** Returns `digest.hexdigest()`.

5. **Side Effects & I/O**
   - **Disk Read:** Sequentially reads all bytes of `path` in 1 MiB blocks.

6. **Error Handling & Edge Cases**
   - Propagates `OSError` if `path` cannot be opened or read (caught and wrapped into `ArchiveError` by `_archive_one` at `archive.py:816-818`).

7. **Complexity & Risk Notes**
   - $O(B)$ time where $B$ is file size in bytes; $O(1)$ memory (1 MiB read buffer).

---

### 3.3 `_inside` (`archive.py:142-147`)

1. **Purpose & Architectural Role**
   Tests whether `child` resolves inside (or equal to) `parent` after symlink/relative-path resolution. Used to prevent `--dest` from being placed inside `--imaging-root`, to filter out archived `plan.json` copies inside `--dest` during plan discovery, and inside `_dest_child`. Also imported by `purge.py` (`purge.py:101`).

2. **Signature, Decorators & Inputs**
   ```python
   def _inside(child: Path, parent: Path) -> bool:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `child: Path` — Candidate inner path.
     - `parent: Path` — Candidate outer container path.

3. **Outputs & Return Semantics**
   - **Returns:** `bool` — `True` if `child.resolve()` is equal to or a descendant of `parent.resolve()`; `False` otherwise.

4. **Step-by-Step Internal Logic**
   1. **Lines 143-146:** Calls `child.resolve().relative_to(parent.resolve())` inside a `try` block; catches `ValueError` and returns `False`.
   2. **Line 147:** Returns `True`.

5. **Side Effects & I/O**
   - Calls `Path.resolve()`, which queries the OS filesystem for symlinks along existing path prefixes.

6. **Error Handling & Edge Cases**
   - Note that `p.relative_to(p)` succeeds (returns `Path(".")`), so `_inside(dest, dest)` returns `True`. Callers that require strict child containment (such as `_dest_child`, `archive.py:209`) explicitly also check `child.resolve() == dest.resolve()`.

7. **Complexity & Risk Notes**
   - $O(D)$ in path depth $D$.

---

### 3.4 `_looks_like_plan_file` (`archive.py:150-163`)

1. **Purpose & Architectural Role**
   Heuristic predicate that inspects a JSON file on disk to determine whether it has observation-plan structure (contains at least one key from `_PLAN_KEYS = ("pointings", "light_frames", "plan_id")`). Used when `load_plan` fails in discovery mode so broken plans are reported as errors while unrelated project JSON files (e.g., `opencode.json`) are silently ignored. Also imported by `purge.py` (`purge.py:102`).

2. **Signature, Decorators & Inputs**
   ```python
   def _looks_like_plan_file(path: Path) -> bool:
   ```
   - **Decorators:** None.
   - **Parameters:** `path: Path` — Path to the JSON file that failed `load_plan`.

3. **Outputs & Return Semantics**
   - **Returns:** `bool` — `True` if `path` parses as a JSON object (`dict`) containing at least one of `"pointings"`, `"light_frames"`, or `"plan_id"`; `False` if unreadable, invalid JSON, not a `dict`, or lacking all three keys.

4. **Step-by-Step Internal Logic**
   1. **Lines 159-162:** Reads and parses `data = json.loads(path.read_text(encoding="utf-8"))`; on `(OSError, ValueError)` returns `False`.
   2. **Line 163:** Returns `isinstance(data, dict) and any(key in data for key in _PLAN_KEYS)`.

5. **Side Effects & I/O**
   - **Disk Read:** Reads `path` into memory as UTF-8 text.

6. **Error Handling & Edge Cases**
   - Unparseable JSON files return `False` (matching `tools/plans.py:_probe_plan_id`); if the user named the file explicitly on the CLI, `run` checks `if explicit or _looks_like_plan_file(plan_file):` (`archive.py:1010`) so explicit non-JSON or malformed files are always reported as errors.

7. **Complexity & Risk Notes**
   - $O(S)$ where $S$ is the size of `path`.

---

### 3.5 `_folder_name` (`archive.py:166-194`)

1. **Purpose & Architectural Role**
   Computes the deterministic, greppable archive directory name (`<sanitized-plan-stem>__<sanitized-plan-id>`, or `<sanitized-plan-stem>` if the stem already contains `plan_id`) and guards against dangerous directory traversal components (`""`, `"."`, `".."`). Also imported by `purge.py` (`purge.py:99`).

2. **Signature, Decorators & Inputs**
   ```python
   def _folder_name(plan_file: Path, plan: ObservationPlan) -> str:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `plan_file: Path` — Path to the plan JSON file (only `plan_file.stem` and `plan_file.name` are used).
     - `plan: ObservationPlan` — Loaded plan model.

3. **Outputs & Return Semantics**
   - **Returns:** `str` — Safe single-component directory name.
   - **Raises:** `ArchiveError` (`archive.py:187-193`) if the resulting `name` is in `("", ".", "..")`.

4. **Step-by-Step Internal Logic**
   1. **Line 177:** Sanitizes the filename stem via `stem = plan_utils.sanitize_filename(plan_file.stem)`.
   2. **Line 178:** Retrieves the base plan ID via `plan_id = plan._base_plan_id()`.
   3. **Lines 179-184:**
      - If `plan_id and plan_id in stem`: sets `name = stem` (avoids duplicating the ID if the filename already embeds it).
      - Else if `plan_id`: sets `name = f"{stem}__{plan_utils.sanitize_filename(plan_id)}"`.
      - Else: sets `name = stem`.
   4. **Lines 185-193:** Checks `if name in ("", ".", ".."):`. Because `ObservationPlan`'s `_PLAN_ID_ALLOWED` charset permits `.` and `sanitize_filename` only strips path separators (so a plan file named `..json` with `plan_id="."` produces `name="."`), this check refuses `""`, `"."`, and `".."` by raising `ArchiveError` with remediation instructions (`nina-pin-id` or rename).
   5. **Line 194:** Returns `name`.

5. **Side Effects & I/O**
   - None (pure string/model computation).

6. **Error Handling & Edge Cases**
   - Prevents catastrophic `shutil.rmtree(dest)` under `--force` when `dest / "." == dest` or `dest / ".." == dest.parent`.

7. **Complexity & Risk Notes**
   - $O(S)$ if `_base_plan_id()` hashes the plan model, else $O(1)$.

---

### 3.6 `_dest_child` (`archive.py:197-215`)

1. **Purpose & Architectural Role**
   Second, belt-and-braces containment guard directly in front of `_archive_one`'s staging/commit path joins: computes `dest / folder` and verifies that the resolved path is strictly inside `dest` (neither equal to `dest` nor outside `dest`).

2. **Signature, Decorators & Inputs**
   ```python
   def _dest_child(dest: Path, folder: str) -> Path:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `dest: Path` — Archive root directory.
     - `folder: str` — Candidate child directory name.

3. **Outputs & Return Semantics**
   - **Returns:** `Path` — `dest / folder`.
   - **Raises:** `ArchiveError` (`archive.py:210-214`) if `(dest / folder).resolve() == dest.resolve()` or `not _inside(child, dest)`.

4. **Step-by-Step Internal Logic**
   1. **Line 208:** Computes `child = dest / folder`.
   2. **Lines 209-214:** If `child.resolve() == dest.resolve() or not _inside(child, dest):`, raises `ArchiveError` stating that `folder` resolves outside or onto `dest`.
   3. **Line 215:** Returns `child`.

5. **Side Effects & I/O**
   - Calls `Path.resolve()` on `child` and `dest`.

6. **Error Handling & Edge Cases**
   - Protects the commit step in `_archive_one` even if `_archive_one` were called directly bypassing `_folder_name`.

7. **Complexity & Risk Notes**
   - $O(D)$ path resolution.

---

### 3.7 `_recover_replaced` (`archive.py:218-238`)

1. **Purpose & Architectural Role**
   Crash-recovery helper for the atomic `--force` swap protocol. Under `--force`, `_archive_one` renames the existing `final` (`<dest>/<folder>`) to `.<folder>.replaced` before renaming `.<folder>.partial` to `final`, then deletes `.<folder>.replaced`. If a prior run was killed between those steps, `_recover_replaced` reconciles `.<folder>.replaced` before the next skip or commit check.

2. **Signature, Decorators & Inputs**
   ```python
   def _recover_replaced(final: Path) -> None:
   ```
   - **Decorators:** None.
   - **Parameters:** `final: Path` — Target archive folder path (`<dest>/<folder>`).

3. **Outputs & Return Semantics**
   - **Returns:** `None`.

4. **Step-by-Step Internal Logic**
   1. **Line 232:** Computes sibling path `previous = final.with_name(f".{final.name}.replaced")`.
   2. **Lines 233-234:** If `not previous.exists():`, returns `None` immediately (common fast path).
   3. **Lines 235-236:** If `final.exists():` (both `.replaced` and `final` exist, meaning the new archive rename succeeded on the prior run and only cleanup was interrupted), deletes the stale backup via `shutil.rmtree(previous, ignore_errors=True)`.
   4. **Lines 237-238:** Else (`final` does not exist, meaning `.replaced` is the only surviving copy of the previous archive), restores it via `previous.rename(final)`.

5. **Side Effects & I/O**
   - **Filesystem Mutation:** Either deletes `.<folder>.replaced` (`shutil.rmtree`) or renames `.<folder>.replaced` back to `<folder>` (`Path.rename`).

6. **Error Handling & Edge Cases**
   - Called in `run` before a live destination decision and in `_archive_one` immediately before commit. Dry-run never calls it: it treats either existing sibling as an existing archive and makes no filesystem change. Thus final-only, replaced-only, and both-present all resolve as existing for preview; normal recovery restores the replaced-only case and cleans the stale sibling in the both-present case.
   - In `run` (`archive.py:1110-1114`), any `OSError` from `previous.rename(final)` is caught and recorded as a per-plan error.

7. **Complexity & Risk Notes**
   - $O(1)$ rename when restoring; $O(F)$ unlink when removing a stale `.replaced` tree of $F$ files.

---

### 3.8 `_merge_weather` (`archive.py:241-272`)

1. **Purpose & Architectural Role**
   Enriches `LIGHT` metadata rows with ambient weather telemetry from sibling `WeatherData.csv` files (via `imaging.read_weather_rows`). Caches weather maps per parent directory so `ExposureNumber` resets across different date/target folders never cross-attach weather rows, and preserves existing image-metadata keys (`exposure_number`, `exposure_start`, `exposure_start_utc`).

2. **Signature, Decorators & Inputs**
   ```python
   def _merge_weather(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
   ```
   - **Decorators:** None.
   - **Parameters:** `rows: list[dict[str, Any]]` — List of `LIGHT` metadata row dicts returned by `read_imaging_csv`.

3. **Outputs & Return Semantics**
   - **Returns:** `list[dict[str, Any]]` — New list of row dicts (returns `rows` unchanged if `rows` is empty; individual rows without a `file_path` or without a matching `exposure_number` in `WeatherData.csv` are appended unmodified, while matched rows are shallow-copied with missing weather keys added).

4. **Step-by-Step Internal Logic**
   1. **Lines 249-250:** If `not rows:`, returns `rows`.
   2. **Lines 251-252:** Initializes per-folder cache `cache: dict[Path, dict[str, dict[str, Any]]] = {}` and output list `merged: list[dict[str, Any]] = []`.
   3. **Lines 253-257:** Iterates `for row in rows:`. Extracts `file_path_str = str(row.get("file_path") or "")`. If empty, appends `row` to `merged` and continues.
   4. **Lines 258-261:** Computes `parent_dir = Path(file_path_str).parent`. On cache miss (`parent_dir not in cache`), populates `cache[parent_dir] = read_weather_rows(parent_dir)`. Looks up `weather_map = cache[parent_dir]`.
   5. **Lines 262-266:** Extracts `exp_nr = str(row.get("exposure_number", "")).strip()` and looks up `wx = weather_map.get(exp_nr)`. If `not wx:`, appends `row` unchanged and continues.
   6. **Lines 267-271:** Creates `out = dict(row)`, copies every `(k, v)` from `wx.items()` where `k not in out` (so image-metadata identity columns win over weather columns), and appends `out` to `merged`.
   7. **Line 272:** Returns `merged`.

5. **Side Effects & I/O**
   - **Disk Read:** Calls `read_weather_rows(parent_dir)` once per unique parent directory of `rows`.

6. **Error Handling & Edge Cases**
   - Missing or malformed `WeatherData.csv` files are handled gracefully inside `read_weather_rows` (which returns `{}`), so `_merge_weather` never aborts an archive on missing weather data.
   - Because `run` calls `_merge_weather` before `_select_frames` and `_divert_frames` (`archive.py:987-991`), `LIGHT` rows diverted to `junk/` also retain their merged weather columns in `junk/ImageMetaData.csv`.

7. **Complexity & Risk Notes**
   - $O(R \cdot K + D \cdot W)$ where $R$ is the number of light rows, $K$ is the number of weather columns, $D$ is the number of unique parent folders, and $W$ is the number of weather CSV rows per folder.

---

### 3.9 `_write_image_metadata_csv` (`archive.py:275-300`)

1. **Purpose & Architectural Role**
   Writes a self-contained `ImageMetaData.csv` sidecar into an archive subdirectory (`lights/`, `flats/`, `darks/`, `biases/`, or `junk/`) containing only the rows whose files actually shipped, augmented with an `archive_path` column (`<type_dir>/<filename>`) so offline tools can join `ImageMetaData.csv` with `manifest.json` without re-deriving filenames.

2. **Signature, Decorators & Inputs**
   ```python
   def _write_image_metadata_csv(
       path: Path, rows: list[dict[str, Any]], rel_paths: dict[str, str]
   ) -> None:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `path: Path` — Destination CSV file path (e.g., `staging / "lights" / "ImageMetaData.csv"`).
     - `rows: list[dict[str, Any]]` — Shipped metadata row dicts (snake_case keys; for `junk/`, also includes `"junk_reason"`).
     - `rel_paths: dict[str, str]` — Mapping from original absolute `str(row["file_path"])` to archive-relative path (`"lights/<name>"`).

3. **Outputs & Return Semantics**
   - **Returns:** `None`.

4. **Step-by-Step Internal Logic**
   1. **Lines 285-286:** If `not rows:`, returns immediately without creating an empty CSV file.
   2. **Lines 287-293:** Collects `fieldnames: list[str] = []` in insertion order across all `row` dicts in `rows` (preserving heterogeneous columns such as weather columns present only on some rows), then appends `"archive_path"` if not already in `fieldnames`.
   3. **Lines 294-300:** Opens `path.open("w", encoding="utf-8", newline="")`, creates `csv.DictWriter(handle, fieldnames=fieldnames, restval="")`, calls `writer.writeheader()`, and writes each row copy with `out["archive_path"] = rel_paths.get(str(row.get("file_path")), "")`.

5. **Side Effects & I/O**
   - **Disk Write:** Creates and writes `path` (parent directory was already created by `_copy_file` when copying the kept frames).

6. **Error Handling & Edge Cases**
   - Only called when `write_metadata and kept_rows` (`archive.py:659`) or `write_metadata and sidecar_rows` (`archive.py:704`), so `path.parent` is guaranteed to exist on disk.

7. **Complexity & Risk Notes**
   - $O(R \cdot C)$ where $R = \text{len}(\text{rows})$ and $C = \text{len}(\text{fieldnames})$.

---

### 3.10 `_progress_facts` (removed)

`_progress_facts` was a thin compatibility wrapper around
`completion.plan_done` and had no remaining callers (`nina-purge` now calls
`plan_done` directly). It was deleted; `completion.plan_done` is the
authoritative predicate for both archiving and purging.

---

### 3.11 `_select_frames` (`archive.py:623-699`)

1. **Purpose & Architectural Role**
   Chooses, per frame type, the metadata rows this plan ships into its type folders. Lights are selected on the plan token **alone** — every attributed frame of every pointing, any filter/exposure, surplus included — so the selection is a deliberate superset of the per-group credit `get_plan_progress` reports. Calibration is the union of the rows `completion.plan_done` credits (age-independent, possibly out-of-window) and every row `filter_metadata_rows` matches inside the calibration window of any pointing, so in-window pool surplus beyond every group's `total_count` is preserved rather than stranded. Out-of-window surplus is not copied. Also shared with `nina-purge` (it imports this function to compute claims verbatim).

2. **Signature, Decorators & Inputs**
   ```python
   def _select_frames(
       plan: ObservationPlan,
       rows: list[dict[str, Any]],
       now: datetime,
       *,
       report: PlanCompletion | None = None,
   ) -> dict[str, list[dict[str, Any]]]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `plan: ObservationPlan` — Plan being archived.
     - `rows: list[dict[str, Any]]` — All live rows from the detailed imaging reader.
     - `now: datetime` — Reference clock for the calibration-window pass.
     - `report: PlanCompletion | None` — A completion report already computed for this plan; recomputed with `plan_done` when omitted. The token inventory comes from the `_TOKEN_INVENTORY` context variable.

3. **Outputs & Return Semantics**
   - **Returns:** `dict[str, list[dict[str, Any]]]` keyed by lowercase `light`/`flat`/`dark`/`bias`, each a path-sorted list deduped by `canonical_file_identity`.
   - **Never-shot plans:** no LIGHT row carries any pane token, so no calibration is selected — its `report.never_shot` flag skips the FLAT/DARK/BIAS pass. Crediting pool frames there would let `--all` stage a calibration-only folder and let `nina-purge` read pool frames as its claim. The token-only LIGHT pass still runs for every plan: a plan whose captured lights match no configured group was shot, so `--all` must still archive those frames. A truly frameless plan therefore ends with zero selected rows and the caller's `no frames on disk match this plan` refusal.

4. **Step-by-Step Internal Logic**
   1. Deduplicate `rows` once (`deduplicate_imaging_rows`) and read the token inventory from `_TOKEN_INVENTORY`.
   2. `add(image_type, row)` records each row under `canonical_file_identity(row["file_path"])`, ignoring pathless rows; the dict key is the canonical identity, so a repeated row cannot ship twice.
   3. For every pointing index `1..len(plan.pointings)`, add every row from `filter_metadata_rows(plan, rows, "LIGHT", pointing_index=index)`.
   4. When `not report.never_shot`, for each of `flat`/`dark`/`bias`: add `report.credited[image_type]`, then add every row from `filter_metadata_rows(..., max_age_days=plan.calibration_window_days, now=now)` for each pointing.
   5. Return every bucket sorted by `str(row["file_path"])`.

5. **Side Effects & I/O**
   - None (pure; reads the context variable and the in-memory rows only).

6. **Error Handling & Edge Cases**
   - Rows without a usable `file_path` are dropped: they can never be copied and never reach `junk/`.
   - A calibration row outside every window is still selected when credited; age is not a selection gate.
   - Degenerate frames are selected here and removed by `_without_degenerate`, so they can be diverted to `junk/` instead of shipping into a type folder.

7. **Complexity & Risk Notes**
   - $O(P \cdot R)$ over pointings $P$ and rows $R$ (each `filter_metadata_rows` pass deduplicates internally).

---

### 3.12 `_without_degenerate` (`archive.py:700-716`)

1. **Purpose & Architectural Role**
   Filters out degenerate captures (`progress.is_junk_row(plan, row, image_type)`) from the dictionary returned by `_select_frames` so degenerate light captures (e.g., 0.00003s Smart Exposure frames carrying the plan's token) never ship into `lights/` where a stacking pipeline would ingest them, allowing `_divert_frames` to route them into `junk/` instead.

2. **Signature, Decorators & Inputs**
   ```python
   def _without_degenerate(
       plan: ObservationPlan, selected: dict[str, list[dict[str, Any]]]
   ) -> dict[str, list[dict[str, Any]]]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `plan: ObservationPlan` — Plan being evaluated.
     - `selected: dict[str, list[dict[str, Any]]]` — Per-type selected rows from `_select_frames`.

3. **Outputs & Return Semantics**
   - **Returns:** `dict[str, list[dict[str, Any]]]` — Same structure as `selected`, with rows satisfying `is_junk_row(plan, row, image_type)` removed.

4. **Step-by-Step Internal Logic**
   1. **Lines 400-403:** Returns a dictionary comprehension `{image_type: [row for row in frames if not is_junk_row(plan, row, image_type)] for image_type, frames in selected.items()}`.

5. **Side Effects & I/O**
   - None (pure function).

6. **Error Handling & Edge Cases**
   - For calibration (`flat`, `dark`, `bias`), `_select_frames` already requires exposure matching within $\pm 0.05\text{ s}$ for darks (`progress._exposure_matches`), so degenerate darks were already excluded from `selected`; `_without_degenerate` specifically catches degenerate `light` frames selected on token alone.

7. **Complexity & Risk Notes**
   - $O(S)$ over selected frames $S$.

---

### 3.13 `_divert_frames` (`archive.py:406-441`)

1. **Purpose & Architectural Role**
   Identifies all live CSV rows classified as **owned** by `plan`'s exact base or valid pane token that **no loaded plan** ships into a type folder (canonical identity absent from `shipped`), pairing each with its diversion reason (`"degenerate"` or `"uncredited"`) for archival into `<dest>/<folder>/junk/`.

2. **Signature, Decorators & Inputs**
   ```python
    def _divert_frames(
        plan: ObservationPlan,
        rows: list[dict[str, Any]],
        shipped: set[str],
        *,
        inventory: PlanTokenInventory | None = None,
    ) -> list[tuple[dict[str, Any], str]]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `plan: ObservationPlan` — Target plan.
     - `rows: list[dict[str, Any]]` — All live rows from the detailed imaging reader.
     - `shipped: set[str]` — Union of canonical source-file identities selected into type folders across **every** loaded plan in Pass 2.
     - `inventory: PlanTokenInventory | None` — Loaded plan-ID/pointing-count inventory for exact ownership classification.

3. **Outputs & Return Semantics**
   - **Returns:** `list[tuple[dict[str, Any], str]]` — List of `(row, reason)` tuples sorted by `str(row.get("file_path"))`, where `reason` is `"degenerate"` if `is_junk_row(plan, row, image_type)` is `True`, else `"uncredited"`.

4. **Step-by-Step Internal Logic**
   1. **Lines 429-430:** Extracts `base_id = plan._base_plan_id()` and initializes `diverted: list[tuple[dict[str, Any], str]] = []`.
   2. **Lines 603-621:** Deduplicates the rows and iterates over each usable source:
      - Reads `path = str(row.get("file_path") or "")`.
      - Derives canonical identity and skips if absent or already in `shipped`.
      - Calls `classify_plan_token(path, plan_id, pointing_count, inventory=...)`; only `own_token` is diverted. Malformed, out-of-range, or ambiguous tokens are not claimed.
      - Reads `image_type = str(row.get("image_type") or "").upper()`.
      - Sets `reason = "degenerate" if is_junk_row(plan, row, image_type) else "uncredited"`.
      - Appends `(row, reason)` to `diverted`.
   3. **Lines 440-441:** Sorts `diverted` by `str(pair[0].get("file_path"))` and returns it.

5. **Side Effects & I/O**
   - None (pure function).

6. **Error Handling & Edge Cases**
   - **Pooled Calibration Protection:** Because `shipped` is the union of canonical selections across **all** loaded plans (including incomplete ones), an own-token calibration frame that falls outside this plan's window but inside another plan's window is in `shipped` and is **not** diverted to `junk/` here; instead, `disk_report` lists it under `disk.not_selected`. Exact ownership diagnostics do not gate whether a frame matches the shared calibration pool.

7. **Complexity & Risk Notes**
   - $O(R + J \log J)$ where $R = \text{len}(\text{rows})$ and $J = \text{len}(\text{diverted})$.

---

### 3.14 `disk_report` (`archive.py:444-525`)

1. **Purpose & Architectural Role**
   Public helper that builds the `manifest.json` `"disk"` section (`rejected`, `gone`, `not_selected`, `junk`) from CSV records and targeted `Path.is_file()` existence probes on `BAD_<name>` twins—never performing an unguided filesystem directory walk. Canonical identities prevent duplicate/alias rows from appearing more than once, and exact inventory-aware token classification scopes `not_selected` and `junk`.

2. **Signature, Decorators & Inputs**
   ```python
    def disk_report(
        plan: ObservationPlan,
        rows: list[dict[str, Any]],
        dropped: list[dict[str, Any]],
        selected: dict[str, list[dict[str, Any]]],
        divert: list[tuple[dict[str, Any], str]],
        *,
        inventory: PlanTokenInventory | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `plan: ObservationPlan` — Plan being archived.
     - `rows: list[dict[str, Any]]` — Live CSV rows for this plan's imaging root.
     - `dropped: list[dict[str, Any]]` — Rows dropped because their recorded `file_path` no longer existed on disk at metadata-read time (classified into `rejected` when a `BAD_<name>` twin exists, or `gone` otherwise). Metadata conflicts are returned as diagnostics, not dropped rows.
     - `selected: dict[str, list[dict[str, Any]]]` — Non-degenerate frames selected for this plan's type folders.
     - `divert: list[tuple[dict[str, Any], str]]` — Frames diverted to `junk/` by `_divert_frames`.
     - `inventory: PlanTokenInventory | None` — Loaded plan-ID/pointing-count inventory used to classify exact token ownership.

3. **Outputs & Return Semantics**
   - **Returns:** `dict[str, list[dict[str, Any]]]` with four exact keys:
     - `"rejected"`: `[{"type": <UPPER>, "source": <path>, "found": "BAD_<name>"}, ...]`
     - `"gone"`: `[{"type": <UPPER>, "source": <path>}, ...]`
     - `"not_selected"`: `[{"type": <UPPER>, "source": <path>}, ...]`
     - `"junk"`: `[{"type": <UPPER>, "source": <path>, "reason": "degenerate" | "uncredited"}, ...]`

4. **Step-by-Step Internal Logic**
   1. Builds `selected_paths` from canonical identities across all lists in `selected.values()`.
   2. **Lines 483-496:** Initializes `rejected = []` and `gone = []`. Iterates `for row in dropped:`:
      - Builds `entry = {"type": str(row.get("image_type") or "").upper(), "source": path}`.
      - Computes `twin = Path(path).with_name(f"BAD_{Path(path).name}") if path else None`.
      - If `twin is not None and twin.is_file():`, sets `entry["found"] = twin.name` and appends `entry` to `rejected`; otherwise appends `entry` to `gone`.
   3. Builds `divert_paths` from canonical identities and deduplicates live rows:
      - Skips identities already selected or diverted.
      - Uses `classify_plan_token(..., inventory=...) == "own_token"` before
        appending one source entry to `not_selected`.
   4. **Lines 512-519:** Builds `junk` list from `divert`, mapping each `(row, reason)` to `{"type": str(row.get("image_type") or "").upper(), "source": str(row.get("file_path") or ""), "reason": reason}`.
   5. **Lines 520-525:** Returns `{"rejected": rejected, "gone": gone, "not_selected": not_selected, "junk": junk}`.

   ```mermaid
   flowchart TD
       subgraph DroppedRows["1. Classify Dropped CSV Rows (lines 485-496)"]
           D0["For each row in dropped"] --> D1["path = str(row.get('file_path') or '')<br/>twin = Path(path).with_name(f'BAD_{Path(path).name}')"]
           D1 --> D2{"twin is not None<br/>and twin.is_file()?"}
           D2 -->|Yes| D3["entry['found'] = twin.name<br/>Append to rejected[]"]
           D2 -->|No| D4["Append to gone[]"]
       end

       subgraph LiveRows["2. Classify Live CSV Rows (lines 498-519)"]
           L0["For each canonical row in rows"] --> L1{"identity empty OR<br/>identity in selected_paths OR<br/>identity in divert_paths?"}
           L1 -->|Yes| L2["Skip (already accounted for in<br/>type folders or junk/)"]
           L1 -->|No| L3{"classify_plan_token(...)=own_token?"}
           L3 -->|Yes| L4["Append to not_selected[]<br/>(own-token row shipped by another plan)"]
           L3 -->|No| L5["Ignore (belongs to another plan)"]
           J0["For each (row, reason) in divert"] --> J1["Append {type, source, reason} to junk[]"]
       end

       D3 & D4 & L4 & J1 --> OUT["Return {'rejected', 'gone', 'not_selected', 'junk'}"]
   ```

5. **Side Effects & I/O**
   - **Filesystem Stat:** Calls `twin.is_file()` once per row in `dropped`.

6. **Error Handling & Edge Cases**
   - `dropped` comes from `_read_imaging_csv_detailed(root=imaging_root, image_type=None, report_dropped=True)` across the imaging root, so `rejected` and `gone` reflect rows absent at metadata-read time. Conflicted identities are diagnosed separately.

7. **Complexity & Risk Notes**
   - $O(|dropped| + |rows| + |divert|)$ time.

---

### 3.15 `_copy_file` (`archive.py:531-539`)

1. **Purpose & Architectural Role**
   Low-level verified file copy helper: ensures the destination parent directory exists, copies `src` to `dst` preserving metadata (`shutil.copy2`), verifies that byte sizes match, optionally verifies SHA-256 digests (`checksum=True`), and returns the copied byte size.

2. **Signature, Decorators & Inputs**
   ```python
   def _copy_file(src: Path, dst: Path, *, checksum: bool) -> int:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `src: Path` — Source file path.
     - `dst: Path` — Destination file path inside the staging folder.
     - `checksum: bool` (keyword-only) — When `True`, verifies `_sha256(src) == _sha256(dst)`.

3. **Outputs & Return Semantics**
   - **Returns:** `int` — Size of the copied file in bytes (`src.stat().st_size`).
   - **Raises:** `ArchiveError` on size mismatch (`archive.py:536`) or SHA-256 mismatch (`archive.py:538`).

4. **Step-by-Step Internal Logic**
   1. **Line 532:** Ensures parent directory exists via `dst.parent.mkdir(parents=True, exist_ok=True)`.
   2. **Line 533:** Copies file data and stat metadata via `shutil.copy2(src, dst)`.
   3. **Lines 534-536:** Reads `src_size = src.stat().st_size`; if `dst.stat().st_size != src_size`, raises `ArchiveError(f"size mismatch after copy: {src} -> {dst}")`.
   4. **Lines 537-538:** If `checksum and _sha256(src) != _sha256(dst):`, raises `ArchiveError(f"checksum mismatch after copy: {src} -> {dst}")`.
   5. **Line 539:** Returns `src_size`.

5. **Side Effects & I/O**
   - Creates `dst.parent` if absent, writes `dst`, stats `src` and `dst`, and (if `checksum=True`) reads both files completely for SHA-256 hashing.

6. **Error Handling & Edge Cases**
   - Any `OSError` (e.g., `ENOSPC` disk full or `PermissionError`) propagates to `_archive_one`, which cleans up `staging` and converts it into `ArchiveError` (`archive.py:811-818`).

7. **Complexity & Risk Notes**
   - $O(B)$ I/O where $B$ is file size ($1\times$ read + $1\times$ write without `--checksum`; $3\times$ read + $1\times$ write with `--checksum`).

---

### 3.16 `_archive_one` (`archive.py:542-836`)

1. **Purpose & Architectural Role**
   Core transactional builder for a single observation plan's archive directory. Assembles `<dest>/.<folder>.partial` containing the four type folders (`lights/`, `flats/`, `darks/`, `biases/`), optional `junk/` folder, per-folder `ImageMetaData.csv` sidecars, verbatim `plan.json`, and `manifest.json` (v3); atomically swaps the staging directory into `<dest>/<folder>` (using `.<folder>.replaced` if `<dest>/<folder>` already exists); and appends a summary record to `<dest>/archive-index.jsonl`. The receipt keeps archive-done eligibility (`complete` == `eligibility.done`) separate from verified source-copy integrity (`archive_integrity`).

2. **Signature, Decorators & Inputs**
   ```python
   def _archive_one(
       plan_file: Path,
       plan: ObservationPlan,
       selected: dict[str, list[dict[str, Any]]],
       *,
       dest: Path,
       complete: bool,
       counts: dict[str, dict[str, int]],
       disk: dict[str, list[dict[str, Any]]],
       divert: list[tuple[dict[str, Any], str]],
       imaging_root: Path,
       write_metadata: bool,
       checksum: bool,
       eligibility: dict[str, Any] | None = None,
       metadata_conflicts: list[dict[str, Any]] | None = None,
   ) -> dict[str, Any]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `plan_file: Path` — Path to source plan JSON file.
     - `plan: ObservationPlan` — Loaded observation plan model.
     - `selected: dict[str, list[dict[str, Any]]]` — Selected non-degenerate rows per lowercase type (`light`, `flat`, `dark`, `bias`).
     - `dest: Path` (keyword-only) — Archive destination root directory.
     - `complete: bool` (keyword-only) — Completeness verdict from `completion.plan_done`.
     - `counts: dict[str, dict[str, int]]` (keyword-only) — Per-type `{"expected": int, "acquired": int}` dict (mutated in-place at line 723 to add `"archived"`).
     - `disk: dict[str, list[dict[str, Any]]]` (keyword-only) — Output of `disk_report`.
     - `divert: list[tuple[dict[str, Any], str]]` (keyword-only) — Output of `_divert_frames`.
      - `imaging_root: Path` (keyword-only) — Resolved N.I.N.A. imaging root.
      - `write_metadata: bool` (keyword-only) — Whether to write `ImageMetaData.csv` sidecars (`not args.no_image_metadata`).
      - `checksum: bool` (keyword-only) — Whether to verify SHA-256 hashes after copying (`args.checksum`).
      - `eligibility: dict[str, Any] | None` — Per-pointing facts used for manifest eligibility and deficit-based warning text.
      - `metadata_conflicts: list[dict[str, Any]] | None` — Detailed-reader diagnostics to report in manifest warnings.
    - **Inner Helper (`copy_one`, `archive.py:592-626`):**
      ```python
      def copy_one(
         row: dict[str, Any],
         *,
         type_name: str,
         type_dir: Path,
         rel_map: dict[str, str],
         used_names: set[str],
     ) -> tuple[Path, str, int] | None:
      ```
      - Checks `src = Path(str(row.get("file_path") or ""))`. If `not src.is_file()`, records `{"type": type_name, "source": str(src)}` in `missing` and returns `None` (`609-612`).
      - Resolves the canonical source identity and skips it if that identity has already been copied into this plan folder. This enforces at-most-once materialization even when one shared source could match multiple groups.
      - Deduplicates colliding filenames from different date folders (`if name in used_names:`) by partitioning on `".fits"` and inserting `f"{stem}_dup{len(used_names)}{dot}{ext}"` (or `f"{name}_{len(used_names)}"` if `".fits"` is absent), then adds `name` to `used_names` (`613-622`).
       - Calls `size = _copy_file(src, type_dir / name, checksum=checksum)`. Any exception is wrapped in a source-naming `ArchiveError`; staging is removed and no commit/index append occurs. The old final archive is untouched because replacement begins only after all copying and manifest assembly.

   **Identity helper (`_archive_source_identities`, `archive.py:743-760`):**
   Builds the set of distinct canonical source identities across the selected
   type rows and diverted `junk/` rows. `_archive_one` compares this set to the
   identities actually copied; duplicate aliases are copied once, and any
   missing or unexpected identity prevents commit.

3. **Outputs & Return Semantics**
    - **Returns:** `dict[str, Any]` — The summary record appended to `<dest>/archive-index.jsonl`, including an `archive_integrity` receipt for distinct selected/copied sources.
   - **Raises:** `ArchiveError` if `_folder_name` or `_dest_child` refuses the folder name, if `copied == 0` (zero selected type-folder frames could be copied, `archive.py:709-718`), or if any copy/verify/filesystem operation fails (cleaning up `staging` first at `archive.py:811-818`).

4. **Step-by-Step Internal Logic**
   1. **Lines 572-581 (Staging Setup):** Computes `folder = _folder_name(plan_file, plan)`, validates `final = _dest_child(dest, folder)`, sets `staging = dest / f".{folder}.partial"`, creates `dest`, removes any leftover `staging` directory (`shutil.rmtree(staging)`), and creates a fresh `staging.mkdir()`.
   2. **Lines 583-590 (Counters):** Initializes `manifest_files`, `missing`, `copied_by_type`, `selected_count`, `total_bytes = 0`, `copied = 0`, `junk_copied = 0`, and `junk_kept = []`.
   3. **Lines 592-626 (`copy_one` closure):** Defines inner helper to copy one frame, handle mid-run vanished files (`missing`), resolve filename collisions (`_dup<N>`), and populate `rel_map`.
   4. **Lines 628-664 (Type-Folder Copy Loop):** Inside `try:`, iterates `for image_type in _ARCHIVE_TYPES:`:
      - Maps `type_dir = staging / _FOLDER_NAMES[image_type]`.
      - Copies each `row` in `selected.get(image_type.lower(), [])` via `copy_one`.
      - Appends `{ "type": image_type, "path": rel_path, "source": str(src), "bytes": size }` to `manifest_files`, increments `total_bytes` and `copied`.
      - Records `copied_by_type[image_type.lower()] = len(kept_rows)`.
      - If `write_metadata and kept_rows:`, writes `type_dir / "ImageMetaData.csv"` via `_write_image_metadata_csv`.
   5. **Lines 670-707 (`junk/` Diversion Copy Loop):** If `divert` is non-empty:
      - Copies each `(row, reason)` into `junk_dir = staging / _FOLDER_NAMES["JUNK"]` via `copy_one(..., type_name="JUNK", ...)`.
      - Adds `"junk_reason": reason` to `sidecar_row`, appends to `junk_kept`, and appends `{ "type": "JUNK", "path": rel_path, "source": str(src), "bytes": size, "frame_type": ..., "reason": reason }` to `manifest_files`.
      - Increments `total_bytes` and `junk_copied`.
      - If `write_metadata and sidecar_rows:`, writes `junk_dir / "ImageMetaData.csv"`.
   6. **Lines 709-718 (Zero-Frame Refusal Gate):** If `copied == 0:`, raises `ArchiveError` (`none of the {selected_count} selected frame(s) could be copied...`). Note that `junk_copied > 0` deliberately does **not** rescue `copied == 0`.
   7. **Lines 722-723 (Update `archived` Counts):** Sets `counts[image_type.lower()]["archived"] = copied_by_type[image_type.lower()]` for each type in `_ARCHIVE_TYPES`.
    8. **Warnings & Manifest Assembly:** Copies `plan_file` to staging and
       builds warnings for incomplete `--all` groups with positive deficits
       and natural verdicts (not `remaining_count`), conflicts excluded by the
       detailed metadata reader, per-type archived deficits, junk diversion,
       and rows already gone at metadata-read time. It also compares the
       selected and copied canonical identity sets; any mismatch aborts before
       the final folder or index can be committed.
    9. **Write `manifest.json` v3:** Writes natural eligibility separately
       from `archive_integrity` (`status="verified"`, distinct selected/copied
       counts, zero unverified sources), preserving the existing manifest
       version and top-level fields.
   10. **Lines 798-810 (Atomic Commit & `.replaced` Swap):**
       - Calls `_recover_replaced(final)`.
       - Sets `previous = final.with_name(f".{final.name}.replaced")` and `had_previous = final.exists()`.
       - If `had_previous:`, renames `final.rename(previous)`.
       - Tries `staging.rename(final)`; on any `BaseException`, restores `if had_previous: previous.rename(final)` and re-raises.
       - If `had_previous:`, deletes `shutil.rmtree(previous, ignore_errors=True)`.
   11. **Lines 811-818 (Exception Cleanup):** On `ArchiveError`, deletes `staging` (`shutil.rmtree(staging, ignore_errors=True)`) and re-raises; on any other `Exception as exc`, deletes `staging` and raises `ArchiveError(f"{exc}") from exc`.
    12. **Append `archive-index.jsonl`:** Builds a record with the same
       `archive_integrity` receipt, appends it to `dest / _INDEX_NAME` only
       after the folder commit, and returns it.

   ```mermaid
   flowchart TD
       A["Start _archive_one"] --> B["folder = _folder_name(plan_file, plan)<br/>final = _dest_child(dest, folder)<br/>staging = dest / f'.{folder}.partial'<br/>Reset & mkdir staging (lines 572-581)"]
       B --> C["Loop image_type in ('LIGHT', 'FLAT', 'DARK', 'BIAS')<br/>Copy rows via copy_one() into staging/&lt;type_dir&gt;/<br/>Write ImageMetaData.csv if write_metadata &amp; kept_rows (lines 629-664)"]
       C --> D{"divert non-empty?<br/>(line 670)"}
       D -->|Yes| E["Copy (row, reason) into staging/junk/<br/>Add junk_reason to sidecar_rows<br/>Write junk/ImageMetaData.csv (lines 671-707)"]
       D -->|No| F{"copied == 0?<br/>(line 709)"}
       E --> F
       F -->|Yes| ERR["rmtree(staging)<br/>raise ArchiveError('none of the selected frames could be copied')<br/>(lines 715-718, 814)"]
       F -->|No| G["Set counts[type]['archived'] = copied_by_type[type]<br/>copy2(plan_file, staging / 'plan.json')<br/>Assemble warnings[] &amp; write staging / 'manifest.json' (v3)<br/>(lines 722-793)"]
       G --> H["_recover_replaced(final)<br/>had_previous = final.exists()<br/>If had_previous: final.rename(.replaced) (lines 798-802)"]
       H --> I["staging.rename(final) (line 804)"]
       I -->|BaseException| ROLLBACK["If had_previous: .replaced.rename(final)<br/>rmtree(staging) &amp; raise (lines 805-818)"]
       I -->|Success| J["If had_previous: rmtree(.replaced)<br/>Append JSON line to dest / 'archive-index.jsonl'<br/>Return record (lines 809-836)"]
   ```

5. **Side Effects & I/O**
   - Mutates `counts[type]["archived"]` in place (`archive.py:723`).
   - Creates `dest`, `staging`, type subdirectories, copies all selected + diverted FITS files, writes `ImageMetaData.csv` sidecars, copies `plan.json`, writes `manifest.json`, renames `staging` to `final` (replacing any prior `final`), and appends to `archive-index.jsonl`.

6. **Error Handling & Edge Cases**
   - **Copy-Time Failure:** If any selected or diverted source passes `is_file()` and then vanishes or raises during `_copy_file` (including a verification error), the plan fails with the source path, its `.partial` staging directory is removed, and no final folder or index record is committed. Under `--force`, the old final archive and index remain unchanged because the swap occurs after copy completion. `--all` does not waive copy integrity.
   - **Metadata-Read-Time Absence:** Rows already absent when the detailed reader runs are not sent to `copy_one`; they appear as `disk.rejected` or `disk.gone`. A metadata conflict is separately diagnosed, excluded from matching/selection, and is not a missing/gone row. The legacy `missing` field remains in v2 for compatibility; current successful archives do not omit a selected source.
   - **Filename Collisions Across Date Folders:** Handled deterministically by `copy_one` (`_dup<N>` before `.fits`).
   - **Rollback on Rename Failure:** Catching `BaseException` (`archive.py:805`) ensures even `KeyboardInterrupt` during `staging.rename(final)` restores `previous.rename(final)`.

7. **Complexity & Risk Notes**
   - Dominated by file copy I/O: $O(\sum \text{bytes})$ across all selected and diverted frames.

---

### 3.17 `_build_parser` (`archive.py:842-917`)

1. **Purpose & Architectural Role**
   Constructs and returns the `argparse.ArgumentParser` for the `nina-archive` CLI.

2. **Signature, Decorators & Inputs**
   ```python
   def _build_parser() -> argparse.ArgumentParser:
   ```
   - **Decorators:** None.
   - **Parameters:** None.

3. **Outputs & Return Semantics**
   - **Returns:** `argparse.ArgumentParser` configured for `prog="nina-archive"` with positional `plans` (`nargs="*"`) and 10 optional flags (`--dest`, `--imaging-root`, `--project-dir`, `--all`, `--force`, `--dry-run`, `--explain-progress`, `--checksum`, `--no-image-metadata`, `--no-weather`).

4. **Step-by-Step Internal Logic**
   1. **Lines 843-858:** Creates `argparse.ArgumentParser` with `prog="nina-archive"`, description, `RawDescriptionHelpFormatter`, and example epilog.
   2. **Lines 859-866:** Adds positional `"plans"` (`nargs="*"`, `metavar="PLAN.json"`).
   3. **Lines 867-916:** Adds `"--dest"` (`default=".archive"`), `"--imaging-root"` (`default=None`), `"--project-dir"` (`default=None`), `"--all"`, `"--force"`, `"--dry-run"`, `"--explain-progress"`, `"--checksum"`, `"--no-image-metadata"`, and `"--no-weather"` (`dest="weather"`, `action="store_false"`, `default=True`).
   4. **Line 917:** Returns `parser`.

5. **Side Effects & I/O**
   - None.

6. **Error Handling & Edge Cases**
   - Note `--no-weather` stores into `args.weather` with default `True`; `run` accesses `getattr(args, "weather", True)` (`archive.py:987`) so synthetic `argparse.Namespace` objects in unit tests that omit `weather` still default to `True`.

7. **Complexity & Risk Notes**
   - $O(1)$.

---

### 3.18 `_resolve_root_and_profile`

1. **Purpose & Architectural Role**
   Thin async wrapper that resolves the N.I.N.A. imaging root and, when available, the active site profile via `metadata.resolve_cli_root_and_profile`, binding `ArchiveError` as the exception type. The profile feeds the calibration-layout advisory without a second N.I.N.A. call.

2. **Signature, Decorators & Inputs**
   ```python
   async def _resolve_root_and_profile(
       args: argparse.Namespace,
   ) -> tuple[Path, ObservatoryProfile | None]:
   ```
   - **Decorators:** None (`async def`).
   - **Parameters:** `args: argparse.Namespace` — Must have `.imaging_root: str | None`.

3. **Outputs & Return Semantics**
   - **Returns:** `(Path, ObservatoryProfile | None)` — Validated imaging root; the profile is `None` when `--imaging-root` bypasses N.I.N.A.
   - **Raises:** `ArchiveError` if `args.imaging_root` is invalid or N.I.N.A. is unreachable when no `--imaging-root` override was provided.

4. **Step-by-Step Internal Logic**
   1. `return await metadata.resolve_cli_root_and_profile(args.imaging_root, ArchiveError, "archive")`.

5. **Side Effects & I/O**
   - May perform an HTTP GET to N.I.N.A.'s profile endpoint if `args.imaging_root is None`; stats the resolved directory on disk.

6. **Error Handling & Edge Cases**
   - Caught in `run`, which prints `✗ {exc}` to `sys.stderr` and returns exit code `1`.

7. **Complexity & Risk Notes**
   - $O(1)$ local path check or single HTTP call.

---

### 3.19 `run` (`archive.py:924-1188`)

1. **Purpose & Architectural Role**
   Top-level async orchestrator for `nina-archive`. Resolves paths, enforces that `--dest` is outside `--imaging-root`, reads all imaging and weather CSVs in a single pass, executes the three-pass archival pipeline (**Pass 1:** load plans; **Pass 2:** compute cross-plan selections and `shipped` union; **Pass 3:** gate completeness, divert own-token junk, build disk report, and dry-run or commit each archive), prints the summary, and computes the exit code.

2. **Signature, Decorators & Inputs**
   ```python
   async def run(args: argparse.Namespace) -> int:
   ```
   - **Decorators:** None (`async def`).
   - **Parameters:** `args: argparse.Namespace` — Parsed CLI arguments from `_build_parser()`.

3. **Outputs & Return Semantics**
   - **Returns:** `int` — `0` on success (at least one plan archived or already archived, and zero errors), `1` on any fatal pre-check failure, per-plan error, or when nothing was archivable (`not archived and already == 0`).

4. **Step-by-Step Internal Logic**
   1. **Lines 931-939 (Path Setup):** Resolves `project_dir` (anchoring relative paths to `config.PROJECT_DIR`), resolves `dest` (anchoring relative paths to `Path.cwd()`), and records `explicit = bool(args.plans)`.
   2. **Lines 941-964 (Plan File Discovery):**
      - If `explicit`: resolves each entry in `args.plans` relative to `project_dir`; if any `not path.is_file()`, prints `✗ plan file not found: {path}` to `stderr` and returns `1`.
      - Else: discovers `[p for p in plan_utils.plan_files(project_dir) if not _inside(p, dest)]`.
      - If `not plan_files:`, prints `no plan files found under {project_dir}` to `stderr` and returns `1`.
   3. **Lines 966-979 (Imaging Root & Containment Check):** Awaits `imaging_root, profile = await _resolve_root_and_profile(args)` (returning `1` on `ArchiveError`). Checks `if _inside(dest, imaging_root):` and returns `1` if `--dest` is inside `--imaging-root`.
   4. **Single-Pass CSV + Weather Read:** Calls `_read_imaging_csv_detailed(...)` for active rows, read-time dropped rows, and duplicate-metadata diagnostics. Conflicts are printed to `stderr`, excluded from progress/selection, and are not treated as gone files. If weather joining is enabled, `_merge_weather` enriches `LIGHT` rows. Catches `FileNotFoundError` and returns `1`.
   5. **Lines 996-1000:** Sets `now = datetime.now(UTC).replace(microsecond=0)` and initializes `archived = []`, `skipped = []`, `errors = []`, `ignored = 0`.
   6. **PASS 1 — Load All Plan Files:** Awaits `plan_utils.load_plan(...)` for each file. On exception, appends an error for explicit or plan-shaped files and otherwise increments `ignored`. Builds a deterministic plan-ID/pointing-count inventory from successfully loaded plans. When a plan asks for calibration and `profile` is available, computes `metadata.calibration_layout(profile)`; `recommended` layouts print one `⚠ Calibration layout` block and the object is kept for `--report-json`.
   7. **PASS 2 — Cross-Plan Selection & `shipped` Union:** For every loaded plan, including incomplete plans, computes its non-degenerate selection using the inventory and adds each selected file's canonical identity to `shipped`.
   8. **PASS 3 — Gate, Divert, Report, Copy:** Computes natural eligibility and counts. An incomplete plan without `--all` is `skip_incomplete` before destination checks. Otherwise `_divert_frames` and `disk_report` use canonical identities and exact ownership classification. After deriving `folder`, live runs recover `.replaced`; dry-runs do not mutate and treat either final or `.replaced` as existing. Eligible existing plans report `already_archived` without force and `rebuild_with_force` with force; absent destinations report `stage` or `stage_with_all_override`. Dry-run only estimates bytes and reports the decision. Live staging commits an index entry only after every copy and final rename succeeds; copy-time exceptions abort and clean staging.
   9. **Lines 1164-1188 (Summary & Exit Code):** Counts `already = sum(1 for _, r in skipped if r.startswith("already archived"))`, prints dry-run or live summary header, prints `⏭ ` lines for `skipped` and `✗` lines to `stderr` for `errors`. Returns `1` if `errors` or (`not archived and already == 0`), else `0`.

   ```mermaid
   flowchart TD
       START["run(args)"] --> INIT["Resolve project_dir &amp; dest<br/>Discover plan_files (explicit or plan_utils.plan_files excluding dest)<br/>Resolve imaging_root &amp; verify not _inside(dest, imaging_root)<br/>(lines 931-979)"]
       INIT -->|Validation Failure| EXIT1_EARLY["Print ✗ to stderr &amp; return 1"]
        INIT -->|Valid| CSV["_read_imaging_csv_detailed()<br/>Rows + dropped + conflict diagnostics<br/>If args.weather: _merge_weather(LIGHT rows)"]
        CSV --> PASS1["PASS 1: Load plans; build deterministic token inventory<br/>Explicit/plan-shaped failures -> errors[]<br/>Unrelated broken JSON -> ignored"]
        PASS1 --> PASS2["PASS 2: For every loaded plan (even incomplete):<br/>Select unique canonical sources<br/>Add identities to global shipped set"]
       PASS2 --> PASS3["PASS 3: Loop over (plan_file, plan), selected (line 1041)"]
       PASS3 --> GATE{"complete or args.all?<br/>(line 1043)"}
       GATE -->|No| SKIP_INC["Append 'incomplete (...)' to skipped[] (lines 1044-1052)"]
        GATE -->|Yes| DIV["Exact-token diversion + canonical disk report<br/>folder = _folder_name(...)"]
        DIV --> MODE{"Dry-run?"}
        MODE -->|Yes| PREDICT["Predict existing = final OR .replaced<br/>No recovery mutation"]
        MODE -->|No| REC["_recover_replaced(final)<br/>Restore replaced-only; clean sibling if both"]
        PREDICT --> LABEL{"Eligible destination decision"}
        REC --> LABEL
        LABEL -->|Existing, no force| SKIP_EX["already_archived"]
        LABEL -->|Existing, force| REBUILD["rebuild_with_force"]
        LABEL -->|Absent, complete| STAGE["stage"]
        LABEL -->|Absent, incomplete with --all| OVERRIDE["stage_with_all_override"]
        REBUILD & STAGE & OVERRIDE --> DRY_CHECK{"Dry-run?"}
        DRY_CHECK -->|Yes| DRY_LOG["Print predicted decision and bytes<br/>Final, .replaced, and index unchanged"]
        DRY_CHECK -->|No| ZERO{"file_count == 0?"}
        ZERO -->|Yes| ERR_ZERO["Append 'no frames on disk match this plan' to errors[]"]
        ZERO -->|No| ARCH1["_archive_one(): copy all sources or abort<br/>Clean staging on any copy exception<br/>Commit final, then append index"]
       SKIP_INC & DRY_LOG & SKIP_EX & ERR_ZERO & ARCH1 --> SUMMARY["Print Summary + skipped[] + errors[]<br/>Return 1 if errors or (not archived and already == 0) else 0<br/>(lines 1165-1188)"]
   ```

5. **Side Effects & I/O**
   - Reads N.I.N.A. profile (optional), walks imaging root CSVs once, reads plan JSONs, writes archive directories and `archive-index.jsonl` (unless `--dry-run`), and writes progress/summary output to `stdout`/`stderr`.

6. **Error Handling & Edge Cases**
   - **Fault Isolation Across Plans:** Once initial pre-checks (imaging root, containment, CSV read) succeed, any failure in Pass 1 or Pass 3 is isolated to that specific plan and recorded in `errors`, allowing all other valid complete plans in the batch to finish archiving before `run` exits `1`.

7. **Complexity & Risk Notes**
   - Single walk over the imaging root (`read_imaging_csv`), followed by $O(L \cdot P \cdot R)$ in-memory matching across $L$ loaded plans, $P$ pointings, and $R$ CSV rows, plus $O(\sum \text{bytes})$ disk copy I/O.

---

### 3.20 `main` (`archive.py:1191-1200`)

1. **Purpose & Architectural Role**
   Synchronous CLI entrypoint registered as `nina-archive` in `pyproject.toml:60` and invoked by `if __name__ == "__main__":` (`archive.py:1203-1204`).

2. **Signature, Decorators & Inputs**
   ```python
   def main(argv: list[str] | None = None) -> int:
   ```
   - **Decorators:** None.
   - **Parameters:** `argv: list[str] | None = None` — Optional CLI argument list; defaults to `sys.argv[1:]`.

3. **Outputs & Return Semantics**
   - **Returns:** `int` — Process exit code (`0` or `1` from `run`, or `SystemExit(2)` from `argparse`).

4. **Step-by-Step Internal Logic**
   1. **Line 1199:** Parses CLI arguments via `args = _build_parser().parse_args(argv)`.
   2. **Line 1200:** Runs `return asyncio.run(run(args))`.

5. **Side Effects & I/O**
   - Boots `asyncio` event loop and executes `run(args)`.

6. **Error Handling & Edge Cases**
   - Standard `argparse` exit `2` on invalid arguments.

7. **Complexity & Risk Notes**
   - $O(1)$ wrapper around `run`.
