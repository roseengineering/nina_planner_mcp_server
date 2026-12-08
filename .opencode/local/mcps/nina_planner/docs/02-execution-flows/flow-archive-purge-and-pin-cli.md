# Execution Flow: Archive, Purge & Pin-ID CLI Lifecycle

[⬆️ Up to Atlas Index](../README.md) · [⬅️ Entrypoints & Lifecycle](./entrypoints-and-lifecycle.md) · [⬅️ Async, State & Error Model](./async-state-and-error-model.md) · [⬅️ Progress, Audit & Telemetry Flow](./flow-progress-audit-and-frame-telemetry.md) · **Related Module Specs:** [CLI Package (`cli/`)](../03-modules/cli/README.md) · [`cli/archive.py`](../03-modules/cli/archive.md) · [`cli/purge.py`](../03-modules/cli/purge.md) · [`cli/pin_id.py`](../03-modules/cli/pin_id.md) · [`tools/plans.py`](../03-modules/tools/plans.md)

---

## 1. End-to-End Archive-Verify-Purge Lifecycle Overview

The observatory's capture-to-cloud lifecycle is orchestrated across one MCP diagnostic tool (`get_nina_settings` in `nina_planner/tools/plans.py:1215-1238`) and three console script CLIs (`nina-pin-id`, `nina-archive`, `nina-purge` defined in `.opencode/local/mcps/nina_planner/pyproject.toml:60-62`). Together they ensure that:
1. Content-derived plan IDs are pinned before any plan JSON edit so existing frames on disk never lose attribution (`nina-pin-id`).
2. Completed plans (and their attributed lights, pooled calibration frames, joined weather CSVs, and own-token `junk/` frames) are atomically staged and committed into `<dest>/<stem>__<plan_id>/` (`nina-archive`).
3. Every live own-token frame is recorded in `manifest.json` (either under its type folder or under `junk/`), guaranteeing `preserved(F)` can be satisfied for `nina-purge`.
4. `nina-purge` offers report-only, `--apply`, and `--purge` CLI phases but prompts for nothing; the archive-lifecycle skill asks for two confirmations. `--apply --purge` can be combined in one invocation, so use separate approvals in the skill flow. Preserved, released ordinary shared calibration is reclaimed by default after 365 days; `--no-purge-calibration` opts out.

```mermaid
stateDiagram-v2
    [*] --> UnpinnedPlan: write_plan_file()\n(stamps plan_id on creation;\nmanual JSON may omit plan_id)
    UnpinnedPlan --> PinnedPlan: nina-pin-id PLAN.json\n(pin_id.py:57-86 stamps _base_plan_id)
    PinnedPlan --> Acquiring: load_sequence() + start_sequence()\nFrames written to <imaging_root> + ImageMetaData.csv
    Acquiring --> CompleteOnDisk: completion.plan_done().done == True\n(light groups complete; shared calibration credit is age-independent; purge applies a separate retention guard)
    CompleteOnDisk --> StagedArchive: nina-archive\n(archive.py:542-836 stages dest/.<folder>.partial)
    StagedArchive --> CommittedArchive: staging.rename(final) -> dest/<folder>\nmanifest.json v3 written; v2 still readable + archive-index.jsonl
    CommittedArchive --> CloudVerified: Operator runs NINA_UPLOAD_CMD\nthen NINA_VERIFY_CMD (exit 0)
    CloudVerified --> Quarantined: nina-purge --apply\n(purge.py:760-850 moves dir to <root>/.quarantine/<dir>)
    Quarantined --> Purged: nina-purge --purge\n(purge.py:853-1163 rechecks plan gates + retention receipt, deletes eligible quarantine + unlinks plan.json)
    Purged --> [*]
```

---

## 2. Flow 0: Environment Readiness Check (`get_nina_settings`)

Before running the archive-upload-verify-purge pipeline (`.agents/skills/archive-lifecycle/SKILL.md`), the controller calls `get_nina_settings()` (`nina_planner/tools/plans.py:1215-1238`):

- Reads `_SETTING_NAMES` (`lines 1202-1208`, `1227-1231`): `NINA_ARCHIVE_DEST`, `NINA_UPLOAD_CMD`, `NINA_VERIFY_CMD`, `NINA_ENDPOINT`, `NINA_DRIVE_MOUNT` from `os.environ`.
- Expands `~` on `NINA_ARCHIVE_DEST` when non-empty (`lines 1232-1235`).
- Computes `missing = [name for name in _SETTING_NAMES if name not in settings]` across all 5 setting names (`line 1236`), while gating `ready = all(name in settings for name in _ARCHIVE_GATE_NAMES)` exclusively on the archive trio `_ARCHIVE_GATE_NAMES = _SETTING_NAMES[:3]` (`line 1212`, `line 1237`).

