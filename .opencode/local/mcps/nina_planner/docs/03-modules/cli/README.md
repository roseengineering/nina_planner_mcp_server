# CLI Lifecycle Engines (`nina-archive`, `nina-purge`, `nina-pin-id`)

[⬆️ Up to Atlas Index](../../README.md) · [➡️ `archive.py`](./archive.md) · [➡️ `purge.py`](./purge.md) · [➡️ `pin_id.py`](./pin_id.md) · [🔗 `progress.py`](../core/progress-accounting.md) · [🔗 `imaging.py`](../core/imaging.md) · [🔗 `plan_utils.py`](../core/plan_utils.md) · [🔗 `tools/plans.py`](../tools/plans.md)

---

## 1. Package Overview

The `nina_planner` package exposes three standalone command-line tools alongside the `nina-planner` MCP server (`pyproject.toml:58-63`). Together, they govern the offline **pin → archive → verify → quarantine → purge** lifecycle of observation plans and captured FITS/XISF frames on the observatory filesystem:

| CLI Binary | Entrypoint Callable | Source Module | Lines | Core Responsibility |
|---|---|---|---:|---|
| **`nina-archive`** | `nina_planner.archive:main` | `.opencode/local/mcps/nina_planner/nina_planner/archive.py` | 1,552 | Copies completed observation plans (light frames, pooled calibration frames, diverted junk frames, joined sidecars, verbatim `plan.json`, and a v3 manifest with separate eligibility and verified-copy receipts) into `--dest`. |
| **`nina-purge`** | `nina_planner.purge:main` | `.opencode/local/mcps/nina_planner/nina_planner/purge.py` | 1,192 | Provides report-only, `--apply`, and `--purge` CLI phases without prompting; the archive-lifecycle skill asks for two confirmations. `--apply` moves eligible directories into `<imaging-root>/.quarantine/`, and `--purge` deletes eligible quarantine contents and original project `plan.json` files. `--apply --purge` may be combined. Preserved, released ordinary pooled `DARK/BIAS/FLAT` sources are reclaimed by default after the retention age (365 days); `--no-purge-calibration` opts out, while `--calibration-retention-days N` changes the age. New archive-integrity receipts are validated before their sources are trusted as preserved; legacy v2 manifests remain readable. |
| **`nina-pin-id`** | `nina_planner.pin_id:main` | `.opencode/local/mcps/nina_planner/nina_planner/pin_id.py` | 166 | Freezes a plan's content-derived hash ID (`plan-<hex12>`) into its explicit `plan_id` JSON field before the user edits the plan, ensuring frames already captured under `_{plan_id}_` continue to attribute to the edited plan. |

---

## 2. End-to-End Lifecycle Architecture

```mermaid
flowchart TD
    subgraph Phase0["0. Pre-Edit Identity Preservation (Optional)"]
        P0["Plan JSON with blank plan_id<br/>(derives volatile plan-&lt;hex12&gt;)"] -->|nina-pin-id PLAN.json| P1["Atomic rewrite via write_text_atomic<br/>Stamps explicit plan_id before edits"]
    end

    subgraph Phase1["1. Acquisition & Attribution"]
        NINA["N.I.N.A. Sequencer + Session Metadata Plugin"] -->|"Writes FITS + ImageMetaData.csv + WeatherData.csv"| ROOT["Imaging Root<br/>(&lt;imaging-root&gt;/&lt;target-or-date-dir&gt;/)"]
        P1 -.->|"Provides _{plan_id}_ token"| NINA
    end

    subgraph Phase2["2. Portable Archival (nina-archive)"]
        ROOT -->|"read_imaging_csv(report_dropped=True)<br/>+ read_weather_rows()"| ARCH["nina-archive"]
        ARCH -->|"Atomically builds .&lt;folder&gt;.partial<br/>then renames to &lt;dest&gt;/&lt;stem&gt;__&lt;plan-id&gt;/"| DEST["Archive Destination (--dest, default ./.archive)<br/>├── plan.json (verbatim)<br/>├── manifest.json (v3)<br/>├── lights/  flats/  darks/  biases/<br/>├── junk/ (degenerate + uncredited)<br/>└── archive-index.jsonl"]
    end

    subgraph Phase3["3. Cloud Transfer & Human Verification"]
        DEST -->|"Operator uploads to cloud storage<br/>& verifies workstation download"| VERIFIED["Verified Off-Site Backup"]
    end

    subgraph Phase4["4. Retirement (nina-purge)"]
        VERIFIED -.->|"Receipts in &lt;dest&gt;/*/manifest.json"| PURGE_REPORT["nina-purge (Report-Only Verdict Table)"]
        PURGE_REPORT -->|"nina-purge --apply<br/>(Requires N.I.N.A. sequence idle)"| QUAR["Quarantine (&lt;imaging-root&gt;/.quarantine/&lt;dir&gt;)<br/>Hidden from _walk_visible / audit_plans<br/>Logged in purge-index.jsonl"]
        QUAR -->|"nina-purge --purge<br/>(Re-verifies 3 plan-file gates + retention receipts)"| DELETED["Unlinks eligible .quarantine/&lt;dir&gt;<br/>Unlinks project plan.json last<br/>Appends purge & plan-file records"]
    end
```

