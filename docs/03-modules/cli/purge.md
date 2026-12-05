# Module Specification: `nina_planner/purge.py` (`nina-purge`)

[⬆️ Up to Atlas Index](../../README.md) · [⬆️ CLI Package](./README.md) · [⬅️ `archive.py`](./archive.md) · [➡️ `pin_id.py`](./pin_id.md) · [🔗 `client.py`](../core/client.md) · [🔗 `imaging.py`](../core/imaging.md) · [🔗 `metadata.py`](../core/metadata.md) · [🔗 `plan_utils.py`](../core/plan_utils.md)

---

## 1. Module Overview

- **File Path:** `.opencode/local/mcps/nina_planner/nina_planner/purge.py`
- **Line Count:** 2,016 lines (`1-2016`)
- **Console Script Entrypoint:** `nina-purge = "nina_planner.purge:main"` (`pyproject.toml:62`)
- **Architectural Layer:** CLI Retirement & Quarantine Engine (`nina_planner` CLI layer)
- **Purpose & Module Docstring (`purge.py:1-90`):**
Completes the observation-plan storage lifecycle by retiring archived frames and finished plan JSON files from the N.I.N.A. imaging root and project directory. The CLI has report-only, `--apply`, and `--purge` phases, but prompts for nothing; the archive-lifecycle skill asks for confirmation, and `--apply --purge` may be combined in one invocation:
   1. **Quarantine (`--apply`):** Moves prunable top-level directories under the imaging root into `<imaging-root>/.quarantine/<dir>` (a dot-directory automatically skipped by `imaging._prunable_dir`, hiding its frames and `ImageMetaData.csv` from `get_plan_progress` and `audit_plans` while keeping recovery a single `mv` away).
   2. **Permanent Deletion (`--purge`):** Re-evaluates the archive gates against `<imaging-root>/purge-index.jsonl`, unlinks eligible directories inside `.quarantine/`, removes the empty `.quarantine/` container, and—as the final step once the plan's lights and uniquely owned frames are gone—unlinks the project's original `plan.json` file (whose verbatim copy is preserved in `<dest>/<stem>__<plan-id>/plan.json`). Retained shared calibration does not block plan-file removal.

   For collision resolution, purge builds the same full project token inventory as archive and excludes `--dest` plus descendants. The inventory is scoped around archive `_select_frames` and `completion.plan_done` calls and reset on success or exception. The archive/plan-file gate signatures and their 3-gate ordering are unchanged, while physical deletion now additionally requires the calibration retention gate, and plan-file removal ignores retained shared calibration per decision D1.

  A recorded frame $F$ is prunable if and only if:
  $$\text{prunable}(F) \iff \text{preserved}(F) \land \left(\forall P \in \text{claims}(F),\ \text{released}(P)\right) \land \text{retention\_ok}(F)$$
   where $\text{preserved}(F)$ means $F$'s source path appears in at least one committed `<dest>/*/manifest.json` (`files[].source`, including `junk/` frames), and $\text{released}(P)$ requires that plan $P$'s archive folder passes all 3 plan-file gates **and** either $P$ still reads archive-done on live rows now (`completion.plan_done`, age-independent: every light group satisfied and every calibration group satisfiable from the shared pool regardless of window age) or its `manifest.json` carries the explicit `--all` waiver (`"complete": false`). Dark groups are matched by type and exposure plus gain, offset, binning, and temperature derived from their plan's attributed light metadata: gain/offset/binning match exactly, and temperature uses measured `CameraTemp` only with the unchanged `1.0 °C` tolerance by default (`NINA_DARK_TEMP_TOLERANCE_C` overrides it). `CameraTargetTemp` is recorded but never used for matching or the setpoint warning. Missing reference fields are unconstrained; missing dark fields fail closed when constrained. Camera identity is not matched. Flats still require FLAT type, a usable `file_path`, exact filter, and the applicable calibration window. Flat exposure, gain, offset, and binning remain ignored. This does not change `completion.plan_done`'s age-independent archive gate. `retention_ok(F)` is always true for non-calibration frames; a calibration source is age-exempt as `JUNK` only when a verified `archive_integrity` receipt records it as `JUNK` and no accepted manifest also lists it as ordinary calibration. Ordinary `DARK/BIAS/FLAT` reclamation is enabled by default and requires an age-qualified `ExposureStartUTC`; `--no-purge-calibration` opts out, while the existing `--purge-calibration` flag remains accepted. For new manifests that include `archive_integrity`, purge verifies the receipt counts, unique source identities, archived relative paths, and recorded byte sizes before using any source path as preserved. New archives write manifest v3; legacy v2 manifests remain readable. Top-level directories are the unit of quarantine: a directory is `PRUNE` only if **every** recorded frame inside it is prunable (an `AND` verdict; `BAD_` reject twins ride along and never block, while directories with zero recorded frames are held).

**Generation trust model.** Each moved tree is stamped with a random `.nina-purge-generation.json` marker, and the record carries that token; deletion re-validates it immediately before `rmtree`. This is designed to stop *accidental* basename reuse and stale records across interrupted runs. The marker and `purge-index.jsonl` are not an authentication boundary: a local writer who can modify `.quarantine/` can forge the index record, and such access already permits direct deletion. A copied marker alone is not enough: the token is bound to the quarantined directory's recorded device/inode, and `_generation_issue` rejects a mismatch (except for the explicit `identity: token-only` case). Records that carry a device/inode identity but no token are validated against it; records with no `generation` field at all are indeterminate and never purgeable. Run `nina-purge` only on a filesystem/account you trust, and keep `.quarantine/` out of shared or untrusted paths; inspect any legacy quarantine manually before `--purge`.

The same trust boundary covers the two path-swap races in `--apply`/`--purge`: a local writer can replace `.quarantine/` with a symlink after the root check, or swap a moved tree between the post-rename check and the marker write, and no amount of `os.rename`/`O_NOFOLLOW` avoids that without a directory-descriptor traversal. Those races are **accepted**: `nina-purge` is a housekeeping tool, not a security boundary, and a writer with that access can already move or delete the frames directly. The guards exist to stop accidents (basename reuse, stale records, interrupted runs), not a hostile local actor.

### 1.1 Inbound Callers
- **CLI Entrypoint:** Invoked as `nina-purge` (`pyproject.toml:62`) or `python -m nina_planner.purge` (`purge.py:1922-1933`).
- **Agent Skills:** Invoked by `.agents/skills/archive-lifecycle/` (run via `uv run --project .opencode/local/mcps/nina_planner`).
- **Automated Test Suite:** `.opencode/local/mcps/nina_planner/tests/test_purge.py` (3342 lines, 14 test classes).

### 1.2 Outbound Imports
- **Python Standard Library (`purge.py:92-102`):**
  - `from __future__ import annotations` (`92`)
  - `argparse` (`94`), `asyncio` (`95`), `json` (`96`), `shutil` (`97`), `sys` (`98`), `from datetime import UTC, datetime` (`99`), `from pathlib import Path` (`100`), `from typing import Any` (`101`)
- **Internal Package Imports (`purge.py:103-118`):**
  - `from . import config, metadata, plan_utils` (`103`)
  - `from .archive import _MANIFEST_NAME, ArchiveError, _folder_name, _human_bytes, _inside, _looks_like_plan_file, _select_frames` (`104-113`) and `from .completion import plan_done` (`115`)
  - `from .client import _sequence_is_running` (`114`)
  - `from .imaging import _prunable_dir, canonical_file_identity, read_imaging_csv` (`116`)
  - `from .models.plan import ObservationPlan` (`117`)

### 1.3 Module Constants & Globals (`purge.py:114-131`)

| Constant | Line(s) | Type | Value | Purpose |
|---|---|---|---|---|
| `_QUARANTINE_DIR` | `120` | `str` | `".quarantine"` | Name of the hidden quarantine subdirectory inside `<imaging-root>` (starts with `"."` so `imaging._prunable_dir` prunes it from CSV walks). |
| `_INDEX_NAME` | `121` | `str` | `"purge-index.jsonl"` | Filename of the append-only JSON Lines audit log inside `<imaging-root>`. |
| `_FRAME_TYPES` | `122` | `tuple[str, ...]` | `("light", "dark", "bias", "flat")` | Lowercase frame type identifiers. |
| `_SIDECAR_NAMES` | `127-129` | `frozenset[str]` | `frozenset({"ImageMetaData.csv", "WeatherData.csv", "AcquisitionDetails.csv"})` | Session Metadata plugin CSV filenames excluded from `_unrecorded_count` so legitimate sidecar CSVs are never flagged as anomalous unrecorded files. |

### 1.4 CLI Flags & Arguments (`_build_parser`, `purge.py:1169-1243`)

| Argument / Flag | `argparse` Configuration | Default | Description |
|---|---|---|---|
| `--dest` | `default=".archive"` | `".archive"` (`./.archive` relative to `cwd`) | Archive directory holding `manifest.json` receipts (must match the `--dest` used with `nina-archive` and resolve outside `--imaging-root`). |
| `--imaging-root` | `default=None` | `None` (queries N.I.N.A. site profile) | N.I.N.A. image save path to purge frames from; overrides the live site-profile lookup so purging works when N.I.N.A. is offline. |
| `--project-dir` | `default=None` | `None` (`config.PROJECT_DIR`) | Project directory holding observation plan JSON files. |
| `--apply` | `action="store_true"` | `False` | Move prune-eligible top-level directories into `<imaging-root>/.quarantine/` (no flags means report-only; there is no `--dry-run` flag). |
| `--purge` | `action="store_true"` | `False` | Permanently delete eligible directories in `<imaging-root>/.quarantine/` and unlink eligible original `plan.json` files (independent of `--apply`; idempotent; may be combined with `--apply`). |
| `--purge-calibration` | `argparse.BooleanOptionalAction` | `True` | Enable reclamation of preserved ordinary pooled `DARK/BIAS/FLAT` when every claimant is released and `ExposureStartUTC` meets the retention age. Accepted for explicit policy even though this is the default. |
| `--no-purge-calibration` | BooleanOptionalAction negated form | — | When passed, set reclamation to false and retain the ordinary calibration library. |
| `--calibration-retention-days N` | positive integer | `365` | Minimum age for calibration reclamation; changing the age does not enable or disable it. Missing, unusable, or future timestamps never expire. |

