# MusicVault v2.2.9 RC3 / Local v0.3.0 — Sheet Authority Repair Report

**Date:** 2026-12-15  
**Candidate Branch:** `candidate/v229-sheet-authority-repair`  
**Pinned Base:** `origin/app/local-v0.3.0-move-review-candidate` (`f343ca60d438c79eb285c1c809f59cdec2a5c0bb`)  
**RC3 Ancestor Confirmed:** `origin/release/v2.2.9-rc3` (`65688ce3fb0323082fbabb156af7752150c098e5`)  
**Protected `origin/main`:** `1c9499000e89a5f502452a2d9f4dcf382be50b4e` (untouched)  
**Package Version / Schema:** `2.2.8.1` / SQLite schema `4` (unchanged)  
**Verdict:** **Candidate ready for owner read-only validation** | **Production execution: HOLD**

---

## 1. Executive Summary

This isolated candidate repairs three verified operational defects identified in the December 15, 2026 owner validation exports (`RC3_Local030_Metadata_Report_20261215T041843Z.json` and `RC3_Local030_Sheets_Plan_20261215T042340Z.json`) without running any live writes, provider lookups, acoustic scans, or taxonomy changes:

1. **P0 — End-to-End Typed BPM Contract Restored:** `build_tracks_write_preview` and `master_sheets.py` now emit and digest-bind explicit `value_type`, `before_value_type`, and `type_only_repair` metadata (`plan_version=2`, `plan_format="typed_v2"`), enforce strict integer BPM normalization/validation at both producer and serializer boundaries, emit true Python `int` values over `valueInputOption="RAW"`, require authoritative raw `userEnteredValue.numberValue` readback for numeric certification (refusing unknown-type or mismatched readback), refuse stale untyped `plan_version=1` master plans before live writes, detect guarded text-to-number BPM type-only repairs separately without mass-converting unverified historical cells, and preserve type-exact rollback and legacy v2.2.7 rollback compatibility.
2. **P0 — Six Contradictory Proposals Reconciled:** All five contradictory BPM proposals (rows 325, 380, 607, 610, 745) and the contradictory Key proposal (row 1090, `01 Come with Me.wav`) are now deterministically held via principled, general-purpose stored-evidence and dedicated key-recovery conflict gates (`tempo_conflict` and `key_recovery_conflict`) — zero hardcoded IDs, zero promotion of disabled/restricted providers, full preservation of manual user locks, and full independent progression of safe fields (`bpm=155` remains writable on row 1090 while `key=10B` is held).
3. **P1 — Reporting Parity & Subgenre Classification Fix:** Fixed the root cause of the 56-record subgenre mismatch (`accepted_resolved=241` vs `write_ready=297` vs `conflicting=60`) in `metadata_reconciliation._classify`, where the HDRR preferred subgenre acceptance reason `"no material conflict"` triggered substring matching on `"conflict"`. Added per-exact-ID, per-field reconciliation (`build_sheet_authority_reconciliation`) and plan delta comparison (`compare_sheet_plans`) separating metadata writes, type-only repairs, supporting review/provenance cells, holds, and actual execution.

---

## 2. Verified Evidence Anchors (Read-Only)

Original owner exports were located read-only and verified unchanged against the brief's SHA-256 digests:

| Artifact | Path | Verified SHA-256 | Match |
|---|---|---|---|
| Metadata Report | `/storage/emulated/0/Download/RC3_Local030_Metadata_Report_20261215T041843Z.json` | `0b89fbc68f103b4fc2b5bbbb00480d3798e4f65307be7fa1c0c1905f4648a308` | Exact |
| Master Sheet Plan | `/storage/emulated/0/Download/RC3_Local030_Sheets_Plan_20261215T042340Z.json` | `d49d244279f09a4ed6291d07200d10629b6ede054ae9b4123e1f07ba1c9029e6` | Exact |
| Master Plan Digest | `plan_sha256` inside export | `da9eed66db9a1bf2e1fea625f1721bd69c1b1c60eb8fc33004d7f80baea6d309` | Exact |
| Preview Digest | `preview_sha256` inside export | `4554bf3fb604aeccdd0f7f0ef23480887b0c90d48f937786d6c209aa26b2818b` | Exact |

