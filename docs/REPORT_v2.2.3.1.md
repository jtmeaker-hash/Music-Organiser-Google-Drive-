# MusicVault v2.2.3.1 — BPM measurement contract hotfix

Targeted production hotfix on top of `release/v2.2.3` (commit
`25890671173807ef45398b2871e9da9fea984c6b`). Published to `release/v2.2.3.1`.
`main` and the previous release branches are untouched. No Sheet write and no Drive movement were
performed by this release.

## Confirmed failure

Menu option 6 ("Targeted metadata recovery plan"), scope `all`:

```
TypeError: float() argument must be a string or a real number, not 'dict'
```

Traceback path: `musicvault/core/evidence_recovery.py` → `classify_evidence_reuse()` →
`_classify_track()` → `_disagreement_values()` (line 308 in v2.2.3).

## Root cause

`musicvault/core/rules.py` `cluster_bpm_candidates()` (lines 929–932 in v2.2.3) returns
`raw_measurements` as **structured measurements**:

```python
raw_measurements = [
    {"family": fam, "raw_bpm": v_num, "verification": v_st}
    for v_num, fam, v_st in matched
]
```

That contract is consumed by `build_track_proposal()` (`bpm_raw_measurements`), coverage, and pinned
by existing tests (`test_v203_remediation.py`, `test_v204_spreadsheet_intelligence.py`,
`test_v205_evidence_and_replay.py`).

`evidence_recovery._disagreement_values()` instead treated each entry as a bare number:

```python
values = sorted({str(int(round(float(v)))) for v in info.get("raw_measurements") or [] ...})
```

`float({...})` therefore raised `TypeError` on the first measurement. The branch is reached for a
`(track, field)` pair with **no accepted BPM value**, i.e. precisely the tracks whose BPM candidates
conflict. Any library containing one such track — the normal reason a BPM sits in the backlog —
crashed the whole preview, so scope `all` failed deterministically.

## Fix

1. **One documented contract and accessor** (`musicvault/core/rules.py`):
   `BPM_MEASUREMENT_VALUE_KEY = "raw_bpm"` and

   ```python
   def bpm_measurement_value(measurement) -> Optional[float]
   ```

   It returns the numeric BPM of a structured measurement, still accepts a bare number or numeric
   string written by an older release, and returns `None` for a mapping without `raw_bpm`, `None`,
   a non-numeric string, booleans, `NaN` and infinity. `cluster_bpm_candidates`' docstring now states
   the contract explicitly.

2. **Recovery reads numbers, not entries** (`musicvault/core/evidence_recovery.py`):
   `_disagreement_values()` iterates measurements, calls `bpm_measurement_value()`, and returns
   `(values, corroborated, excluded)`. A malformed entry is described (index, value type, a bounded
   representation) and excluded, never coerced.

3. **Explicit reporting**:
   - per entry: `excluded_measurements` count and a `malformed_bpm_measurement` block;
   - per report/plan: `excluded_measurements` list, `counts.excluded_bpm_measurements`;
   - CLI/menu plan output prints `Excluded measurements:` when non-zero.

4. **Per-track isolation**: `classify_evidence_reuse()` wraps `_classify_track()`. A track whose
   stored evidence cannot be evaluated becomes a reported exclusion
   (`errors`, `counts.excluded_tracks`, `CATEGORY_CLASSIFICATION_ERROR` hold with
   `blocks: classification_error_excluded`) instead of aborting the library pass. The error type and
   message are stored in the plan; nothing is written and no value is proposed for that track.

5. **Version**: `musicvault.__version__` = `2.2.3.1`, matching `setup.py` and the `install.sh`
   banners (the version-consistency test enforces this).

### Preserved behaviour

- BPM output stays an **integer** display value (`bpm_info["display_int"]`, `format_display_bpm`).
- Half/double-tempo corroboration is unchanged: `octave_adjusted`, `direct_families`, raw float
  measurements and family provenance are preserved; the resolved tempo is still `MEDIUM` unless two
  direct families agree.
- `EVIDENCE_RECOVERY_VERSION` deliberately stays `"v2.2.3"`: the plan schema and digest basis are
  unchanged, so an approved v2.2.3 plan still validates and applies. New keys are additive and are
  not part of `compute_recovery_plan_sha256`.
- Apply remains local-only (`field_decisions`), never touches `tracks` tags, Sheet, Drive, provider
  calls, research state or caches. Manual locks and `USER_LOCKED`/`HIGH_LOCKED`/`VERIFIED`
  decisions stay protected.
