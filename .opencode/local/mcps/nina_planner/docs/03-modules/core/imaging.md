# `nina_planner.imaging` — Visible Tree Walks, Windows Drive Mapping & `ImageMetaData.csv` Attribution

[⬆️ Up to Atlas Index](../../README.md) · [⬆️ Core Package](./README.md) · **Callees:** [`nina_utils.py`](./nina_utils.md) · **Callers:** [`metadata.py`](./metadata.md) · [`plan_utils.py`](./plan_utils.md) · [`system_time.py`](./system_time.md) · [`models/profile.py`](../models/profile.md) · [`tools/plans.py`](../tools/plans.md) · [`archive.py`](../cli/archive.md) · [`purge.py`](../cli/purge.md)

---

## 1. Module Overview

| Attribute | Value |
|---|---|
| **Source File** | `.opencode/local/mcps/nina_planner/nina_planner/imaging.py` |
| **Line Count** | 523 lines |
| **Architectural Layer** | Core Domain Service — Filesystem Traversal, Cross-Platform Path Mapping & Session Metadata CSV Ingestion |
| **Package** | `nina_planner` |

### Purpose & Module Docstring (`imaging.py:1-8`)

`imaging.py` is the filesystem ingestion layer for N.I.N.A.'s Session Metadata plugin outputs (`ImageMetaData.csv` and `WeatherData.csv`) and cross-platform path translation. It enforces three core guarantees across the system:
1. **Pruned Tree Traversal (`_prunable_dir`, `_walk_visible`, `visible_rglob`):** Every directory walk skips hidden dot-directories (`.git`, `.opencode`, `.venv`, `.quarantine`, SMB `.snapshot`, macOS `.Trashes`) and dependency/cache trees (`node_modules`, `__pycache__`) in place, preventing snapshot/quarantine copies from duplicating CSV rows or inflating frame counts, and avoiding symlink cycles (`followlinks=False`).
2. **Windows-to-Host Drive Rebasing (`windows_to_local`):** Translates Windows drive-rooted paths (`Z:\landing\...`) written by N.I.N.A. onto POSIX/WSL/macOS mount points via `NINA_DRIVE_MOUNT` (defaulting to `/mnt/<drive>`).
3. **Existence-Gated, Unique-Path Attribution (`read_imaging_csv`):** Drops any row whose recorded `file_path` no longer exists, then deduplicates surviving metadata by `canonical_file_identity` across CSVs and frame types. Identical rows keep the first stable traversal occurrence; conflicting matching or ownership metadata excludes the entire source identity and is returned by the internal detailed reader as a metadata-conflict diagnostic, not as a missing file. `report_dropped=True` still exposes genuinely absent/`BAD_` rows to `nina-archive` and `nina-purge`.

### Inbound Callers

| Caller Module | Imported Symbols | Call Sites & Usage Context |
|---|---|---|
| `nina_planner/metadata.py` | `read_imaging_csv` (`8`) | `read_metadata` (`65`) runs `read_imaging_csv(root=root, image_type=image_type)` in a worker thread. |
| `nina_planner/plan_utils.py` | `_walk_visible` (`20`) | `plan_files` (`252`) walks visible directories under `plan_dir`. |
| `nina_planner/models/profile.py` | `windows_to_local` (`11`) | `ObservatoryProfile.local_image_save_path` (`128`) translates `self.image_save_path`. |
| `nina_planner/system_time.py` | `windows_to_local` (`18`) | `get_launcher_paths` (`110`) maps Windows `%TEMP%` into a WSL-local path. |
| `nina_planner/tools/plans.py` | `_prunable_dir`, `_walk_visible` (`15-18`) | `_count_fits` (`462`) and `audit_plans` (`994`, `1006`) prune hidden/tool dirs during orphan and `BAD_` FITS scans. |
| `nina_planner/archive.py` | `_read_imaging_csv_detailed`, `read_weather_rows` | `_merge_weather` calls `read_weather_rows`; `run` consumes active rows, dropped rows, and conflict diagnostics from the detailed reader. |
| `nina_planner/purge.py` | `_prunable_dir`, `read_imaging_csv` (`107`) | `_classify` calls `_prunable_dir` (`349`); `run` calls `read_imaging_csv(root=root, image_type=None, report_dropped=True)` (`797-798`). |

### Outbound Imports

