# MusicVault v2.2.9 Candidate — Legacy Metadata Reconciliation & Library Integrity Report

**Date:** 2026-12-10  
**Candidate branch:** `reconciliation/v229-legacy`  
**Verified base:** `origin/release/v2.2.8.1` (`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`)  
**Package version retained:** `2.2.8.1` (final release version deferred until owner resolves release ownership with the parallel `freebuff/v229-ai-key-recovery` workstream)  
**Database schema:** `SCHEMA_VERSION = 4` (unchanged; zero schema migration)  
**Queue contracts preserved:** `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` and `serialization_contract = "v2.2.8_typed_bpm"` untouched  
**Live mutations executed by agent:** **ZERO** (zero Google Sheets writes, zero Google Drive moves or folder creations, zero SQLite production DB mutations, zero changes to `/root/Music-Organiser-Google-Drive-` or its `.venv`, zero network research calls)

---

## 1. Branch Ownership, Sibling Workstream Status & Merge Dependencies

Remote verification against `https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git` prior to branching confirmed:

| Workstream / Ref | Remote Status (Verified 2026-12-10) | Relationship to This Candidate |
|---|---|---|
| `origin/release/v2.2.8.1` (`5b3f10f`) | Published & checked out in owner's workspace (`v2.2.8.1`); typed BPM repair already executed live (`0` remaining string-integer BPM cells observed). | **Base commit** for `reconciliation/v229-legacy`. Reused directly via `enrich_snapshot_raw_types()` and `build_bpm_type_repair_queue()`. |
| `freebuff/v229-ai-key-recovery` | **Not published** on remote at audit time. | **Intact & non-colliding.** Not superseded; no AI/OpenRouter code modified or gated. AI-only assertions remain strictly non-independent unless backed by a retrieved verified source. |
| `release/v2.2.9` | **Not published** on remote at audit time. | **Untouched.** Final version bump (`2.2.9` or subsequent) deferred until owner integrates reviewed candidate branches. |
| `reconciliation/v229-legacy` | **This isolated candidate branch.** | Cleanly separable: 5 new modules (`legacy_inventory.py`, `legacy_reconciliation.py`, `legacy_folder_integrity.py`, `legacy_workflow.py`, `cli/legacy_review.py`), 1 new test file, plus minimal additive wiring in `__main__.py` and `menu.py` (options `66–68`). |

**Conflict assessment:** Minimal merge surface (`musicvault/__main__.py`, `musicvault/cli/menu.py`, `CHANGELOG.md`). Package version files (`__init__.py`, `setup.py`, `install.sh`, `tests/test_stage1_installer.py`) were intentionally left at `2.2.8.1` to prevent version-bump collisions with `freebuff/v229-ai-key-recovery`.

---

## 2. Production Access, Isolation & Live vs Fixture Accounting

### What Was Accessed (Strictly Read-Only)
1. **Owner SQLite DB (`/root/.config/musicvault/musicvault.db`):** Snapshotted via SQLite URI read-only mode (`?mode=ro`) + online backup API into `/root/mv229_reconcile_audit/musicvault_snapshot.db`. Verified byte-for-byte unchanged (`SHA-256: d76c38f5d4009f9a25a5665b783e8884fb18b1d72de05bf17b9296368c4a7acb`, zero `-wal`/`-shm` sidecars created).
2. **Master Google Sheet (Read-Only `SheetsService`, GET/HEAD enforced):** Executed full read-only `Tracks` inventory (`2,295` nonblank rows, all columns including subjective/review/state/lock/user columns), raw `userEnteredValue` BPM type audit, and read-only discovery of all 8 auxiliary tabs: `Rules`, `Summary`, `Move Log`, `Vault Audit`, `Vault Audit v0.3`, `Vault Audit v0.4`, `Vault Audit v0.5`, and `Artist_Rules`.
3. **Google Drive Source & Vault Roots (Read-Only `DriveService`, GET/HEAD enforced):** Executed complete recursive read-only ancestry walk across both configured Source and Vault roots (`listing_complete = true`).
4. **Isolation verification:** All code development, venv installation (`/root/mv229_reconcile/.venv`), isolated audits, CLI smoke checks, and the full 1,576-test suite ran strictly outside `/root/Music-Organiser-Google-Drive-`. Temporary credential copies in the audit scratch folder were scrubbed immediately after the read-only audit; production `.env`, `token.json`, `musicvault.db`, and `/root/Music-Organiser-Google-Drive-` were verified byte-for-byte unchanged.