---

## 3. Shared Cross-Module Invariants

The three CLI modules and `tools/plans.py` (`audit_plans`, `get_plan_progress`) are tightly coupled by six shared invariants:

### 3.1 Attribution & Token Stability (`_{plan_id}_`)
- A plan with an empty `plan_id` derives a deterministic 12-hex-character ID (`plan-<hex12>`) via `ObservationPlan._base_plan_id()` (`models/plan.py:377-382`) by hashing the plan JSON minus `plan_id`.
- N.I.N.A. embeds `_{plan_id}_` (or pane-suffixed `_{plan_id}-<N>_`) into every captured light frame path.
- Editing any field of an unpinned plan changes its derived hash, severing attribution for already-captured frames. Running `nina-pin-id` before editing stamps the derived hash into `plan_id` (`pin_id.py:74-83`), making it immutable across subsequent edits.
- Both `nina-archive` and `nina-purge` call `archive._select_frames`, which delegates to `progress.filter_metadata_rows`. Selection and progress collapse duplicate metadata by canonical source-path identity; distinct paths with the same basename stay distinct. Light selection is exact-token based (all valid frames carrying the plan's token, regardless of filter/exposure or surplus count), whereas calibration frames (`FLAT`, `DARK`, `BIAS`) are the credited set from `completion.plan_done` **plus** every in-window matching surplus frame (in-window by `plan.calibration_window_days` around any pointing's session start); out-of-window surplus is not copied, and a never-shot plan (no token light) selects no calibration at all.

### 3.2 Completeness Verdict & `--all` Waiver
- `completion.plan_done` (imported directly by both `archive.py` and `purge.py`) is the single archive-done predicate: every pointing's light groups satisfied and every flat/dark/bias group satisfiable from the shared pool, **independent of calibration age**. It is not a window-aware acquisition verdict.
- Dark groups match by type and exposure plus gain, offset, binning, and temperature derived from this plan's attributed `LIGHT` rows in `ImageMetaData.csv`. Gain/offset/binning match exactly; temperature uses measured `CameraTemp` only and the unchanged `1.0 °C` tolerance by default (`NINA_DARK_TEMP_TOLERANCE_C` overrides it). `CameraTargetTemp` is recorded but never used for matching or the setpoint warning. Missing light-reference fields are unconstrained; a missing dark field fails closed when constrained. Camera identity is not matched.
- Flats still require FLAT type, a usable `file_path`, exact filter, and the applicable calibration window. Flat exposure, gain, offset, and binning remain ignored.
- These matching constraints do not change the caller's existing age policy: `completion.plan_done` remains independent of calibration age.
- Acquired counts use unique canonical source files and first-fit allocation, not metadata-row occurrences. It checks `acquired_count` vs `total_count`; calibration age and window state are reported as diagnostics, never gates.
- By default, `nina-archive` refuses incomplete plans. Passing `--all` overrides this gate and records `"complete": false` in `manifest.json`.
- Incomplete `--all` warnings name groups with positive deficits and their natural verdicts. An expired deficit is reported as `expired_with_deficit` even when its `remaining_count` is zero; mixed open and expired deficits are reported separately.
- At purge time, `nina-purge` recomputes `completion.plan_done` against live rows: a plan releases its claims if and only if its archive gates pass **and** either it is still archive-done on disk now (age-independent) **or** its `manifest.json` carries the explicit `"complete": false` (`--all`) waiver.

