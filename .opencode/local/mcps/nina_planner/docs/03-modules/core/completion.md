# `nina_planner.completion` — The Authoritative Archive-Done Predicate

[⬆️ Up to Atlas Index](../../README.md) · [⬆️ Core Package](./README.md) · **Callees:** [`plan.py`](../models/plan.md) · **Callers:** [`archive.py`](../cli/archive.md) · [`purge.py`](../cli/purge.md) · [`tools/plans.py`](../tools/plans.md)

---

## 1. Module Overview

| Attribute | Value |
|---|---|
| **Source File** | `.opencode/local/mcps/nina_planner/nina_planner/completion.py` |
| **Architectural Layer** | Core Domain Policy — one definition of "this plan is done for archival" |
| **Package** | `nina_planner` |

`completion.plan_done()` answers whether **this plan is done for archive** and supplies the age-independent verdict for releasing that plan's claims. It does **not** by itself authorize deleting a physical calibration source: `nina-purge` applies separate preservation, claimant-release, and calibration-retention gates.

It deliberately does **not** answer "what is left to shoot", "are the frames any good", or "is the copy on the archive disk intact". Those remain `progress.plan_progress` / `progress.progress_verdict` (quality- and window-aware), `tools/plans.audit_plans` row statuses, and `archive_integrity` respectively.

Three divergent "done" predicates existed previously — `get_plan_progress.complete` (quality + window aware), `audit_plans.all_saved` (quality-agnostic, junk-sensitive, window-aware), and the archive gate (window-aware, quality-free). `completion.plan_done` adds one explicit archive-done predicate; the archive uses it to decide whether to archive, and purge uses it to decide whether a plan's claims may be released. Purge still decides physical-source deletion with its own gates, including the separate calibration-retention rule.

### Inbound Callers

| Caller | Symbol | Usage |
|---|---|---|
| `nina_planner/archive.py` | `plan_done`, `PlanCompletion` | Gate (`report.done`), counts (`report.counts()`), calibration selection (`report.credited`), manifest eligibility (`archive._manifest_eligibility`), `--explain-progress`, and the `--report-json` per-plan entries. |
| `nina_planner/purge.py` | `plan_done` | Live claimant-release check: a plan is released when `report.done` (age-independent), or when its manifest's `complete: false` is the `--all` waiver. This does not bypass purge's separate calibration-retention gate. |
| `nina_planner/tools/plans.py` | `plan_done` | `get_plan_progress` adds `done_for_archive` + `archive_completion`; `audit_plans` adds the additive `archive` block. |

### Outbound Imports

The module reuses `progress.py`'s matching primitives verbatim — it does not re-implement token, filter, exposure or dedup rules:

| Symbol | Purpose |
|---|---|
| `progress.plan_progress` | Per-pointing, per-group **light** counts (no quality kwargs are passed). |
| `progress.allocate_group_rows` | The shared first-fit allocator (`prefer` puts in-window frames first). |
| `progress._session_start` | The calibration anchor: earliest attributed light for a pointing. |
| `progress._within_age` | The ±`calibration_window_days` window test. |
| `progress._exposure_instant` | The only trusted stamp (`ExposureStartUTC`); rows without it never credit. |
| `progress._calibration_row_source` | `own_token` / `shared_pool` / `unknown_source` attribution. |
| `imaging.canonical_file_identity` | Dedup of credited rows by canonical source identity. |
| `nina_utils.to_local_display` | Local-ISO rendering of anchors and window ends. |

---

## 2. Normative Definition of "Done"

A plan is **done for archive** when **both** conditions hold.

### 2.1 Lights — per pointing, per group

For every pointing of the plan and every light group:

```
acquired >= total_count
```

A light frame is acquired only when:

1. its recorded path carries that pointing's exact delimited plan-id token — `_{base_plan_id}_` for a single-pointing plan, `_{base_plan_id}-{index}_` for a mosaic pane (inventory-aware `progress.classify_plan_token`); **and**
2. its filter equals the group's `filter_name`; **and**
3. its duration is within ±0.05 s of the group's `exposure_time_seconds`.