### 1.5 Exit Code Contract (`purge.py:1-131`, `1246-1668`)

| Exit Code | Condition | Source |
|---:|---|---|
| `0` | No errors or stale-archive refusals occurred (`not (errors_occurred or refusals)`) **and** either: (a) in report-only mode (`not (args.apply or args.purge)`), at least one directory is prune-eligible (`actionable > 0`); (b) under `--apply`, at least one directory was moved to `.quarantine/` (`actionable > 0`); or (c) `--purge` was passed (`return 0 if args.purge else 1` — `--purge` is idempotent even when `actionable == 0`). | `run` (`purge.py:1659-1668`) |
| `1` | `--imaging-root` resolution failed (`1273-1275`); `--dest` is inside `--imaging-root` (`1276-1286`); `read_imaging_csv` raised `FileNotFoundError` (`1288-1296`); any plan-shaped JSON failed to load or had an illegal `_folder_name` (`errors` non-empty at `1398-1408`); any plan failed Gate 2 byte-identity check (`refusals` non-empty at `1410-1418`); N.I.N.A. sequence is currently `RUNNING` when `--apply` (with prunable dirs) or `--purge` is requested (`1537-1544`); any quarantined item was kept/failed or plan-file unlink failed under `--purge` (`1585-1591`, `1616-1617`); or `actionable == 0` when `not args.purge` (`1661-1667`). | `run` (`purge.py:1246-1668`) |
| `2` | Invalid CLI arguments (`argparse` usage error). | `_build_parser().parse_args(argv)` (`purge.py:1169-1243`) |

---

## 2. Classes, Data Models & Exceptions

### `PurgeError(Exception)` (`purge.py:133-134`)
- **Inheritance:** `builtins.Exception`
- **Docstring:** `"An action could not proceed; the message is user-facing."`
- **Role:** Passed to `metadata.resolve_cli_root(args.imaging_root, PurgeError, "purge")` inside `_resolve_root` (`purge.py:287-288`) and caught in `run` (`purge.py:1246-1668`).

---

## 3. Function & Method Reference

### 3.1 `_now` (`purge.py:140-141`)

1. **Purpose & Architectural Role**
   Returns the current UTC timestamp truncated to whole seconds (`microsecond=0`), used for calibration-window preference (`_select_frames`) and ISO-8601 `"at"` timestamps in `purge-index.jsonl`.

2. **Signature, Decorators & Inputs**
   ```python
   def _now() -> datetime:
   ```
   - **Decorators:** None.
   - **Parameters:** None.

3. **Outputs & Return Semantics**
   - **Returns:** `datetime` — Timezone-aware `UTC` `datetime` with `microsecond=0`.

4. **Step-by-Step Internal Logic**
   1. **Line 141:** `return datetime.now(UTC).replace(microsecond=0)`.

5. **Side Effects & I/O**
   - Reads system clock.

6. **Error Handling & Edge Cases**
   - Extracted as a helper so unit tests (`tests/test_purge.py`) can monkeypatch `purge._now` deterministically.

7. **Complexity & Risk Notes**
   - $O(1)$.

---

### 3.2 `_norm` (`purge.py:144-146`)

1. **Purpose & Architectural Role**
   Normalizes any path-like value into a canonical `str(Path(str(path)))` string so `manifest.json` `files[].source` strings and live CSV `row["file_path"]` strings compare identically in `preserved` and `claims` lookups.

2. **Signature, Decorators & Inputs**
   ```python
   def _norm(path: Any) -> str:
   ```
   - **Decorators:** None.
   - **Parameters:** `path: Any` — Path string or `Path` object.

3. **Outputs & Return Semantics**
   - **Returns:** `str` — Normalized path string (`str(Path(str(path)))`).

4. **Step-by-Step Internal Logic**
   1. **Line 146:** `return str(Path(str(path)))`.

5. **Side Effects & I/O**
   - None (pure lexical normalization via `pathlib.Path`).

6. **Error Handling & Edge Cases**
   - Collapses redundant slashes and trailing separators identically to how `archive._archive_one` recorded `str(src)`.

7. **Complexity & Risk Notes**
   - $O(1)$.

---

### 3.3 `_append_index` (`purge.py:202-204`)

1. **Purpose & Architectural Role**
   Appends a single JSON record line to `<base>/purge-index.jsonl` (`_INDEX_NAME`).

2. **Signature, Decorators & Inputs**
   ```python
   def _append_index(base: Path, record: dict[str, Any]) -> None:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `base: Path` — The N.I.N.A. imaging root directory.
     - `record: dict[str, Any]` — Serializable audit record (`"action": "quarantine" | "purge" | "plan-file"`).

3. **Outputs & Return Semantics**
   - **Returns:** `None`.

4. **Step-by-Step Internal Logic**
   1. **Lines 203-204:** Opens `(base / _INDEX_NAME).open("a", encoding="utf-8") as handle:` and writes `json.dumps(record, ensure_ascii=False) + "\n"`.

5. **Side Effects & I/O**
   - **Disk Write:** Creates or appends to `<base>/purge-index.jsonl`.

6. **Error Handling & Edge Cases**
   - Propagates `OSError` if the imaging root is unwritable.

7. **Complexity & Risk Notes**
   - $O(1)$ append I/O.

---

### 3.4 `_tree_size` (`purge.py:207-215`)

1. **Purpose & Architectural Role**
   Recursively counts total regular files and total bytes under `path` (`path.rglob("*")`) for post-quarantine and pre-purge accounting in `purge-index.jsonl` and console summaries.

2. **Signature, Decorators & Inputs**
   ```python
   def _tree_size(path: Path) -> tuple[int, int]:
   ```
   - **Decorators:** None.
   - **Parameters:** `path: Path` — Directory tree to measure.

3. **Outputs & Return Semantics**
   - **Returns:** `tuple[int, int]` — `(files, total)` where `files` is the count of regular files (`child.is_file()`) and `total` is the sum of `child.stat().st_size` in bytes.

4. **Step-by-Step Internal Logic**
   1. **Lines 209-210:** Initializes `files = 0` and `total = 0`.
   2. **Lines 211-214:** Iterates `for child in path.rglob("*"):`; if `child.is_file():`, increments `files += 1` and `total += child.stat().st_size`.
   3. **Line 215:** Returns `files, total`.

5. **Side Effects & I/O**
   - **Filesystem Walk:** Calls `rglob("*")` and `stat()` on every file under `path`.

6. **Error Handling & Edge Cases**
   - Includes sidecar CSVs (`ImageMetaData.csv`, `WeatherData.csv`, `AcquisitionDetails.csv`) in total file/byte accounting.

7. **Complexity & Risk Notes**
   - $O(N)$ in total directory entries $N$ under `path`.

---

### 3.5 `_unrecorded_count` (`purge.py:218-229`)

1. **Purpose & Architectural Role**
   Computes the number of anomalous "unrecorded" files inside a quarantined directory `path`—files that are neither recorded CSV frames, `BAD_` reject twins, nor known Session Metadata sidecar CSVs (`_SIDECAR_NAMES`).

2. **Signature, Decorators & Inputs**
   ```python
   def _unrecorded_count(path: Path, recorded: int) -> int:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `path: Path` — Quarantined directory path.
     - `recorded: int` — Sum of recorded frames plus `BAD_` rejects in that directory (`entry["frames"] + entry["rejects"]`).

3. **Outputs & Return Semantics**
   - **Returns:** `int` — Non-negative count `max(count - recorded, 0)` of non-sidecar files exceeding `recorded`.

4. **Step-by-Step Internal Logic**
   1. **Line 225:** Initializes `count = 0`.
   2. **Lines 226-228:** Iterates `for child in path.rglob("*"):`; if `child.is_file() and child.name not in _SIDECAR_NAMES:`, increments `count += 1`.
   3. **Line 229:** Returns `max(count - recorded, 0)`.

5. **Side Effects & I/O**
   - **Filesystem Walk:** Walks `path.rglob("*")`.

6. **Error Handling & Edge Cases**
   - `max(..., 0)` prevents negative numbers if a recorded frame vanished between CSV read and quarantine move.
   - Excluding `_SIDECAR_NAMES` prevents `ImageMetaData.csv`, `WeatherData.csv`, and `AcquisitionDetails.csv` from triggering false-positive `"unrecorded file(s) rode along"` warnings (`purge.py:218-229, 760-850`).

7. **Complexity & Risk Notes**
   - $O(N)$ in total directory entries $N$ under `path`.

---

### 3.6 `_unique_join` (`purge.py:232-236`)

1. **Purpose & Architectural Role**
   Deduplicates a list of hold-reason strings while preserving first-seen order, and truncates lists longer than `limit` (default `3`) with a `"; +<K> more"` suffix for compact verdict-table display.