---

## 3. Live Read-Only Baseline Audit Results (`baseline_live_readonly_v2`)

Redacted manifests saved in:
- `docs/legacy_reconciliation_baseline_manifest_redacted.json` (manifest digest `7917df9dd841b75ad5757bb462b7abd80e8ba50e4d7d5cbb4ffbff66e2b3a53d`)
- `docs/legacy_reconciliation_pilot_manifest_redacted.json` (40 stratified exact tracks, IDs redacted for repo publication)

### 3.1 Inventory & Exact Denominator Accounting (Live vs DB vs Sheet)

| Population | Observed Count | Notes |
|---|---:|---|
| Exact Drive File ID Union | **2,295** | 100% 1-to-1 match across DB, Sheet, and live Drive |
| SQLite `tracks` | **2,295** | Schema v4; `0` quarantined, `0` content_stale, `2,293` artist+title, `1,195` ISRC |
| SQLite `root_membership` | **2,295** | `837` source, `1,458` vault (`destination`), `0` overlap conflict, `0` unknown |
| Live Drive complete recursive walk | **2,295** | `837` source, `1,458` vault, `0` overlap, `listing_complete = true` |
| Master Sheet `Tracks` nonblank rows | **2,295** | `2,295` unique Drive IDs, `0` duplicate IDs, `0` missing IDs |
| Orphaned Sheet rows / Unindexed Drive files | **0 / 0** | Confirmed against complete live Drive listing |
| Auxiliary tabs exact-ID linked / unlinked rows | **2,268 / 1,264** | 8 historical/reference tabs inspected; unlinked rows retained separately (`authoritative = false`) |
| Duplicate recording candidate groups | **134** | Same ISRC or normalized artist+title across distinct file IDs (flagged only; never merged or deleted) |
| Stale recorded path or `Status="MOVED"` discrepancies | **1,291** | Sheet `Source Folder` / `Status` text stale relative to actual live Drive ancestry |

### 3.2 Live Field-Level Reconciliation Matrix (Side by Side)

| Field | Present (Non-Placeholder) | Missing Backlog | `PRESERVE_MANUAL` | `RETAIN_SUPPORTED` | `RETAIN_PROVISIONAL` | `PROPOSE_CORRECTION` | `REVIEW_CONFLICT` | `REVIEW_UNSUPPORTED` | `HOLD_INTEGRITY` | State Reg. Proposals | BPM Type Repairs | Alias Norm. |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **genre** | 1,517 | 778 | 0 | 346 | 550 | 1 | 39 | 581 | 0 | 346 | 0 | 80 |
| **subgenre** | 708 | 1,587 | 0 | 103 | 62 | 0 | 135 | 408 | 0 | 103 | 0 | 55 |
| **bpm** | 117 | 2,178 | 0 | 77 | 31 | 0 | 1 | 8 | 0 | 77 | 0 | 0 |
| **key** | 17 | 2,278 | 0 | 2 | 7 | 0 | 0 | 8 | 0 | 2 | 0 | 0 |
| **Total** | **2,359** | **6,821** | **0** | **528** | **650** | **1** | **175** | **1,005** | **0** | **528** (`526` missing DB) | **0** | **135** |