- No schema migration, no research reset, no migration of existing databases, journals or
  checkpoints.

## Consumer audit (`raw_measurements` / `bpm_raw_measurements`)

| Consumer | State |
| --- | --- |
| `evidence_recovery._disagreement_values` | **Defective** — `float(entry)`; fixed to use `bpm_measurement_value` |
| `rules.field_decision` (line ~1630) | Truthiness check only (`bpm_info["raw_measurements"]`); safe |
| `coverage._resolve_col_provenance` | Read `m["family"]` behind an `isinstance` guard; now additionally requires a numeric `raw_bpm` |
| `coverage.decisions` | Passes `bpm_raw_measurements` through as `raw_measurements` in the field view; no numeric coercion |
| `rules.build_track_proposal` | Publishes `bpm_raw_measurements` unchanged; no numeric coercion |
| `tempo_audit`, `key_recovery_audit` | Use analyzer-analysis fields (`raw_bpm` of the acoustic record), not this contract |

No other module performed arithmetic on measurement entries, so there was a single defect site.

## Option 36 (key-only recovery)

Option 36 calls `run_key_only_recovery` → `key_recovery_audit.plan_key_only_recovery`, which builds
its own key-hold audit. Inspection and a regression test confirm that module does not import
`evidence_recovery`, does not call `_disagreement_values` and contains no `raw_measurements`
reference; its summary reports `bpm_values_touched: 0`. Option 36 never shared the BPM crash and
remains BPM-preserving. It did, however, have a separate reconciliation defect, fixed below.

## Key audit → key-only plan reconciliation (option 35 vs option 36)

### Reported symptom

On the production library:

- option 35 (key-hold audit) reported **75** tracks recoverable from cached evidence;
- option 36 (key-only recovery) proposed **1** recovery;
- both reported **1,542** tracks requiring targeted key re-analysis.

### Root cause

`plan_key_only_recovery` (the filters at `key_recovery_audit.py` lines 615–618) selected an item only
when `hold["reusable"]` existed, the key was a Camelot value, and

```python
if item["key"] == item["previous_key"] and item["previous_status"] == "verified":
    continue
```

`previous_status` is `KeyState.status`, a **transient resolver result**: `collect_key_states()`
recomputes it on every run from `candidates` and `acoustic_analyses`. It is not persistence. The
production majority case is a stale-analyzer acoustic key (2.0.7) together with a recording-verified
catalogue value that **agrees** with it: `evaluate_key_state` accepts the acoustic key, so the
track reports `verified` with that key, while the audit correctly counts the (redundant) catalogue
value as reusable evidence. The plan then dropped those tracks as "already verified" although no
`field_decisions(key)` row existed — the key was never in the durable metadata authority. That is
exactly 74 of the 75: one genuine correction was proposed, 74 resolvable tracks were silently
dropped, and the two options could never reconcile.

### Fix

1. **Durable-authority lookup.** `_durable_key_rows()` reads `field_decisions(key)` and
   `manual_field_locks(key)` for the in-scope file IDs. `_durable_rank()` ranks the stored row by the
   stronger of its `state` and `level` (`USER_LOCKED` > `HIGH_LOCKED`/`VERIFIED`/`ACCEPTED` >
   `MEDIUM_PROVISIONAL`/`PROVISIONAL` > `REVIEW`/`SUGGESTED`).
2. **Five disjoint buckets**, computed per track by `_recovery_bucket()` and reported by both
   options:

   | Bucket | Meaning | Plan action |
   | --- | --- | --- |
   | `cached_evidence_available` | reusable evidence exists now (the old "recoverable" count) | — |
   | `already_verified_no_change_required` | the durable authority already holds this key at an equal or stronger rank | none |
   | `authority_upgrade_available` | same key, stored but weaker (e.g. `MEDIUM_PROVISIONAL` row, HIGH evidence) | `upgrade_authority` |
   | `actual_key_correction_available` | no stored key (`persist_verified_key`) or a different stored key (`correct_key`) | written |
   | `excluded_candidates` | protected or contradictory durable authority — always with a reason | none |

   Exclusion reasons are explicit: `manual_lock_preserved`, `existing_user_locked_decision`,
   `existing_stronger_durable_authority` (a higher-ranked stored key is never overwritten or
   downgraded).
