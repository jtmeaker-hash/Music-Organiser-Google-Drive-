# MusicVault v2.2.8.1 — Typed BPM Repair Preflight Hotfix Report

**Date:** 2026-12-10  
**Base release:** `origin/release/v2.2.8` (`5bad100ad4d448e11d0d173eb15cdce9d81d0b0c`)  
**Candidate branch:** `release/v2.2.8.1`  
**Database schema:** `SCHEMA_VERSION = 4` (unchanged)  
**Queue contract:** `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` preserved; `serialization_contract = "v2.2.8_typed_bpm"` unchanged.  
**Live mutations executed by agent:** **ZERO** (isolated clone `/root/mv2281`, isolated virtualenv `/root/mv2281/.venv`, zero live Google Sheets writes, zero Google Drive moves, zero production DB/config/ref mutations).

---

## 1. Root Cause Analysis (Verified Against Live Exports & Exact Code References)

### Production Evidence Verified (Read-Only Exports)

Cross-joining the owner's three read-only exports by `(file_id, range)` independently confirmed:

| Export Artifact | File SHA-256 | Verified Logical Summary |
|---|---|---|
| `bpm_type_audit_228_20261210T111655Z.json` | `daaeac04710fc4e61732c071626eceaab2c5a864d3670e6cb1d867a64e42d527` | `2,295` rows audited (`method=user_entered_value`): `28` numeric integer, `89` string integer, `2,178` empty, `0` formula/protected/unknown/other/non-integer. Snapshot fingerprint: `f69072ec83c34b3500d020a1010676eccf2d06685548549c9b2ffde6b4b4b40c`. |
| `bpm_type_repair_queue_2.2.8_20261210T111114309759Z.json` | `3833877ca15e7a2664775a1b9b94a25c335b28effd86ea7e3acdb54d9e3fbec1` | `89` unique matching targets in `4` bounded batches (`25, 25, 25, 14`), all BPM-only, `type_only_repair=true`, `before_value_type="string"`, `value_type="number"`. Queue digest: `8687c5013968a9f64fd73daed6836daade6f93ad4bbe4ee70065b504efa0cbd5`. |
| `sheet_refusal_2.2.8_20261210T111628881610Z.json` | `31a1f0b64124dca3a27650fc27ff9c56728e8345726d68f88ba90d2e6fb1723f` | Same queue digest (`8687c501...`). All `4` batches classified `unreadable` (`25, 25, 25, 14` `unknown`; `0` `expected_before`/`expected_after`/`other`), `actual_type="unknown"` on all `89` cells, `executions=[]`, `resume.totals={"stale": 4}`, `not_attempted_rows=89`, zero Sheet mutation. |

### Exact Code Chain Behind the Live Failure (`v2.2.8` @ `5bad100`)

1. **`bpm-type-audit` succeeded live** because `audit_bpm_cell_types()` (`musicvault/core/bpm_type_audit.py:86-114` in `v2.2.8`) called `read_sheet_snapshot(reader, ...)` and then explicitly invoked `reader.read_cells_user_entered(spreadsheet_id, bpm_ranges)`, which `SheetsService` exposed via `read_cells_user_entered_grid()`.
2. **`sheet-batches --action run` (and `resume`, `reconcile`, `recover`) failed closed on all 89 targets** because:
   - `run_sheet_batches()` (`musicvault/cli/v225.py:1301, 1445, 1592`) resolved `sheets = _resolve_sheets(config)` -> real **`SheetsService`** (`musicvault/cli/commands.py:4634-4641`).
   - `SheetsService` (`musicvault/services/sheets.py:425-568` in `v2.2.8`) exposed `fetch_master_rows()` (display-only `FORMATTED_VALUE`), **not** `read_values(..., value_render_option=...)` and **not** `get_spreadsheet_metadata()`.
   - `run_sheet_batches()` called `read_sheet_snapshot(sheets, config.sheet_id, tab=tab)` (`musicvault/cli/v225.py:1605`) followed directly by `observations_from_snapshot(snapshot)` (`:1610`) without ever calling `read_cells_user_entered()`.
   - Inside `read_sheet_snapshot()` (`musicvault/core/sheet_live.py:310-370` in `v2.2.8`), `hasattr(reader, "read_values")` evaluated to `False` for `SheetsService`, leaving `unformatted_rows = None` and setting `CellFact.raw_type = "unknown"` for every non-empty cell.
   - Inside `batch_precondition()` (`musicvault/core/sheet_batch_queue.py:822-830` in `v2.2.8`), every `type_only_repair` cell had `actual == expected_before` (e.g. `"167" == "167"`) but `actual_type == "unknown"`, falling through to `status = CLASS_UNKNOWN` -> batch `status = "unreadable"` -> pre-write refusal.