---

## 3. Flow 1: Pinning Content-Derived Plan IDs (`nina-pin-id`)

Implemented in `nina_planner/pin_id.py:1-166`. When an observation plan JSON has `plan_id: ""`, `ObservationPlan._base_plan_id()` (`nina_planner/models/plan.py:377-382`) derives `"plan-" + sha1(canonical_json)[:12]` from the plan's content. Editing any field of an unpinned plan would change its hash and orphan already-captured frames. `nina-pin-id` stamps that derived ID into `plan_id` before the edit.

```mermaid
sequenceDiagram
    autonumber
    actor CLI as Operator / Agent
    participant Main as pin_id.main / run<br/>(pin_id.py:126-162)
    participant Pin as pin_plan_file<br/>(pin_id.py:57-86)
    participant PU as plan_utils<br/>(plan_utils.py:30-53, 258-287)
    participant Model as ObservationPlan<br/>(models/plan.py:377-382)

    CLI->>Main: nina-pin-id [--dry-run] PLAN.json ...
    Main->>Main: _build_parser().parse_args(argv) (92-123, 161)
    loop For each entry in args.plans (133-150)
        Main->>Main: path = _resolve(entry) (46-51, 134)
        alt not path.is_file() (135-138)
            Main-->>CLI: print("✗ plan file not found: ...", stderr); errors += 1; continue
        end
        Main->>Pin: await pin_plan_file(path, dry_run=args.dry_run) (140)
        Pin->>Pin: path = _resolve(str(plan_file)) (67)
        Pin->>PU: await load_plan(str(path)) (69)
        alt load_plan raises Exception (70-71)
            Pin-->>Main: raise PinError(f"{path.name}: {str(exc).splitlines()[0]}")
        end
        PU-->>Pin: ObservationPlan
        alt plan.plan_id is already non-empty (72-73)
            Pin-->>Main: return f"already pinned: {plan.plan_id}"
        else plan.plan_id == "" (74-86)
            Pin->>Model: plan_id = plan._base_plan_id() (74)
            alt dry_run is True (75-76)
                Pin-->>Main: return f"would pin {path}: {plan_id}"
            else dry_run is False (77-86)
                Pin->>Pin: pinned = plan.model_copy(update={"plan_id": plan_id}) (77)
                Pin->>PU: anyio.to_thread.run_sync(write_text_atomic, path, pinned.model_dump_json(indent=2)) (81-83)
                Pin-->>Main: return f"pinned {path}: {plan_id}" (86)
            end
        end
    end
    Main-->>CLI: return 1 if errors else 0 (151)
```

---

## 4. Flow 2: Three-Pass Atomic Plan Archiving (`nina-archive`)

Implemented in `nina_planner/archive.py`. `archive.run(args)` executes a three-pass pipeline so shared calibration frames and exact own-token uncredited/degenerate frames are reconciled across **all** loaded plans before any archive folder is staged. Matching, progress, and archive bookkeeping count canonical source-file identities once; conflicting metadata for one identity is excluded and diagnosed rather than arbitrarily credited.

Token ownership uses one inventory built from the full project plus successfully loaded explicit selections (including selected files outside the project), with `--dest` and descendants excluded. Explicit arguments still decide which plans are copied: unselected project plans participate only in resolving collisions such as a mosaic's pane token matching another plan's base ID.