| Category | Import Statement | Line(s) | Purpose |
|---|---|---|---|
| **Future** | `from __future__ import annotations` | `10` | Postponed evaluation of type annotations. |
| **Stdlib** | `import csv` | `12` | `csv.DictReader` in `_read_csv`. |
| **Stdlib** | `import os` | `13` | `os.walk` in `_walk_visible` and `os.environ.get("NINA_DRIVE_MOUNT")` in `windows_to_local`. |
| **Stdlib** | `import sys` | `14` | Checks `sys.platform == "win32"` in `windows_to_local`. |
| **Stdlib** | `from collections.abc import Iterator` | `15` | Return type for `_walk_visible`. |
| **Stdlib** | `from pathlib import Path, PureWindowsPath` | `16` | Host path operations (`Path`) and platform-independent Windows path parsing (`PureWindowsPath`). |
| **Stdlib** | `from typing import Any, Literal, overload` | `17` | `@overload` signatures and `Literal[False]` / `Literal[True]` typing for `read_imaging_csv`. |
| **Internal** | `from .nina_utils import to_snake` | `19` | Normalizes PascalCase CSV header column names to `snake_case` in `_read_csv`. |

### Module-Level Constants (`imaging.py:32-60`)

| Constant | Line | Type | Value | Purpose |
|---|---:|---|---|---|
| `_PRUNED_DIR_NAMES` | `32` | `frozenset[str]` | `frozenset({"node_modules", "__pycache__"})` | Explicit non-dot directory names excluded from every directory walk alongside any directory starting with `"."`. |
| `FRAME_TYPES` | `36` | `tuple[str, ...]` | `("light", "dark", "bias", "flat")` | The four canonical lowercase frame types recognized during `ImageMetaData.csv` ingestion. |
| `_FRAME_TYPES_UPPER` | `37` | `tuple[str, ...]` | `("LIGHT", "DARK", "BIAS", "FLAT")` | Uppercase tuple derived from `FRAME_TYPES` (`tuple(t.upper() for t in FRAME_TYPES)`) for fast membership checks in `read_imaging_csv` when `image_type=None`. |
| `_MAX_DETECTED_STARS_DIGITS` | `46` | `int` | `19` | Maximum decimal-digit magnitude (`Decimal.adjusted() < 19`) accepted by `_detected_stars_count`; larger exponents or literals are rejected before `to_integral_value`/`int` could allocate them. Exact zero is returned before this bound, so `0`, `0.0`, `0e19`, and `-0` all parse as one count. |
| `_FINGERPRINT_PLAN_TOKEN_RE` | `56-60` | `re.Pattern[str]` | Zero-width delimiter lookarounds over `[A-Za-z0-9.\-]+` | Fingerprint-only plan-token parser used by `_parsed_plan_tokens` for duplicate comparison; it accepts leading `.`/`-` IDs and single shared delimiters, and never participates in attribution or progress credit. |

### Overloads (`imaging.py:411-420`)

`read_imaging_csv` defines two `@overload` signatures so static type checkers (`mypy`) resolve the exact return type based on the `report_dropped` keyword literal:
1. **`report_dropped: Literal[False] = False` (`411-414`):**
   ```python
   @overload
   def read_imaging_csv(
       root: Path, image_type: str | None, *, report_dropped: Literal[False] = False
   ) -> list[dict[str, Any]]: ...
   ```
2. **`report_dropped: Literal[True]` (`417-420`):**
   ```python
   @overload
   def read_imaging_csv(
       root: Path, image_type: str | None, *, report_dropped: Literal[True]
   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]: ...
   ```

---

## 2. Classes, Data Models & Exceptions

`imaging.py` defines **no classes, Pydantic models, or custom exception subclasses**.
- Raises standard `FileNotFoundError` from `_require_root` when the imaging root directory is missing or not a directory.

---

## 3. Function & Method Reference