3. **Why the live 3-track numeric fill pilot succeeded** (`Tracks!E891/E1861/E1845`): empty-to-number fills (`before=""`, `type_only_repair=False`) matched `actual == expected_before` (`"" == ""`) in `batch_precondition`, and then the write executor used `ControlledSheetsService`, which *did* expose `read_values` and `read_cells_user_entered`.
4. **Why v2.2.8 unit tests missed the bug**: `tests/test_v228_bpm_filter_numeric_writes_and_drive_counts.py` passed one combined `RealisticGoogleSheetsTransport` (exposing `read_values(..., value_render_option=...)`) as both `sheets_override` and `executor_override`, masking the missing methods on real `SheetsService`.

### Secondary Hardening Gaps Closed in the Same Contract

Audit of the full type-sensitive call chain also uncovered and fixed:
- `read_cells_user_entered_grid()` (`musicvault/services/sheets.py`) previously ignored `startRow`/`startColumn` offsets, did not request or validate `sheets(properties(title))` tab identity, treated missing/short `data_blocks` as `"empty"` instead of `"unknown"`, and `parse_user_entered_value()` treated missing `userEnteredValue` with non-empty `formattedValue`/`effectiveValue` as `"empty"`.
- `ControlledSheetsService` had a duplicate `read_cells_user_entered` definition and its `get_spreadsheet_metadata()` omitted `protectedRanges` from its `fields` mask (`SheetsService` lacked `get_spreadsheet_metadata()` completely).
- `_read_single_cells_typed()` (`musicvault/core/sheets_sync.py`) defaulted ranges missing from `uev_map` to `"empty"` instead of `"unknown"`.
- `_reconcile_apply_cells()` used display-only `_read_cells_for_guard()`, which could certify an interrupted type-only repair or wrong-type numeric fill as `"complete"` by display equality (`"167" == "167"`).
- `rollback_sheets_manifest()` verified post-rollback cells via display-only `_read_cells_for_guard()` without verifying restored `raw_type == "string"` or row Drive File IDs, and `build_bpm_type_repair_queue()` overwrote exact original raw strings with canonical `str(ival)`.
- `batch_precondition()` did not check row Drive File ID identity, tab consistency, or manual BPM locks.

---

## 2. Minimal Fix Summary & Modified Files

