---
name: archive-lifecycle
description: Archive completed plans, upload the archive to the user's cloud storage, verify the upload, then free the imaging root with nina-purge. Use when the user asks to archive, back up, upload, or clean up finished imaging sets.
---

# Archive → upload → verify → purge

Run these in order. Stop at any failure. Do not skip a step.

The `nina-archive` / `nina-purge` CLIs are **not on PATH** — run every one of them through `uv`, from the project root:

```bash
uv run --project .opencode/local/mcps/nina_planner nina-archive --dest "$DEST" --dry-run --explain-progress
uv run --project .opencode/local/mcps/nina_planner nina-purge --dest "$DEST" --purge-calibration --calibration-retention-days 365
```

Every bare `nina-archive …` / `nina-purge …` command in the steps below means `uv run --project .opencode/local/mcps/nina_planner <command>`. If `uv` is missing, stop and tell the user (`brew install uv`).

## 0. Settings

Call `get_nina_settings()`. It reports the MCP server's **own environment** — what the server actually received at launch (the `environment` block of its opencode.json entry plus anything inherited from the shell), so it stays correct even when a config file on disk differs from the running server:

- `NINA_ARCHIVE_DEST` — local archive folder (call it `DEST`).
- `NINA_UPLOAD_CMD` — uploads `DEST` to cloud storage (gcloud, rclone, aws ...).
- `NINA_VERIFY_CMD` — confirms the upload is complete.
- `NINA_ENDPOINT` / `NINA_DRIVE_MOUNT` — N.I.N.A. connection and imaging-root mapping. They do not gate `ready`, but the CLIs **do** read them from their own process environment (the endpoint to fetch the site profile, the drive mapping to turn the profile's `Z:\…` path into a local one) — so pass every set value through on each invocation: `NINA_ENDPOINT=… NINA_DRIVE_MOUNT=… uv run --project .opencode/local/mcps/nina_planner nina-archive …`.

If the tool call itself errors, fall back to reading the `environment` block of `.opencode/opencode.json` (the `nina-planner` MCP entry) — a file snapshot, not the running server's env.

If `ready` is false, stop and tell the user which names are in `missing`. **Never continue to purge without `NINA_VERIFY_CMD`.** It is the only check that the cloud copy is whole.

A missing `NINA_ENDPOINT` or `NINA_DRIVE_MOUNT` never blocks this flow — their defaults apply (`127.0.0.1:1888`, `/mnt/<drive>` on non-Windows hosts). But when the imaging root cannot be resolved or N.I.N.A. cannot be reached, call `get_nina_status()` first to separate "API down" from "endpoint unset/wrong" — the CLI's own `Is NINA running?` cannot tell them apart — then report those names and their defaults to the user from `missing` instead of searching the repo for them.

Never add `--delete`-style flags (`--delete-unmatched-destination-objects`, `aws s3 sync --delete`, `rclone sync` semantics) to an upload command; a stale local folder must never remove cloud files. If the configured command does, warn the user.

## 1. Archive

1. `nina-archive --dest "$DEST" --dry-run --explain-progress` and show the
   natural completion verdict, local gate decision, and each pointing/group.
   If the run prints `⚠ Calibration layout`, relay that advisory to the user
   before continuing: it means the profile's calibration patterns put
   calibration in a plan-scoped, mixed-with-lights, or un-dated top-level
   folder, so `nina-purge` can hold the plan folder (and its lights) for the
   calibration retention age. The recommended per-type pattern is in the
   output and in `README.md` → Notes. It affects future acquisitions only —
   never edit the N.I.N.A. profile or move existing frames yourself.
2. `nina-archive --dest "$DEST" --checksum`.

`nina-archive` stages files in the local `DEST`; it does not upload or verify
them. Those are separate steps below. A cloud sync may include archives from an
earlier local run, so cloud presence alone does not prove this invocation
staged a plan.

Every archive-done plan is archived — the default run sweeps every plan in the
project and has no "done only if recent" switch. A plan is archive-done when
every pointing's lights are complete **and** every flat/dark/bias group is
satisfied from the shared pool, **independent of calibration age**: a plan can
be done with zero own-token flats, darks, or biases when matching frames from
other plans (including older frames outside its `calibration_window_days`) fill
its groups. Out-of-window calibration is credited and copied into
`flats/`/`darks/`/`biases/`, with a warning and
`window.calibration_expired: true` in the manifest's `eligibility` — that is
expected, not a reason to
run the archive again. Calibration selection is the credited set **plus every
in-window matching surplus frame** (so pooled surplus cannot be stranded);
out-of-window surplus is not copied — and since no manifest lists it, `nina-purge`
will hold that landing directory until it is archived or removed by hand. The
explanation reports this source
attribution and each mosaic pointing's calibration window as a **diagnostic**
(plan-level calibration does not gate per pane). Do not add `--all` for
out-of-window calibration: `--all` is only the explicit override that archives
plans which are genuinely NOT done (missing lights or a real calibration
deficit), it records `override_applied: true` with a deficit warning, and it
never waives copy integrity. `--force` rebuilds an existing local folder but
never bypasses the not-done gate. A folder an earlier `--all` run left with
`manifest.complete: false` is rebuilt automatically once the plan is done —
no `--force` needed. Originals are copied, never moved. Pass `--imaging-root`
if N.I.N.A. is down.

**Dark matching uses the plan's attributed `LIGHT` rows in `ImageMetaData.csv`.**
Gain, offset, and binning must match exactly. Temperature uses measured
`CameraTemp` only and the unchanged `1.0 °C` tolerance by default
(`NINA_DARK_TEMP_TOLERANCE_C` overrides it). `CameraTargetTemp` is recorded
but never used for matching or the setpoint warning.
If the light reference has no value for a field, that field is unconstrained;
if a dark row lacks a field the lights provide, it does not match.
`load_sequence(action="dark")` uses the earliest light's gain, offset, and
binning, falling back to camera defaults (gain/offset `-1`, binning `1x1`)
when no light metadata is available.

Flats still require FLAT type, a usable `file_path`, exact filter, and the
applicable calibration window. Flat exposure, gain, offset, and binning remain ignored. Archive-done remains age-independent;
the applicable window clause describes progress matching and adds no archive
age gate.

Before upload, confirm the newly committed manifest has
`archive_integrity.status: "verified"` and matching distinct selected/copied
source counts. `manifest.complete` is the archive-done verdict, not the
copy receipt: a shared-pool or out-of-window dark may have no relevant own-plan
token or window, but it must still appear in this plan's archived `darks/`
folder. A committed archive that was just re-built reports `version: 3`; an
older `complete: true` v2 folder is left untouched and stays valid. Stop if a
new archive lacks or fails its integrity receipt; do not upload or purge it.

Degenerate or otherwise-uncredited own-token frames (e.g. a `0.00003s` Smart-Exposure dark) are copied to the folder's `junk/` and listed in `manifest.files[]` — a `🗑 … → junk/` line means they shipped, which is what lets `nina-purge` read them as preserved.

## 2. Upload

Print `NINA_UPLOAD_CMD` and ask the user to confirm it before the first run in a session. Run it with `bash -c`.

## 3. Verify

Run `NINA_VERIFY_CMD`. If it reports anything pending or different, stop: do not purge, and re-run the upload.

## 4. Purge (the imaging root only)

`nina-purge` reads the `manifest.json` files under `DEST` and never modifies `DEST`.

1. `nina-purge --dest "$DEST" --purge-calibration --calibration-retention-days 365` (report only). Show the verdict table.
2. **Ask the user** before `nina-purge --dest "$DEST" --apply --purge-calibration --calibration-retention-days 365`. This moves folders into `.quarantine/`; nothing is deleted. It refuses while a sequence is running. The quarantined plans' JSON files now read as `NEVER_SHOT` — do **not** move them by hand: the next step's `--purge` removes them after its gates pass (their verbatim `plan.json` is in the archive; `purge.py` prints the names after `--apply`).

> **Calibration-retention warning:** Ordinary pooled `DARK/BIAS/FLAT` sources are reclaimed by default after 365 days when every discovered claimant is released and the source is preserved. `--no-purge-calibration` opts out and retains ordinary calibration; `--calibration-retention-days N` changes the age threshold (default `365`). This skill explicitly passes `--purge-calibration --calibration-retention-days 365` to keep the policy visible. Top-level directories remain all-or-nothing: a directory mixing lights and calibration is held as a unit if any recorded frame is held. A legacy `.quarantine/` child without a complete, consistent retention receipt is kept with a `restore and re-classify` diagnostic. Archived copies under `DEST` are not reused by `load_sequence`. The CLI has no `--yes` prompt and does not verify a cloud copy; the confirmations in this skill and `NINA_VERIFY_CMD` provide those human and cloud-verification gates.

3. **Ask again** before `nina-purge --dest "$DEST" --purge --purge-calibration --calibration-retention-days 365`. This deletes for real and is irreversible — and it also removes each purged plan's original plan JSON, the step that clears the `NEVER_SHOT` leftover.

## 5. Clean up the local archive

Only after purge, and only after the user confirms: `rm -rf "$DEST"/*/`.

This removes the plan folders but keeps `archive-index.jsonl` (an append-only log), so it keeps growing and the next upload never overwrites the cloud copy with a shorter file. A leftover hidden `.<name>.partial` folder from an interrupted run is not matched; remove it by hand.

Run purge before this step: purge needs the manifests in those folders, and without them it holds every frame as "not preserved".