| Symbol | Kind | Lines | Summary |
|---|---|---|---|
| [`_prunable_dir`](#31-_prunable_dir) | `def` | `63-65` | Returns `True` if a directory name starts with `"."` or is in `_PRUNED_DIR_NAMES`. |
| [`_walk_visible`](#32-_walk_visible) | `def` | `68-81` | Pruned, deterministic depth-first `os.walk` generator over visible directories. |
| [`visible_rglob`](#33-visible_rglob) | `def` | `84-91` | Finds all files with exact name `name` under `root` in visible directories. |
| [`windows_to_local`](#34-windows_to_local) | `def` | `94-110` | Maps Windows drive paths onto the local host filesystem via `NINA_DRIVE_MOUNT` or `/mnt/<drive>`. |
| [`read_weather_rows`](#35-read_weather_rows) | `def` | `113-132` | Reads `WeatherData.csv` in `type_dir` into an `exposure_number`-keyed dict, degrading to `{}` on error. |
| [`_read_csv`](#36-_read_csv) | `def` | `135-137` | Reads a UTF-8/BOM CSV file via `csv.DictReader` and converts column keys with `to_snake`. |
| [`_resolve_image_path`](#37-_resolve_image_path) | `def` | `140-153` | Maps `file_path` via `windows_to_local` and resolves relative paths against candidate `bases`. |
| [`_resolve_existing_file`](#38-_resolve_existing_file) | `def` | `156-165` | Resolves `file_path` via `_resolve_image_path` and returns it only if `Path(resolved).is_file()` is `True`. |
| [`canonical_file_identity`](#39-canonical_file_identity) | `def` | — | Produces a normalized absolute host path identity after Windows mapping and relative-path resolution. |
| [`deduplicate_imaging_rows`](#310-deduplicate_imaging_rows) | `def` | — | Collapses matching canonical-path rows and returns conflicts with source-path diagnostics. |
| [`_require_root`](#311-_require_root) | `def` | `395-408` | Raises `FileNotFoundError` with an operator hint if `root.is_dir()` is `False`. |
| [`_read_imaging_csv_detailed`](#312-_read_imaging_csv_detailed) | `def` | — | Internal archive interface returning `(rows, dropped, diagnostics)`. |
| [`read_imaging_csv`](#313-read_imaging_csv) | `def` | `411-459` | Walks visible CSVs, verifies file existence, deduplicates unique source identities, and returns attributed rows (plus optional dropped rows). |

---

### 3.1 `_prunable_dir`

**Location:** `nina_planner/imaging.py:63-65`

#### 1. Purpose & Architectural Role
Predicate deciding whether a directory name must be excluded from every filesystem walk in `nina_planner`. Shared by `_walk_visible` (`80`), `tools/plans.py` (`994`), and `purge.py` (`349`). Notably, `nina-purge` quarantines folders into `<imaging-root>/.quarantine/<dir>`, which starts with `"."`, so `_prunable_dir` automatically hides quarantined frames from every subsequent attribution and audit scan.

#### 2. Signature, Decorators & Inputs
```python
def _prunable_dir(name: str) -> bool:
```
- **`name` (`str`):** Single directory basename (not a full path).

#### 3. Outputs & Return Semantics
- Returns `True` if `name.startswith(".")` or `name in _PRUNED_DIR_NAMES` (`{"node_modules", "__pycache__"}`); `False` otherwise.

#### 4. Step-by-Step Internal Logic
1. **Check prefix and set membership (`65`):** `return name.startswith(".") or name in _PRUNED_DIR_NAMES`.

#### 5. Side Effects & I/O
- Pure in-memory string check; no I/O.

#### 6. Error Handling & Edge Cases
- Expects a single path component (`name`), not a multi-segment path.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(1)$ average time.

---

### 3.2 `_walk_visible`

**Location:** `nina_planner/imaging.py:68-81`

#### 1. Purpose & Architectural Role
Generator wrapping `os.walk(root)` that prunes hidden and tool directories in place (`dirnames[:] = ...`) before descending, sorts both `dirnames` and `filenames` deterministically, and never follows directory symlinks (`os.walk` default `followlinks=False`).

#### 2. Signature, Decorators & Inputs
```python
def _walk_visible(root: Path) -> Iterator[tuple[Path, list[str]]]:
```
- **`root` (`Path`):** Root directory to walk.

#### 3. Outputs & Return Semantics
- Yields `(Path(dirpath), sorted(filenames))` tuples in deterministic depth-first lexicographical directory order for `root` and every visible subdirectory beneath it.

#### 4. Step-by-Step Internal Logic
1. **Iterate `os.walk(root)` (`79`):** Loops `for dirpath, dirnames, filenames in os.walk(root):` (top-down by default, `followlinks=False`).
2. **In-place prune and sort `dirnames` (`80`):** Assigns `dirnames[:] = sorted(d for d in dirnames if not _prunable_dir(d))` so `os.walk` never enters pruned subdirectories and visits remaining subdirectories in alphabetical order.
3. **Yield current directory and sorted filenames (`81`):** `yield Path(dirpath), sorted(filenames)`.

#### 5. Side Effects & I/O
- Reads directory entries lazily via `os.scandir` inside `os.walk`.

#### 6. Error Handling & Edge Cases
- **Non-existent `root`:** `os.walk` yields nothing and stops cleanly without raising (callers that require `root` to exist call `_require_root(root)` first).
- **Hidden files:** Only *directories* are filtered by `_prunable_dir`; hidden files inside a visible directory are yielded in `sorted(filenames)` (`81`).

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(V + F \log F)$ over visible directories $V$ and their files $F$; pruned subtrees (`node_modules`, `.git`, `.snapshot`, `.quarantine`) are never traversed ($O(1)$ skip at parent level).

---

### 3.3 `visible_rglob`

**Location:** `nina_planner/imaging.py:84-91`

#### 1. Purpose & Architectural Role
Pruned replacement for `root.rglob(name)` (when `name` is an exact filename rather than a wildcard pattern) using `_walk_visible`. Used by `read_imaging_csv` (`478`) to locate every `ImageMetaData.csv` under the imaging root in deterministic order while ignoring `.quarantine/`, `.snapshot/`, `.Trashes/`, etc.

#### 2. Signature, Decorators & Inputs
```python
def visible_rglob(root: Path, name: str) -> list[Path]:
```
- **`root` (`Path`):** Root directory to search.
- **`name` (`str`):** Exact filename to match (e.g., `"ImageMetaData.csv"`).

#### 3. Outputs & Return Semantics
- Returns `list[Path]` of matching file paths in depth-first sorted directory order.

#### 4. Step-by-Step Internal Logic
1. **List comprehension over `_walk_visible` (`89-90`):** Returns `[directory / name for directory, names in _walk_visible(root) if name in names]`.

#### 5. Side Effects & I/O
- Traverses visible directory tree under `root`.

#### 6. Error Handling & Edge Cases
- Note that `name in names` tests exact filename equality, not glob pattern matching.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(\text{total entries in visible directories})$.

---

### 3.4 `windows_to_local`

**Location:** `nina_planner/imaging.py:94-110`

#### 1. Purpose & Architectural Role
Maps a Windows path string recorded by N.I.N.A. (either in the profile's `ImageSavePath`, in `ImageMetaData.csv`'s `FilePath` column, or from Windows `%TEMP%`) onto the host filesystem where `nina_planner` is running.
- On Windows (`sys.platform == "win32"`), returns `Path(windows_path)` unchanged.
- On POSIX hosts (macOS, Linux, WSL), parses drive-rooted paths (`C:\...`, `Z:/...`) with `PureWindowsPath` and rebases the path components after the drive root onto `drive_mount` (or `os.environ.get("NINA_DRIVE_MOUNT")`, defaulting to `/mnt/<drive_letter_lower>`).
- Drive-less relative or POSIX paths pass through verbatim as `Path(windows_path)`.

#### 2. Signature, Decorators & Inputs
```python
def windows_to_local(windows_path: str, drive_mount: str | None = None) -> Path:
```
- **`windows_path` (`str`):** Path string to convert (may be Windows drive-rooted, Windows relative, or already POSIX).
- **`drive_mount` (`str | None`, default `None`):** Optional explicit local mount prefix overriding `NINA_DRIVE_MOUNT`.

#### 3. Outputs & Return Semantics
- Returns a `Path` representing the host-local equivalent of `windows_path`. Performs no disk I/O.

#### 4. Step-by-Step Internal Logic
1. **Short-circuit on Windows host (`102-103`):** If `sys.platform == "win32"`, returns `Path(windows_path)`.
2. **Parse as `PureWindowsPath` and check for drive letter (`104-106`):** Constructs `win = PureWindowsPath(windows_path)` (`104`). If `not win.drive` (`105`), returns `Path(windows_path)` (`106`).
3. **Resolve mount point (`107-109`):**
   - If `drive_mount is None` (`107`), reads `drive_mount = os.environ.get("NINA_DRIVE_MOUNT")` (`108`).
   - Sets `mount = drive_mount or f"/mnt/{win.drive[0].lower()}"` (`109`), handling both `drive_mount=None` and `drive_mount=""`.
4. **Rebase path segments (`110`):** Returns `Path(mount).joinpath(*win.parts[1:])` (where `win.parts[0]` is the drive root like `'Z:\\'` and `win.parts[1:]` are the subdirectories and filename).

#### 5. Side Effects & I/O
- Reads `os.environ.get("NINA_DRIVE_MOUNT")` when `drive_mount is None` on non-Windows platforms. No filesystem I/O.

#### 6. Error Handling & Edge Cases
- **Drive-less paths (`not win.drive`, `105-106`):** If `PureWindowsPath(windows_path).drive` is empty (e.g., POSIX paths or relative paths without a drive letter), returns `Path(windows_path)` unchanged without consulting `drive_mount` or `NINA_DRIVE_MOUNT`.
- **UNC paths (`\\server\share\...`):** `PureWindowsPath` sets `win.drive = '\\\\server\\share'`, so `win.drive[0].lower()` would be `'\\'`, unless `NINA_DRIVE_MOUNT` is set.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(\text{number of path components})$.

---

### 3.5 `read_weather_rows`

**Location:** `nina_planner/imaging.py:113-132`

#### 1. Purpose & Architectural Role
Reads per-exposure weather telemetry from `<type_dir>/WeatherData.csv` (written alongside `ImageMetaData.csv` by N.I.N.A.'s Session Metadata plugin) and indexes rows by `exposure_number` (as a stripped string). Called by `archive.py:_merge_weather` (`260`) to join ambient weather metrics (`temperature`, `dew_point`, `humidity`, `wind_speed`, etc.) onto archived `ImageMetaData.csv` records.

#### 2. Signature, Decorators & Inputs
```python
def read_weather_rows(type_dir: Path) -> dict[str, dict[str, Any]]:
```
- **`type_dir` (`Path`):** Directory containing `ImageMetaData.csv` (or its parent date directory) where `WeatherData.csv` may reside.

#### 3. Outputs & Return Semantics
- Returns `dict[str, dict[str, Any]]` mapping each non-empty `exposure_number` string to its snake_cased CSV row dict.
- Returns `{}` if `WeatherData.csv` does not exist, is empty, or fails to parse for any reason.

#### 4. Step-by-Step Internal Logic
1. **Check file existence (`120-122`):** Builds `path = type_dir / "WeatherData.csv"` (`120`); if `not path.is_file()` (`121`), returns `{}` (`122`).
2. **Parse CSV with fail-open fallback (`123-126`):** Calls `rows = _read_csv(path)` (`124`); on any `Exception` (`125`), returns `{}` (`126`).
3. **Index by `exposure_number` (`127-132`):**
   - Initializes `out: dict[str, dict[str, Any]] = {}` (`127`).
   - Iterates `for r in rows:` (`128`), extracts `exp_nr = str(r.get("exposure_number", "")).strip()` (`129`).
   - If `exp_nr` is non-empty (`130`), stores `out[exp_nr] = r` (`131`, later rows with the same `exposure_number` overwrite earlier ones).
   - Returns `out` (`132`).

#### 5. Side Effects & I/O
- Synchronous file existence check (`is_file()`) and CSV read (`_read_csv`).

#### 6. Error Handling & Edge Cases
- **Graceful degradation (`125-126`):** Any I/O error, Unicode decode error, or CSV corruption returns `{}` so a corrupt or missing `WeatherData.csv` never aborts an archive run.
- **Missing `ExposureNumber` column or blank cell:** `r.get("exposure_number", "")` defaults to `""`, which strips to `""` and is skipped (`130`). Note: if `r.get("exposure_number")` is `None` (e.g., truncated CSV line), `str(None)` is `"None"`, which is truthy—though well-formed headers always map missing cells only on short rows.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(W)$ where $W$ is the number of rows in `WeatherData.csv`.

---

### 3.6 `_read_csv`

**Location:** `nina_planner/imaging.py:135-137`

#### 1. Purpose & Architectural Role
Low-level CSV reader used by `read_weather_rows` (`124`) and `read_imaging_csv` (`482`). Opens `path` with `encoding="utf-8-sig"` (transparently stripping any UTF-8 BOM written by Windows/.NET CSV writers) and normalizes every header key through `nina_utils.to_snake` (e.g., `FilePath` $\rightarrow$ `file_path`, `ExposureStartUTC` $\rightarrow$ `exposure_start_utc`, `HFRStDev` $\rightarrow$ `hfr_st_dev`, `GuidingRMSArcSec` $\rightarrow$ `guiding_rms_arc_sec`).

#### 2. Signature, Decorators & Inputs
```python
def _read_csv(path: Path) -> list[dict[str, Any]]:
```
- **`path` (`Path`):** Path to the CSV file on disk.

#### 3. Outputs & Return Semantics
- Returns `list[dict[str, Any]]`, one dictionary per data row, with `snake_case` keys and raw string values (or `None` if a row has fewer columns than the header).

#### 4. Step-by-Step Internal Logic
1. **Open and parse with `csv.DictReader` (`136-137`):** Opens `path` in `"r"` mode with `encoding="utf-8-sig"` and `newline=""`, iterates `csv.DictReader(f)`, and transforms each row via `{to_snake(k): v for k, v in row.items()}`.

#### 5. Side Effects & I/O
- Synchronous disk read of `path`.

#### 6. Error Handling & Edge Cases
- **Extra columns without headers:** If a data row has more fields than the header row, `csv.DictReader` places overflow values under key `None`. Calling `to_snake(None)` would raise `AttributeError` in `read_imaging_csv` (caught in `read_weather_rows`). Well-formed N.I.N.A. Session Metadata CSVs always match header column counts.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(\text{rows} \times \text{columns})$.

---

### 3.7 `_resolve_image_path`

**Location:** `nina_planner/imaging.py:140-153`

#### 1. Purpose & Architectural Role
Converts a raw `file_path` string from `ImageMetaData.csv` into a host-local path string without requiring the file to exist when the path is absolute, or probing candidate base directories (`bases`) in order when the path is relative. Used directly by `read_imaging_csv` (`490`) to populate best-effort `file_path` on dropped rows (`report_dropped=True`), and wrapped by `_resolve_existing_file` (`162`) for active rows.

#### 2. Signature, Decorators & Inputs
```python
def _resolve_image_path(
    file_path: str | None,
    bases: tuple[Path, ...] = (),
) -> str | None:
```
- **`file_path` (`str | None`):** Raw `FilePath` value from a CSV row, or `None` / `""`.
- **`bases` (`tuple[Path, ...]`, default `()`):** Ordered tuple of base directories to probe when `file_path` is relative. `read_imaging_csv` passes `(csv_dir, parent_dir, root)` (`481`).

#### 3. Outputs & Return Semantics
- Returns `None` if `file_path` is `None` or empty `""`.
- If `windows_to_local(file_path)` is absolute, returns `str(p)` immediately without checking disk existence.
- If `p` is relative, checks `Path(base) / p` for each `base` in `bases` and returns `str(candidate)` for the first candidate where `candidate.is_file()` is `True`. If none exist on disk, returns `str(p)` (the unresolved relative path).

#### 4. Step-by-Step Internal Logic
1. **Guard empty input (`144-145`):** If `not file_path`, returns `None`.
2. **Apply Windows-to-local mapping (`146`):** `p = Path(windows_to_local(file_path))`.
3. **Return immediately if absolute (`147-148`):** If `p.is_absolute()`, returns `str(p)`.
4. **Probe candidate bases for relative paths (`149-152`):** Iterates `for base in bases:`; computes `candidate = Path(base) / p` (`150`) and if `candidate.is_file()` (`151`), returns `str(candidate)` (`152`).
5. **Fallback (`153`):** Returns `str(p)`.

#### 5. Side Effects & I/O
- Performs `candidate.is_file()` filesystem `stat` calls only when `p` is relative.

#### 6. Error Handling & Edge Cases
- **Three relative path conventions supported via `bases = (csv_dir, parent_dir, root)`:**
  1. Relative to the CSV's own folder (`csv_dir`, e.g., `2026-09-21/LIGHT/ImageMetaData.csv` recording `frame.fits`).
  2. Relative to the CSV folder's parent (`parent_dir`, e.g., `2026-09-21/ImageMetaData.csv` or `2026-09-21/LIGHT/ImageMetaData.csv` recording `LIGHT/frame.fits`).
  3. Relative to the imaging root (`root`, e.g., recording `target/2026-09-21/LIGHT/frame.fits`).

#### 7. Complexity & Risk Notes
- **Time Complexity:** At most $|bases|$ (`3`) `stat` calls.

---

### 3.8 `_resolve_existing_file`

**Location:** `nina_planner/imaging.py:156-165`

#### 1. Purpose & Architectural Role
Resolves `file_path` via `_resolve_image_path(file_path, bases)` and verifies that the resulting path actually exists as a regular file on disk (`Path(resolved).is_file()`). This is the gate that prevents `read_imaging_csv` from crediting deleted files or frames N.I.N.A. rejected and renamed to `BAD_<filename>`.

#### 2. Signature, Decorators & Inputs
```python
def _resolve_existing_file(
    file_path: str | None,
    bases: tuple[Path, ...] = (),
) -> str | None:
```
- **`file_path` (`str | None`):** Raw `FilePath` cell from `ImageMetaData.csv`.
- **`bases` (`tuple[Path, ...]`, default `()`):** Candidate base directories for relative resolution.

#### 3. Outputs & Return Semantics
- Returns the resolved path `str` if and only if `file_path` is non-empty and resolves to an existing file on disk; otherwise returns `None`.

#### 4. Step-by-Step Internal Logic
1. **Guard empty input (`160-161`):** If `not file_path`, returns `None`.
2. **Resolve path (`162`):** `resolved = _resolve_image_path(file_path, bases)`.
3. **Verify file existence (`163-164`):** If `resolved and Path(resolved).is_file()`, returns `resolved`.
4. **Return `None` (`165`):** Returns `None` if the file is missing.

#### 5. Side Effects & I/O
- Performs `Path(resolved).is_file()` filesystem `stat`. (Note: if `file_path` was relative and matched a `base` in `_resolve_image_path`, `is_file()` is checked once inside `_resolve_image_path` and once on line `163`; if `file_path` was relative and matched no `base`, line `163` checks `Path(resolved).is_file()` against the current working directory—covered by `test_relative_path_with_no_match_dropped`.)

#### 6. Error Handling & Edge Cases
- **Relative path when CWD happens to contain a matching filename:** Because `_resolve_image_path` falls back to `str(p)` when no `base` matches, `Path(resolved).is_file()` on line `163` checks relative to the process CWD as a final fallback.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(|bases|)$ `stat` syscalls.

---

### 3.9 `canonical_file_identity` and `deduplicate_imaging_rows`

`canonical_file_identity(path, bases=())` applies Windows-to-local mapping and the reader's relative-path resolution, then returns `os.path.normcase(str(Path(path).resolve(strict=False)))`. Identity is path-based: symlink aliases resolve together, distinct directories with the same basename remain distinct, and hard-link paths remain distinct.

`deduplicate_imaging_rows(rows, *, image_type=None)` returns `(unique_rows, diagnostics)`. It compares all recognized frame types before applying the optional type filter. Matching metadata includes type, filter, exposure, normalized UTC capture time, light quality metrics (`hfr`, `hfr_st_dev`, `detected_stars`, `guiding_rms_arc_sec`), and the complete plan-token set. Plan tokens are fingerprinted as a sorted, unique tuple of full delimited values by imaging's own fingerprint-only parser (`_parsed_plan_tokens`, `_FINGERPRINT_PLAN_TOKEN_RE`), so a token's wrapper form or position in the path cannot make otherwise identical rows compare unequal. This parser is deliberately separate from `progress`'s conservative attribution parser: it accepts the full plan-ID schema alphabet `[A-Za-z0-9.-]+`, so an ID whose first character is `.` or `-` is a real token, and it uses zero-width delimiter lookarounds so two tokens sharing one delimiter (`_M31.center_2026plan_`) are both captured regardless of their order in the path. It never decides plan ownership or progress credit. `detected_stars` is normalized by the exact, `Decimal`-based `_detected_stars_count`: finite non-negative integral spellings (`100`, `100.0`, `1e2`) share one canonical count fingerprint, while fractional, non-finite, negative, blank, and malformed values fingerprint deterministically (missing/blank as empty, invalid non-empty values as an `invalid:`-prefixed form) and never masquerade as a valid count. Exact zero (`0`, `0.0`, `0e19`, `-0`) is returned before the magnitude bound, so every zero spelling fingerprints identically. The parser also bounds a non-zero count's magnitude (`_MAX_DETECTED_STARS_DIGITS = 19` decimal digits), so an absurd exponent or a thousands-of-digits literal is rejected as invalid before `int()` would materialize it, while adjacent large integers (`9007199254740993`) still stay exact and distinct. Identical duplicates keep the first stable input row. A disagreement excludes every row for that canonical identity and adds a diagnostic with `source_path`, `identity`, `conflicting_fields`, and a readable `message`. Rows without a usable path have no identity and remain individual rows; progress separately excludes pathless calibration rows.

---

### 3.10 `_read_imaging_csv_detailed`

The archive-facing internal helper has signature:

```python
def _read_imaging_csv_detailed(
    root: Path,
    image_type: str | None = None,
    *,
    report_dropped: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
```

It returns active rows, read-time missing/dropped rows, and metadata-conflict diagnostics. This lets archive reporting distinguish a conflict from a file absent at read time or renamed to `BAD_`. The public `read_imaging_csv` remains backward-compatible: it returns either `rows` or `(rows, dropped)` exactly as before.

---

### 3.11 `_require_root`

**Location:** `nina_planner/imaging.py:395-408`

#### 1. Purpose & Architectural Role
Fail-closed guard called at the start of the internal reader behind `read_imaging_csv` (`475`). If `root` does not exist or is not a directory, `visible_rglob` (`os.walk`) would silently yield nothing and return `[]`, causing `get_plan_progress`, `load_sequence`, and `audit_plans` to mistake an unmounted SMB share or wrong `NINA_DRIVE_MOUNT` for "0 frames acquired" and re-shoot completed targets.

#### 2. Signature, Decorators & Inputs
```python
def _require_root(root: Path) -> None:
```
- **`root` (`Path`):** Resolved imaging root path to verify.

#### 3. Outputs & Return Semantics
- Returns `None` if `root.is_dir()` is `True`.
- Raises `FileNotFoundError` otherwise.

#### 4. Step-by-Step Internal Logic
1. **Check directory existence (`402-403`):** If `root.is_dir()`, returns `None`.
2. **Raise `FileNotFoundError` (`404-408`):** Raises `FileNotFoundError` naming `root` and advising the operator to check the site profile's image save path and `NINA_DRIVE_MOUNT`.

#### 5. Side Effects & I/O
- Performs one `root.is_dir()` `stat` call.

#### 6. Error Handling & Edge Cases
- Fails if `root` does not exist OR if `root` is a regular file or broken symlink rather than a directory.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(1)$.

---

### 3.13 `read_imaging_csv`

**Location:** `nina_planner/imaging.py:411-459` (overloads at `411-414`, `417-420`; implementation at `423-459`)

#### 1. Purpose & Architectural Role
Discovers visible CSVs in one pruned walk, resolves Windows/relative paths, drops rows whose source file is absent, and deduplicates active metadata by canonical path across CSVs and frame types before applying the requested type filter. It stamps surviving rows with `"frame_type"` and `"source": "image_metadata"`. Conflicting duplicates are excluded, not arbitrarily selected. The public `report_dropped=True` return remains `(rows, dropped)` for compatibility.

#### 2. Signature, Decorators & Inputs
```python
@overload
def read_imaging_csv(
    root: Path, image_type: str | None, *, report_dropped: Literal[False] = False
) -> list[dict[str, Any]]: ...

@overload
def read_imaging_csv(
    root: Path, image_type: str | None, *, report_dropped: Literal[True]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]: ...

def read_imaging_csv(
    root: Path,
    image_type: str | None = None,
    *,
    report_dropped: bool = False,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[dict[str, Any]]]:
```
- **Decorators:** Two `@typing.overload` declarations (`411`, `417`).
- **`root` (`Path`):** Host-local imaging root directory.
- **`image_type` (`str | None`, default `None`):** Case-insensitive frame type filter (`"light"`, `"dark"`, `"bias"`, `"flat"`), or `None` to collect all four canonical `FRAME_TYPES` in one pass.
- **`report_dropped` (`bool`, keyword-only, default `False`):** When `False`, returns `rows`. When `True`, returns `(rows, dropped)`.

#### 3. Outputs & Return Semantics
- **When `report_dropped=False`:** Returns `list[dict[str, Any]]` of active rows whose image files exist on disk. Each row contains all snake_cased CSV columns plus:
  - `"file_path"`: resolved host-local path string (if `raw_path` was non-empty).
  - `"frame_type"`: uppercase `row_image_type` (`"LIGHT"`, `"DARK"`, `"BIAS"`, or `"FLAT"`).
  - `"source"`: `"image_metadata"`.
- **When `report_dropped=True`:** Returns `(rows, dropped)` where `dropped` is a `list[dict[str, Any]]` of rows that matched the `image_type` filter and had a non-empty `file_path`, but whose file did not exist on disk. Each dropped row has `"file_path"` rewritten to `_resolve_image_path(raw_path, bases)` (best-effort mapped path without existence requirement) and does **not** have `"frame_type"` or `"source"` added.

#### 4. Step-by-Step Internal Logic
1. **Validate root exists:** Calls `_require_root(root)`.
2. **Collect and resolve every recognized frame type:** For each visible CSV, resolves every LIGHT/DARK/BIAS/FLAT path against `(csv_dir, parent_dir, root)` and separates rows missing at read time.
3. **Deduplicate before filtering:** `deduplicate_imaging_rows` compares all frame types; identical rows collapse and conflicting identities are excluded with diagnostics.
4. **Apply the optional frame-type filter:** The requested type is applied only after duplicate conflict detection, so cross-type conflicts cannot be hidden.
5. **Return the compatibility shape:** The internal detailed helper returns `(rows, dropped, diagnostics)`; `read_imaging_csv` returns the historic list or `(rows, dropped)` pair.

```mermaid
flowchart TD
    A["read_imaging_csv(root, image_type=None, *, report_dropped=False)"] --> B["_require_root(root)"]
    B --> C["For each visible ImageMetaData.csv"]
    C --> D["Read every recognized frame type"]
    D --> E["Resolve path and check file existence"]
    E --> F{"Missing source file?"}
    F -- Yes --> G{"report_dropped?"}
    G -- Yes --> H["Append mapped row to dropped"]
    G -- No --> I["Exclude from active rows"]
    F -- No --> J["Stamp resolved path / frame_type / source"]
    H --> K["Continue CSV traversal"]
    I --> K
    J --> K
    K --> C
    C -- Done --> L["Deduplicate across frame types by canonical identity"]
    L --> M["Exclude conflicts; collect path/field diagnostics"]
    M --> N["Apply optional image_type filter"]
    N --> O{"report_dropped?"}
    O -- Yes --> P(["Public: (rows, dropped)<br/>Detailed: (rows, dropped, diagnostics)"])
    O -- No --> Q(["Return rows"])
```

#### 5. Side Effects & I/O
- Walks visible directories under `root`, reads every discovered `ImageMetaData.csv`, and calls `Path.is_file()` on every matching row's `file_path`.

#### 6. Error Handling & Edge Cases
- **Rows with empty or missing `file_path`:** They have no canonical identity. Lights cannot match without a path token, and calibration progress excludes pathless rows because they cannot be selected for copying.
- **Duplicate/conflicting paths:** Identical matching metadata collapses to the first stable row. Differences in matching fields, light-quality values, full sorted unique delimited plan-token sets, or exact `Decimal`-normalized `detected_stars` counts exclude that identity and produce a metadata-conflict diagnostic; this is not a gone-file classification.
- **`BAD_` renamed files:** When N.I.N.A. marks a frame bad on disk, it renames `frame.fits` $\rightarrow$ `BAD_frame.fits` without updating `ImageMetaData.csv`. `_resolve_existing_file` returns `None`, so the rejected frame is automatically excluded from `rows` and placed in `dropped` when `report_dropped=True`.

#### 7. Complexity & Risk Notes
- **Time Complexity:** $O(D + M \times |bases|)$ where $D$ is visible directory entries under `root`, $M$ is all recognized CSV rows, and $|bases| = 3$. Single-walk design avoids scanning the directory tree separately for each frame type.