3. **Reconciliation by exact file ID.** The audit emits `recovery_buckets`,
   `recovery_bucket_file_ids`, `excluded_candidates` (+ `excluded_candidate_reasons`),
   `durable_authority` (`keys_stored`, `resolver_verified_not_stored[_file_ids]`) and a
   `recovery_reconciliation` block whose `reconciled` flag asserts
   `cached = already_verified + upgrade + correction + excluded`. The plan emits the same five counts
   plus `reconciliation` with `plan_item_file_ids`, `already_verified_file_ids`,
   `excluded_candidate_file_ids`, `invalid_camelot_excluded`, `partitioned`, `reconciled` and the
   file-ID/count check for targeted re-analysis.
4. **Apply stays conservative.** It re-classifies first; an `already_verified` item is skipped as
   `already_applied`, an excluded item is skipped with its reason, a vanished bucket is held as
   `no_recovery_available_since_approval`, and the write itself skips when the stored row already
   equals the key at an equal or higher rank, so an authority level is never lowered.

### Verification of this fix

- **Full suite: 1,192 passed, exit 0** (1,159 baseline + 22 BPM-contract tests + 11 new
  reconciliation tests, run with a capability-validated `FFMPEG_BINARY`).
- **New tests** (`tests/test_v2231_key_audit_reconciliation.py`): a resolver-verified key with no
  durable row is proposed and only becomes "already verified" after it is applied; only the durable
  authority can mark a key as already verified; manual locks count as durable; the five buckets are
  disjoint and reconcile on a mixed library (correction ×2, upgrade, already stored, user-locked,
  re-analysis only); excluded reasons are named and protected tracks stay out of the plan; an
  upgrade raises the level and is idempotent; apply never downgrades a stored level; a key
  correction leaves the BPM decision and acoustic BPM untouched; disagreement and missing evidence
  land in no bucket; options 35 and 36 print the same reconciled counts; the report lines name every
  bucket.
- **Manual end-to-end check**, real interactive menu on a seeded library with the production shape
  (20 stale-acoustic tracks whose catalogue value agrees, 2 corrections, 1 `USER_LOCKED` decision,
  1 stale-only track):
  - option 35: cached evidence **23** = already verified 0 + upgrade 0 + correction **22** +
    excluded **1** (`existing_user_locked_decision`); re-analysis **1**;
  - option 36: recoverable keys **22**, cached evidence **23**, excluded **1**, re-analysis **1**,
    `Reconciled by file ID: True`;
  - both exit `0`, no `failed` line, and the 20 agreeing tracks are now proposed instead of being
    dropped — the discrepancy is resolved by reporting and by durable verification, not by removing
    a safeguard.

### Compatibility note

The audit's `audit_sha256` basis gains `durable_authority` / `recovery_bucket` fields, and the plan
item list gains bucket/durable fields, so `plan_sha256` changes for a given library. The plan is
read-only and digest-approved per run: regenerate and re-approve the preview. The apply gate, the
journal, the local-only scope, the manual-lock protection and the BPM guarantees are unchanged.

## Universal live progress reporting

### Reported symptom

Long previews and audits printed nothing until they finished, so normal processing could not be
distinguished from a frozen engine. Options 4 and 5 only showed a persisted snapshot / a specific
execution journal, never what was happening right now.

### Implementation

One shared module, `musicvault/core/live_progress.py`, used by every long-running action:

- `LiveProgress` reports start confirmation, stage, processed/total + percentage, current track /
  provider / API operation, elapsed, measured rate, ETA and live counters; `retry()`, `rate_limited()`,
  `timeout()`, `note()` and `error()` make retries and stalls explicit.
- A daemon heartbeat thread prints a heartbeat and refreshes the record every `heartbeat_seconds`
  even while the main thread is blocked inside a slow provider call. `STALLED` is derived from the
  last real progress event, not from the heartbeat, so a frozen stage is visible.
- `operation()` / `progress_operation()` wrap an action and record accurate terminal states:
  `completed`, `failed`, `interrupted` (Ctrl+C, re-raised) and `cancelled` (operator declined).
- Records are plain JSON files (`<config_dir>/live_progress/op-<pid>-<id>.json`), written atomically
  with temp file + `os.replace`. `read_live_operations()` reconciles each record with the real process:
  a dead pid becomes `interrupted` (never a phantom `running`), and a live pid with no progress for
  the stall window becomes `stalled`. Finished records of dead processes are pruned after a day.