2. **Signature, Decorators & Inputs**
   ```python
   def _unique_join(reasons: list[str], limit: int = 3) -> str:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `reasons: list[str]` — Raw per-frame hold reasons collected in `_classify`.
     - `limit: int = 3` — Maximum unique reasons to display verbatim before summarizing the remainder.

3. **Outputs & Return Semantics**
   - **Returns:** `str` — Semicolon-separated summary string.

4. **Step-by-Step Internal Logic**
   1. **Line 233:** Deduplicates while preserving order via `seen = list(dict.fromkeys(reasons))`.
   2. **Lines 234-235:** If `len(seen) > limit:`, returns `"; ".join(seen[:limit]) + f"; +{len(seen) - limit} more"`.
   3. **Line 236:** Returns `"; ".join(seen)`.

5. **Side Effects & I/O**
   - None (pure string formatting).

6. **Error Handling & Edge Cases**
   - Empty `reasons` returns `""`.

7. **Complexity & Risk Notes**
   - $O(R)$ where $R = \text{len}(\text{reasons})$.

---

### 3.7 `_plan_file_gate` (`purge.py:239-284`)

1. **Purpose & Architectural Role**
   Enforces the three archive-integrity gates for a project plan file **before** any frame is released, quarantined, or purged, and before the plan file itself can be unlinked:
   - **Gate 1 (`archive_ok`):** `<dest>/<stem>__<plan-id>/plan.json` must exist.
   - **Gate 2 (`not stale`):** `<dest>/<stem>__<plan-id>/plan.json` must be byte-for-byte identical to `plan_file`.
   - **Gate 3 (`not _inside(plan_file, dest)`):** `plan_file` must not reside inside `--dest`.

2. **Signature, Decorators & Inputs**
   ```python
   def _plan_file_gate(
       plan_file: Path, plan: ObservationPlan, dest: Path
   ) -> tuple[str, bool, bool, str]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `plan_file: Path` — Path to the project's plan JSON file.
     - `plan: ObservationPlan` — Loaded observation plan model.
     - `dest: Path` — Archive root directory (`--dest`).

3. **Outputs & Return Semantics**
   - **Returns:** `tuple[str, bool, bool, str]` — `(folder, archive_ok, stale, reason)` where:
     - `folder: str` is `str(dest / _folder_name(plan_file, plan))`.
     - `archive_ok: bool` is `True` iff Gate 3 and Gate 1 pass (and reading bytes for Gate 2 did not raise `OSError`).
     - `stale: bool` is `True` iff Gate 1 passed but `plan_file.read_bytes() != archived.read_bytes()` (Gate 2 failed).
     - `reason: str` is `""` when all three gates pass, or a descriptive refusal reason otherwise.
    - **Raises:** `ArchiveError` (propagated from `_folder_name` on line 261 if `plan_id` is `"."` or `".."`).

4. **Step-by-Step Internal Logic**
   1. **Lines 261-262:** Computes `folder_path = dest / _folder_name(plan_file, plan)` and `folder = str(folder_path)`.
   2. **Lines 263-264 (Gate 3):** If `_inside(plan_file, dest):`, returns `folder, False, False, "plan file is inside --dest (never deleted)"`.
   3. **Lines 265-272 (Gate 1):** Checks `archived = folder_path / "plan.json"`. If `not archived.is_file():`, sets `reason` to `f"no archive folder at {folder_path}"` (when `not folder_path.is_dir()`) or `f"no plan.json in archive folder {folder_path}"` (when folder exists without `plan.json`), and returns `folder, False, False, reason`.
   4. **Lines 273-283 (Gate 2):** Compares `identical = plan_file.read_bytes() == archived.read_bytes()`.
      - On `OSError as exc:`, returns `folder, False, False, f"cannot compare against the archive ({exc})"`.
      - If `not identical:`, returns `folder, True, True, "archive is stale, re-run nina-archive --force first"`.
   5. **Line 284:** Returns `folder, True, False, ""`.

5. **Side Effects & I/O**
   - **Disk Read:** Stats `folder_path` and `archived`, and reads bytes of both `plan_file` and `archived`.

6. **Error Handling & Edge Cases**
    - When Gate 2 fails (`stale=True`), `archive_ok` is still `True` (indicating Gate 1 passed), and `run` appends `(plan_file, gate_reason)` to `refusals` (`purge.py:1246-1668`), blocking release of the entire `plan_id` (`purge.py:1246-1668`), blocking quarantine purge in `_quarantine_gates` (`purge.py:912-1067`), keeping the plan file in `_sweep_plan_files` (`purge.py:1070-1163`), and forcing exit code `1` (`purge.py:1246-1668`).

7. **Complexity & Risk Notes**
   - $O(S)$ byte comparison where $S$ is the size of `plan.json`.

---

### 3.8 `_resolve_root` (`purge.py:287-288`)

1. **Purpose & Architectural Role**
   Resolves the N.I.N.A. imaging root directory from `args.imaging_root` or the active N.I.N.A. site profile via `metadata.resolve_cli_root`, raising `PurgeError` on failure.

2. **Signature, Decorators & Inputs**
   ```python
   async def _resolve_root(args: argparse.Namespace) -> Path:
   ```
   - **Decorators:** None (`async def`).
   - **Parameters:** `args: argparse.Namespace` — Parsed CLI arguments containing `.imaging_root`.

3. **Outputs & Return Semantics**
   - **Returns:** `Path` — Existing imaging root directory.
   - **Raises:** `PurgeError` on failure.

4. **Step-by-Step Internal Logic**
   1. **Line 288:** `return await metadata.resolve_cli_root(args.imaging_root, PurgeError, "purge")`.

5. **Side Effects & I/O**
   - Queries N.I.N.A. API if `args.imaging_root is None`; stats the resolved path.

6. **Error Handling & Edge Cases**
    - Caught in `run` (`purge.py:1246-1668`), printing `✗ {exc}` to `stderr` and returning `1`.

7. **Complexity & Risk Notes**
   - $O(1)$.

---

### 3.9 `_idle_state` (`purge.py:291-309`)

1. **Purpose & Architectural Role**
   Safety gate that probes N.I.N.A. via `client._sequence_is_running()` before any mutation of the imaging root (`--apply` or `--purge`). Refuses mutation if a sequence is actively `RUNNING` (which could be appending rows to `ImageMetaData.csv`), while treating an unreachable/offline N.I.N.A. as idle.

2. **Signature, Decorators & Inputs**
   ```python
   async def _idle_state() -> tuple[bool, str]:
   ```
   - **Decorators:** None (`async def`).
   - **Parameters:** None.

3. **Outputs & Return Semantics**
   - **Returns:** `tuple[bool, str]` — `(may_proceed, message)`:
     - `(True, "")` when N.I.N.A. is reachable and no sequence is running.
     - `(True, f"N.I.N.A. unreachable ({exc}) — proceeding as if idle")` when `_sequence_is_running()` raises any exception.
     - `(False, "a N.I.N.A. sequence is RUNNING — stop it before purging (it may be appending CSV rows)")` when a sequence is running.

4. **Step-by-Step Internal Logic**
   1. **Lines 300-303:** Awaits `running = await _sequence_is_running()` inside a `try` block; on any `Exception as exc`, returns `True, f"N.I.N.A. unreachable ({exc}) — proceeding as if idle"`.
   2. **Lines 304-308:** If `running:`, returns `False, "a N.I.N.A. sequence is RUNNING — stop it before purging (it may be appending CSV rows)"`.
   3. **Line 309:** Returns `True, ""`.

5. **Side Effects & I/O**
   - Performs an HTTP GET probe to N.I.N.A.'s sequence state endpoint via `_sequence_is_running()`.

6. **Error Handling & Edge Cases**
    - Only called when `root_wants_mutation = (args.apply and prunable) or args.purge` is `True` (`purge.py:1246-1668`), so report-only runs and `--apply` runs with zero prunable directories never block on a running sequence.

7. **Complexity & Risk Notes**
   - Single HTTP request with timeout.

---

### 3.10 `_read_manifests` (`purge.py:315-401`)

1. **Purpose & Architectural Role**
   Scans all committed archive folders in `<dest>/*/manifest.json` (ignoring hidden dot-folders like `.<name>.partial` and `.<name>.replaced`), building the per-`plan_id` manifest map, the global `preserved` set of normalized source paths, and source sets for verified `JUNK` and ordinary calibration. Legacy v2 receipts without `archive_integrity` retain the previous read path and can preserve listed sources, but do not grant the JUNK age exemption. If the field is present, the receipt and each listed copy must validate before any of its sources count as preserved or JUNK-exempt.

2. **Signature, Decorators & Inputs**
   ```python
    def _read_manifests(
        dest: Path,
    ) -> tuple[
        dict[str, dict[str, Any]],
        set[str],
        set[str],
        set[str],
        list[str],
    ]:
   ```
   - **Decorators:** None.
   - **Parameters:** `dest: Path` — Archive root directory (`--dest`).

3. **Outputs & Return Semantics**
    - **Returns:** a five-value tuple `(by_plan, preserved, junk_sources, ordinary_calibration, warnings)` where:
      - `by_plan: dict[str, dict[str, Any]]` maps `plan_id` to its parsed `manifest.json` dict (if multiple archive folders share a `plan_id`, a manifest with `"complete": false`—the `--all` waiver—wins the merge).
      - `preserved: set[str]` is the union of `_norm(entry["source"])` across every valid manifest's `files[]` list (including `"type": "JUNK"` entries).
      - `junk_sources: set[str]` contains source paths explicitly listed as `JUNK` in manifests with a verified `archive_integrity` receipt.
      - `ordinary_calibration: set[str]` contains source paths listed as ordinary `FLAT`, `DARK`, or `BIAS` in accepted manifests; these take precedence over a JUNK classification for retention.
      - `warnings: list[str]` contains human-readable warnings for missing `dest`, unreadable manifests, manifests lacking `plan_id`, or invalid new-format integrity receipts.