| File | Scope of Change |
|---|---|
| `musicvault/services/sheets.py` | Upgraded `USER_ENTERED_CELL_FIELDS` to request `properties(title)`, `userEnteredValue`, `effectiveValue`, `formattedValue`. Hardened `parse_user_entered_value()` and `read_cells_user_entered_grid()` for tab identity, nonzero `startRow`/`startColumn` offsets, sparse `GridData`, and strict `empty` vs `unknown` separation. Added read-only `read_values()` and `get_spreadsheet_metadata()` (with `protectedRanges`) to `SheetsService`; updated `ControlledSheetsService.get_spreadsheet_metadata()` to include `protectedRanges` and removed duplicate `read_cells_user_entered`. |
| `musicvault/core/sheet_live.py` | Added `raw_value` and `locked` fields on `CellFact`, captured verified filename (`Original Filename`/`Title` header only, zero extra network calls) and Sheet manual BPM locks in `read_sheet_snapshot()`, and added the single authoritative `enrich_snapshot_raw_types()` helper with fail-closed error handling and optional DB `manual_field_locks` enforcement. |
| `musicvault/core/bpm_type_audit.py` | Switched `audit_bpm_cell_types()` to `enrich_snapshot_raw_types()`, enforced DB/Sheet manual locks and strict rejection of bools/errors/formulas/floats/non-integers/unknowns, failed closed on raw grid errors, preserved filenames and exact original raw strings in `build_bpm_type_repair_queue()`, and reported `ineligible_selected_ids` cleanly. |
| `musicvault/core/sheet_batch_queue.py` | Enforced type-only repair invariants (BPM-only, `string -> number`, equal canonical BPM in `[40, 350]`) in `verify_queue_integrity()`, included `tab` and `type_only_repair` in `batch_payload()`, included identity/raw-value/lock metadata in `observations_from_snapshot()`, and upgraded `batch_precondition()` with exact raw value + raw type + identity + tab + protection/lock classification and per-cell diagnostics. |
| `musicvault/core/sheets_sync.py` | Hardened `serialize_cell_value()` (rejecting `bool`/non-finite/non-integer), `_read_single_cells_typed()` (missing range -> `unknown`), `_reconcile_apply_cells()` (raw-type aware; never certifies by display equality), `_verify_applied_cells()` (strict raw type + row Drive ID readback), `execute_approved_tracks_writes()` (tab check, BPM-only/canonical check, DB manual lock + `protectedRanges` check, authoritative raw preflight, `live_before_raw_values` persistence), and `rollback_sheets_manifest()` (Drive ID check, raw-type pre-check, exact raw string restore, post-rollback raw-type + Drive ID verification). |
| `musicvault/core/sheet_batch_recovery.py` | Prevented `reconcile_batch_recovery()` from certifying `written_verified` when raw storage type does not match expected numeric type; updated stale `v2.2.7` recovery note wording. |
| `musicvault/cli/v225.py` | Wired fresh `read_sheet_snapshot()` + `enrich_snapshot_raw_types()` across `reconcile`, `recover`, per-batch `run`/`resume`, and post-run summaries; added structured `refusal_category` diagnostics (`transport_failure`, `raw_type_unavailable`, `protected`, `manual_locked`, `identity_mismatch`, `stale_or_changed_value`) including stale-approved resume batches; enhanced `preview` output with original/target raw types and `canonical_bpm`; extended `discover_sheet_queues()` for `bpm_type_repair_queue_*.json`; updated version to `2.2.8.1` and stale `v2.2.7` wording. |
| `musicvault/cli/menu.py` | Added optional comma-separated exact file IDs prompt in menu option `64` when proposing a repair; updated stale `v2.2.7` queue prompts. |
| `musicvault/__init__.py`, `setup.py`, `install.sh` | Updated package version consistently to `2.2.8.1`. |
| `tests/test_stage1_installer.py` | Updated exact package-version assertion `"2.2.8"` -> `"2.2.8.1"` (sole change to existing tests; zero weakened assertions). |
| `tests/test_v2281_typed_bpm_repair_preflight_hotfix.py` | Added 12 comprehensive isolated acceptance & regression tests covering Groups A–F over real `SheetsService` / `ControlledSheetsService` wiring. |

---

## 3. Before vs After Preflight Classification & Isolated Lifecycle Evidence

### Sanitized 89-Target Reproduction (2,295 rows: 28 numeric, 89 string, 2,178 empty)

| Metric | Pre-Fix `v2.2.8` (Real `SheetsService`) | Post-Fix `v2.2.8.1` (Real `SheetsService`) |
|---|---|---|
| `bpm-type-audit` method & counts | `user_entered_value`: `28 / 89 / 2178` | `user_entered_value`: `28 / 89 / 2178` |
| Batch sizes | `25 / 25 / 25 / 14` | `25 / 25 / 25 / 14` |
| Preflight `expected_before` | `0 / 0 / 0 / 0` | **`25 / 25 / 25 / 14`** |
| Preflight `unknown` | `25 / 25 / 25 / 14` | **`0 / 0 / 0 / 0`** |
| Batch precondition status | `unreadable` x4 (`totals: stale=4`) | **`ready` x4 (`totals: pending=4`)** |
| Display-only reader (negative check) | Refused (`unreadable`, 0 writes) | **Still refused (`raw_type_unavailable`, 0 writes, 0 SQLite ops)** |