An isolated read-only copy of the owner's snapshot DB (`~/mv_engine_test_20261215T040957Z/musicvault.db`, copied read-only to scratch with `chmod 0444`, zero `.env`/`token.json` access, zero network calls) was used for offline root-cause tracing and replay comparison; the original directory and production paths were never modified.

---

## 3. Root Causes & Code Changes

### 3.1 P0: Typed BPM Contract End-to-End
- **Root causes found:**
  1. `musicvault/core/sheets_sync.py` (`build_tracks_write_preview`): emitted `field_changes` and `cell_writes` without `field`, `value_type`, `before_value_type`, or `type_only_repair`. Downstream `serialize_cell_value(..., value_type="")` deliberately retained legacy string semantics, causing all 651 BPM writes to be planned and serialized as strings over `RAW` transport.
  2. `musicvault/core/master_sheets.py`: `_row_canonical`, `compute_master_sheet_sha256`, `_stable_cells`, and `_row_matches_approved` omitted all type fields (so type tampering could not invalidate `plan_sha256`), `_validate` accepted untyped `plan_version=1` plans, and `_execute_locked` used `status.startswith("applied")`, mistakenly certifying `applied_verification_mismatch` as `"written"`.
  3. `musicvault/core/sheets_sync.py` (`_verify_applied_cells`, `_reconcile_apply_cells`, `execute_approved_tracks_writes`): only enforced raw `number` readback for `type_only_repair=True`, allowing new numeric BPM writes (`value_type="number"`) to pass verification when raw type readback was unavailable or unknown, and did not explicitly reject empty-display formulas (`raw_type == "formula"`) at preflight.
- **Changes implemented:**
  - `musicvault/core/sheets_sync.py`: added `normalize_bpm_write_value`, emitted explicit `value_type` (`"number"` for BPM, `"string"` for key/genre/subgenre/review cells), `before_value_type`, and `type_only_repair` on every planned change/cell; added guarded BPM text-to-number type-only repair detection strictly for verified/accepted BPMs under lock/formula/protection guards (leaving numeric cells as no-ops and unverified historical text untouched); enforced BPM integer bounds (`40..350`) in `serialize_cell_value`; required raw type readback (`found_type == "number"`) for both new numeric BPM writes and type-only repairs in `_verify_applied_cells`, `_reconcile_apply_cells`, and preflight; added explicit preflight formula guard.
  - `musicvault/core/master_sheets.py`: bumped `MASTER_SHEET_PLAN_VERSION = 2` (`plan_format="typed_v2"`, `typed_bpm_contract=True`, `value_input_option="RAW"`); bound `field`, `value_type`, `before_value_type`, `type_only_repair`, and optional `selected_file_ids` into `plan_sha256` and drift matching; refused stale untyped `plan_version < 2` master plans before live writes; rejected `applied_verification_mismatch` and unverified/unknown-type numeric batches from being marked `"written"`; reported `type_only_repair_writes` separately from `metadata_field_writes` and `review_cell_writes`; added optional exact `file_ids` scoping (`--file-id`).
  - `musicvault/cli/v223.py` & `musicvault/__main__.py`: enriched `_read_tracks_sheet` with read-only raw cell type (`userEnteredValue` + `FORMULA`) and `protectedRanges` inspection when supported by the Sheets service; exposed repeatable `--file-id` on `master-sheets-plan` so future live pilots can safely scope small explicitly approved subsets without JSON surgery.