4. **Step-by-Step Internal Logic**
     1. **Lines 337-349:** Initializes `by_plan`, `preserved`, `junk_sources`, `ordinary_calibration`, and `warnings`. If `not dest.is_dir():`, returns all five values with the missing-archive warning.
    2. **Lines 350-355:** Iterates `for folder in sorted(dest.iterdir()):`. Skips if `not folder.is_dir() or folder.name.startswith(".")`. Checks `manifest_path = folder / _MANIFEST_NAME`; skips if `not manifest_path.is_file()`.
    3. **Parse and validate (`356-379`, `404-489`):** Parses a manifest object and extracts `plan_id`. If `archive_integrity` is present, calls `_archive_integrity_issue(folder, data)`; an invalid receipt is warned about and the whole manifest is ignored, so it contributes neither a plan release nor preserved source paths. Validation checks verified status, non-negative matching counts, unique canonical source identities, contained relative archive paths, and current file sizes.
    4. **Merge and preserve (`380-400`):** Merges valid manifests by `plan_id`, allowing an explicit `--all` waiver (`complete: false`) to win. Adds normalized `files[].source` paths to `preserved`, verified JUNK sources to `junk_sources`, and ordinary calibration sources to `ordinary_calibration`.
    5. **Return (`401`):** Returns `by_plan, preserved, junk_sources, ordinary_calibration, warnings`.

5. **Side Effects & I/O**
   - **Disk Read:** Lists `dest` and reads `<dest>/*/manifest.json`.

6. **Error Handling & Edge Cases**
    - Ignoring `folder.name.startswith(".")` (`purge.py:315-401`) guarantees that an interrupted `.<name>.partial` staging directory or leftover `.<name>.replaced` backup directory can never prematurely mark frames as `preserved` or release a plan.

7. **Complexity & Risk Notes**
   - $O(M + F)$ where $M$ is the number of archive folders and $F$ is total archived file entries across all manifests.

---

### 3.11 `_classify` (`purge.py:495-694`)

1. **Purpose & Architectural Role**
   Groups all live recorded CSV frames (`rows`), `BAD_` reject twins (`rejects`), and existing visible top-level directories under `root` by top-level directory name, and computes the per-directory `prune` vs. `hold` verdict (`out`) alongside a list of frames/rejects located outside `root` (`outside`).

2. **Signature, Decorators & Inputs**
   ```python
   def _classify(
       root: Path,
       rows: list[dict[str, Any]],
       rejects: list[Path],
       claims: dict[str, set[str]],
       released: set[str],
       preserved: set[str],
       plan_names: dict[str, str],
       notes: dict[str, str],
   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `root: Path` — N.I.N.A. imaging root.
     - `rows: list[dict[str, Any]]` — Live CSV rows from `read_imaging_csv`.
     - `rejects: list[Path]` — Existing `BAD_<name>` reject files on disk derived from `dropped_rows`.
     - `claims: dict[str, set[str]]` — Mapping from normalized frame path `_norm(file_path)` to the set of claiming `plan_id`s.
     - `released: set[str]` — Set of `plan_id`s that passed all archive gates and completeness/waiver checks.
     - `preserved: set[str]` — Set of normalized source paths present in committed `manifest.json` files.
     - `plan_names: dict[str, str]` — Mapping from `plan_id` to `plan_file.name` for human-readable hold reasons.
     - `notes: dict[str, str]` — Mapping from unreleased `plan_id` to its specific hold note (e.g., `"not archived"`, `"archive is stale..."`, `"archived, incomplete now (...)"`).
   - **Inner Helper (`bucket_for`, `purge.py:495-694`):**
     ```python
     def bucket_for(path: Path) -> str | None:
     ```
     Returns `path.resolve().relative_to(root_resolved).parts[0]`, or `None` on `(ValueError, IndexError)` (when `path` is outside `root` or equals `root`).

3. **Outputs & Return Semantics**
   - **Returns:** `tuple[list[dict[str, Any]], list[dict[str, Any]]]` — `(out, outside)` where:
     - `out`: Sorted list of per-directory verdict dicts, each containing:
       - `"dir": str` (top-level folder name under `root`)
       - `"verdict": "prune" | "hold"`
       - `"reason": str`
       - `"frames": int` (recorded live frame count)
       - `"rejects": int` (`BAD_` twin count)
       - `"bytes": int` (total bytes of live frames + `BAD_` twins)
       - `"plan_ids": list[str]` (sorted union of claiming `plan_id`s for frames in this directory)
     - `outside`: List of `{"path": str, "type": Any}` dicts for CSV rows or `BAD_` twins resolving outside `root`.

4. **Step-by-Step Internal Logic**
   1. **Lines 520-529:** Initializes `buckets = {}`, `outside = []`, `root_resolved = root.resolve()`, and defines inner `bucket_for(path)`.
   2. **Lines 530-545:** Buckets each row in `rows` and each `twin` in `rejects` by top-level directory `name = bucket_for(...)`; if `name is None`, appends to `outside`.
   3. **Lines 546-550:** Enumerates visible top-level directories on disk via `on_disk = {p.name for p in root.iterdir() if p.is_dir() and not _prunable_dir(p.name)}` so empty or wholly-unrecorded directories are included.
   4. **Lines 561-655:** Iterates `for name in sorted(on_disk | set(buckets)):`:
      - For each `row` in `entries["frames"]`:
        - Normalizes `path = _norm(row["file_path"])` and adds `Path(path).stat().st_size` to `total_bytes` (ignoring `OSError`).
        - Looks up `claimants = claims.get(path, set())` and unions `plan_ids |= claimants`.
      - If `path not in preserved:`: appends `"not preserved — run nina-archive first"` to `held_reasons` and continues.
      - Computes `unreleased = sorted(claimants - released)`. If non-empty, formats `named` with `plan_names` and `notes` and appends `f"claimed by {named}"` to `held_reasons`.
       - If all claimants are released, applies the calibration-retention gate: ordinary `DARK/BIAS/FLAT` reclamation is enabled by default and becomes eligible when its usable `ExposureStartUTC` meets the retention age; `--no-purge-calibration` retains it. A calibration source is age-exempt as `JUNK` only when a verified `archive_integrity` receipt records it as JUNK and no accepted manifest also lists it as ordinary calibration. Only a preserved frame with released claims and a passing retention gate increments `prunable_frames`.
      - Counts `reject_count = len(entries["rejects"])` and adds each reject twin's stat size to `total_bytes`.
   5. **Lines 661-672 (Directory Verdict Selection):**
      - If `held_reasons` is non-empty: `verdict = "hold"`, `reason = _unique_join(held_reasons)`.
      - Else if `prunable_frames or reject_count`: `verdict = "prune"`, `reason = "preserved; all claims released" if prunable_frames else "BAD_ rejects only"`.
      - Else (zero recorded frames and zero rejects, i.e., empty or unrecorded directory): `verdict = "hold"`, `reason = "no recorded frames (unrecorded files are never classified)"`.
   6. **Lines 673-694:** Appends the verdict dict to `out` and returns `out, outside`.

   ```mermaid
   flowchart TD
      A["Start _classify(root, rows, rejects, claims, released, preserved, ...)"] --> B["Bucket rows &amp; rejects by top-level dir under root<br/>Items outside root -> outside[]<br/>Enumerate on_disk visible dirs (not _prunable_dir)<br/>(lines 520-550)"]
      B --> C["For each dir name in sorted(on_disk | set(buckets))<br/>(line 561)"]
      C --> D["For each recorded frame row in entries['frames']<br/>(line 577)"]
      D --> E{"path in preserved?<br/>(line 611)"}
      E -->|No| F["held_reasons.append(<br/>'not preserved — run nina-archive first')"]
      E -->|Yes| G{"claimants - released<br/>non-empty? (line 614)"}
      G -->|Yes| H["held_reasons.append(<br/>f'claimed by {named}')"]
      G -->|No| R{"retention_ok(frame)?<br/>(ordinary calibration enabled by default + age)"}
       R -->|No| HOLD_CAL["held_reasons.append(<br/>calibration retention reason)"]
      R -->|Yes| I["prunable_frames += 1<br/>(includes preserved orphans with 0 claimants)"]
      F & H & HOLD_CAL & I --> J["After all frames + rejects in dir:<br/>Evaluate Directory Verdict (lines 661-672)"]
      J --> K{"held_reasons<br/>non-empty?"}
      K -->|Yes| V_HOLD1["verdict = 'hold'<br/>reason = _unique_join(held_reasons)"]
      K -->|No| L{"prunable_frames &gt; 0<br/>or reject_count &gt; 0?"}
      L -->|Yes| V_PRUNE["verdict = 'prune'<br/>reason = 'preserved; all claims released'<br/>or 'BAD_ rejects only'"]
      L -->|No| V_HOLD2["verdict = 'hold'<br/>reason = 'no recorded frames<br/>(unrecorded files are never classified)'"]
      V_HOLD1 & V_PRUNE & V_HOLD2 --> OUT["Append entry to out[] &amp; return (out, outside)"]
   ```

5. **Side Effects & I/O**
   - **Filesystem Read/Stat:** Lists `root.iterdir()`, resolves frame paths, and stats recorded frames and `BAD_` twins.

6. **Error Handling & Edge Cases**
    - **Orphan Frames (`claimants == set()`):** If a frame is not claimed by any loaded plan (`claimants` is empty), `unreleased = sorted(set() - released)` is empty, so it is prune-eligible only if it is preserved and its retention gate passes (an orphan ordinary calibration source is reclaimed by default once it meets the retention age, unless `--no-purge-calibration` is set).
   - **Wholly Unrecorded Directories:** A directory on disk with no recorded CSV frames and no `BAD_` twins falls into the final `else` branch (`verdict = "hold"`), preventing `nina-purge` from ever touching user directories that N.I.N.A.'s Session Metadata plugin never wrote to.

7. **Complexity & Risk Notes**
   - $O(R + B + D \log D)$ where $R$ is live rows, $B$ is `BAD_` twins, and $D$ is top-level directory count.

---

### 3.12 `_quarantine` (`purge.py:922-1110`)

1. **Purpose & Architectural Role**
   Executes the `--apply` phase: moves each `prunable` top-level directory `root / name` into `root / ".quarantine" / name` (appending `~1`, `~2`, ... if a directory of that name already exists in `.quarantine/`), measures total bytes and unrecorded files, stamps a random generation marker into the moved tree, and appends a `"quarantine"` record to `<root>/purge-index.jsonl`.

2. **Signature, Decorators & Inputs**
   ```python
   def _quarantine(
       root: Path,
       entries: list[dict[str, Any]],
       *,
       retained: set[str],
   ) -> list[dict[str, Any]] | None:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `root: Path` — N.I.N.A. imaging root.
     - `entries: list[dict[str, Any]]` — List of `prunable` directory dicts from `_classify`, each carrying the `identity` snapshot (`device`/`inode`) taken at classification.
     - `retained: set[str]` — Frame paths the caller decided to retain; any directory containing one is skipped.