```mermaid
sequenceDiagram
    autonumber
    actor CLI as Operator / Agent
    participant Run as archive.run<br/>(archive.py:924-1188)
    participant Meta as metadata / imaging<br/>(metadata.py, imaging.py)
    participant PUtil as plan_utils.py<br/>(load_plan_token_inventory)
    participant Prog as progress<br/>(progress.py)
    participant Stage as _archive_one<br/>(archive.py)
    participant FS as Filesystem (<dest> & <imaging_root>)

    CLI->>Run: nina-archive [--dest .archive] [--checksum] [--dry-run] ...
    Note over Run,FS: Pass 1: Root validation, detailed CSV read, weather, plan discovery
    Run->>Meta: await _resolve_root_and_profile(args)
    Run->>Run: Verify not _inside(dest, imaging_root)
    Run->>Meta: _read_imaging_csv_detailed(root, report_dropped=True)
    Meta-->>Run: (unique rows, read-time dropped rows, conflict diagnostics)
    Run->>Run: Print conflict diagnostics; exclude conflicted identities
    opt args.weather is True
        Run->>Run: _merge_weather(LIGHT rows) via read_weather_rows
    end
    Run->>Run: Discover & load plans outside dest
    Run->>PUtil: load_plan_token_inventory(project + selected plans, exclude_paths=[dest])
    PUtil-->>Run: full project/request token inventory

    Note over Run,Prog: Pass 2: Global selection & canonical shipped-identity union
    loop For each (_loaded_file, loaded_plan) in loaded
        Run->>Prog: _select_frames(loaded_plan, rows, now) with inventory
        Run->>Run: _without_degenerate(loaded_plan, selected)
        Run->>Run: Add selected canonical identities to shipped
    end

    Note over Run,FS: Pass 3: Eligibility gate, read-only/live recovery decision, diversion & staging
    loop For each ((plan_file, plan), selected)
        Run->>Prog: Compute eligibility + plan_done with shared inventory
        alt Incomplete and no --all
            Run->>Run: decision = skip_incomplete (before destination handling)
        else Eligible or --all supplied
            Run->>Run: Exact-token diversion + canonical disk classification
            alt args.dry_run
                Run->>FS: Read final and .replaced existence only
                Run->>Run: Predict existing if either sibling exists; never mutate
            else Live run
                Run->>FS: _recover_replaced(final)
            end
            Run->>Run: Label existing / absent decision with --force and --all
            alt Decision is already_archived
                Run->>Run: Skip existing archive
            else Decision stages/rebuilds
                alt args.dry_run
                    Run->>Run: Report bytes and decision; preserve final, .replaced, index
                else Live archive
                    Run->>Stage: _archive_one(plan_file, plan, selected, ..., divert, disk)
                    Stage->>FS: Create dest/.<folder>.partial
                    Stage->>FS: Copy unique type-folder sources and sidecars
                    Stage->>FS: Copy diverted own-token sources to junk/
                    alt Source vanishes or copy/verification raises
                        Stage->>FS: Remove staging; do not commit final or index
                        Note over Stage,FS: --all does not waive copy integrity; --force preserves prior final
                    else All copies succeed
                        Stage->>FS: Write plan.json + manifest v3 (v2 remains readable) with eligibility, archive_integrity, and deficit warnings
                        Stage->>FS: Atomic swap (.partial -> final, via .replaced if needed)
                        Stage->>FS: Append archive-index.jsonl only after commit
                    end
                end
            end
        end
    end
    Run-->>CLI: Print summary & return exit code
```

### Key Invariants in `nina-archive`
1. **Canonical `shipped` Set & Exact-Token `junk/` Diversion:**
   - A live row is eligible for own-plan diversion only when `classify_plan_token` recognizes an exact base ID or valid pane token against the deterministic loaded-plan inventory. A broad `_<base-id>-...` prefix does not establish ownership; ambiguous base/pane collisions and malformed suffixes are unknown.
   - A row whose canonical source identity is not selected into any loaded plan's type folders is diverted to `junk/` with `reason="degenerate"` (e.g., `0.00003s` Smart-Exposure darks) or `reason="uncredited"` (outside a window or an unrequested filter/exposure). Distinct directories with identical basenames remain distinct identities.
   - Because `junk/` files are recorded in `manifest.json` (`files[]` with `"type": "JUNK"`), `nina-purge` sees their sources as preserved. A calibration source gets the JUNK age exemption only when a verified `archive_integrity` receipt records it as JUNK; legacy manifests without a verified receipt still preserve their listed sources but grant no age exemption.
2. **Weather Sidecar Join (`_merge_weather`, `lines 241-272`, called at `lines 987-991`):**
   - Joins the meteorological columns from sibling `WeatherData.csv` keyed by `(Path(file_path_str).parent, str(exposure_number))` so multi-night captures never cross-contaminate exposure numbers. Applied only to `LIGHT` rows (including light rows later diverted to `junk/`).