**Key live baseline observations:**
- **Legacy-without-state gap quantified:** `2,100` populated legacy fields lack both durable DB `field_decisions` and Sheet state columns (`1,393` genre, `638` subgenre, `54` BPM, `15` key); `526` verified existing values qualify for metadata-only DB state registration (without altering Sheet display values).
- **BPM raw type status refreshed:** All `117` populated BPM cells returned `user_entered_value` numeric integers (`0` string-integer repairs remaining, confirming v2.2.8.1 repair was already applied live prior to this audit).
- **Historical evidence vs current authority vs live writes:** `1,555` tracks carry populated legacy metadata, `431` tracks have at least one field currently supported by eligible cleared evidence, and `0` writes / `0` moves were executed by this audit.
- **Top priority triage flags observed live:** `source_folder_only_classification` (1,626), `hdrr_recording_specific` (1,456), `blocked_evidence:provider_terms_not_cleared` (200), `umbrella_dance_club` (197), `hdrr_artist_derived_only` (176), `uptempo_frenchcore_hybrid` (149), `spelling_or_enharmonic_alias` (135), `genre_subgenre_inconsistency` (107), `remix_or_version_identity_conflict` (48), `blocked_evidence:provider_disabled_by_policy` (23), `hardstyle_subgenre_distinction` (21), `blocked_evidence:stale_acoustic_evidence` (17), `hardstyle_vs_hardcore_happy_hardcore` (16).

### 3.3 Live Folder Integrity Summary (Observed vs Executable)

| Placement Category | Observed Tracks | Executable Move Candidate? |
|---|---:|---|
| `vault_correct_nested` (Vault parent + matching subgenre) | **1,165** | No — strict no-op (nested preserved) |
| `vault_correct_parent` (Vault matching parent) | **60** | No — strict no-op |
| `vault_wrong_parent` | **6** | Assessed separately via parent-only eligibility |
| `vault_wrong_subfolder` | **64** | Assessed separately via subgenre workflow |
| `source_still_pending` | **818** | Assessed separately via parent-only eligibility |
| `vault_missing_verified_destination` | **19** | Safe create-on-execute proposal inside verified Vault root only |
| `membership_unknown` (Vault tracks lacking canonical parent genre) | **163** | Held |
| `membership_conflict` | **0** | Held |
| **Separate executable move candidates (read-only)** | **35** | `move_authorized = false`, `executable = false` |

### 3.4 Stratified Pilot Selection & Release Gate Status
- **Selected pilot:** `40` exact tracks stratified across `bpm_key_disagreement` (1), `dance_club_hardstyle` (4), `hardcore_frenchcore_hybrids` (4), `hardstyle_variants` (4), `legacy_notes_uncertainty` (4), `missing_state_legacy` (4), `provisional_classifications` (4), `source_tracks` (3), `supported_controls` (4), `vault_tracks` (4), `wrong_folder_vault` (4).
- **Structural safety gates:** `zero_manual_lock_violations = true`, `zero_wrong_id_proposals_eligible = true`, `zero_unsafe_auto_writes_or_moves = true`.
- **Overall Release Gate:** **`ADVISORY`** (`blind_labels_provided = false`, `sample_size_labelled_fields = 0`). Remains strictly advisory until the owner supplies blind human-verified labels on the pilot sample and reviews the exported proposals.

---

## 4. Architecture & Export Schemas

### New / Updated Modules
- `musicvault/core/legacy_inventory.py` — Read-only SQLite backup snapshot helper, full-field `Tracks` reader (all columns + formulas + protections + v2.2.8.1 raw BPM types), auxiliary tab discovery/parser (exact Drive ID join only), complete recursive live Drive walker (`Dict[str, List[str]]` + list-compatible), and exact-ID union inventory.
- `musicvault/core/legacy_reconciliation.py` — Deterministic field-level reconciliation engine emitting exactly one primary disposition (`PRESERVE_MANUAL`, `RETAIN_SUPPORTED`, `RETAIN_PROVISIONAL`, `PROPOSE_CORRECTION`, `REVIEW_CONFLICT`, `REVIEW_UNSUPPORTED`, `HOLD_INTEGRITY`, plus separate `MISSING` backlog) and explicit `change_kind` (`none`, `state_registration_only`, `type_only_repair`, `alias_normalization`, `substantive_correction`), with same-lineage deduplication, HDRR track vs artist separation, Camelot mode strictness, acoustic disagreement detection, and subjective-field retention.
- `musicvault/core/legacy_folder_integrity.py` — Verified root-ID and ancestry folder integrity auditor separating observed placements, move candidates, and verified-missing vs unknown folders.
- `musicvault/core/legacy_workflow.py` — Coherent pipeline orchestrator, atomic checkpoint/resume (`durable_decision = false`), cross-run delta/regression tracker, export bundle writer, stratified pilot selector & blind gate evaluator, public ID/secret redactor, standard `v2.2.7_sheet_batch_queue` correction builder, and digest-bound metadata-only DB registration apply + rollback helpers.
- `musicvault/cli/legacy_review.py`, `musicvault/__main__.py`, `musicvault/cli/menu.py` — Coherent CLI commands (`legacy-audit`, `legacy-review`, `legacy-reconcile-preview`) and Termux-width-safe menu options `66–68` (all existing commands & options `1–65` preserved).