- **No database involvement:** monitoring opens no connection and performs no write. A read-only
  preview can be watched from a second terminal without touching the library.
- **No fabricated numbers:** the total is optional; without it, `percent` and `eta_seconds` are
  `None` and render as `unknown`. The rate only appears once items have been measured over time.

Instrumented actions: scan, hydration, research, acoustic analysis, metadata recovery plan/apply,
key-hold audit, key-only recovery plan/apply, eligibility comparison, parent plan/execute/
reconcile/rollback, Sheet plan/execute/rollback, master progress, subgenre plan/execute/rollback,
tempo/HDRR/library/completion/inventory audits and the full-library pass. Research, hydration,
acoustic, master-parent and master-sheet callbacks feed processed/total and the current track; the
provider layer reports request starts, retries, 429 windows and timeouts from the real code paths.

`musicvault progress --live [--watch] [--once] [--export-json FILE]` is the second terminal; menu 4
shows live operations (and offers to watch until they finish), menu 5 shows the live block beside the
execution-journal snapshot. `MUSICVAULT_PROGRESS=off` silences the line output when a script needs
clean stdout; the machine-readable surface remains available.

### Verification

- **Full suite: 1,210 passed, exit 0** (1,159 baseline + 22 BPM-contract + 11 key-audit + 18
  live-progress tests) with a capability-validated `FFMPEG_BINARY`.
- **New tests** (`tests/test_v2231_live_progress.py`): start/stage/item lines with percentage, rate,
  ETA and counters; `unknown` (never fabricated) percentage/ETA without a denominator; heartbeats
  during a deliberately slow provider call plus the `STALLED` flag; accurate completed/failed/
  interrupted/cancelled states; a 5,000-item run that stays accurate with bounded output; records
  readable with **no database file created or modified**; dead pids reported as `interrupted` (no
  phantom active operations); a live-but-stuck record reported as `stalled`; the real CLI
  `progress --live --once --export-json` (including the machine-readable payload); the real
  interactive menu options 4 and 5 showing live operations; a real menu option 2 research run with a
  deliberately slow provider stub; and a real interrupted action recording `interrupted`.
- **Manual end-to-end check** on a seeded 12,000-track library with `Key hold audit` running in one
  process and the monitor in another:

  ```
  Active operations: 1
    ▶ RUNNING     | Key hold audit | pid 14030 | stage classifying key holds |
      2726/12000 23% | elapsed 3s | rate 879.5/s | eta 10s | heartbeat 0s ago
        current: f11568
  ```

  After `SIGINT`: the audit exits with the signal status, the record becomes
  `state=interrupted` (`processed=2876`, `percent=24.0`, `pid_alive=false`) and the monitor reports
  `Active operations: 0` — no phantom run. A 1,200-track run of the same audit completed normally and
  was reported as `COMPLETED`.

### Limitations

- Progress is per machine/config directory; a monitor cannot see an operation running on a different
  host with a different config directory.
- Percentage and ETA appear only where the core exposes a real total. Planner/audit actions that do
  not enumerate per track report items processed and elapsed/rate without a percentage rather than a
  guess.
- A monitor cannot resume or cancel a run; cancellation is still Ctrl+C in the engine terminal (or
  declining a preview), and checkpoints remain the resume mechanism.
- Progress records are observability data, not a journal: deleting them changes nothing about a run.

## Production Master Sheet preview reconciliation

### What the first whole-library preview reported

| Finding | Count |
|---|---|
| Unique indexed Sheet rows | 2,295 |
| Proposed BPM writes, all `MEDIUM_PROVISIONAL` / `local_acoustic` | 712 |
| Supporting review cells (Q:AA) | 4,898 |
| Proposed key, parent-genre and subgenre writes | 0 |
| BPM proposals that repeat an already resolved database value | 706 |
| BPM proposals that contradict the completion decision state | 6 |
| Stale acoustic key fields skipped | 768 |
| Terms-held candidates | 310 (AudioMeta 286, HDRR 24) |

`706 + 6 = 712` and `286 + 24 = 310`: both sums are exact, so the totals were not the defect.
The defect was that the preview could not say which bucket a write belonged to, and it had no view of
the durable decision at all.

### Why the six conflicting BPM records became eligible

`planned_row` (`musicvault/core/rules.py`) read only the Sheet row: lock/state columns M/P, the
current cell, placeholder text and the new evidence confidence. `build_tracks_write_preview`
(`musicvault/core/sheets_sync.py`) read only `candidates`, never `field_decisions`,
`manual_field_locks` or `metadata_conflicts`.