3. **Copy Integrity, Read-Only Preview, and Crash-Safe Swap:**
    - Staging occurs inside `dest/.<folder>.partial`. A selected source that disappears after its existence check, any copy exception, or a size/checksum mismatch aborts the plan, removes staging, and commits neither final folder nor index row. This remains true under `--all`; under `--force`, failure occurs before the swap so the old archive and index are preserved.
    - Live recovery treats `.replaced`-only as the previous archive to restore, and final-plus-`.replaced` as final plus a stale sibling to clean. Dry-run predicts final-only, replaced-only, both-present, and neither-present states without changing either folder or `archive-index.jsonl`. Incomplete default-gate decisions take precedence; otherwise eligible destinations are labeled `already_archived`, `rebuild_with_force`, `stage`, or `stage_with_all_override`.
    - `--all` warnings list groups with positive deficits and their verdicts. Expired groups can have `remaining_count == 0`; the warning does not infer a deficit from that field.
    - `manifest.complete` remains the natural shared-pool acquisition verdict. A committed new manifest adds `archive_integrity` with distinct selected/copied source counts and `status: "verified"`; the field is not written until all selected identities have been copied. A pooled dark can satisfy a plan without an own token, but the source is copied into that plan's `darks/` folder.

---

## 5. Flow 3: Manifest-Verified Quarantine & Permanent Purge (`nina-purge`)

Implemented in `nina_planner/purge.py:1-1682`. `nina-purge` frees space in the N.I.N.A. imaging root only when every frame in a top-level directory is **preserved** (listed by source `file_path` in a committed `<dest>/*/manifest.json`), all of its claimants are released, and its retention gate passes. Ordinary shared calibration is reclaimed by default when its `ExposureStartUTC` meets the retention age (365 days); `--no-purge-calibration` opts out, and `--calibration-retention-days N` changes the age.

Purge builds the same project-wide token inventory with `--dest` excluded, then scopes it around archive `_select_frames` and `completion.plan_done` without changing those helper signatures or return values. A `finally`-reset context restores any previous inventory even when selection or progress raises. Ambiguous tokens remain unclaimed, and the separate calibration-retention gate applies in addition to the existing deletion/manifest gates.

Dark claims and archive eligibility use the plan's attributed light metadata: darks must match exposure plus gain, offset, binning, and temperature from `ImageMetaData.csv`. Gain/offset/binning match exactly; temperature uses measured `CameraTemp` only and the unchanged `1.0 °C` tolerance by default (`NINA_DARK_TEMP_TOLERANCE_C` overrides it). `CameraTargetTemp` is recorded but never used for matching or the setpoint warning. Missing light-reference fields are unconstrained; missing dark fields fail closed when constrained. Camera identity is not matched.

Flats still require FLAT type, a usable `file_path`, exact filter, and the applicable calibration window. Flat exposure, gain, offset, and binning remain ignored. Archive eligibility remains age-independent; the existing window policy is unchanged.

When a manifest includes the additive `archive_integrity` receipt, purge validates its counts and unique source identities and confirms every listed archive-relative file exists at the recorded size before trusting its `files[].source` paths as preserved. Legacy v2 manifests without that field remain readable; an invalid new receipt is ignored with a warning, so its sources stay held.

