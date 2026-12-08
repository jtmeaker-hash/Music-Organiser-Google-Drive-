# MusicVault v2.2.3 — Full library execution and metadata recovery

Release branch: `release/v2.2.3` (cut from `release/v2.2.2.1` @ `57d69f2`).
`main` is not modified. No schema migration: schema stays at version 4.

This release converts the verified v2.2.2.1 execution engines into a whole-library workbench. It
removes the operator-facing 25-move and 50-row approval ceilings, adds field-level parent
eligibility, turns cached evidence into recoverable metadata, and brings every primary workflow into
the interactive menu with live progress and a single completion dashboard.

---

## 1. Scope delivered

| Requirement | Delivered by | Verified by |
|---|---|---|
| 3. Master bulk parent organisation | `core/master_parent.py`, `core/master_plan.py` | `tests/test_v223_master_parent.py` (15) |
| 4. Master bulk Sheet execution | `core/master_sheets.py` | `tests/test_v223_master_sheets.py` (10) |
| 5. Field-level research-terminal routing | `core/eligibility.py`, `routing.py`, `validation.py` | `tests/test_v223_eligibility.py` |
| 6. Cached-evidence recovery | `core/evidence_recovery.py` | `tests/test_v223_evidence_recovery.py` |
| 7. Key-only recovery | `core/key_recovery_audit.py` | `tests/test_v223_key_recovery.py` |
| 8. Acoustic BPM audit | `core/tempo_audit.py` | `tests/test_v223_tempo_audit.py` |
| 9. HDRR policy audit | `core/hdrr_audit.py` | `tests/test_v223_hdrr_policy.py` (14) |
| 10. Genre/artist/hybrid handling | existing resolver + `eligibility` comparisons | eligibility and routing suites |
| 11. Missing destination folders | `parent_route_batch.plan_folder_creation`, `master_parent` folder gate | master parent batch + folder tests |
| 12. Manual subgenre Sheet workflow | `core/subgenre_workflow.py` | `tests/test_v223_subgenre_workflow.py` |
| 13. Interactive menu redesign | `cli/menu.py`, `cli/v223.py`, `__main__.py` | `tests/test_v223_cli_menu.py`, `test_v2221_menu_integration.py` |
| 14. Live progress and reliability | `cli/v223.run_master_progress`, `core/master_plan.journal_progress` | `tests/test_v223_cli_menu.py` |
| 15. Unified completion dashboard | `core/completion.py`, `cli/v223.run_completion_dashboard` | `tests/test_v223_completion.py` (2,295-track fixture) |
| 16. Upgrade preservation | additive code only, no migration, no reset path | full regression suite |

---

## 2. Architecture and implementation summary

### 2.1 One mutation engine, two control layers

The only code that mutates Google Drive or Google Sheets remains the v2.2.2.1 executors:

* `execute_parent_route_batch_plan` — one Drive `update` per file, journal before the attempt,
  read-back verification, local membership commit only on success.
* `execute_approved_tracks_writes` — one bounded `batchUpdate` of Sheet cells, pre-flight drift and
  lock checks, before/after capture.

v2.2.3 adds control layers on top rather than a second executor:

```
master plan (whole library, immutable digest)
   └── automatic batch slice: automatic internal batches (≤25 moves / ≤50 rows)
          └── existing v2.2.2.1 executor (unchanged single-file / single-batch semantics)
                 └── journal (rollback_manifests) → read-back → local commit
```

`master_plan.py` supplies the shared primitives: canonical JSON digests, manifest IDs,
`save_journal`/`load_journal`, `journal_progress` snapshots, staleness classification, exclusive
`master_execution_lock`, resume selection and duplicate refusal. Because the lock lives in the
database (`musicvault/db_lock.py`), a second process cannot start a conflicting master run, and a
stale journal is *not* treated as an active process: it is resumable immediately.

### 2.2 Approval contract

* The preview digest is computed over the canonical plan payload (mode, scope, exact file IDs, exact
  destinations, field selection, before values). Editing one entry changes the digest.
* Execution requires `--confirm-sha256` equal to the stored digest, and, when given, an approval ID
  set that must equal the plan's set exactly. A stale or tampered plan is refused before any cloud
  call.
* Folder creation is a separate approval dimension: `--approve-folder-key` must name the exact
  canonical folder keys (`vault_folders.folder_key(vault_id, name)` = `<vault_id>:<normalised>`).
  A folder that was not approved is never created, and its associated moves stay held.
* Re-running an applied plan returns `already_applied` / `refused_duplicate` instead of writing
  again. A partially applied plan resumes at the first untouched item.