This is exactly `progress.plan_progress(...)`'s light-group semantics with **no** quality thresholds passed. Surplus frames are fine (`acquired > total` is done).

Rules:

- A **degenerate** light (duration under `max(0.01, half the plan's shortest exposure)`, `progress.is_junk_row`) still **counts for acquisition**. Its handling is unchanged: the archive drops it from the copy selection and diverts it to `junk/` as `degenerate`.
- A **quality-failing** light (HFR, HFR σ, star count, guiding RMS) still **counts for archive-done**. Quality filtering remains the concern of `get_plan_progress` / `load_sequence` and the quality watchdog.
- Extra filters in the plan do not matter beyond group matching; groups sharing filter+exposure use the existing first-fit allocation.

### 2.2 Calibration — plan-level, shared pool, age-independent

For **every** flat, dark and bias group of the plan (all groups, in plan order):

```
acquired >= total_count
```

A calibration frame is creditable when:

1. its `ImageType` matches the group type;
2. it has a non-empty recorded `file_path` (pathless rows can never be copied and never credit);
3. it has a parseable `ExposureStartUTC` (a frame with no timestamp never credits);
4. it matches the group's constraints (`progress.frame_group_constraints`): FLAT by exact `filter_name`, DARK by exposure ±0.05 s plus gain, offset, binning, and temperature derived from this plan's attributed `LIGHT` rows in `ImageMetaData.csv`, BIAS by type alone;
5. it may carry **any** token or none — own-token, another plan's token, and pool-only frames all credit (the shared pool);
6. **age is not a gate.** Frames outside every calibration window still credit.

Flats still require FLAT type, a usable `file_path`, exact filter, and the applicable calibration window. Flat exposure, gain, offset, and binning remain ignored. The applicable window depends on the caller: progress matching uses it, while this completion predicate remains age-independent as described above.

For dark matching, gain, offset, and binning are exact matches. Temperature uses measured `CameraTemp` only and the unchanged `1.0 °C` tolerance by default (`NINA_DARK_TEMP_TOLERANCE_C` overrides it). `CameraTargetTemp` is recorded but never used for matching or the setpoint warning. A missing field in the light reference leaves that field unconstrained; if the reference contains it, a dark row missing the field does not match. Camera identity is not matched. These settings are derived from light metadata, not added to the plan schema: `dark_frames` still specifies only exposure and count.

Allocation is first-fit in plan group order over unique canonical source identities. Within one group, **in-window frames are preferred over out-of-window frames**; out-of-window frames are claimed only when in-window matches are insufficient. Surplus in-window frames are left for later groups exactly as `progress.allocate_group_rows` does with `prefer` set. The archive copies the credited set **plus every in-window matching surplus frame**, so pooled frames beyond every group's `total_count` are preserved rather than stranded; out-of-window surplus is not copied.

**Mosaic rule:** calibration groups are plan-level. A frame is in-window if it lies within ±`calibration_window_days` of **any** pointing's anchor (union of anchors). A later pane's older anchor therefore cannot block a plan whose calibration exists. Per-pane window diagnostics remain in `PointingCompletion.calibration_diagnostic_groups` for humans; they never gate.

### 2.3 Never shot

A plan is **never shot** when no LIGHT row carries any pointing's token (token-based, not `acquired == 0` group-based: a captured light whose filter/exposure matches no plan group still means the plan was shot, and its attributed frames remain archivable with `--all`). It is not done (its light groups are short) and is reported distinctly from a partial deficit. It credits **no calibration at all** — every flat/dark/bias group reads `acquired=0`, `deficit=expected`, `verdict="incomplete"`, with empty `credited` rows and zero source counts — so it can never claim shared-pool frames, and its calibration groups are excluded from `deficits()` (the lights are the blocker). `--all` still cannot create an archive folder from nothing: "no frames on disk match this plan" stands.