```mermaid
sequenceDiagram
    autonumber
    actor CLI as Operator / Agent
    participant Run as purge.run<br/>(purge.py:1246-1668)
    participant Gates as _read_manifests / _plan_file_gate / _classify<br/>(purge.py:239-284, 315-401, 495-694)
    participant PUtil as plan_utils.py<br/>(load_plan_token_inventory)
    participant Prog as archive.py<br/>(_select_frames / plan_done)
    participant Idle as _idle_state<br/>(purge.py:291-309)
    participant Mut as _quarantine / _purge_quarantine / _sweep_plan_files<br/>(purge.py:760-1163)
    participant FS as Filesystem (<imaging_root>, <dest>, <project_dir>)

    CLI->>Run: nina-purge [--dest .archive] [--apply] [--purge] [--purge-calibration | --no-purge-calibration] [--calibration-retention-days N]
    Run->>Run: Resolve imaging root & verify not _inside(dest, root) (1271-1286)
    Run->>FS: Read ImageMetaData.csv (report_dropped=True) (1288-1296)
    Run->>PUtil: load_plan_token_inventory(project_dir, exclude_paths=[dest])
    PUtil-->>Run: project-wide inventory
    Run->>Gates: _read_manifests(dest) -> (by_plan, preserved, junk_sources, ordinary_calibration, warnings) (315-401, 1316-1333)
    Run->>Gates: Load all project plans outside dest (abort on any broken plan-shaped JSON) (1348-1408)
    Run->>Prog: _select_frames / plan_done inside scoped inventory context
    Run->>Gates: Check _plan_file_gate & build claims across all plans (239-284, 1359-1397)
    Run->>Gates: Compute released set & scan BAD_ twins from dropped_rows (1428-1468)
    Run->>Gates: _classify(root, rows, rejects, claims, released, preserved, ...) (495-694, 1470-1484)
    Gates-->>Run: (dirs: list[prune|hold], outside: list)

    opt (args.apply and prunable) or args.purge (1537-1544)
        Run->>Idle: await _idle_state() -> client._sequence_is_running() (291-309, 1539)
        alt Sequence is RUNNING in N.I.N.A.
            Idle-->>Run: (False, "a N.I.N.A. sequence is RUNNING...")
            Run->>Run: Print error & set errors_occurred = True (1540-1542)
        end
    end

    opt args.apply is True and prunable and not errors_occurred (1546-1571)
        Run->>Mut: _quarantine(root, prunable) (760-850, 1547)
        Mut->>FS: Move each prunable dir to <root>/.quarantine/<name>[~N]
        Mut->>FS: Append {"action": "quarantine", ...} to <root>/purge-index.jsonl
    end

    opt args.purge is True and not errors_occurred (1573-1617)
        Run->>Gates: _quarantine_gates(root, plan_records, by_plan, plan_names) (912-1067, 1582)
        Run->>Mut: _purge_quarantine(root, purgeable, skip_reasons) (853-909, 1583)
        Mut->>FS: shutil.rmtree(<root>/.quarantine/<child>) & log {"action": "purge"}
        Run->>Mut: _sweep_plan_files(plan_records, root=root, dirs=dirs, held_claimants=held_ids, purge=True) (1070-1163, 1607-1617)
        Mut->>FS: plan_file.unlink() once lights and uniquely owned frames are gone; retained shared calibration is excluded (D1)
        Mut->>FS: Append {"action": "plan-file", ...} to <root>/purge-index.jsonl
    end
    Run-->>CLI: Print report & return exit code (0 or 1, lines 1659-1668)
```

### Key Safety Gates in `nina-purge`
1. **Fail-Closed Plan Discovery (`purge.py:1246-1668`):** Unlike `audit_plans` (which tolerates corrupt unreferenced JSON), `nina-purge` aborts immediately (`exit 1`) if any plan-shaped JSON file (`_looks_like_plan_file`) fails to load, because an unreadable plan's calibration claims are unknown.
2. **Three-Gate Plan & Quarantine Verification (`_plan_file_gate` at `239-284` & `_quarantine_gates` at `912-1067`):**
   - **Gate 1 (`lines 263-272`):** The plan's committed archive directory `<dest>/<folder>/` and `<dest>/<folder>/plan.json` must exist on disk (`archive_ok=True`).
   - **Gate 2 (`lines 273-283`):** `<dest>/<folder>/plan.json` must be **byte-identical** (`read_bytes()`) to the live project plan JSON. Any post-archive edit marks the archive `stale=True`, refuses to release or delete that plan's frames/file (`lines 1372-1373, 1430-1432`), and exits `1` (`lines 1659-1660`) until `nina-archive --force` refreshes it.
   - **Gate 3 (`lines 263-264`):** The plan file must not reside inside `--dest` (checked first in `_plan_file_gate` and excluded during discovery at `lines 1348-1350`).
3. **Shared Calibration Reclamation (`_classify` at `495-694`):** Claimant release is not sufficient by itself to prune ordinary shared calibration. A frame `F` must be preserved, every claimant must be released, and its retention age must pass. By default, preserved ordinary `DARK/BIAS/FLAT` is eligible after 365 days; `--no-purge-calibration` retains it, and `--calibration-retention-days N` changes the threshold. `--purge-calibration` remains accepted to explicitly request the default policy.
4. **Unrecorded Files & Empty-CSV Directory Hold (`_classify` at `495-694`, `_unrecorded_count` at `218-229`, `_quarantine` at `760-850`):** A directory with zero recorded CSV frames and zero `BAD_` rejects is held (`"no recorded frames (unrecorded files are never classified)"`, `lines 670-672`). When a directory *does* contain prunable recorded frames (and zero held frames), any non-sidecar files not in `ImageMetaData.csv` ride along into `.quarantine/`, where `_unrecorded_count` tallies them into the `purge-index.jsonl` record (`"unrecorded"`) and prints `"⚠ <dir>: <N> unrecorded file(s) rode along — inspect before --purge"`.