### Isolated 4-Batch Full Simulation (`test_E1`)

- Wire serialization verified: `valueInputOption == "RAW"`, every written value strictly Python `int` (`type(v) is int`), zero `USER_ENTERED` coercion, zero unrelated cell mutations, zero musical BPM changes across all `2,295` rows.
- Exact count progression (`numeric / string / empty`):
  `28/89/2178` -> `53/64/2178` (b001) -> `78/39/2178` (b002) -> `103/14/2178` (b003) -> `117/0/2178` (b004).
- Later approved batches did **not** become stale after earlier batches in the same queue modified other cells.
- Zero `uncertain` rows after every verified batch; repeat run produced **0** additional wire writes.
- Rollback verified (`test_B2`, `test_C1`): restores exact original `userEnteredValue.stringValue` (including surrounding whitespace `" 160 "`), verifies `raw_type == "string"` on readback, refuses on post-write value change or Drive File ID change, and refuses to certify when corrupt rollback leaves `numberValue`.
- Wrong-type & partial/uncertain recovery verified (`test_C2`): injected string `"160"` readback fails with `applied_verification_mismatch` (`type_mismatch`), partial write classifies `partial_or_conflicting` with `retry_allowed=False`, and `_reconcile_apply_cells` / `reconcile_batch_recovery` cannot certify by display equality.

---

## 4. Full Isolated Test Suite & CLI Smoke Summary

See `docs/TEST_SUMMARY_v2.2.8.1.txt` for shard-by-shard timings and exact command logs:
- **New v2.2.8.1 acceptance suite (`tests/test_v2281_typed_bpm_repair_preflight_hotfix.py`):** `12 passed, 0 failed, 0 skipped`
- **Focused regression suites (9 files incl. all 20 v2.2.7.1 OS-lock tests & 20 v2.2.8 tests):** `130 passed, 0 failed, 0 skipped`
- **Full regression suite (all 112 test files, 4 strictly disjoint isolated shards):** **`1,561 passed, 0 failed, 0 skipped, 0 xfailed, 0 errors`** (`1,549` baseline + `12` new) in `594.70s` wall time.
- **Installed CLI smoke (run from `/tmp` with isolated config/export dirs):** `musicvault --version` -> `musicvault 2.2.8.1`, `bpm-type-audit --help`, `sheet-batches --help`, `trust-benchmark --export`, and `export-status` all exited `0`.

---

## 5. Production Non-Mutation Status & Remaining Limitations

- **Production non-mutation:** All development, venv installation, CLI smoke, and full tests ran strictly inside isolated `/root/mv2281` and ephemeral temp directories. Production checkout `/root/Music-Organiser-Google-Drive-` (HEAD `5bad100ad4d448e11d0d173eb15cdce9d81d0b0c`), `/root/.config/musicvault/musicvault.db` (no WAL/SHM sidecars created), `.env` (`DRY_RUN=True`), `token.json`, `sheet_batch_journal.jsonl`, and all pre-existing files in `/sdcard/Download/MusicVault/Exports/` were verified byte-for-byte unchanged via pre/post SHA-256 comparison.
- **Offline vs Live boundary:** All tests ran offline against an API-shaped Google Sheets v4 fake transport. **The live repair is NOT proven live until the owner runs a supervised 2–3 cell pilot on the real spreadsheet.**
- **Independent workstreams untouched:** `DRY_RUN=True` remains in production `.env`. The 677 previously proposed acoustic BPM fills still require musical review, and the 34 previously reported parent moves still require fresh route verification; neither is authorized or modified by this hotfix.

---

## 6. Actual CLI Syntax & Supervised Owner Handoff (Termux / Debian PRoot)

No invented flags — every flag below matches `musicvault --help` in `v2.2.8.1`:

1. **Back up production DB (and verify no WAL/SHM):**
   ```bash
   cp -a ~/.config/musicvault/musicvault.db ~/.config/musicvault/musicvault.db.pre_v2281_$(date -u +%Y%m%dT%H%M%SZ).sqlite
   sha256sum ~/.config/musicvault/musicvault.db
   ```