### 2.3 Field-level parent eligibility (requirement 5)

Investigated contract: `validation.parent_route_eligibility` previously required a terminal research
state for the track as a whole, so a track whose BPM or key study was still open was refused parent
routing even when recording identity and parent genre were settled.

`eligibility.field_level_parent_eligibility` evaluates the parent-genre field in isolation:

* identity verified, parent-genre evidence present and consistent → eligible;
* research still open on BPM, key, subgenre, or an unrelated provider → no longer blocking;
* identity unverified, parent-genre conflict, low confidence, provider-authority violation, owner
  approval missing → still held, with the original reason string preserved;
* `compare_parent_eligibility` reports before/after totals, newly eligible tracks, regressions and
  per-reason exclusion attribution (`eligibility-compare`).

The legacy contract stays the default and keeps its exact digest; opting in adds a distinct digest
key, so an old approved plan can never be silently reinterpreted.

### 2.4 Cached-evidence recovery and key recovery (requirements 6–7)

`evidence_recovery.py` classifies each stored candidate/resolution as reusable, deferred, stale or
blocked, then builds a deterministic plan over local state only: 0 provider calls, 0 Sheet/Drive
writes, no cache deletion, no research-state reset. `apply_recovery_plan` writes to the local metadata
authority (`field_decisions`) behind an approval digest, and reports how many previously unusable
fields became usable.

`key_recovery_audit.py` attributes the production key holds (missing evidence, 768 stale acoustic
exclusions, 96 candidate exclusions, 139 provider-term holds, identity mismatch, catalogue
disagreement, protected manual key) and plans key-only recovery. It writes keys only: BPM values are
asserted unchanged, 24 Camelot values and major/minor conversion are preserved, and no key is
invented when evidence is insufficient.

### 2.5 Acoustic BPM audit (requirement 8)

`tempo_audit.py` tests the 160-BPM concentration rather than assuming it: half/double-tempo confusion
per genre profile (Hardstyle, Rawstyle, Happy Hardcore, Hardcore, Uptempo, Frenchcore, Hard Techno,
Drum & Bass, House, Pop, Hip-Hop, acoustic), clustering, weaker rhythmic evidence, candidate score
separation and agreement between independent sources. It recommends integer BPMs and explicitly
returns `insufficient_evidence` instead of forcing a range.

### 2.6 HDRR policy (requirement 9)

`hdrr_audit.py` explains, per field, why a supposedly cleared provider is held: licence terms per
field versus provenance, recording-specific evidence versus artist-derived hint, identity support
versus genre authority, self-corroboration (HDRR confirming HDRR is not independent), and preserved
conflict/manual holds. The five production examples are investigated explicitly, including Sefa —
One Tribe as a suspected Hardstyle/Rawstyle misclassification.

### 2.7 Missing folders and manual subgenre workflow (requirements 11–12)

Missing canonical destinations appear in the master preview as proposals with their parent chain and
candidate files. Creation runs only on explicit approval, verifies the new folder by read-back, and
then releases the associated moves; duplicated or malformed paths are refused before creation.

The manual workflow is: install the editable dropdown (`subgenre-dropdown`), type a subgenre in the
Tracks sheet, run `subgenre-plan` (reads User Subgenre only, never Suggested Subgenre), approve the
digest, run `subgenre-execute`. It creates approved missing subgenre folders first, moves in
resumable ≤25-file batches, and `subgenre-rollback` restores the journaled parents. Machine
suggestions never trigger movement and the parent genre is never changed implicitly.

### 2.8 Operator surface (requirements 13–15)

`cli/menu.py` is grouped Library processing / Metadata and Sheets / Organisation / System. Options
1–26 keep their v2.2.2.1 meaning (pinned by tests); 27–45 add the whole-library workflows and the
legacy bounded batch plan. The v2.2.2.1 wiring audit still binds every menu call to its command
signature, so menu and CLI cannot drift.

`master-progress` prints operation, current track/provider, completed/total, moved/held/failed/
skipped, batch n of m, elapsed, throughput, ETA, last success and resume availability, and exports
the same snapshot as JSON. Stale or finished records are labelled `stale` / `finished`; a blocked
provider call is labelled `blocked_network` — never an active process.

`completion-report` returns independent counts and percentages (BPM, key, parent genre, subgenre) and
keeps Vault membership distinct from correct organisation and research completion distinct from
usable metadata, with primary and secondary hold attribution and JSON + CSV export.

---

## 3. Baseline versus candidate