### 3.2 P0: Reconciliation of Six Contradictory Proposals
- **Root causes found:**
  1. **Five BPM rows (325, 380, 607, 610, 745):** `sheets_sync.py` (and `library_authority.py`) stripped `DISABLED_RESEARCH_PROVIDERS` (`sonovault`) *before* BPM conflict evaluation. While disabled/unlicensed providers must never be promoted or written to Sheets, stripping them before conflict detection blinded the planner to non-stale, content-version-matching, recording-supported SonoVault candidates that directly contradicted the standalone acoustic BPMs (including 200 vs 100 on Pop, 128 vs 130 on Dance Pop, 109 vs 164 on Hip-Hop, 182 vs 91 on Rock, and 117 vs 175 on Drum & Bass).
  2. **Key row 1090 (`1DVRVYap8OajLJ060SaxmWqSm41QzqQ3l`, `01 Come with Me.wav`):** Standalone acoustic DSP v2.2.0 reported `10B` (D major, `MEDIUM`, `r=0.665`, `margin=0.137`) and a prior `key_only_recovery` run wrote a provisional `field_decisions` row (`MEDIUM_PROVISIONAL`, `10B`, `2026-12-09T02:43:39Z`), whereas dedicated key recovery (`collect_key_states`) correctly flagged `status="conflict"` due to relative major/minor disagreement (`10B` vs SonoVault `10A` for the same song/ISRC `DEWM92200354`, 155 BPM). `sheets_sync.py` neither checked dedicated key recovery conflict state nor prevented a provisional durable transfer from bypassing a key recovery conflict (and misclassified `Local Acoustic DSP` durable transfers as `provenance_class="catalogue"`).
- **Changes implemented:**
  - `musicvault/core/field_contract.py`: added `HOLD_KEY_RECOVERY_CONFLICT = "key_recovery_conflict"`, shared `evaluate_stored_candidate_conflicts(...)`, updated `evaluate_change(..., stored_conflict=...)` so genuine stored-candidate BPM contradictions and dedicated key-recovery conflicts hold the affected field even over single-provider MEDIUM/HIGH or provisional durable decisions while preserving explicit manual user locks (`manual_field_locks` / `MANUAL_STATES`) and keeping legitimate uptempo DJ 2x octave corroborations intact; fixed `provenance_classes` and `_authority_provenance` so durable acoustic transfers report `local_acoustic` / `acoustic`.
  - Wired the shared conflict gate into both `musicvault/core/sheets_sync.py` (`master-sheets-plan` / `sheets-preview`) and `musicvault/core/library_authority.py` + `musicvault/core/authority_contract.py` + `musicvault/core/sheet_live.py` (`sheet-batches`).

#### Exact Before / After on the Six Contradictory IDs

| Drive File ID | Hist. Row | Track | Field | Old v1 Plan | Root Cause / Stored Evidence | New v2 Plan Decision | Independent Fields |
|---|---|---|---|---|---|---|---|
| `1OW7pd8wFLFfm4Yuq4ACND2l6sv8j7CyQ` | 325 | Galway Girl - Martin Jensen Remix | `bpm` | Propose `"200"` (string) | Pop (non-uptempo): SonoVault `100.0` (exact, Duration supported) + embedded `100` vs Acoustic `200.0` | **HELD** (`tempo_conflict`) | Preserved |
| `18Ij9PR9frl9K0ebLR4lSHcGT5LXzW8Ds` | 380 | Keep on Moving - Kastuvas, Emie | `bpm` | Propose `"128"` (string) | Pop/Dance Pop: SonoVault `130.0` (exact, Duration supported) vs Acoustic `128.0` (2 BPM conflict) | **HELD** (`tempo_conflict`) | Preserved |
| `12TWA2VM7L-lYsKeyoiy3azpRH0M_n91y` | 607 | Black and Yellow - Wiz Khalifa | `bpm` | Propose `"109"` (string) | Hip-Hop: SonoVault `164.0` (exact, ISRC supported) vs Acoustic `109.0` (3:2 ratio conflict) | **HELD** (`tempo_conflict`) | Preserved |
| `1AGO479cJ5M6X7mBxT86QsBxweBDRSm-K` | 610 | I Kinda Like That - The Paradox | `bpm` | Propose `"182"` (string) | Rock (non-uptempo): SonoVault `91.0` (exact, ISRC supported) + embedded `90.9` vs Acoustic `182.0` | **HELD** (`tempo_conflict`) | Preserved |
| `1SG6ilJ3b9LbzbRjzqBPTY5SLiryqCuOd` | 745 | In Da Club - D-Nasty | `bpm` | Propose `"117"` (string) | Drum & Bass: SonoVault `175.0` (exact, ISRC supported) vs Acoustic `117.0` (2/3 alias conflict) | **HELD** (`tempo_conflict`) | Preserved |
| `1DVRVYap8OajLJ060SaxmWqSm41QzqQ3l` | 1090 | 01 Come with Me.wav | `key` | Propose `"10B"` (provisional durable transfer) | Dedicated key recovery `conflict` (`10B` acoustic vs `10A` SonoVault, `relative_major_minor`) | **HELD** (`key_recovery_conflict`) | **`bpm=155` (`number`) remains writable!** |