### 3.3 The `junk/` Diversion Invariant & `manifest.json` v3 (v2 readable)
- `nina-archive` enforces the invariant that **every live own-token CSV row lands in `manifest.files[]`** (`archive.py:48-51`).
- Degenerate captures (e.g., 0.00003s `Smart Exposure` darks/lights identified by `progress.is_junk_row`) are stripped from normal type selection by `_without_degenerate` (`archive.py:387-403`).
- After computing the union of selected canonical file identities across **all** loaded plans (`shipped` in Pass 2), `_divert_frames` collects remaining rows classified as this plan's exact base ID or valid pane token against the loaded-plan inventory. It does not use a broad prefix test: malformed/out-of-range suffixes and ambiguous base-ID/pane-ID collisions are unknown for ownership reporting. The shared calibration pool is unchanged; source ownership does not gate a calibration match.
- These diverted frames are copied into `<dest>/<folder>/junk/` (`_FOLDER_NAMES["JUNK"]`) and recorded in the current v3 `manifest.json` under both `files[]` (`"type": "JUNK"`, `"frame_type": ...`, `"reason": ...`) and `disk.junk`; v2 manifests remain readable.
- Because `nina-purge` builds its `preserved` set from the union of accepted `manifest.files[].source` paths (`purge.py:315-401`), diverted `junk/` frames are preserved. A calibration frame gets the JUNK age exemption only when a verified `archive_integrity` receipt records it as JUNK; legacy manifests without a verified receipt still preserve their listed sources but grant no age exemption.

### 3.4 Siril-Compatible Folder Naming vs. N.I.N.A. Manifest Types
- On disk inside each archive folder (`<dest>/<stem>__<plan-id>/`), frame subdirectories use lowercase plural names (`lights/`, `flats/`, `darks/`, `biases/`, plus `junk/`), defined in `_FOLDER_NAMES` (`archive.py:106-112`), satisfying Siril's case-sensitive preprocessing scripts (`OSC_Preprocessing.ssf`) while remaining compatible with header-driven stackers (PixInsight WBPP, Astro Pixel Processor, DeepSkyStacker).
- Inside `manifest.json`, frame types remain uppercase (`"LIGHT"`, `"FLAT"`, `"DARK"`, `"BIAS"`, `"JUNK"`) to match N.I.N.A.'s `ImageType` verbatim.

### 3.5 Destination Containment & Atomic Directory Swap
- Both `nina-archive` (`archive.py:971-979`) and `nina-purge` (`purge.py:1246-1668`) refuse to run if `--dest` resolves inside `--imaging-root` (`_inside(dest, imaging_root)`), because archived `ImageMetaData.csv` sidecars inside the imaging root would be discovered by `read_imaging_csv` on subsequent passes and double-count every archived frame.
- Both tools also filter out any plan files inside `--dest` during project directory discovery (`not _inside(p, dest)` at `archive.py:959` and `purge.py:1246-1668`).
- `_folder_name` (`archive.py:166-194`) and `_dest_child` (`archive.py:197-215`) guard against `"."` or `".."` plan IDs so `dest / folder` can never resolve to `dest` itself or above it before `shutil.rmtree`.
- `_archive_one` builds each archive in `<dest>/.<folder>.partial`, moves any existing `<dest>/<folder>` aside to `<dest>/.<folder>.replaced`, renames staging into `<dest>/<folder>`, and removes `.replaced` (`archive.py:798-810`). `_recover_replaced` (`archive.py:218-238`) reconciles interrupted swaps on the next run, and `purge._read_manifests` ignores dot-prefixed directories (`folder.name.startswith(".")`, `purge.py:315-401`) so half-built staging folders never release frames.
- Before a live decision, recovery restores a `.replaced`-only archive and removes a stale `.replaced` sibling when the final folder already exists. Dry-run predicts both cases without calling the mutating recovery helper: final-only, replaced-only, and both-present count as existing; neither-present is absent. Eligible existing plans report `already_archived` without `--force` and `rebuild_with_force` with it; incomplete plans report `skip_incomplete` before destination handling. The dry-run leaves final, `.replaced`, and `archive-index.jsonl` unchanged.