3. **Outputs & Return Semantics**
   - **Returns:** `list[dict[str, Any]] | None` — Subset of `entries` that were actually moved into `.quarantine/`, or `None` when the quarantine root is unusable (a symlink or an existing non-directory). `None` is a hard failure: nothing is moved, so the frames stay in the imaging root and `run` exits non-zero.

4. **Step-by-Step Internal Logic**
   1. **Lines 938-945:** Sets `quarantine = root / _QUARANTINE_DIR`. If `quarantine` is a symlink, or exists but is not a directory, prints `✗ {quarantine}: quarantine root is not a real directory — refusing to move anything` to `stderr` and returns `None`. This runs before any `os.rename`, so a symlinked container can never carry frames outside the imaging root.
   2. **Lines 946-953:** Builds `retained_dirs` by resolving each retained frame path relative to `root.resolve()` and keeping its first path segment.
   3. **Lines 954-982:** Iterates `for entry in entries:`. Skips a directory named in `retained_dirs` with a `⚠ retained calibration source detected` note; refuses a symlinked source with `✗ source is a symlink — kept for inspection` (the link is never renamed, and `_write_quarantine_generation` is never reached); then skips a directory that is no longer on disk (`src.is_dir()` false or `src.stat()` raising `OSError`) with a `⚠ vanished before the move` note.
   4. **Lines 983-1002:** Requires the classification identity: a non-dict `identity` is refused with `✗ no recorded directory identity — re-classify before applying`; a recorded `device`/`inode` that differs from `src.stat()` is refused with `✗ directory changed since classification`. Either refusal leaves the directory in place.
   5. **Lines 1003-1054:** Ensures `quarantine.mkdir(parents=True, exist_ok=True)`, finds a collision-free candidate (`name`, then `name~1` … `name~999`), and moves it with `os.rename`. `os.rename` is atomic and never moves `src` *inside* an existing directory. A last-instant symlink swap is detected right after the rename (`candidate.is_symlink()`) and renamed back. The moved tree is re-`stat`ed and checked with `os.path.samestat` against the pre-move source; a mismatch is reported as `moved tree identity changed` and the moved tree is never recorded.
   6. **Lines 1055-1097:** Calls `_tree_size(target)` and `_unrecorded_count(...)`, writes the generation marker with `_write_quarantine_generation(target)` (a failure keeps the moved tree unrecorded, never purgeable), and constructs the index `record` (`"action": "quarantine"`, `"dir"`, `"quarantine"`, `"frames"`, `"rejects"`, `"unrecorded"`, `"bytes"`, `"claimants"`, `"image_type_counts"`, `"pooled_calibration_counts"`, `"calibration_retention"`, the optional `"retention_receipt"`, and `"generation"` when the marker was written), then `_append_index(root, record)`.
   7. **Lines 1098-1109:** Prints `📦 {name} → {record['quarantine']}/ ...` and, if `unrecorded > 0`, prints `⚠ {name}: {unrecorded} unrecorded file(s) rode along — inspect before --purge`. Appends `entry` to `moved`.
   8. **Line 1110:** Returns `moved`.

5. **Side Effects & I/O**
   - **Filesystem Move:** Creates `<root>/.quarantine/` only when the first directory moves, and moves top-level frame directories into it.
   - **Marker Write:** Writes `.nina-purge-generation.json` inside each moved tree.
   - **Audit Log Write:** Appends one `"action": "quarantine"` JSON line per moved directory to `<root>/purge-index.jsonl`.

6. **Error Handling & Edge Cases**
   - **Unusable Container:** A pre-existing `.quarantine` symlink (or file) aborts the whole move with `None`; no frames leave the imaging root. `_purge_quarantine` independently refuses a symlinked container.
   - **Missing/Stale Identity:** A directory whose classification `stat` failed, or whose device/inode changed before the move, is not quarantined under the old PRUNE verdict; a source that is (or becomes) a symlink is refused before any marker is written.
   - **Collision Suffixing (`~1`, `~2`):** If a directory with the same name is quarantined twice across separate sessions before `--purge` is run, the `~<N>` suffix preserves both directories, and `_quarantine_gates` matches `Path(str(record["quarantine"])).name` so `name~1` is properly tracked in `purge-index.jsonl`.

7. **Complexity & Risk Notes**
   - `os.rename` within the same filesystem (`root` to `root/.quarantine`) is an O(1) atomic rename per directory, verified with `os.path.samestat` against the pre-move source. It is followed by an O(F) stat walk in `_tree_size` and `_unrecorded_count`, and the moved tree is stamped with a random generation marker before its index record is appended.

---

### 3.13 `_purge_quarantine` (`purge.py:1113-1235`)

1. **Purpose & Architectural Role**
   Executes the frame-deletion step of `--purge`: iterates through `<root>/.quarantine/`, permanently deletes **only the directories** present in `purgeable`, skips and reports everything else (held directories and loose files) with its reason, logs a `"purge"` summary record to `purge-index.jsonl`, and removes the `.quarantine` directory itself if empty.

2. **Signature, Decorators & Inputs**
   ```python
   def _purge_quarantine(
       root: Path, purgeable: dict[str, dict[str, Any]], skips: dict[str, str]
   ) -> tuple[int, int, int]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `root: Path` — N.I.N.A. imaging root.
     - `purgeable: dict[str, dict[str, Any]]` — Child names inside `.quarantine/` cleared for deletion by `_quarantine_gates`, mapped to the generation record the gates validated (marker `token` plus recorded `device`/`inode`, or an explicit `identity: token-only` record). Records with no generation are never in this mapping.
     - `skips: dict[str, str]` — Mapping from held child name to its gate refusal reason from `_quarantine_gates`.

3. **Outputs & Return Semantics**
   - **Returns:** `tuple[int, int, int]` — `(removed, skipped, failed)` counts of top-level items inside `.quarantine/`.

4. **Step-by-Step Internal Logic**
   1. **Lines 1127-1136:** Sets `quarantine = root / _QUARANTINE_DIR`. A symlink (whatever it targets, including a regular file or a dangling link) is refused first with `0, 0, 1`; only a real directory proceeds. If it is not a directory at all, prints `nothing to purge — no quarantine at {quarantine}` and returns `0, 0, 0`.
   2. **Lines 1137-1142:** Initializes `removed = files = total = skipped = failed = 0` and resolves the container (`OSError` is reported as unreadable, `0, 0, 1`).
   3. **Lines 1143-1150:** Iterates `for child in sorted(quarantine.iterdir()):`. If `not child.is_dir() or child.name not in purgeable`, increments `skipped += 1`, prints `⏭ {child.name}: kept in quarantine — {skips.get(child.name, 'not released')}`, and continues. Loose quarantine files are therefore retained for manual inspection, never unlinked.
   4. **Lines 1151-1156:** Reads `expected = purgeable[child.name]` and runs `_generation_issue(child, expected)` unconditionally, re-verifying the marker token and the recorded device/inode. A token-bearing record without a valid identity (and without the explicit `identity: token-only` marker) fails closed as malformed, as does an empty/unvalidated record (never produced by the gates). Any issue prints `✗ {child.name}: {issue}` to `stderr`, increments `failed += 1`, and keeps the child.
   5. **Lines 1157-1165:** Refuses a symlinked child or one whose resolved parent is not the quarantine root.
   6. **Lines 1166-1182:** Snapshots `before = child.stat()`, atomically renames the validated child to an unguessable `.purging-<uuid>` tombstone, and requires `os.path.samestat(before, after)`. A mismatch is reported as `quarantine tree changed during purge`, the tombstone is renamed back when the original name is free, and `failed += 1`.
   7. **Lines 1183-1191:** Re-runs `_generation_issue(tombstone, expected)` on the tombstone — the full identity, so a copied marker token with a different inode is still refused — and rolls the tombstone back on any issue.
   8. **Lines 1192-1203:** Requires the tombstone to still be a real directory (not a symlink) and only then calls `shutil.rmtree(tombstone)` after `_tree_size`. On `OSError` the tombstone is renamed back, the error is printed, and `failed += 1`.
   9. **Lines 1204-1235:** If `removed > 0:`, appends `{"at": ..., "action": "purge", "removed": removed, "files": files, "bytes": total}` to `purge-index.jsonl` and prints `🗑 purged {removed} quarantined item(s), {files} files, {_human_bytes(total)} freed`. Attempts `quarantine.rmdir()` (ignoring `OSError` when kept/failed items remain) and returns `removed, skipped, failed`. A non-zero `failed` also makes `run` skip the plan-file sweep, so a plan is never unlinked while its frames may remain in quarantine.

5. **Side Effects & I/O**
   - **Permanent Deletion:** Calls `shutil.rmtree` only on purgeable directories under `<root>/.quarantine/`, then `quarantine.rmdir()`.
   - **Audit Log Write:** Appends `"action": "purge"` record to `<root>/purge-index.jsonl`.

6. **Error Handling & Edge Cases**
   - Any directory not in `purgeable` is left completely untouched inside `.quarantine/`, as are loose files; `quarantine.rmdir()` silently fails with `OSError` (directory not empty), preserving the container.
   - A directory swapped in after the gate check is kept even if it carries a copied marker token, because the recorded device/inode is compared again after the tombstone rename.

7. **Complexity & Risk Notes**
   - $O(F)$ filesystem unlinks across all files $F$ in `purgeable` directories.

---

### 3.14 `_quarantine_gates` (`purge.py:1238-1450`)

1. **Purpose & Architectural Role**
    Re-verifies plan-file and retention-receipt gates against quarantined directories before `--purge` unlinks them (and during report-only preview). Reconstructs each quarantined directory's claiming `plan_id`s from `<root>/purge-index.jsonl` `"action": "quarantine"` records and verifies that every claimant still has a valid, non-stale archive (or a surviving `manifest.json` if its plan file was already removed). A legacy `.quarantine/` child without a complete, consistent retention receipt fails closed with `restore and re-classify`; directories moved into `.quarantine/` manually by hand (no index record) are never auto-purged either.

2. **Signature, Decorators & Inputs**
   ```python
   def _quarantine_gates(
       root: Path,
       plan_records: list[dict[str, Any]],
       by_plan: dict[str, dict[str, Any]],
       plan_names: dict[str, str],
   ) -> tuple[
       Path | None,
       dict[str, set[str]],
       dict[str, dict[str, Any]],
       dict[str, str],
       set[str],
   ]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `root: Path` — N.I.N.A. imaging root.
     - `plan_records: list[dict[str, Any]]` — Per-plan gate & selection records built in `run`.
     - `by_plan: dict[str, dict[str, Any]]` — Parsed manifests keyed by `plan_id` from `_read_manifests`.
     - `plan_names: dict[str, str]` — Mapping from `plan_id` to `plan_file.name`.