For each of the six, `field_decisions(bpm)` held a value and a state, the Sheet BPM cell was empty or
a placeholder, and a fresh `local_acoustic` candidate proposed a different integer at MEDIUM. The
planner took its "blank or placeholder" branch and wrote the new value as `MEDIUM_PROVISIONAL`
without comparing it to the stored decision. The completion dashboard read the stored decision, so
the two disagreed. The stored decision is correct; the planner treated an empty cell as unresolved.

### Why 706 looked like new work

Those 706 proposals repeated a value the database had already resolved. The value was not wrong —
the Sheet cell was simply empty. That is a **transfer** of existing metadata, not a recovery. With no
access to the decision, the planner reported all 712 as one anonymous total.

### Why no key, parent-genre or subgenre write was proposed

Two different reasons, now reported apart per field (`field_outcomes`):

* **already populated** — the Sheet cell holds a concrete value, so `planned_row` protects it
  (`EXISTING_UNVERIFIED` or the prior verified state); the field is not blocked;
* **genuinely held** — `TERMS_HOLD`, `REVIEW`, `REVIEW_HOLD`, `PAIR_INCOMPATIBLE_HOLD`,
  `EXISTING_CONFLICT_REVIEW`, or a new contract hold;
* **skipped evidence** — 768 stale acoustic key fields are dropped by analyzer version (BPM needs
  2.0.7, key needs 2.2.0), which is neither a populated field nor a blocked field.

The terms-held total now splits by evidence family, because AudioMeta and HDRR have different terms:
310 candidates = 286 AudioMeta + 24 HDRR.

### The shared field eligibility contract

New module `musicvault/core/field_contract.py`, used by the Sheet writer, the completion dashboard
and the tempo audit:

* `load_field_authority` bulk-reads `field_decisions`, `manual_field_locks`, unresolved
  `metadata_conflicts` and `acoustic_analyses` for exact file IDs. Read-only, chunked, fail-closed.
* `evaluate_change` returns `write` or `hold` with one canonical code:
  `manual_lock`, `durable_conflict`, `unresolved_metadata_conflict`,
  `unresolved_recording_identity`, `tempo_conflict`.
* A MEDIUM `local_acoustic` BPM or key now needs a resolved recording identity. A MEDIUM acoustic
  BPM also needs a tempo result of `keep` with the same integer; an independent BPM source that
  disagrees without a 2x/0.5x explanation is a `tempo_conflict`, not a write.
* An allowed write is classified as `existing_transferred`, `newly_resolved`, `confidence_upgrade`
  or `correction`. A durable decision that already holds the value keeps its own level and state, so
a transferred `HIGH_LOCKED` value is not downgraded to MEDIUM.

### Counts the preview now reports

`existing_metadata_transferred`, `newly_resolved_metadata`, `confidence_upgrades`, `corrections`,
`supporting_review_cells` (never recovered metadata), `field_outcomes` per field, `authority_held`
(sample with file ID, before/after, hold code and the durable value/state), and
`terms_held_by_family`. The master plan carries the same block as `outcomes`; the approval digest
still binds rows and cells only, so a held change is absent from the plan and cannot be approved.

`completion-report` adds a `field_authority` block (durable resolved, populated in database,
conflict review, manual locked, unresolved conflicts, per field) and the tempo audit compares each
BPM verdict with the durable decision (`decision_agrees`, `decision_conflict`, summary counts), so
the dashboard, the audit and the planner cannot disagree silently.

### Preserved safeguards

Manual overrides and locks still win; a concrete Sheet value is never overwritten; licensing and
provider retention stay enforced per field; BPM stays an integer everywhere; approval gates,
plan digests, journals, rollback manifests and read-only previews are unchanged (no schema change,
no new write).

The operator note is `docs/FINDINGS_v2.2.3_production.md`.

### Regressions for this reconciliation

* `tests/test_v2231_field_contract.py` (16) — production-shaped: existing transfer, the six-conflict
  hold with durable value/state, manual lock, unresolved metadata conflict, tempo conflict,
  recording identity, stale key with live BPM, populated key vs blocked key, confidence upgrade,
  placeholder correction, newly resolved, terms split by family, read-only counts, master plan
  outcome block and integer BPM.
* `tests/test_v2231_completion_authority.py` (6) — dashboard `field_authority` buckets and read-only.
* `tests/test_v2231_tempo_authority.py` (7) — audit vs durable BPM reconciliation.