### 3.6 Report-Only, Quarantine (`.quarantine/`) & Purge
- `nina-purge` has report-only, `--apply`, and `--purge` phases; it never prompts. The archive-lifecycle skill asks for confirmations before the mutating steps. `--apply --purge` can be combined in one invocation.
  1. **Report-only (default):** Prints the per-directory `PRUNE` / `HOLD` verdict table and previews plan-file removals without writing quarantine or index data. There is no `--dry-run` flag.
  2. **`--apply` (Quarantine):** Moves prunable top-level directories into `<imaging-root>/.quarantine/<dir>` (appending `~1`, `~2` on name collision, `purge.py:760-850`). Because `imaging._prunable_dir` skips dot-directories (`.quarantine`), quarantined frames immediately disappear from `read_imaging_csv`, `get_plan_progress`, and `audit_plans`, while remaining recoverable with a single `mv`.
  3. **`--purge` (Permanent Delete):** Evaluates `_quarantine_gates` (`purge.py:912-1067`) against `purge-index.jsonl` claimants and retention receipts, unlinks eligible directories inside `.quarantine/`, removes the empty `.quarantine/` container, and finally runs `_sweep_plan_files` (`purge.py:1070-1163`) to unlink each plan's original JSON after its lights and uniquely owned selected frames are gone. Retained shared calibration does not block plan-file removal. A legacy quarantine child without a complete, consistent retention receipt is kept with a `restore and re-classify` diagnostic.
- Before any frame or plan file is released or deleted, `_plan_file_gate` (`purge.py:239-284`) enforces three gates:
  - **Gate 1 (`archive_ok`):** `<dest>/<stem>__<plan-id>/plan.json` must exist as a file.
  - **Gate 2 (`not stale`):** `<dest>/<stem>__<plan-id>/plan.json` must be **byte-identical** (`plan_file.read_bytes() == archived.read_bytes()`) to the live project plan file. If edited after archiving, `stale=True` refuses the entire plan ID (`archive is stale, re-run nina-archive --force first`).
  - **Gate 3 (`not _inside(plan_file, dest)`):** The plan file itself must not reside inside `--dest`.
- Ordinary pooled `DARK/BIAS/FLAT` reclamation is enabled by default after all current claimants release and the source's `ExposureStartUTC` meets the retention age. `--calibration-retention-days N` sets that age (default `365`); `--no-purge-calibration` opts out and retains ordinary calibration. `--purge-calibration` remains accepted to explicitly request the default policy.

---

## 4. On-Disk Artifacts & Schema Reference

### 4.1 `<dest>/<stem>__<plan-id>/manifest.json` (current writer v3; v2 readable; `archive.py:765-793`)
The current writer emits v3; `purge._read_manifests` (`purge.py:315-401`) still reads legacy v2 manifests. A legacy manifest without a verified receipt can preserve its listed sources but does not grant the JUNK age exemption.

```json
{
  "tool": "nina-archive",
   "version": 3,
  "archived_at": "2026-10-03T12:00:00+00:00",
  "plan_file": "/abs/path/to/plans/m15.json",
  "plan_id": "plan-0123456789ab",
  "target": "M 15",
  "intent": "full",
  "pointing_count": 1,
  "imaging_root": "/abs/path/to/N.I.N.A",
  "complete": true,
  "eligibility": {
    "complete": true,
    "override_applied": false,
    "override_flag": null,
    "policy": "shared_calibration_pool",
    "pointings": [
      {
        "pointing_index": 1,
        "label": "M15 center",
        "complete": true,
        "groups": [
          {
            "frame_type": "light",
            "group_index": 1,
            "expected": 20,
            "acquired": 20,
            "deficit": 0,
            "remaining": 0,
            "verdict": "complete"
          },
          {
            "frame_type": "dark",
            "group_index": 1,
            "expected": 10,
            "acquired": 10,
            "deficit": 0,
            "remaining": 0,
            "verdict": "complete",
            "window_open": true,
            "window_end": "2026-10-10T12:00:00-04:00",
            "own_token_acquired": 10,
            "shared_pool_acquired": 0,
            "unknown_source_acquired": 0
          }
        ]
      }
    ]
  },
  "archive_integrity": {
    "status": "verified",
    "selected_source_count": 66,
    "copied_source_count": 66,
    "unverified_source_count": 0
  },
  "counts": {
    "light": { "expected": 20, "acquired": 20, "archived": 20 },
    "flat":  { "expected": 15, "acquired": 15, "archived": 15 },
    "dark":  { "expected": 10, "acquired": 10, "archived": 10 },
    "bias":  { "expected": 20, "acquired": 20, "archived": 20 }
  },
  "files": [
    {
      "type": "LIGHT",
      "path": "lights/frame_0001.fits.fz",
      "source": "/abs/path/to/N.I.N.A/2026-10-02/frame_0001.fits.fz",
      "bytes": 16777216
    },
    {
      "type": "JUNK",
      "path": "junk/dark_smart_exp.fits.fz",
      "source": "/abs/path/to/N.I.N.A/2026-10-02/dark_smart_exp.fits.fz",
      "bytes": 16777216,
      "frame_type": "DARK",
      "reason": "degenerate"
    }
  ],
  "file_count": 66,
  "total_bytes": 1107296256,
  "missing": [],
  "disk": {
    "rejected": [{ "type": "LIGHT", "source": "/abs/.../f.fits", "found": "BAD_f.fits" }],
    "gone": [],
    "not_selected": [],
    "junk": [{ "type": "DARK", "source": "/abs/.../dark_smart_exp.fits.fz", "reason": "degenerate" }]
  },
  "warnings": []
}
```