| Item | Baseline (`release/v2.2.2.1` @ `57d69f2`) | Candidate (`release/v2.2.3`) |
|---|---|---|
| Version | 2.2.2.1 | 2.2.3 |
| Schema | 4 | 4 (unchanged) |
| Full suite | 945 passed | 1159 passed |
| New v2.2.3 tests | — | 214 |
| Master parent cap | 25 operator-approved moves | 25 internal, whole-library approval |
| Sheet cap | 50 operator-approved rows | 50 internal, whole-library approval |
| Parent eligibility | terminal research required for the whole track | field-level, opt-in, safeguards retained |
| Menu actions | 26 | 45 (1–26 preserved) |
| Progress | journal list | live snapshot + JSON export + stale detection |
| Completion view | scattered reports | one dashboard, JSON + CSV |

Baseline was re-run from a detached worktree of `release/v2.2.2.1` with the same virtual
environment, so the comparison is measured, not quoted.

---

## 4. Test results

Command (both trees, same venv):

```
python -m pytest -q --timeout=300
```

* Baseline: **945 passed, 0 failed, 169.10 s** — re-run from the detached worktree in this environment.
* Candidate: **1159 passed, 0 failed, 0 skipped, 200.67 s** (`--timeout=300`).
* New v2.2.3 modules counted by `--collect-only`: 214.

Scenario coverage required by §17:

| Scenario | Test |
|---|---|
| >25 moves in one plan | `test_master_plan_lists_the_whole_library_not_a_25_file_slice`, `test_one_approval_executes_more_than_25_moves_in_internal_batches` |
| >50 Sheet rows in one plan | `test_master_preview_lists_more_than_fifty_rows`, `test_one_approval_writes_more_than_fifty_rows_in_internal_batches` |
| Interrupted execution + resume | `test_interrupted_execution_resumes_without_replaying_work`, `test_interrupted_sheet_execution_resumes_without_duplicate_writes` |
| Stale/tampered digest refused | `test_tampered_plan_and_missing_digest_are_refused_before_any_move`, `test_digest_tamper_is_refused_before_any_write` |
| Duplicate prevention | `test_duplicate_execution_of_the_same_approved_digest_is_refused` |
| Concurrent protection | `test_a_concurrent_run_is_refused_by_the_shared_database_lock` |
| Unknown outcome reconciliation | `test_an_unknown_transport_outcome_is_reconciled_never_retried` |
| Per-file / per-batch rollback | `test_master_rollback_restores_every_journaled_batch`, `test_master_sheet_rollback_restores_every_batch` |
| Source→Vault and Vault correction | `test_master_plan_covers_source_and_existing_vault_corrections` |
| Approved missing folder creation | `test_missing_destination_is_listed_but_never_created_during_preview`, `test_approved_missing_folder_is_created_verified_then_the_file_moves` |
| Manual subgenre selection + sync | `tests/test_v223_subgenre_workflow.py` (22) |
| Parent routing with optional metadata missing | `test_parent_route_does_not_require_unrelated_optional_metadata`, `tests/test_v223_eligibility.py` |
| Stale key recovery keeps good BPM | `tests/test_v223_key_recovery.py` (15) |
| Half/double tempo detection | `tests/test_v223_tempo_audit.py` (17) |
| Terms and HDRR policy | `tests/test_v223_hdrr_policy.py` (14) |
| Formula/protected-cell preservation | `test_drifted_row_is_held_and_never_overwritten`, existing Sheet suites |
| Progress count reconciliation | `tests/test_v223_cli_menu.py` (5 tests, 48 parametrised cases) |
| 2,295-track synthetic library | `tests/test_v223_completion.py` (12) |
| Every menu action binds | `tests/test_v2221_menu_integration.py`, `tests/test_v223_cli_menu.py` |

No existing test was removed, weakened or skipped. Acoustic fixtures use the real `ffmpeg` binary
(`imageio-ffmpeg` static build in this environment).

---

## 5. Termux installation

```bash
pkg update && pkg upgrade -y
pkg install -y python git ffmpeg libjpeg-turbo libpng freetype
git clone https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git
cd Music-Organiser-Google-Drive-
git checkout release/v2.2.3
python -m venv .venv
. .venv/bin/activate
pip install --upgrade pip wheel
pip install -r requirements.txt
python -m musicvault --version      # must print 2.2.3
python -m musicvault                 # interactive menu
```

Upgrade in place (keeps config, credentials, database, journals, research checkpoints):

```bash
cd Music-Organiser-Google-Drive-
git fetch origin
git checkout release/v2.2.3
git pull --ff-only origin release/v2.2.3
. .venv/bin/activate && pip install -r requirements.txt
python -m musicvault --version
```