3. **Outputs & Return Semantics**
   - **Returns:** `tuple[Path | None, dict[str, set[str]], dict[str, dict[str, Any]], dict[str, str], set[str]]` — `(quarantine, claimants, purgeable, skips, indeterminate)` where:
     - `quarantine: Path | None` is `root / _QUARANTINE_DIR` if it exists as a directory, else `None`.
     - `claimants: dict[str, set[str]]` maps quarantined child folder name (e.g., `"2026-10-02"` or `"2026-10-02~1"`) to its claiming `plan_id` set from `purge-index.jsonl`.
     - `purgeable: dict[str, dict[str, Any]]` maps child names inside `.quarantine/` safe to delete to the generation record the gates validated (marker `token` plus recorded `device`/`inode`, or an explicit `identity: token-only` record). A child whose record has no generation is indeterminate and never appears here.
     - `skips: dict[str, str]` maps held child names to their refusal reason string.
     - `indeterminate: set[str]` names children whose claimant information could not be trusted.

4. **Step-by-Step Internal Logic**
   1. **Lines 1275-1277:** Checks `quarantine = root / _QUARANTINE_DIR`; if `not quarantine.is_dir():`, returns `None, {}, {}, {}, set()`.
   2. **Lines 1278-1347:** Reads `index = root / _INDEX_NAME` line by line (ignoring invalid JSON lines). For every record with `record.get("action") == "quarantine" and record.get("quarantine"):`, sets `claimants[Path(str(record["quarantine"])).name] = set(record.get("claimants") or [])`; malformed records are tracked separately so their names can never authorize deletion.
   3. **Lines 1348-1353:** Builds lookup sets/dicts from `plan_records`:
      - `stale_ids = {r["plan_id"] for r in plan_records if r["stale"]}`
      - `gate1_ids = {r["plan_id"] for r in plan_records if r["archive_ok"]}`
      - `gate1_reason = {r["plan_id"]: r["gate_reason"] for r in plan_records if not r["archive_ok"]}`
      - `file_ids = {r["plan_id"] for r in plan_records}`
   4. **Lines 1357-1450:** Iterates `for child in sorted(quarantine.iterdir()):`:
      - If `not child.is_dir():`, sets `skips[child.name] = "loose file in quarantine — inspect manually"`, adds it to `indeterminate`, and continues (loose files are never purged).
      - If the child is named by a malformed record, or any unscoped malformed record exists, sets a `malformed quarantine record — restore and re-classify` skip and adds it to `indeterminate`.
      - Looks up `ids = claimants.get(child.name)`. If `ids is None:`, sets `skips[child.name] = "no quarantine record — inspect manually"`, adds it to `indeterminate`, and continues.
      - Loops `for plan_id in sorted(ids):`:
        - If `plan_id in stale_ids:`: records `bad = f"{plan_names.get(plan_id, plan_id)} [{plan_id}: archive is stale]"` and marks the claimant indeterminate.
        - Else if `plan_id in file_ids:`: if `plan_id not in gate1_ids:`, records `bad = f"{plan_names.get(plan_id, plan_id)} [{plan_id}: {gate1_reason.get(plan_id, 'no archive folder')}]"` (a known live plan, so not indeterminate).
        - Else (`plan_id` has no live plan file in `--project-dir`): if `plan_id not in by_plan:`, records `bad = f"{plan_names.get(plan_id, plan_id)} [{plan_id}: no plan file and no manifest]"` and marks the claimant indeterminate.
      - Then validates the stored generation record: a record with no `generation` at all is `no quarantine generation — restore and re-classify` and indeterminate; otherwise `_generation_issue` checks the marker token/device/inode. The pooled-calibration counts and retention receipt are checked next; each failure sets `bad` and marks the record indeterminate.
      - If `bad` is non-empty, sets `skips[child.name] = bad`; else sets `purgeable[child.name] = generation` (the validated generation record).
   5. **Line 1450:** Returns `quarantine, claimants, purgeable, skips, indeterminate`.

   ```mermaid
   flowchart TD
       A["Start _quarantine_gates(root, plan_records, by_plan, plan_names)"] --> B{"(root / '.quarantine').is_dir()?<br/>(line 1276)"}
       B -->|No| RET_NONE["Return (None, {}, {}, {}, set())"]
       B -->|Yes| C["Read <root>/purge-index.jsonl<br/>Map Path(record['quarantine']).name -> set(record['claimants'])<br/>Build stale_ids, gate1_ids, gate1_reason, file_ids (lines 1278-1353)"]
       C --> D["For each child in sorted(quarantine.iterdir()) (line 1357)"]
       D --> E{"child.is_dir()?<br/>(line 1358)"}
       E -->|No (loose file)| F["skips + indeterminate<br/>(retained for inspection)"]
       E -->|Yes| G{"ids = claimants.get(child.name)<br/>ids is None? (line 1366)"}
       G -->|Yes| H["skips[child.name] =<br/>'no quarantine record — inspect manually'"]
       G -->|No| I["For each plan_id in sorted(ids) (line 1373)"]
       I --> J{"plan_id in stale_ids?<br/>(Gate 2 failed)"}
       J -->|Yes| BAD_STALE["bad = '... [plan_id: archive is stale]'"]
       J -->|No| K{"plan_id in file_ids?"}
       K -->|Yes| L{"plan_id in gate1_ids?<br/>(Gate 1 passed)"}
       L -->|No| BAD_G1["bad = '... [plan_id: <gate1_reason>]'"]
       L -->|Yes| NEXT_ID["Check next plan_id (or pass)"]
       K -->|No (plan file already removed)| M{"plan_id in by_plan?<br/>(manifest exists)"}
       M -->|No| BAD_NOMAN["bad = '... [plan_id: no plan file and no manifest]'"]
       M -->|Yes| NEXT_ID
       BAD_STALE & BAD_G1 & BAD_NOMAN --> RECORD_SKIP["skips[child.name] = bad"]
       NEXT_ID -->|All ids passed| RECORD_OK["purgeable[child.name] = generation"]
       F & H & RECORD_SKIP & RECORD_OK --> OUT["Return (quarantine, claimants, purgeable, skips, indeterminate)"]
   ```

5. **Side Effects & I/O**
   - **Disk Read:** Reads `<root>/purge-index.jsonl` and lists `<root>/.quarantine/`.

6. **Error Handling & Edge Cases**
   - **Orphaned Quarantine Entries (`ids == set()`):** If a quarantined directory contained only preserved orphan frames or `BAD_` rejects (`claimants == []` in `purge-index.jsonl`), `ids` is `set()` (not `None`), the inner `for plan_id in sorted(ids):` loop runs 0 times, `bad` remains `""`, and the directory is added to `purgeable`.
   - **Manually Quarantined Directories (`ids is None`):** If a user manually moved a folder into `.quarantine/`, `claimants.get(child.name)` is `None`, so `_quarantine_gates` refuses to delete it (`"no quarantine record — inspect manually"`).
   - **Records Without a Generation:** A quarantine record with no `generation` field carries no identity to bind to the tree, so it is kept (`"no quarantine generation — restore and re-classify"`) and marked indeterminate; the basename alone never authorizes deletion.
   - **Incomplete Token Identity:** A token-bearing generation record must also carry usable `device`/`inode` (or the explicit `identity: token-only` marker written when the platform has no usable inode). A token with missing/malformed identity fields fails closed as `"malformed quarantine record — restore and re-classify"`.

7. **Complexity & Risk Notes**
   - $O(L + Q \cdot C)$ where $L$ is lines in `purge-index.jsonl`, $Q$ is items in `.quarantine/`, and $C$ is claimants per directory.

---

### 3.15 `_sweep_plan_files` (`purge.py:1453-1549`)

1. **Purpose & Architectural Role**
   Evaluates and (when `purge=True`) unlinks each project `plan.json` file as the **final** step per plan—only after its archive gates pass (`not stale and archive_ok`), none of its quarantined directories remain in `.quarantine/` (`plan_id not in held_claimants`), and none of its lights or uniquely owned selected frames still exist on disk (`purge=True`) or in a held directory (`purge=False` preview). Retained shared calibration is skipped for this plan-file presence check; it does not block plan retirement.