### 2.4 How the calibration window behaves

The window keeps three jobs and loses one.

| Question | Answer |
|---|---|
| May this plan be archived? | **Age-independent** — frames present is enough. |
| Which calibration frames get copied? | **`credited` ∪ every in-window matching surplus frame**; out-of-window surplus is not copied. `counts[*].archived` counts what shipped, so for calibration it **can exceed `expected`** when in-window surplus ships. |
| What should I shoot next? (`remaining_count`, `load_sequence --mode remaining`, `audit_plans` `EXPIRED`) | **Window-aware, unchanged.** |
| Is `get_plan_progress.complete` true? | **Window- and quality-aware, unchanged**; `done_for_archive` is the archive answer. |
| May `nina-purge` release this plan's claims? | **Archive-done** (age-independent); the `--all` waiver also releases the plan's claims. |
| May `nina-purge` delete a physical calibration source? | Not from `plan_done()` alone. Purge also requires preservation, all discovered claimants released, and the 365-day calibration retention age by default; `--no-purge-calibration` opts out. |

The anchor itself is unchanged: ±`calibration_window_days` around the **earliest attributed light** for each pointing. For archive-done, calibration is plan-level, so a frame counts as "in-window" if it lies inside **any** pointing's window (union of anchors). The window decides *preference*, never *eligibility*.