2. **Fetch candidate branch and verify exact pinned SHA (do NOT pull into dirty state without checking):**
   ```bash
   cd ~/Music-Organiser-Google-Drive-
   git fetch origin release/v2.2.8.1
   git rev-parse FETCH_HEAD   # verify exact published SHA before checkout
   git checkout --detach FETCH_HEAD
   ```
3. **Install into authoritative `.venv` and verify version & safety settings:**
   ```bash
   .venv/bin/pip install --no-deps --no-build-isolation -e .
   .venv/bin/musicvault --version
   grep -E '^(DRY_RUN|ALLOW_PROVISIONAL_MOVES)=' ~/.config/musicvault/.env
   ```
4. **Read-only raw BPM type audit (verify unchanged baseline: 28 numeric / 89 string / 2,178 empty):**
   ```bash
   .venv/bin/musicvault bpm-type-audit --export
   ```
   Stop if counts differ from `28 / 89 / 2,178` or if any formula/protected/unknown anomalies appear.
5. **Fresh scoped 3-cell pilot repair proposal (exact verified IDs for `Tracks!E59`, `Tracks!E2138`, `Tracks!E96` — no accidental widening):**
   ```bash
   .venv/bin/musicvault bpm-type-audit --propose-repair \
     --file-id "<EXACT_ID_E59>" \
     --file-id "<EXACT_ID_E2138>" \
     --file-id "<EXACT_ID_E96>" \
     --label bpm_repair_pilot
   ```
   Record the exact printed `Queue file:` path as `QPATH` and `Queue digest:` as `QDIGEST` (do not rely on newest-file globs):
   ```bash
   QPATH="<exact printed Queue file path>"
   QDIGEST="<exact printed Queue digest>"
   ```
6. **Preview exact payload & verify original/target raw types (`string -> number`), filenames, and identical canonical BPM:**
   ```bash
   .venv/bin/musicvault sheet-batches --action preview --queue-path "$QPATH" --batch-id bpm_repair_pilot-b001
   .venv/bin/musicvault sheet-batches --action reconcile --queue-path "$QPATH"
   ```
   Confirm `bpm_repair_pilot-b001` shows `expected_before: 3`, `unknown: 0`, `other: 0`.
7. **Approve exact digest for that single batch:**
   ```bash
   .venv/bin/musicvault sheet-batches --action approve \
     --queue-path "$QPATH" \
     --confirm-sha256 "$QDIGEST" \
     --batch-id bpm_repair_pilot-b001
   ```
8. **Separate owner-authorized single-batch live run:**
   ```bash
   .venv/bin/musicvault sheet-batches --action run \
     --queue-path "$QPATH" \
     --batch-id bpm_repair_pilot-b001
   ```
   Confirm `Status: applied_verified  rows=3 cells=3` and `Read-back: verified verified=3 mismatched=0 type_verified=True`. Stop immediately on any refusal or mismatch and preserve the exported diagnostic JSON.
9. **Post-pilot raw audit, repeat-run zero-write check, and read-only reconcile:**
   ```bash
   .venv/bin/musicvault bpm-type-audit --export
   .venv/bin/musicvault sheet-batches --action run --queue-path "$QPATH" --batch-id bpm_repair_pilot-b001
   .venv/bin/musicvault sheet-batches --action reconcile --queue-path "$QPATH"
   ```
   Expected on unchanged baseline after the 3-cell pilot: **`numeric_integer: 31`, `string_integer: 86`, `empty: 2,178`**, zero unrelated mutations, and repeat-run prints `already verified; it is never replayed` with zero writes.
10. **Subsequent batches (only after owner verifies the 3-cell pilot):**
    Generate a fresh full repair proposal (`bpm-type-audit --propose-repair`) and preview/approve/run each `<=25`-row batch individually with digest-bound approvals and post-batch raw audits. Only after all 89 repairs independently verify (conditional on unchanged baseline and eligibility): **`117` numeric, `0` string, `2,178` empty** with identical canonical BPM values.