### Auto-Export Bundle Structure (`/sdcard/Download/MusicVault/Exports/legacy_reconciliation_<run_id>/`)
1. `audit_manifest.json` — Run ID, base SHA, sources, exact denominators, per-field tracker, folder summary, pilot gate evaluation, cross-run delta, and `manifest_sha256`.
2. `field_reconciliation.json` / `.csv` — One row per exact `(file_id, field)` with `row_num`, `raw_prior_value`, `raw_prior_type`, `canonical_prior_value`, `sheet_state_column`, `durable_decision_value/state`, `resolved_evidence_value/confidence`, `proposed_value`, `disposition`, `change_kind`, `hdrr_basis`, `manual_locked`, `membership_role`, `eligible_for_apply`, `registration_proposal_needed`, `type_only_repair_needed`, `flags`, `reasons`.
3. `correction_queue.json` / `.csv` — Advisory substantive & alias correction candidates.
4. `state_registration_plan.json` / `.csv` — Metadata-only DB registration proposals (`plan_sha256`, `mutates_sheet_display = false`, `applied = false`).
5. `folder_integrity_report.json` / `.csv` — Observed placements vs separate executable move candidates & verified-missing folder proposals.
6. `missing_backlog.json` / `.csv` — Separate blank/placeholder backlog for targeted research planning.
7. `user_review_list.json` / `.csv` — Human-friendly filename, old/new value, rationale, lock status, and exact CLI accept/lock guidance.
8. `stratified_pilot_selection.json` — Deterministic stratified pilot file IDs and stratum counts.
9. `../legacy_checkpoints/legacy_checkpoint_<run_id>.json` — Atomic resumable checkpoint (`durable_decision = false`).

---

## 5. Verification, Regression Suite & CLI Smoke Results

All tests ran strictly offline inside isolated `/root/mv229_reconcile` with isolated `TMPDIR`, `MUSICVAULT_CONFIG_DIR`, and `MUSICVAULT_DEFAULT_EXPORT_DIR`:

- **New acceptance suite (`tests/test_v229_legacy_reconciliation.py`):** **`15 passed, 0 failed, 0 skipped`** (9.10s) — covers legacy-with-no-state, old valid retained, same-lineage dedup, AI-only rejection, manual locks & malformed lock JSON, taxonomy aliases vs umbrella Hardstyle upgrade, HDRR recording vs artist basis, remix identity conflict, Camelot mode conflict, acoustic BPM/key conflict, auxiliary tabs exact-ID-only non-authority, live Drive `Dict[str, List[str]]` walk, Vault no-op & nested preservation, wrong root same folder name, verified missing vs unknown folder, partial listing holds, stale `MOVED` status, duplicate/missing IDs, protected/formula cells, queue integrity & live-cell race precondition refusal, state registration apply/idempotence/rollback/refusals, checkpoint/resume/invalidation/regressions, stratified pilot & blind gates, public redaction, real CLI `main()`, and Termux <=76-char menu options `66–68`.
- **Full regression suite (all 113 test files, 4 strictly disjoint isolated shards):**
  - Shard 1/4 (29 files): `473 passed` in `250.78s`
  - Shard 2/4 (28 files): `421 passed` in `528.23s`
  - Shard 3/4 (28 files): `357 passed` in `146.27s`
  - Shard 4/4 (28 files): `325 passed` in `133.74s`
  - **FULL SUITE TOTAL:** **`1,576 passed, 0 failed, 0 skipped, 0 xfailed, 0 errors`** (`1,561` preserved baseline + `15` new; **0** existing test assertions modified or weakened).