2. **Signature, Decorators & Inputs**
   ```python
   def _sweep_plan_files(
       records: list[dict[str, Any]],
       *,
       root: Path,
       dirs: list[dict[str, Any]],
       held_claimants: set[str],
       purge: bool,
   ) -> tuple[int, int, int]:
   ```
   - **Decorators:** None.
   - **Parameters:**
     - `records: list[dict[str, Any]]` — `plan_records` list built in `run`.
     - `root: Path` (keyword-only) — N.I.N.A. imaging root.
     - `dirs: list[dict[str, Any]]` (keyword-only) — Directory verdict list from `_classify`.
     - `held_claimants: set[str]` (keyword-only) — Set of `plan_id`s whose quarantined directories were kept in `.quarantine/`.
     - `purge: bool` (keyword-only) — `True` under `--purge` (actually unlinks files and writes `"action": "plan-file"` records to `purge-index.jsonl`); `False` in report-only preview mode.
   - **Inner Helper (`index_plan_file`, `purge.py:1070-1163`):**
     ```python
     def index_plan_file(
         record: dict[str, Any],
         plan_file: Path,
         *,
         deleted: bool,
         reason: str | None = None,
     ) -> None:
     ```
     Appends `{"at": ..., "action": "plan-file", "plan_id": record["plan_id"], "plan_file": str(plan_file), "folder": record["folder"], "plan_file_deleted": deleted, "reason"?: reason}` to `<root>/purge-index.jsonl`.

3. **Outputs & Return Semantics**
   - **Returns:** `tuple[int, int, int]` — `(removed, kept, failed)` counts of evaluated plan files.