| Situation | Archive outcome | What you see |
|---|---|---|
| All calibration inside the window | **done**, archived | no warning; `out_of_window_credited = 0` |
| All calibration exists, outside every window | **done**, archived | `window.calibration_expired = true` + warning; frames land in type folders, not `junk/` |
| Enough in-window frames plus extra older surplus | **done**, archived | the archive copies the credited frames **and** every in-window matching surplus frame (so `archived` can exceed `expected`); out-of-window surplus stays uncredited (`junk/` for own-token frames, `disk.not_selected` for another plan's) |
| In-window frames short, older matching frames available | **done**, archived | in-window claimed first, older frames fill the deficit; warning names the out-of-window credit |
| No matching frames anywhere | **not done**, skipped | skip line names `DARK 4/10 (incomplete)`; `--all` is the only override |
| Window still open, frames short | **not done** | `remaining_count > 0`: sequencing can still shoot the missing calibration |
| Window closed, frames short | **not done** | `remaining_count = 0`: the night loop will not chase it; only new pool frames or `--all` can archive it |
| Mosaic: one pane's anchor old, another recent | **done** if the plan-level groups are satisfied | per-pane diagnostics still show each pane's `window_open`; they do not gate |

The manifest, `--explain-progress`, the summary and `--report-json` carry the window state as a warning so an operator can spot an archive that leaned on old calibration. A "recent calibration only" archive would be a new opt-in flag, not a return of the default gate.

### 2.5 Non-goals

Archive-done is **not** about:

- image quality, HFR, HFR σ, star counts, guiding RMS, eccentricity, cloud;
- presence or absence of junk frames (junk stays diverted and preserved);
- camera-identity matching (the `CAMERA` folder is organisational only);
- plan-file fields for dark gain, offset, binning, or temperature (matching derives these from attributed light metadata);
- calibration age/currency (a 2024 master dark matching a 2026 plan is done);
- archive copy integrity (`archive_integrity` is a separate receipt);
- automatic invocation. Nothing in the night loop or `RUN-FINISHED` calls `nina-archive`; archiving stays human/agent-initiated.

---

## 3. Public API

### 3.1 `PlanCompletion`

```python
@dataclass
class PlanCompletion:
    plan_id: str
    done: bool
    never_shot: bool
    lights_complete: bool
    calibration_complete: bool
    pointings: list[PointingCompletion]
    calibration: list[GroupCompletion]          # plan-level flat/dark/bias groups
    window: WindowReport
    credited: dict[str, list[dict[str, Any]]]   # "flat"/"dark"/"bias" -> rows to copy
    counts_by_type: dict[str, dict[str, int]]
```

| Member | Meaning |
|---|---|
| `done` | `lights_complete and calibration_complete`. The archive-done verdict and one input to purge's claimant-release check; it does not authorize physical-source deletion by itself. |
| `never_shot` | No LIGHT row carries any pointing's token (token-based, not group-based: a captured light whose filter/exposure matches no group still means the plan was shot). Reported, never done. |
| `credited` | The claimed rows per type, deduped by `canonical_file_identity` and sorted by `file_path`. The archive copies these **plus every in-window matching surplus frame** (see 2.2), so out-of-window surplus is the only match left behind. |
| `deficits()` | Only the light groups whose verdict is not `complete`, plus the plan-level calibration groups when the plan was shot at all (`never_shot` omits calibration: its blocker is the lights). Counts, never rows. |
| `counts()` | `counts_by_type` (see 3.5). |

### 3.2 `GroupCompletion`

One exposure group's acquisition counts plus attribution diagnostics.

| Field | Type | Notes |
|---|---|---|
| `frame_type` | `str` | `"light"` \| `"flat"` \| `"dark"` \| `"bias"` |
| `pointing_index` | `int \| None` | Set for lights, `None` for plan-level calibration. |
| `group_index` | `int` | 1-based, plan group order. |
| `expected` / `acquired` / `deficit` | `int` | `deficit = max(expected - acquired, 0)`. |
| `verdict` | `str` | `"complete"` \| `"incomplete"` (diagnostics use `"expired_with_deficit"` too). |
| `in_window_acquired` / `out_of_window_acquired` | `int` | Calibration credit split; preference guarantees out-of-window frames were necessary for that group. |
| `own_token_acquired` / `shared_pool_acquired` / `unknown_source_acquired` | `int` | `progress._calibration_row_source` over the credited rows. |
| `window_open` / `window_end` | `bool \| None` / `str \| None` | Calibration diagnostics. |
| `credited` | `list[dict]` | The claimed metadata rows. |
| `reference` | `dict[str, Any]` | Additive light-derived reference for dark groups (gain, offset, binning, temperature values, tolerance, and preferred acquisition values); empty for light groups and when no dark reference is available. |

### 3.3 `PointingCompletion`

| Field | Type | Notes |
|---|---|---|
| `pointing_index` | `int` | 1-based. |
| `label` | `str \| None` | Mosaic pane label or subtitle. |
| `lights_complete` / `never_shot` | `bool` | Per-pane light verdict; `never_shot` is token-based (no LIGHT row carries that pane's token). |
| `light_groups` | `list[GroupCompletion]` | That pane's light groups. |
| `calibration_diagnostic_groups` | `list[GroupCompletion]` | Window-aware, informational — never consulted for `done`. |
| `window_open` / `window_end` | `bool` / `str \| None` | That pane's own window diagnostic. |

### 3.4 `WindowReport`

| Field | Type | Notes |
|---|---|---|
| `calibration_window_days` | `int` | `plan.calibration_window_days`. |
| `anchors` | `list[dict]` | `[{pointing_index, anchor, window_end, open}]`, local ISO-8601 with offset. |
| `any_open` | `bool` | Any pointing's window currently open. |
| `expired_with_deficit` | `bool` | **No** pointing's window is open **and** calibration is incomplete. A mosaic with one pane still open never reports an expired deficit. Diagnostic only. |
| `calibration_expired` | `bool` | `done` relied on at least one out-of-window frame. |
| `out_of_window_credited` | `int` | Sum of `out_of_window_acquired`. |

### 3.5 `plan_done(...)`

```python
def plan_done(
    plan: ObservationPlan,
    rows: list[dict[str, Any]],
    *,
    now: datetime,
    inventory: PlanTokenInventory | None = None,
) -> PlanCompletion:
```

Implementation contract:

1. **Clock:** normalize `now` exactly as `plan_progress` does — aware → UTC then naive; naive → taken as UTC. All comparisons are naive UTC.
2. **Per pointing:** `plan_progress(plan, rows, pointing_index=index, now=reference_now, inventory=inventory)` with **no quality kwargs**; light groups become `GroupCompletion`s (`verdict = "complete" if acquired >= expected else "incomplete"`).
3. **Anchor/window:** `anchor = _session_start(...) or reference_now`; `open = anchor - window <= now <= anchor + window`.
4. **Calibration credit:** creditable rows are those with an `ExposureStartUTC`; `allocate_group_rows(..., max_age_days=None, session_start=None, prefer=in_any_window)` claims each group's first `total_count` rows; `in_window_acquired` counts credited rows inside any pointing's window.
5. **Verdict:** `calibration_complete = all groups complete`; `done = lights_complete and calibration_complete`.
6. **Window report:** `calibration_expired = done and out_of_window_credited > 0`; `expired_with_deficit = not any_open and not calibration_complete`.
7. **Counts** (`counts()`) — the legacy shape plus diagnostics, with `archived` initialized to 0 for the archive to fill in:

```python
{
  "light": {"expected": ..., "acquired": ...},
  "flat":  {"expected": ..., "acquired": ...,
            "in_window_acquired": ..., "out_of_window_acquired": ...,
            "archived": 0},
  "dark":  {...},
  "bias":  {...},
}
```

`credited_calibration_rows(...)` is a thin wrapper returning `plan_done(...).credited`.

---

## 4. Output Contracts

### 4.1 Manifest eligibility (manifest version 3)

`archive._manifest_eligibility` is the authoritative manifest-block builder; it consumes the `PlanCompletion` fields (and the per-pane `pointings` diagnostics from `archive._eligibility_facts`). `manifest.complete` equals `eligibility.done`; `archive_integrity` is unchanged.

Manifest `calibration` groups are **uppercase** (`"frame_type": "FLAT"`) and carry `blocks_gate`; the MCP `archive_completion`/`audit` deficits and `--report-json` `deficits` are **lowercase** (`"frame_type": "flat"`) and do not carry `blocks_gate`. A never-shot plan's calibration groups carry `blocks_gate: false` (its lights are the blocker).

```json
"complete": true,
"eligibility": {
  "complete": true,
  "done": true,
  "override_applied": false,
  "override_flag": null,
  "policy": "shared_calibration_pool",
  "lights_complete": true,
  "calibration_complete": true,
  "never_shot": false,
  "window": {
    "calibration_window_days": 7,
    "anchors": [
      {"pointing_index": 1, "anchor": "2026-09-20T21:00:00-04:00",
       "window_end": "2026-09-27T21:00:00-04:00", "open": false}
    ],
    "any_open": false,
    "expired_with_deficit": false,
    "calibration_expired": true,
    "out_of_window_credited": 10
  },
  "calibration": [
    {"frame_type": "FLAT", "pointing_index": null, "group_index": 1,
     "expected": 10, "acquired": 10, "deficit": 0, "verdict": "complete",
     "in_window_acquired": 10, "out_of_window_acquired": 0,
     "own_token_acquired": 0, "shared_pool_acquired": 10,
     "unknown_source_acquired": 0, "window_open": false,
     "window_end": "2026-09-27T21:00:00-04:00", "blocks_gate": false}
  ],
  "pointings": [
    {"pointing_index": 1, "label": "M31 core", "complete": true,
     "lights_complete": true, "calibration_diagnostic_complete": true,
     "never_shot": false, "window_open": false,
     "window_end": "2026-09-27T21:00:00-04:00",
     "groups": [ /* existing shape, plus "blocks_gate" */ ]}
  ]
}
```

`counts` per type keeps `expected`, `acquired`, `archived`; calibration adds `in_window_acquired` and `out_of_window_acquired`. `archived` is what actually shipped, so for calibration it can exceed `expected` when in-window surplus frames are copied alongside the credited set (out-of-window surplus never ships). Index records add `"done": <bool>` and `"calibration_expired": <bool>`.

### 4.2 `nina-archive --report-json PATH`

Written atomically with `plan_utils.write_text_atomic` (relative paths resolve against the cwd). Report writing never changes the exit code.

```json
{
  "tool": "nina-archive",
  "version": 1,
  "generated_at": "2026-11-30T22:10:00-05:00",
  "dest": "/abs/archive",
  "imaging_root": "/abs/landing",
  "dry_run": false,
  "plans": [
    {
      "plan_file": "/abs/project/m31.json",
      "plan_id": "plan-abc123",
      "target": "M31",
      "intent": "Galaxy portrait",
      "outcome": "archived",
      "done": true,
      "lights_complete": true,
      "calibration_complete": true,
      "never_shot": false,
      "calibration_expired": true,
      "window": { "...": "same object as eligibility.window" },
      "deficits": [
        {"frame_type": "light", "pointing_index": 1, "group_index": 1,
         "expected": 20, "acquired": 12, "deficit": 8, "verdict": "incomplete"}
      ],
      "folder": "m31_...__plan-abc123",
      "file_count": 51,
      "total_bytes": 123456,
      "error": null
    }
  ],
  "summary": {
    "archived": 3, "upgraded": 1, "would_archive": 0, "would_upgrade": 0,
    "already_archived": 2, "not_done": 1, "never_shot": 1,
    "calibration_expired": 1, "errors": 0, "ignored": 0
  }
}
```

`outcome` is one of `archived`, `upgraded`, `would_archive`, `would_upgrade`, `already_archived`, `not_done`, `never_shot`, `error`. Unknown/ignored JSON files are not listed. `summary.calibration_expired` counts only plans that staged (or would stage) **this run** — an `already_archived` or `not_done` plan never inflates it, however expired its window is.

### 4.3 MCP tool fields

- **`get_plan_progress`** keeps `complete` (quality- and window-aware, unchanged) and adds `done_for_archive: bool` plus `archive_completion`: `{done, lights_complete, calibration_complete, never_shot, calibration_expired, window, deficits}` — counts only, no rows; `deficits` lists the incomplete light groups, plus the calibration groups only when the plan was shot at all (`never_shot` omits calibration; its blocker is the lights).
- **`audit_plans`** keeps `all_saved`, row statuses, `left_to_do`, `blocked` and `never_shot` unchanged and adds `archive`: `{done: [plan_id...], not_done: [...], never_shot: [...], by_plan: {plan_id: {done, lights_complete, calibration_complete, never_shot, calibration_expired, deficits}}}`. `archive.done` may legitimately be true while `all_saved` is false — an `EXPIRED` row whose matching calibration exists out of window (the archive credits age-independently, the audit does not).

---

## 5. Consumers and Compatibility

| Consumer | Uses | Behaviour change |
|---|---|---|
| `archive.py` | gate, counts, `credited` selection, eligibility, warnings, `--report-json` | Out-of-window matching calibration is now archived; dark matching also uses the plan's attributed light settings, and previously-skipped plans may become done. |
| `purge.py` | live claimant-release check | A done archive whose calibration is out-of-window releases that plan's claims. Physical-source deletion still requires preservation and all claimant-release checks; ordinary shared calibration is reclaimed by default after 365 days, with `--no-purge-calibration` as an opt-out. The `--all` waiver (`manifest.complete is False`) and the byte-identical `plan.json` gate are unchanged. |
| `tools/plans.py` | reporting only | Existing fields untouched; additions are additive. |

- **Manifest v2 → v3.** All v2 fields are retained; the version bump marks the changed meaning of `complete` plus the new eligibility fields. `purge` reads both.
- **Old archives.** A v2 folder with `complete: true` stays `already_archived`. A v2 folder with `complete: false` is auto-upgraded (`rebuild_upgrade`) the next time the plan is done. `--force` remains the universal rebuild.
- **No plan-file migration.** `calibration_window_days` keeps its default and validation; only its role in the archive gate changed.
- **`get_plan_progress.complete`** is unchanged; new callers use `done_for_archive`. No existing field is renamed or removed.