## Verification

Environment: Python 3.12.3, `pytest 9.2.0`, isolated temporary HOME/config/DB per test, external
sockets blocked. The two tests that build FLAC fixtures need ffmpeg; the CI/dev host image used here
has none, so the baseline was run with `FFMPEG_BINARY` pointing at a capability-validated static
binary (otherwise those two fail with "This test needs a working ffmpeg" — an environment gap, not a
code failure).

- **Full suite**: `1,239 passed` — the complete existing `1,159`-test baseline plus `22` BPM-contract,
  `11` key-audit-reconciliation, `18` live-progress, `16` field-contract, `6` completion-authority
  and `7` tempo-authority regression tests. Exit status `0`.
- **New regression tests** (`tests/test_v2231_bpm_measurement_contract.py`):
  - structured measurements and the `raw_bpm` accessor;
  - conflicting BPM candidates produce a plan instead of a crash;
  - half/double-tempo resolution keeps integer BPM, confidence and provenance;
  - malformed measurements are excluded, reported and never invented;
  - one unclassifiable track is excluded while the plan completes;
  - whole-library recovery preview (`scope="all"`) reports holds/recovery and leaves the database
    untouched;
  - the real CLI subcommand `metadata-recovery-plan --scope all` runs end to end;
  - the real interactive menu option 6 runs end to end;
  - option 36 does not share the affected path.
- **Manual end-to-end check** against a seeded library with one conflicting-BPM track, one clean
  track and one track with no evidence:
  - CLI: `metadata-recovery-plan --scope all` → exit `0`, 3 tracks evaluated, 2 holds, digest
    `9575fa3c4340c9e2…`;
  - interactive: menu option 6 with scope `all` → same 3 tracks, 2 holds, identical plan digest
    `9575fa3c4340c9e2…`, no `failed` line;
  - the conflicting track is held under `bpm` (unresolved provider disagreement) — the exact input
    that crashed v2.2.3.

## Known limitations

- The fix reads the number, it does not repair bad stored data. A measurement that has no usable
  `raw_bpm` (e.g. `null`, `"n/a"`, `NaN`, `inf`) is excluded and counted; if it was the only
  measurement for a field, that field simply stays unresolved.
- `excluded_measurements` reports the *shape* of the malformed entry (index, type, bounded
  representation), not which provider wrote it when the entry no longer carries a family.
- A track excluded by the per-track guard is reported with the error type/message but its fields are
  neither classified nor proposed; rerun after correcting the stored record.
- Option 6 is still read-only: approving and applying a plan remains a separate, digest-confirmed
  step, and apply continues to write only the local metadata authority.
- Acoustic-analysis `raw_bpm` (tempo audit) is a different record and was not changed.

## Upgrade instructions

1. Fetch the hotfix branch/tag and check out `release/v2.2.3.1` (or pull the tag) over the existing
   v2.2.3 installation:
   ```
   git fetch origin
   git checkout release/v2.2.3.1
   pip install -e .        # or ./install.sh on Termux, which re-verifies dependencies
   ```
2. No database migration, no re-scan and no research reset are required. The existing
   `musicvault.db`, journals/rollback manifests, manual locks, artist rules and cached candidates
   are used as-is.
3. Re-run menu 6 (or `musicvault metadata-recovery-plan --scope all`) — the previously crashing
   library should now produce a plan. Read `Excluded measurements:` / `Excluded tracks:` and the
   plan JSON's `excluded_measurements` / `errors` before approving a digest.
4. Any plan JSON produced by v2.2.3 remains valid; its digest basis did not change, so an already
   approved plan can still be applied with `metadata-recovery-apply --confirm-sha256`.
5. Rollback is a plain checkout of `release/v2.2.3` / the previous commit; this hotfix changes no
   schema and no stored data by itself.

Hotfix commit: `a8e958ddf4c5305495133c154964f0eb83e2d78e` on `release/v2.2.3.1`
(parent `25890671173807ef45398b2871e9da9fea984c6b`).
Key-audit reconciliation commit: `6344fb5a8cb34f999e3544bbe3c5294873461cd1`
Live-progress reporting commit: `d0def5df198c59c6aac11faa1990755e636bc302`
Master Sheet authority reconciliation commit: `5a03c9b1854013be9114db98aac2427eb8bc8415`
(same branch, no schema or data change; `main` and `release/v2.2.3` remain untouched).