4. **Step-by-Step Internal Logic**
   1. **Lines 1094-1096:** Builds `verdict_by_dir = {entry["dir"]: entry["verdict"] for entry in dirs}`, resolves `root_resolved = root.resolve()`, and initializes `removed = kept = failed = 0`.
   2. **Lines 1098-1116:** Defines inner helper `index_plan_file`.
   3. **Lines 1117-1143:** Iterates `for record in records:`:
      - Checks `plan_file = record["file"]`; if `not plan_file.is_file():`, continues (already gone).
      - Determines `reason = ""`:
        - If `record["stale"] or not record["archive_ok"]:`: sets `reason = record["gate_reason"]`.
        - Else if `record["plan_id"] in held_claimants:`: sets `reason = "frames still in quarantine"`.
        - Else loops `for path in record["selected"]:` and skips retained shared calibration, which is not this plan's uniquely owned data:
          - If `not Path(path).is_file():`, continues (frame is gone).
          - If `purge:`: sets `reason = "frames still present"` and breaks (under `--purge`, any frame still on disk in the imaging root means it wasn't quarantined+purged yet).
          - Else (report-only preview): resolves `top = frame.resolve().relative_to(root_resolved).parts[0]`; if outside `root` or `verdict_by_dir.get(top) != "prune"`, sets `reason = "frames still present"` and breaks.
   4. **Lines 1144-1149:** If `reason` is non-empty: increments `kept += 1`, prints `⏭ kept plan file {plan_file} ({reason})`, and (if `purge=True`) calls `index_plan_file(record, plan_file, deleted=False, reason=reason)`, then continues.
   5. **Lines 1150-1152:** If `not purge:` (report-only preview and `reason == ""`): prints `🗄 would remove plan file {plan_file}` and continues.
   6. **Lines 1153-1162:** Calls `plan_file.unlink()`. On `OSError as exc:`, prints `✗ cannot remove plan file {plan_file}: {exc}` to `stderr`, increments `failed += 1`, and logs `index_plan_file(..., deleted=False, reason=str(exc))`. On success, increments `removed += 1`, prints `🗄 removed plan file {plan_file}`, and logs `index_plan_file(..., deleted=True)`.
   7. **Line 1163:** Returns `removed, kept, failed`.

5. **Side Effects & I/O**
   - **Filesystem Unlink (when `purge=True`):** Unlinks `plan_file` and appends `"action": "plan-file"` records to `<root>/purge-index.jsonl`.

6. **Error Handling & Edge Cases**
   - Guarantees that a plan file is **never** unlinked while any of its lights or uniquely owned selected frames remain in the imaging root or in `.quarantine/`. Per decision D1, retained shared calibration does not keep the plan file alive.

7. **Complexity & Risk Notes**
   - $O(P \cdot S)$ where $P$ is plan count and $S$ is selected frames per plan.

---

### 3.16 `_build_parser` (`purge.py:1169-1243`)

1. **Purpose & Architectural Role**
   Constructs and returns the `argparse.ArgumentParser` for the `nina-purge` CLI.

2. **Signature, Decorators & Inputs**
   ```python
   def _build_parser() -> argparse.ArgumentParser:
   ```
   - **Decorators:** None.
   - **Parameters:** None.

3. **Outputs & Return Semantics**
   - **Returns:** `argparse.ArgumentParser` configured with `prog="nina-purge"` and 7 optional flag groups (`--dest`, `--imaging-root`, `--project-dir`, `--apply`, `--purge`, `--purge-calibration` / `--no-purge-calibration`, `--calibration-retention-days`).

4. **Step-by-Step Internal Logic**
   1. **Lines 1170-1187:** Instantiates `argparse.ArgumentParser` with `prog="nina-purge"`, description, `RawDescriptionHelpFormatter`, and example epilog.
   2. **Lines 1188-1242:** Adds `"--dest"` (`default=".archive"`), `"--imaging-root"` (`default=None), `"--project-dir"` (`default=None), `"--apply"` (`action="store_true"`), `"--purge"` (`action="store_true"`), `"--purge-calibration"` (`argparse.BooleanOptionalAction`, default `True`, also accepts `"--no-purge-calibration"`), and `"--calibration-retention-days"` (positive integer, default `365`).
   3. **Line 1243:** Returns `parser`.

5. **Side Effects & I/O**
   - None.

6. **Error Handling & Edge Cases**
   - Accepts no positional arguments; any unexpected positional argument triggers `argparse` exit code `2`.

7. **Complexity & Risk Notes**
   - $O(1)$.

---

### 3.17 `run` (`purge.py:1246-1668`)

1. **Purpose & Architectural Role**
   Top-level async orchestrator for `nina-purge`. Resolves paths and containment, reads imaging CSVs and archive manifests, loads all project plans (aborting immediately if any plan-shaped JSON fails to load so claims are never guessed), evaluates the plan-file gates and live completeness/waiver claimant-release status, applies the calibration-retention policy while classifying top-level directories, checks N.I.N.A. sequence idle state if mutating, executes `--apply` and/or `--purge` (or a report-only preview), and returns the exit code.

2. **Signature, Decorators & Inputs**
   ```python
   async def run(args: argparse.Namespace) -> int:
   ```
   - **Decorators:** None (`async def`).
   - **Parameters:** `args: argparse.Namespace` — Parsed CLI arguments from `_build_parser()`.

3. **Outputs & Return Semantics**
   - **Returns:** `int` — `0` on success (or idempotent `--purge`), `1` on any error, stale-archive refusal, or when nothing actionable was found in report/`--apply` mode.

4. **Step-by-Step Internal Logic**
   1. **Lines 1253-1286 (Path & Containment Setup):** Resolves `project_dir` and `dest`, awaits `root = await _resolve_root(args)` (returning `1` on `PurgeError`), and verifies `if _inside(dest, root): return 1`.
    2. **Lines 1288-1333 (CSV & Manifest Read):** Calls `rows, dropped_rows = read_imaging_csv(root=root, image_type=None, report_dropped=True)` (returning `1` on `FileNotFoundError`). Calls `_read_manifests(dest)` for `(by_plan, preserved, junk_sources, ordinary_calibration, manifest_warnings)` and prints any `manifest_warnings` to `stderr`.
   3. **Lines 1348-1408 (Load Plans, Run Gates, Build Claims):**
      - Iterates over `[p for p in plan_utils.plan_files(project_dir) if not _inside(p, dest)]`.
      - Awaits `plan_utils.load_plan(str(plan_file))`. On failure, if `_looks_like_plan_file(plan_file)` is `True`, appends to `errors`; else increments `ignored += 1`.
      - Calls `_plan_file_gate(plan_file, plan, dest)` (catching `ArchiveError` into `errors`). If `stale` is `True`, appends `(plan_file, gate_reason)` to `refusals`.
      - Calls `selected = _select_frames(plan, rows, now)`, appends to `plan_records`, and adds `plan_id` to `claims[_norm(file_path)]` for every selected frame.
       - **Lines 1398-1408 (Unknown-Claims Abort):** If `errors` is non-empty, prints `✗ {plan_file.name}: {reason} — purge refuses to guess this plan's claims` to `stderr` and returns `1` immediately before touching anything.
    4. **Lines 1410-1418 (Stale Refusal Reporting):** If `refusals` is non-empty, prints `✗ {plan_file.name}: {reason} — refusing to release or remove this plan's frames or file` to `stderr` and continues sweeping other plans.
    5. **Lines 1428-1453 (Compute `released` Set):** For each unique `plan_id` in `plan_records`:
      - If `any(r["stale"] for r in records)`: records `notes[plan_id] = "archive is stale..."` and continues.
      - If `by_plan.get(plan_id) is None`: records `notes[plan_id] = "not archived"` and continues.
      - If no record for `plan_id` has `archive_ok=True`: records `notes[plan_id] = records[0]["gate_reason"]` and continues.
      - Checks `waived = manifest.get("complete") is False` and `report = plan_done(passing[0]["plan"], rows, now=now, inventory=inventory)`. If `waived or report.done`, adds `plan_id` to `released`; else records `notes[plan_id] = f"archived, incomplete now ({deficit})"`. `report.done` is the age-independent archive-done predicate, so an archive that leaned on out-of-window calibration releases that plan's claims; physical-source pruning still requires the separate retention gate.
    6. **Lines 1455-1520 (`BAD_` Twins & Verdict Table):** Resolves `BAD_` twins from `dropped_rows` into `rejects` (or increments `gone`), calls `dirs, outside = _classify(...)`, and prints the `🔍` directory verdict table (`✂️ ` `PRUNE` vs. `🔒` `HOLD`).
    7. **Lines 1536-1544 (Idle Sequence Gate):** If `root_wants_mutation = (args.apply and prunable) or args.purge` is `True`, awaits `allowed, message = await _idle_state()`. If `not allowed`, prints `✗ {message}` to `stderr` and sets `errors_occurred = True`.
    8. **Lines 1931-1957 (`--apply` Execution):** If `args.apply and prunable and not errors_occurred`, calls `moved = _quarantine(root, prunable, retained=retained)`. A `None` return (unusable quarantine root) sets `errors_occurred = True`; otherwise adds `actionable += len(moved)` and prints the `✅` quarantine summary and `📌` `NEVER_SHOT` plan-file hint.
    9. **Lines 1961-2017 (`--purge` Execution):** If `args.purge and not errors_occurred`:
      - Calls `_quarantine_gates(root, plan_records, by_plan, plan_names)`.
      - Calls `purged, kept_dirs, failed = _purge_quarantine(root, purgeable, skip_reasons)` and adds `actionable += purged` (setting `errors_occurred = True` if `kept_dirs or failed`).
      - Collects `held_ids` from any remaining children in `quarantine_dir`, calls `swept, _kept, sweep_failed = _sweep_plan_files(..., purge=True)`, and adds `actionable += swept` (setting `errors_occurred = True` if `sweep_failed`).
    10. **Lines 2019-2050 (Report-Only Preview):** If `not (args.apply or args.purge)`, sets `actionable += len(prunable)` and runs `_quarantine_gates` + `_sweep_plan_files(..., purge=False)` to preview quarantine skips and plan-file removals. No `--dry-run` flag is needed or provided.
    11. **Lines 1659-1668 (Exit Code):** If `errors_occurred or refusals:`, returns `1`. If `actionable == 0:`, prints `🔍 nothing to do` and returns `0 if args.purge else 1`. Otherwise returns `0`.

   ```mermaid
   flowchart TD
      START["run(args)"] --> INIT["Resolve project_dir, dest, root<br/>Verify not _inside(dest, root)<br/>read_imaging_csv(report_dropped=True)<br/>_read_manifests(dest) -> by_plan, preserved (lines 1253-1333)"]
      INIT --> LOAD["Discover &amp; load all project plans outside dest<br/>Run _plan_file_gate() &amp; _select_frames() -> claims, plan_records<br/>(lines 1348-1397)"]
      LOAD --> ERR_CHK{"Any broken plan-shaped JSON<br/>or bad folder name? (line 1357)"}
      ERR_CHK -->|Yes| ABORT["Print ✗ purge refuses to guess claims &amp; return 1 (lines 1398-1408)"]
      ERR_CHK -->|No| REL["Compute released plan_ids:<br/>not stale AND manifest exists AND archive_ok<br/>AND (manifest complete==False OR plan_done done)<br/>(lines 1428-1453)"]
      REL --> CLASS["_classify() top-level dirs &amp; print ✂️ PRUNE / 🔒 HOLD table<br/>(lines 1455-1520)"]
      CLASS --> IDLE{"(args.apply and prunable)<br/>or args.purge? (line 1537)"}
      IDLE -->|Yes| IDLE_CHK["await _idle_state()<br/>If sequence RUNNING -> errors_occurred = True (lines 1538-1544)"]
      IDLE -->|No| MODE{"Check Mode Flags"}
      IDLE_CHK --> MODE
      MODE -->|--apply| APPLY["_quarantine(root, prunable) -> .quarantine/<br/>Append quarantine records to purge-index.jsonl<br/>actionable += len(moved) (lines 1546-1571)"]
      MODE -->|--purge| PURGE["_quarantine_gates() -> _purge_quarantine()<br/>Collect remaining held_ids in .quarantine/<br/>_sweep_plan_files(purge=True) -> unlink plan.json last<br/>actionable += purged + swept (lines 1573-1617)"]
      MODE -->|Report-only (neither)| DRY["actionable += len(prunable)<br/>Preview _quarantine_gates() &amp; _sweep_plan_files(purge=False)<br/>(lines 1619-1657)"]
      APPLY & PURGE & DRY --> EXIT["If errors_occurred or refusals: return 1<br/>If actionable == 0: return 0 if args.purge else 1<br/>Else: return 0 (lines 1659-1668)"]
   ```

5. **Side Effects & I/O**
   - Reads N.I.N.A. profile/sequence status (optional), walks imaging root CSVs, reads archive manifests and project plans, and (under `--apply` / `--purge`) mutates `<root>/.quarantine/`, `<root>/purge-index.jsonl`, and project `plan.json` files.

6. **Error Handling & Edge Cases**
    - **Combined `--apply --purge` Invocation:** Because `if args.apply ...` (`1546`) and `if args.purge ...` (`1573`) are sequential `if` blocks, passing both `--apply` and `--purge` in a single invocation quarantines prunable directories first and then immediately purges `.quarantine/` and sweeps plan files in the same run.
    - **Idempotent `--purge`:** Running `nina-purge --purge` when everything has already been purged (`actionable == 0` and no errors/refusals) prints `🔍 nothing to do` and returns `0` (`purge.py:1661-1667`).

7. **Complexity & Risk Notes**
   - Single walk over imaging CSVs plus $O(L \cdot P \cdot R)$ in-memory selection across $L$ plans, $P$ pointings, and $R$ CSV rows.

---

### 3.18 `main` (`purge.py:1671-1678`)

1. **Purpose & Architectural Role**
   Synchronous CLI entrypoint registered as `nina-purge` in `pyproject.toml:62` and invoked by `if __name__ == "__main__":` (`purge.py:1922-1933`).

2. **Signature, Decorators & Inputs**
   ```python
   def main(argv: list[str] | None = None) -> int:
   ```
   - **Decorators:** None.
   - **Parameters:** `argv: list[str] | None = None` — Optional CLI argument list; defaults to `sys.argv[1:]`.

3. **Outputs & Return Semantics**
   - **Returns:** `int` — Exit code from `run(args)` (`0` or `1`), or `SystemExit(2)` from `argparse`.

4. **Step-by-Step Internal Logic**
   1. **Line 1677:** Parses CLI arguments via `args = _build_parser().parse_args(argv)`.
   2. **Line 1678:** Runs `return asyncio.run(run(args))`.

5. **Side Effects & I/O**
   - Starts an `asyncio` event loop and executes `run(args)`.

6. **Error Handling & Edge Cases**
   - `argparse` raises `SystemExit(2)` on invalid flags.

7. **Complexity & Risk Notes**
   - $O(1)$ synchronous entrypoint wrapper.

---

## What purge will and will not delete

> **What purge will and will not delete.** `--apply` moves eligible *top-level directories*, never individual files: if any recorded frame in a directory is held, the whole directory stays. Ordinary pooled `DARK/BIAS/FLAT` sources are eligible for reclamation by default after every current claimant releases and their `ExposureStartUTC` meets the 365-day retention age; `--no-purge-calibration` retains them. The verified-receipt JUNK exception is described in the table below. The archive under `--dest` is never touched, and its per-plan copies are not reused by `load_sequence`.

| Type / path | Preserved required | All claimants released required | Default result | Flag that changes it |
|---|---:|---:|---|---|
| `LIGHT` frame | yes | yes | prune-eligible | none |
| ordinary `DARK` | yes | yes | eligible when age-qualified | `--no-purge-calibration` retains |
| ordinary `BIAS` | yes | yes | eligible when age-qualified | `--no-purge-calibration` retains |
| ordinary `FLAT` | yes | yes | eligible when age-qualified | `--no-purge-calibration` retains |
| source archived as `JUNK` in a manifest with a verified `archive_integrity` receipt | yes | yes (if claimed) | prune-eligible, no age gate unless also listed as ordinary calibration | none — the explicit exception |
| `BAD_` reject twin | no | no | non-blocking, rides with directory | none |
| sidecar CSV (`ImageMetaData.csv`, `WeatherData.csv`, `AcquisitionDetails.csv`) | no | no | not classified, rides | none |
| unrecorded file | no | no | not classified, rides if directory moves; unrecorded-only directory held | none |
| project `plan.json` | archive `plan.json` + byte identity + outside `--dest` | non-retained selected sources gone (retained calibration excluded) | kept until `--purge` gates pass | `--purge` (see §6.1) |
| archive folder under `--dest` | n/a | n/a | never deleted or modified | none |

One held row holds the whole top-level directory. `BAD_` twins, sidecars, and unrecorded files ride along with a moved directory; `plan.json` is removed last. For the project `plan.json` row, retained shared calibration is excluded from the presence check; the plan's lights and uniquely owned frames still gate removal. There is no cloud verification in the CLI.

### Calibration flags and authorization chain

Ordinary pooled `DARK/BIAS/FLAT` reclamation is enabled by default when each source is preserved, every discovered claimant is released, and its `ExposureStartUTC` is at least the retention age. `--no-purge-calibration` opts out and retains ordinary calibration; the existing `--purge-calibration` flag remains accepted to explicitly request the default policy. `--calibration-retention-days N` sets the age (positive integer; default `365`); changing it does not enable or disable reclamation. Missing, blank, malformed, or future timestamps never expire. `DARKFLAT` is not a recognized frame type; it produces a warning only and does not change a verdict. Report-only remains the default action; nothing moves without `--apply` and nothing is deleted without `--purge`. An `--apply` receipt records the policy used for the quarantine move; a later `--purge` uses that receipt to authorize deletion. `--apply --purge --purge-calibration --calibration-retention-days 365` may also perform both phases in one invocation.

### Legacy quarantine

A quarantine child with no retention receipt is kept with the diagnostic `restore and re-classify`, because its frame type and age cannot be proven. Restore it from `.quarantine/` to the imaging root, then re-classify it.