The abbreviated `eligibility.pointings[].groups` illustration shows one light
and one calibration group; actual manifests include every group in every
pointing. `complete` is the natural shared-pool acquisition verdict;
`archive_integrity` separately states that every selected canonical source
was copied and verified. A pooled dark may have no own-plan token but is still
copied into this plan's `darks/` folder. The v2 `missing` field is retained for
compatibility with older archives that recorded copy-time disappearances.
Current archives abort and clean staging if a selected source disappears or
cannot be copied, so a successfully committed current manifest does not use
`missing` to describe omitted frames. A row already absent when metadata is
read is instead classified under `disk.rejected` or `disk.gone`.

### 4.2 `<dest>/archive-index.jsonl`
Appended by `archive._archive_one` after the folder commit, one JSON line per committed archive folder:
- Keys include `archived_at`, `plan_id`, `plan_file`, `folder`, `target`, `complete`, `archive_integrity`, `counts`, `file_count`, `junk`, `total_bytes`, `missing` (count), and `disk` (`{rejected, gone, not_selected, junk}` integer counts).

### 4.3 `<imaging-root>/purge-index.jsonl`
Appended by `purge._append_index` (`purge.py:202-204`) across three action types:
1. **`"action": "quarantine"`** (`purge.py:760-850`): `{ "at", "action": "quarantine", "dir", "quarantine", "frames", "rejects", "unrecorded", "bytes", "claimants": [<plan_id>, ...] }`. Read back by `_quarantine_gates` (`purge.py:912-1067`) during `--purge` to map quarantined directory names to claiming `plan_id`s.
2. **`"action": "purge"`** (`purge.py:853-909`): `{ "at", "action": "purge", "removed", "files", "bytes" }`.
3. **`"action": "plan-file"`** (`purge.py:1070-1163`): `{ "at", "action": "plan-file", "plan_id", "plan_file", "folder", "plan_file_deleted": bool, "reason"?: str }`.

---

## 5. Module Documentation Index

1. **[`archive.py` — `nina-archive` Specification](./archive.md)**
   Complete specification of `ArchiveError` and all archive CLI functions (`_using_token_inventory`, `_human_bytes`, `_sha256`, `_inside`, `_looks_like_plan_file`, `_folder_name`, `_dest_child`, `_recover_replaced`, `_merge_weather`, `_write_image_metadata_csv`, `_eligibility_facts`, `_manifest_eligibility`, `_eligibility_decision`, `_print_eligibility`, `_select_frames`, `_without_degenerate`, `_divert_frames`, `disk_report`, `_archive_source_identities`, `_copy_file`, `_archive_one`, `_build_parser`, `_resolve_root_and_profile`, `_print_calibration_layout`, `run`, `main`).
2. **[`purge.py` — `nina-purge` Specification](./purge.md)**
   Complete specification of `PurgeError` and all 19 functions (`_now`, `_norm`, `_append_index`, `_tree_size`, `_unrecorded_count`, `_unique_join`, `_plan_file_gate`, `_resolve_root`, `_idle_state`, `_read_manifests`, `_archive_integrity_issue`, `_classify`, `_quarantine`, `_purge_quarantine`, `_quarantine_gates`, `_sweep_plan_files`, `_build_parser`, `run`, `main`).
3. **[`pin_id.py` — `nina-pin-id` Specification](./pin_id.md)**
   Complete specification of `PinError` and all 5 functions (`_resolve`, `pin_plan_file`, `_build_parser`, `run`, `main`).
