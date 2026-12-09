# MusicVault v2.2.6 — Release Report

Production execution and integration recovery.

**Status: CODE_READY. Production gates G2–G5 and the live half of G7/G8 are NOT RUN.** This report
does not claim a production verification, a deployment, or a library-wide result.

## 1. Candidate

| Item | Value |
|---|---|
| Branch | `release/v2.2.6` |
| Base | `release/v2.2.5` at `356e96d1000dd9a9f1ccca75933084a6982c7fc7` |
| Base verified | `git ls-remote origin refs/heads/release/v2.2.5` matched, ancestry checked, worktree clean before the first change |
| Version | `2.2.6` in `musicvault/__init__.py`, `setup.py` and every `install.sh` banner |
| Schema | unchanged (`SCHEMA_VERSION = 4`). No migration, no database reset, no backfill |
| Candidate SHA | the commit on `release/v2.2.6` that carries this file (`git rev-parse release/v2.2.6`) |

No source file, audio file, export, journal or stored decision was deleted or rewritten.

## 2. What changed

### 2.1 Verified folder inventory (section 4)

New `musicvault/core/folder_inventory.py`. Five folder facts stay separate:

| State | Meaning | Creation allowed |
|---|---|---|
| `exists` | the path resolved to exactly one folder ID | no |
| `verified_missing` | a **complete** read of the parent has no folder of that name | yes, after approval |
| `ambiguous` | two or more folders share the name under one parent | never |
| `unknown` | the path was not read | never |
| `error` | the read raised or was incomplete | never |

`plan_folder_creation` emits at most one action per root and normalised path, only for
`verified_missing`.

### 2.2 Parent planner (section 4)

`musicvault/core/parent_planner.py` rewritten:

* destination resolution goes through the inventory, so an absent folder ID is `unknown`, not
  `missing`;
* no verification callback means `requires_live_verification`, never `ready_to_move`;
* a missing or trashed file is `rejected`; a Sheet genre that contradicts the accepted parent is
  `held_for_authority_conflict`;
* outcomes are mutually exclusive and reconciled (`reconciliation.balanced`);
* `benchmark_planner` reports `modelled_before_calls` (v2.2.4 order, a model) and
  `observed_after_calls` (calls this run made), with `measured: false` and
  `evidence: fixture_planner_calls_only` when no real verifier exists. The synthetic always-true
  verifier is gone.

`run_parent_plan` now reads the configured `SOURCE_FOLDER_ID` and `VAULT_FOLDER_ID`, builds the
inventory from the real Drive service (read-only `get_children_folders`), takes current parents from
stored root membership, and verifies placement only up to `--verify-limit`. Without credentials the
plan reports `destination_folder_unknown` for every unresolved path and proposes no folder.

### 2.3 Bounded, resumable Sheet batches (section 2)

New `musicvault/core/sheet_batch_queue.py`:

* the full ledger is kept; the over-limit plan returns every write row plus `batch_estimate`;
* the queue is deterministic in exact file-ID order, at most 25 changed rows per batch, one entry
  per file ID;
* each batch has its own digest, preview, holds and manifest entry; the queue digest covers the
  whole manifest and an approval must match it exactly;
* a batch executes only while its snapshot fingerprint still matches; a changed Sheet makes every
  batch `stale` and nothing is written;
* the journal distinguishes `started`, `verified`, `failed`, `uncertain`, `rolled_back`; a verified
  batch is never replayed and a started/uncertain batch blocks the queue until it is rechecked;
* rollback uses the existing `rollback_sheets_manifest` markers recorded in the journal.

Menu options added: 60 prepare, 61 approve and run one batch, 62 resume/reconcile. CLI:
`sheet-batches --action prepare|approve|run|resume|reconcile|rollback`. Option 55 remains the
whole-library read-only preview and now points at option 60.

### 2.4 Placeholders and legacy values (section 3)

Genre `Unclassified` and Subgenre `Needs Review` / `pending` are recognised by
`is_placeholder_value` (case, whitespace and non-breaking-space normalised). A placeholder becomes
its own `placeholder_replacement` category with before/after, evidence and confidence. A manual
lock, conflict, formula or protected cell still wins. A placeholder with no non-placeholder resolved
value is a named hold, not a no-op. `Dance`, `Club`, `Hardstyle` and unknown tokens are never treated
as placeholders.

### 2.5 Manual authority (section 1)

`field_authority` now compares a manual lock **exactly**, not by taxonomy family. A lock of
`Rawstyle` is not satisfied by a resolved `Hardstyle`. This closes a real overwrite path that the
family comparison left open.

### 2.6 Genre and HDRR diagnostics (section 5)

New `musicvault/core/genre_diagnostics.py` and menu option 63 / `genre-quality`:
mutually exclusive unknown-subgenre reasons (absent upstream, present but unmapped, malformed,
out-of-domain, stale, conflict, valid recovered) with the raw payload and freshness kept;
specialist conflicts where recording-specific HIGH HDRR contradicts a generic label; Sheet-versus-
authority parent agreement; and suggestions without an accepted parent listed by exact ID with an
explicit "not auto-routed" note. No new genre value is invented.

### 2.7 OAuth headless fallback (section 7)