### 3.3 P1: Reporting Parity & Subgenre Classification Fix
- **Root cause found:** In `musicvault/core/metadata_reconciliation.py` (`_classify`), `elif state == "CONFLICT" or "conflict" in reason.casefold()` ran before `elif resolved:` and matched `"no material conflict"` in all 56 accepted HDRR preferred-policy subgenre reasons (`32` Hardcore + `24` Hardstyle = `56`), marking them `category="conflicting"` while still setting `write_ready=True`.
- **Changes implemented:** Added `_reason_indicates_conflict` (ignoring explicit negations `"no material conflict"`, `"no conflict"`, `"without conflict"`, `"non-conflicting"`), evaluated `resolved` before fuzzy reason scanning, guaranteed `write_ready` requires `category == "accepted"`, and added `build_sheet_authority_reconciliation(...)` and `compare_sheet_plans(...)` for exact-ID, per-field parity across stored audit, durable state, dedicated key recovery, live Sheet planner, routing classification, and actual execution.

---

## 4. Offline Snapshot DB Replay & Reconciliation Counts

> **Replay scope note:** Executed strictly read-only on an isolated copy of `~/mv_engine_test_20261215T040957Z/musicvault.db` with zero network calls, zero DB mutations, and zero live Sheet calls. The live Google Sheet was NOT contacted; for the Master Plan delta, the 678 rows from `RC3_Local030_Sheets_Plan_20261215T042340Z.json` were replayed from their exported `before` cells (unchanged populated columns on those rows are not present in the old export, so exact fresh live-Sheet totals require the owner's read-only validation run below).

### 4.1 `metadata-report` Before vs After (Full 2,365-Track Snapshot DB)

| Field | Old `accepted_resolved` | New `accepted_resolved` | Old `conflicting` | New `conflicting` | `provisional` | `write_ready` |
|---|---:|---:|---:|---:|---:|---:|
| `genre` | 753 | **753** | 0 | **0** | 331 | 753 |
| `subgenre` | 241 | **297** (+56) | 60 | **4** (-56) | 9 | 297 |
| `bpm` | 1,143 | **1,143** | 15 | **15** | 0 | 1,143 |
| `key` | 345 | **345** | 268 | **268** | 0 | 345 |

All 4 remaining subgenre conflicts (`14cJmDqQbTP8NU6wRlhEPGJQ1jZp6q5SX`, `1PvqBUuwevD7KYlAgzY5xM19BllFgsfYh`, `12cQYIs3BSgcWCHBB9RFOez_NFV4rSPmL`, `1WbkIxlaxvjo-oPtdwEQS_R72tdDxMPnJ`) are genuine `state="conflict"` disagreements (`write_ready=False`).

### 4.2 Master Sheet Plan Exact-Field Delta (734 Previously Proposed Fields)
- **Preserved & upgraded to typed v2:** `728` metadata field writes (`646` BPM with `value_type="number"`, `76` Key, `1` Genre, `5` Subgenre with `value_type="string"`).
- **Removed (held):** `6` fields — the exact 5 contradictory BPM proposals (`tempo_conflict`) and 1 contradictory Key proposal (`key_recovery_conflict`).
- **Row 1090 (`1DVRVYap8OajLJ060SaxmWqSm41QzqQ3l`):** `key=10B` held; `bpm=155` (`value_type="number"`) preserved as independently writable.
- **Type-only repairs:** Will be measured accurately from live `userEnteredValue` inspection during the owner's read-only `master-sheets-plan` validation run (cannot be inferred from the untyped v1 export).

---

## 5. Verification & Test Results

- **Pinned base baseline (`f343ca60d438c79eb285c1c809f59cdec2a5c0bb`):** independently reproduced **1,691 passed, 0 failed**.
- **New acceptance & regression suite (`tests/test_v229_sheet_authority_repair.py`):** **8 passed, 0 failed** covering:
  - End-to-end `master-sheets-plan` → immutable JSON export → `master-sheets-execute` → `execute_approved_tracks_writes` → `ControlledSheetsService` → `master-sheets-rollback` over `FakeGoogleSheetsV4ApiService` (`RAW` Python `int` for BPM, `userEnteredValue.numberValue` readback, string preservation for key/genre/subgenre/review cells, guarded text-to-number repair, numeric no-op, historical text preservation, formula/protected/manual-lock guards, exact prior-type rollback).
  - Canonical digest invalidation on `value_type` / `type_only_repair` tampering, refusal of stale untyped `plan_version=1` plans before live writes, strict integer BPM payload refusal (`bool`, `NaN`, `inf`, float, text, out-of-range).
  - Raw type mismatch (corrupt string write) and unknown/stripped `userEnteredValue` readback refusing to certify rows as written.
  - Multi-batch (`>50` rows), crash interruption + resume without duplicate writes, post-batch live drift hold, and legacy v2.2.7 string-BPM rollback compatibility.
  - Exact six-contradiction fixtures across both `master-sheets-plan` and `sheet-batches` (`library_authority` + `sheet_live`), positive controls (Hardcore 100↔200 octave corroboration, clean MEDIUM BPM & verified key), explicit user locks, empty-display formula preflight refusal, and Hardstyle `<150` BPM guard.
  - P1 subgenre `"no material conflict"` parity, `build_sheet_authority_reconciliation`, `compare_sheet_plans`, and real CLI `--version` / `--help` / `--file-id` smoke.
- **Full candidate regression suite:** **1,699 passed, 0 failed, 1 warning** (`pytest -q --tb=short` in `/root/mv_sheet_authority_repair_venv`, 1,691 baseline + 8 new acceptance tests; wall time `23m59s` / pytest reported `3030.95s` while sharing CPU with isolated sibling test run). During verification, the strict raw-type BPM readback guard caught that the subprocess fake transport `FileBackedFakeSheets` inside `tests/test_v2271_database_self_lock_hotfix.py` coerced all `RAW` writes to strings and lacked `read_cells_user_entered`; updating that fake transport to faithfully preserve `RAW` types and implement `read_cells_user_entered` (with zero weakened assertions) brought the full suite to `1699 passed, 0 failed`.
- **Production integrity:** Owner checkout (`~/mv_local_v030`), existing venvs, production DB, `.env`, `token.json`, `origin/main`, `origin/release/v2.2.9-rc3`, and `origin/app/local-v0.3.0-move-review-candidate` remain completely untouched.

---

## 6. Limitations & Remaining Separate Workstreams

- **Production execution remains HOLD** until the owner runs the read-only validation commands below, inspects the fresh typed `plan_version=2` JSON and `metadata-report` JSON, and explicitly approves a small scoped pilot.
- **Separate workstreams intentionally untouched:** Owner taxonomy routing (`Hardstyle/Happy Hardcore`), Tunnel Vision correction, and Local UI Ready-filter bug remain strictly separate.
- **Future small pilot mechanism:** `master-sheets-plan` now natively supports repeatable `--file-id <EXACT_DRIVE_ID>` so a future approved live pilot can be scoped to an exact small subset (e.g., 5–10 verified IDs) with full backup, exact `plan_sha256`, raw `userEnteredValue` + Drive-ID readback, and independent verification — no JSON surgery and no all-row blind execution required.

---

## 7. Owner Copy-Paste Termux Validation Commands (Read-Only, Isolated)

> All commands below operate ONLY on a brand-new isolated worktree, venv, and copied config/database with `DRY_RUN=true`. They NEVER modify your production database, original exports, or Google Sheets/Drive.

```bash
# 1. Fetch and create an isolated worktree + venv for the candidate
cd ~/Music-Organiser-Google-Drive-
git fetch origin
git worktree add ~/mv_sheet_repair_val origin/candidate/v229-sheet-authority-repair
python3 -m venv --system-site-packages ~/mv_sheet_repair_val_venv
~/mv_sheet_repair_val_venv/bin/pip install --no-build-isolation --no-deps -e ~/mv_sheet_repair_val

# Verify isolated import & CLI version
cd /tmp && ~/mv_sheet_repair_val_venv/bin/python -c "import musicvault; print(musicvault.__file__, musicvault.__version__)"
~/mv_sheet_repair_val_venv/bin/musicvault --version

# 2. Create a fresh isolated config + database copy (NEVER mutate original test or prod DB)
TS=$(date -u +%Y%m%dT%H%M%SZ)
VAL_CFG=~/mv_sheet_repair_cfg_${TS}
OUT_DIR=/sdcard/Download/MusicVault
mkdir -p "$VAL_CFG" "$OUT_DIR"
cp ~/mv_engine_test_20261215T040957Z/musicvault.db "$VAL_CFG/musicvault.db"
cp ~/mv_engine_test_20261215T040957Z/.env "$VAL_CFG/.env"
cp ~/mv_engine_test_20261215T040957Z/client_secrets.json "$VAL_CFG/client_secrets.json"
cp ~/mv_engine_test_20261215T040957Z/token.json "$VAL_CFG/token.json"
# Force DRY_RUN=True in the isolated copy and verify backup hash
grep -q '^DRY_RUN=' "$VAL_CFG/.env" && sed -i 's/^DRY_RUN=.*/DRY_RUN=True/' "$VAL_CFG/.env" || echo 'DRY_RUN=True' >> "$VAL_CFG/.env"
sha256sum ~/mv_engine_test_20261215T040957Z/musicvault.db "$VAL_CFG/musicvault.db"

# 3. Read-only metadata-report (zero network, zero DB writes)
MUSICVAULT_CONFIG_DIR="$VAL_CFG" ~/mv_sheet_repair_val_venv/bin/musicvault \
  metadata-report --scope all \
  --export-json "$OUT_DIR/SheetRepair_Metadata_Report_${TS}.json"

# 4. Read-only master-sheets-plan (reads live Sheet ONLY, zero writes)
MUSICVAULT_CONFIG_DIR="$VAL_CFG" ~/mv_sheet_repair_val_venv/bin/musicvault \
  master-sheets-plan --fields all \
  --export-json "$OUT_DIR/SheetRepair_Master_Plan_${TS}.json"

# 5. Read-only BPM raw-type audit (optional corroboration of existing Sheet BPM types)
MUSICVAULT_CONFIG_DIR="$VAL_CFG" ~/mv_sheet_repair_val_venv/bin/musicvault \
  bpm-type-audit --export

# 6. Verify DB remained unmodified and record export SHA-256 digests
sha256sum "$VAL_CFG/musicvault.db" \
  "$OUT_DIR/SheetRepair_Metadata_Report_${TS}.json" \
  "$OUT_DIR/SheetRepair_Master_Plan_${TS}.json"
```

*(For a future small live pilot AFTER independent review of the fresh exports above, generate a scoped plan with `--file-id <ID1> --file-id <ID2> ...`, verify its fresh `plan_sha256`, and execute only that exact subset after explicit owner approval.)*