No migration command is needed; schema 4 is unchanged. Make a verified backup first anyway
(menu **20**, or `python -m musicvault backup --label pre_223`).

---

## 6. Safe production validation sequence

Nothing below writes until step 6, and each write step needs the digest printed by the step before
it. Run from the project directory with the venv active.

1. **Backup.** Menu **20** / `python -m musicvault backup --label pre_223`. Confirm the `.sqlite`
   file exists and is non-zero.
2. **Status.** Menu **19** (`status`) and menu **17** (`reliability`): confirm no phantom run.
3. **Read-only census.** Menu **44** (`completion-report --export-json completion_pre.json
   --export-csv completion_pre.csv`). Record the counts.
4. **Eligibility investigation.** Menu **9** (`eligibility-compare --export-json elig.json`). Confirm
   the newly-eligible count and that no regression appears.
5. **Master parent preview, pilot.** Menu **24**, mode `pilot`, save `master_parent_plan_223.json`.
   Read every destination, then execute with menu **25** and the journal
   `master_parent_journal_223.jsonl`.
6. **Reconcile.** If any item reports unknown, menu **38** with the manifest ID. Never re-run an
   unknown item directly.
7. **Master parent, all eligible.** Menu **24**, mode `all`, review, then menu **25**.
8. **Sheet preview.** Menu **27**, fields `all` (or `bpm`, then `key`), save
   `master_sheets_plan_223.json`; verify the metadata-field count and the before/after sample.
9. **Sheet execute.** Menu **28** with the same file and journal `master_sheets_journal_223.jsonl`.
10. **Progress.** Menu **5** at any time; it distinguishes active, blocked, stale and finished.
11. **Verification.** Menu **44** again and diff the counts; menu **15** library audit.
12. **Subgenre (optional).** Menu **43** dropdown → edit the Sheet → menu **40** preview → menu **41**
    execute → menu **42** rollback if needed.

Every preview prints a digest; execution refuses a plan whose digest no longer matches, so a stale
file can never be executed by accident.

---

## 7. Rollback and recovery

| Situation | Action |
|---|---|
| Interrupted master parent run | Re-run menu **25** with the same plan and journal; it resumes at the first untouched item. |
| Unknown transport outcome | Menu **38** (`master-parent-reconcile`) reads the current parents back; no retry occurs. |
| Undo confirmed moves | Menu **39** with the journal manifest ID, then confirm the rollback digest. |
| Undo Sheet writes | Menu **29**; per-batch pre-write values are restored; manual edits require `--accept-manual-edit-overwrite`. |
| Undo subgenre moves | Menu **42**. |
| Database restore | Stop the app, replace `musicvault.db` with the verified backup, restart. Journals live inside the database, so rollback data returns with it. |
| Key-only / evidence recovery | Journaled locally; the pre-change field decisions are in the journal payload. |

Rollback never guesses: every restore target comes from the journal written before the mutation. A
rollback of a partially executed plan only restores the confirmed movements it finds.

---

## 8. Known issues and remaining limitations

* **Production figures are historical.** The 2,295 / 722 / 5,690 numbers came from the last live
  preview; re-run the previews before quoting current totals.
* **Sheet formulas and manual overrides** are protected, not rewritten. A cell that holds a formula
  is reported as `protected` and requires a manual edit.
* **Provider-term holds** remain for fields whose licence does not permit retention. HDRR
  artist-derived hints stay visible but are never counted as recording-specific authority.
* **Field-level eligibility is opt-in.** The default remains the v2.2.2.1 contract so an existing
  approved plan keeps its digest; choose field-level in the preview to lift the unrelated-field
  holds.
* **Acoustic fixtures** need `ffmpeg`; on a host without it those tests are skipped by pytest, not
  failed. In this release they ran against the real static build.
* **Live Google validation was not performed here.** All cloud surfaces in this environment are
  local fakes; validation steps 1–12 in §6 are the operator's first live run.
* **Unknown outcomes** intentionally stop and require reconciliation; they are never auto-retried,
  so a genuinely hung upload needs operator attention.
* **The completion dashboard** reports what the database knows. Tracks never scanned or hydrated are
  counted as `not_evaluated`, not as complete.

---

## 9. Release checklist

- [x] Dedicated branch `release/v2.2.3` from `57d69f2`; `main` untouched.
- [x] Full suite green (1159 passed) and baseline re-measured (945 passed).
- [x] No schema change, no destructive command, no production mutation during development.
- [x] Menu and CLI share one implementation; every binding audited.
- [x] CHANGELOG, this report, Termux install, validation and rollback sequences written.