- **Installed CLI smoke (run from `/tmp` with isolated config/export dirs):** `musicvault --version` (`2.2.8.1`), `legacy-audit --help`, `legacy-review --help`, `legacy-reconcile-preview --help`, `bpm-type-audit --help`, `sheet-batches --help`, and `export-status` all exited `0`.

### Remaining Limitations & Blocked Items
1. **Blind human pilot evaluation pending:** Gate status remains `ADVISORY` until the owner reviews and labels the 40-track stratified pilot export.
2. **Terms-gated / disabled provider evidence (`200` terms-not-cleared, `23` disabled SonoVault):** Held transparently under current licensing policy; no hidden fallback or network calls performed.
3. **No live writes or moves executed:** Neither metadata corrections, state registrations, folder creations, nor Drive moves were executed.

---

## 6. Verified Operator Commands & Safe Staged Application Plan (Termux / Debian PRoot)

Every command below is verified directly against `--help` in `reconciliation/v229-legacy`:

1. **Back up production DB first (before switching or applying anything):**
   ```bash
   cp -a ~/.config/musicvault/musicvault.db ~/.config/musicvault/musicvault.db.pre_legacy_audit_$(date -u +%Y%m%dT%H%M%SZ).sqlite
   sha256sum ~/.config/musicvault/musicvault.db
   ```
2. **Inspect candidate branch in an isolated checkout or fetch after owner review:**
   ```bash
   git fetch origin reconciliation/v229-legacy
   git rev-parse FETCH_HEAD
   ```
3. **Run read-only baseline & reconciliation audit (auto-exports to `/sdcard/Download/MusicVault/Exports/`):**
   ```bash
   # Offline DB-only baseline (zero network):
   musicvault legacy-audit --run-id baseline_01

   # Full read-only live Sheet + live Drive cross-join (zero writes/moves):
   musicvault legacy-audit --run-id baseline_live_01 --live-sheet --live-drive
   ```
   *(Or interactive menu option `66`.)*
4. **Review exported findings & progress tracker (read-only, auto-discovers latest audit):**
   ```bash
   musicvault legacy-review --limit 25
   musicvault legacy-review --disposition PROPOSE_CORRECTION
   musicvault legacy-review --disposition REVIEW_CONFLICT --field genre
   ```
   *(Or interactive menu option `67`.)*
5. **Generate strictly separated, digest-bound read-only proposals (never executes):**
   ```bash
   # Tiny 2-5 item supervised pilot for metadata corrections (standard v2.2.7 Sheet batch queue):
   musicvault legacy-reconcile-preview --surface metadata-corrections --file-id <ID1> --file-id <ID2> --max-rows 5

   # Metadata-only DB state registration proposal (no Sheet display edits):
   musicvault legacy-reconcile-preview --surface state-registration --max-rows 5

   # Folder integrity preview (separates observed placements from move candidates):
   musicvault legacy-reconcile-preview --surface folder-integrity --live-sheet --live-drive
   ```
   *(Or interactive menu option `68`.)*
6. **Later explicit owner-approved execution (ONLY after reviewing pilot exports & backing up):**
   - Sheet metadata corrections: execute via existing `musicvault sheet-batches --action preview / approve / run` (starting with `2–5` rows, then `<=25` per batch, with fresh live preflight, typed read-back, and rollback).
   - Parent moves: execute strictly via existing `musicvault parent-plan` / `master-parent-plan` + `master-parent-execute` after parent decisions are accepted.
   - No deployment or live mutation is authorized until owner reviews this report and explicitly approves next actions.