`musicvault/auth.py` prints the real authorization URL before waiting for the loopback callback,
never uses the removed out-of-band flow, forces `open_browser=False` when `BROWSER` is set, falls
back to an ephemeral port when 8080 is busy, and names the failure cause (expired, revoked,
network, denied consent, misconfiguration). The previous token is preserved until a successful
replacement and is still written atomically with mode 0600.

## 3. Test evidence

Command: `python3 -m pytest tests -q -p no:cacheprovider`

| Run | Result |
|---|---|
| Baseline `356e96d` (targeted check) | 5 environment failures pre-exist (see below) |
| Candidate | 1,478 passed, 5 failed |

The 5 failures are **pre-existing on the v2.2.5 baseline** and were reproduced in a clean worktree at
`356e96d`:

* `test_stage6_cli_ui_e2e::test_cli_help_and_status_offline`
* `test_v2231_live_progress::test_cli_progress_live_reads_a_second_terminal_status`
* `test_v2231_live_progress::test_cli_progress_live_reports_no_phantom_when_nothing_runs`
* `test_v206_acoustic_licensing_and_orchestration::test_v206_flac_midfile_seeking_seektable_framesync_corrupt_and_short_tracks`
* `test_v206_acoustic_licensing_and_orchestration::test_v206_combined_hydration_key_policy_disagreements_and_versioned_reanalysis`

Cause: this development machine installs Google libraries in the user site directory
(`$HOME/.local`). The three subprocess tests isolate `HOME`, so the child cannot import `google`.
The two acoustic tests need the ffmpeg/FLAC fixture tooling that this image does not provide. Neither
cause is in the changed code. The operator device has the real dependencies.

New tests: `tests/test_v226_execution.py` (25), `tests/test_v226_genre_quality.py` (16),
`tests/test_v226_oauth_headless.py` (8). Updated to the corrected contract:
`tests/test_v225_workstreams.py` (two assertions that pinned the fixed defects) and
`tests/test_stage1_installer.py` (release version).

## 4. Acceptance gates

| Gate | State | Evidence |
|---|---|---|
| G0 baseline, ancestry, version, clean tree | DONE | `git ls-remote`, `merge-base`, clean worktree, version 2.2.6 consistent |
| G0 migration/rollback | NOT APPLICABLE | no schema change; no backup or rollback needed |
| G1 1,106-row bounded batches, digest, stale, resume, rollback | DONE (fixture) | `test_v226_execution.py`: 45 batches, 1,106 rows once, digest match, stale and uncertain behaviour, real executor round-trip with read-back and no replay |
| G2 production Sheet read-only preview | NOT RUN | needs the operator device and credentials |
| G3 approved Sheet pilot | NOT RUN | needs operator approval and the real Sheet |
| G4 parent planner regression + real folder read | PARTIAL | full regression with fake paginated inventory done; real Drive read NOT RUN |
| G5 approved parent movement pilot | NOT RUN | needs the operator device |
| G6 HDRR/genre regressions | DONE (fixture) | `test_v226_genre_quality.py`; real payload set NOT RUN |
| G7 disabled acoustics enforced | PARTIAL | no new acoustic call was added; the orchestrator path was not re-run on the device |
| G8 Termux menu, export path, OAuth fallback, resume | PARTIAL | menu options, CLI parity and OAuth fallback tested; device path and interrupt/restart NOT RUN |
| G9 publish candidate | DONE | `release/v2.2.6` committed and pushed; no live gate claimed |

## 5. Known limits and remaining holds

* No production Sheet or Drive call was made from this environment. The 1,106-row and 2,295-track
  figures are reproduced as fixtures, not re-measured against the live library.
* The 468 unknown subgenres and 101 accepted suggestions without a parent are still diagnosed, not
  fixed. Nothing was auto-routed.
* The 264 placeholder candidates and 60 other holds are diagnostics, not a quota. Each still needs
  evidence and, for a placeholder, the operator's review category.
* The parent preview cannot report a ready movement without a per-file verification budget
  (`--verify-limit`). This is deliberate.
* `.env` values, tokens, client IDs and library data are not in any commit or export.

## 6. Operator handoff (menu first)

1. Option 20 — verified database backup.
2. Option 54 — authority report. Read the per-field counts and the hold reasons.
3. Option 55 — read-only live Sheet preview. Note the row count and the batch estimate.
4. Option 60 — prepare batches (pilot: up to 25 exact IDs).
5. Option 61 — review the printed queue digest, confirm, run one batch. Check the read-back line.
6. Option 62 — resume or reconcile after an interrupt.
7. Option 56 — parent preview. Read `Ready to move`, `Missing (verified)`, `Unknown`, `Ambiguous`.
8. Parent pilot (option 25 / 38 with its own approval), then a bulk queue with a separate approval.

Rollback of an applied Sheet batch: `sheet-batches --action rollback --queue-path <file>
--confirm-sha256 <queue digest>`. The existing executor restores only cells that still hold the value
it wrote.

## 7. Environment

Python 3.12(Linux), pytest, ffmpeg missing for two acoustic fixtures, Google client library present
in the user site directory. The operator device is Android Termux / Debian PRoot in tmux.
