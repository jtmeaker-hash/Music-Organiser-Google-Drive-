# MusicVault v2.2.7 — Release Report (Option B Consolidation & Production Recovery)

> [!IMPORTANT]
> **Release Gate Status**
> - **Gate 1 — Offline & Isolated Termux Release Validation:** **PASS** (`108` test modules, `1,509` passed, `0` failed, `0` errors, `0` skipped in `307.9s` on `isolated_venv_v227`, Python `3.13.5`, `ffmpeg 8.1.2`, `google-auth-oauthlib 1.2.1`, code commit `ee7148a2d436fdfe0f25c8098679c141c3083651`).
> - **Gate 2 — Owner-Approved Live Sheet Pilot (2 rows / 3 cleared cells):** **NOT AUTHORIZED**.
> - **Gate 3 — Owner-Approved Bounded Sheet Bulk (`<=25` rows/batch):** **NOT AUTHORIZED**.
> - **Gate 4 — Independent Owner-Approved Live Vault Parent-Move Pilot (2–5 tracks):** **NOT AUTHORIZED**.
>
> **v2.2.7 is NOT production-proven until independent code review completes and owner-approved live pilots (Gates 2–4) verify real Google Sheets and Google Drive effects.**

---

## 1. Candidate, Baseline & Ancestry

| Item | Value |
|---|---|
| Repository | `https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git` |
| Candidate branch | `release/v2.2.7` |
| Verified base | `531426e6938592746b19205c42aeed670a34632b` (`v2.2.6.1`, installed production baseline — untouched) |
| Rejected candidates (NOT installed / NOT based on) | `release/v2.2.6.2` (`30735f2427462e60737581db5c9080743737ccee`); `release/v2.2.6.3` (`c2de958fe55880a066fc1d558499b931687bfbf2`) |
| Historical reference (verified full SHA) | `release/v2.2.2.1` = `57d69f2641371fd4088177d5028c8de3ab477ae4` |
| Selective port from `30735f2` | `normalise_membership_role()` and `membership_role_contract()` only (with blank-`parent_id` edge-case fix) |
| Gate 1 verified code commit | `ee7148a2d436fdfe0f25c8098679c141c3083651` (5 incremental commits ahead of `531426e6`) |
| Final release commit (docs + changelog) | `HEAD` of `release/v2.2.7` (zero code diff from `ee7148a2`) |
| Annotated tag | `v2.2.7` (created only after Gate 1 PASS; `main` untouched) |
| Version string | `2.2.7` (`musicvault/__init__.py`, `setup.py`, `install.sh`) |
| SQLite schema | Unchanged (`SCHEMA_VERSION = 4`); zero schema migration or DB reset required |
| Recommended PR target | `release/v2.2.6.1` (clean diff for independent review; `main` is 107 commits behind `v2.2.6.1` and requires owner approval before merge) |

### Incremental Commit History (`531426e..release/v2.2.7`)

1. `3189d6b` — `F-10: isolate test exports/config before collection and fix OAuth 1.2.1 TimeoutError handling`
2. `849ee55` — `F-02/F-03/F-11: enforce shared licensing, truthful provenance, tempo/acoustic guards, canonical subgenre, and Vault membership`
3. `bfad36f` — `F-01/F-08/F-09: unified SQLite Sheet execution lane, read-only legacy journal reconciliation, metadata-only writes, and unique approval lifecycle`
4. `301cc0d` — `F-04/F-05/F-06/F-07: unified parent routing lane (Vault aliases & parity), chronological queue UX, concise menu, v2.2.7`
5. `ee7148a` — `F-04/Gate-1: grouped advanced menu catalog and full Gate 1 edge-case regressions`
6. `HEAD` — `docs: add MusicVault v2.2.7 changelog and release report`

---

## 2. `F-01`–`F-11` Verification Matrix

| ID | Root Cause | Patch Summary | Regression Test (failed pre-fix → passes post-fix) | Status | Remaining Caveat |
|---|---|---|---|---|---|
| **F-01** | Legacy `sheet_batch_journal.jsonl` cross-queue adoption deadlocked fresh queues; `recovery_decision` lines were filtered out; pre-write errors tainted state as `uncertain`; `manifest.status` emitted spurious `content_mismatch`. | Moved durable Sheet operation/recovery storage into SQLite `rollback_manifests` (`SCHEMA_VERSION = 4`), preserving legacy `sheet_batch_journal.jsonl` strictly byte-for-byte read-only. Added fingerprint-bound `not_written` recovery clearance, `PreWriteRefusalError` (`pre_write_refused`), `database_lock` concurrency protection, automatic refusal diagnostic JSON export, and honest `not_available` manifest classification. Files: `sheet_batch_queue.py`, `sheet_batch_recovery.py`, `sheets_sync.py`, `cli/v225.py`. | `test_f01_f08_legacy_recovery_fresh_retry_repeat_zero_rollback_and_reapply`, `test_gate1_crash_before_and_after_mutation_mixed_readback_and_legacy_queue_refusal` | **FIXED (Gate 1 PASS)** | Live reconciliation against production Google Sheet pending owner-approved Gate 2. |
| **F-02** | `library_authority.py` and `sheet_live.py` bypassed `licensing.resolve_cleared_families()`, `DISABLED_RESEARCH_PROVIDERS`, acoustic analyzer currency/confidence, and `tempo_resolution`, allowing 758 disabled/uncleared cells, 803 empty-provenance cells, 134 questionable acoustics, and 12 half-tempo BPMs. | Wired `load_authority_records()` to enforce `resolve_cleared_families()`, disabled providers, `is_provider_field_permitted()`, per-field acoustic currency (`bpm>=2.0.7`, `key>=2.2.0`) + `MEDIUM`/`HIGH` confidence floor, `tempo_resolution.resolve_tempo()`, independent eligible source rescue, and truthful structured provenance. Held blank provenance (`empty_structured_provenance`, keeping artist-derived HDRR hints advisory). Files: `library_authority.py`, `sheet_live.py`, `authority_contract.py`. | `test_f02_shared_licensing_disabled_providers_provenance_stale_acoustics_and_tempo` | **FIXED (Gate 1 PASS)** | See §2.1 domain revalidation on `2.0.7` BPM vs `2.2.0` Key. |
| **F-03** | `_norm_value("subgenre")` (`field_contract.py`) and `_authority_agrees("subgenre")` (`rules.py:1966`) called `canonical_genre()` instead of `canonical_subgenre()`, collapsing `Euphoric` and `Rawstyle` to `"hardstyle"` and silently bypassing manual locks / populated user subgenres as `already_correct`. | Switched both helpers to `canonical_subgenre()` so subgenre normalization stays distinct from parent-genre aliases. Files: `field_contract.py`, `rules.py`. | `test_f03_subgenre_values_agree_and_manual_lock_protection` (reproduces *Living Fast* conflict + manual lock block) | **FIXED (Gate 1 PASS)** | None in offline scope. |
| **F-04** | Menu 61/62 used lexicographic `sorted(files)[-1]` (selecting older `2.2.6` over `2.2.6.1`/`2.2.7`), aborted on a single corrupt JSON file, allowed executing incompatible old queues, and exposed a 64-item sprawling landing screen. | Added `discover_sheet_queues()` (sorted by validated manifest UTC timestamp + semantic version), per-file corrupt JSON skipping, pre-`v2.2.7` queue execution hold (`incompatible_legacy_queue`), and concise 7-item Core Workflow landing screen with grouped legacy `1–63` catalog under `a`. Files: `cli/v225.py`, `cli/menu.py`. | `test_f04_queue_discovery_sorting_corrupt_skip_and_legacy_hold`, `test_gate1_stale_foreign_approvals_col0_formula_unknown_readback_manual_lock_route_and_menu_e2e` | **FIXED (Gate 1 PASS)** | Menu `a` catalog preserves all legacy numbers (`<=76` cols for Termux). |
| **F-05 / F-06 / F-07** | Competing parent planners diverged from executor; `parent_route_batch` crashed/capped at `>25` tracks and used `field_level_eligibility=False`; Vault folder aliases (`Pop -> Pop & Alternative`, `Hip-Hop -> Hip-Hop & Rap`) were missing or mixed with source folders; `routing.py:251–290` had unreachable dead code after `return`; `parent_planner.py` double-counted `requires_live_verification`. | Consolidated `run_parent_plan` (live Drive) onto `parent_route_batch` with `master=True, max_items=0, field_level_eligibility=True, enforce_licensing=True` for unbounded previews (`>25`) and exact preview/executor parity (execution remains bounded to `<=25`). Added Vault-only `FolderInventory.resolve_vault_parent()` aliases, verified listing completeness check (`destination_folder_unknown` on incomplete read), `membership_conflict` hold, fixed `routing.py` dead code + licensing exclusion, and fixed `parent_planner.py` double-count. Files: `parent_route_batch.py`, `folder_inventory.py`, `parent_planner.py`, `routing.py`, `cli/v225.py`. | `test_f05_f06_f07_unified_parent_routing_30_tracks_aliases_and_parity`, `test_gate1_routing_incomplete_listing_duplicate_folders_conflicts_and_cli_parity` | **FIXED (Gate 1 PASS)** | Live Drive parent ancestry verification and 24 missing-folder creations require separate owner-approved Gate 4. |
| **F-08** | Reusing content digest as approval identity prevented fresh approved re-execution after a verified rollback of identical payload content. | Issued unique per-approval `approval_id` (`approval-<utc>-<uuid8>`) bound to exact queue/batch digests and SQLite operation lineage; repeated same approval stays idempotent (`nothing_to_do`), while verified rollback + fresh approval reapplies cleanly. Files: `sheet_batch_queue.py`, `cli/v225.py`. | `test_f01_f08_legacy_recovery_fresh_retry_repeat_zero_rollback_and_reapply`, `test_gate1_stale_foreign_approvals_col0_formula_unknown_readback_manual_lock_route_and_menu_e2e` | **FIXED (Gate 1 PASS)** | None in offline scope. |
| **F-09** | `sheet_live.py` failed to enforce whole-sheet `protectedRanges` (omitted `endRowIndex`/`endColumnIndex`), ignored `unprotectedRanges` exceptions, failed open on protection metadata read errors, didn't unwrap 2D header arrays, and `sheets_sync` could write non-metadata `Q:AA` audit cells. | Reused `sheets_sync.execute_approved_tracks_writes(..., metadata_only=True)` so ONLY explicitly approved metadata cells (`Genre`/`Subgenre`/`BPM`/`Key`) change. Enforced whole-sheet protection + conservative `unprotectedRanges`, fail-closed protection read (`CELL_UNKNOWN`), 2D header unwrapping, and arbitrary `drive_id_col_0` (including column `0`). Files: `sheets_sync.py`, `sheet_live.py`, `manual_state.py`. | `test_f09_whole_sheet_protection_drive_col_and_prewrite_refusal`, `test_gate1_protected_unprotected_exceptions_and_metadata_read_failure`, `test_gate1_stale_foreign_approvals_col0_formula_unknown_readback_manual_lock_route_and_menu_e2e` | **FIXED (Gate 1 PASS)** | Live Sheets UI spot-check pending Gate 2/3. |
| **F-10** | Tests touched production `/sdcard/Download/MusicVault/Exports/` via import-time default paths; `test_v226_oauth_headless.py` failed collection on `google-auth-oauthlib 1.2.1` (`WSGITimeoutError`); `auth.py:299` swallowed `TimeoutError` inside `except OSError`. | Added `pytest_configure` pre-collection isolation (`MUSICVAULT_DEFAULT_EXPORT_DIR`, `HOME`, `XDG_CONFIG_HOME`, `MUSICVAULT_CONFIG_DIR`) propagating to child subprocesses; wired `exports.py` override; added `WSGITimeoutError` compatibility shim; handled `except TimeoutError` before `OSError` in `auth.py`. Files: `tests/conftest.py`, `core/exports.py`, `auth.py`, `tests/test_v226_oauth_headless.py`. | `test_f10_default_export_dir_is_isolated_even_in_subprocess`, `tests/test_v226_oauth_headless.py` (9/9), pre/post SHA-256 integrity proof (0 bytes changed) | **FIXED (Gate 1 PASS)** | None. |
| **F-11** | `reliability.py:132` filtered `role='vault'` while SQLite stores `role='destination'`, silently hiding 1,453 Vault tracks; `30735f2`'s `membership_role_contract()` misclassified blank `parent_id` rows as `unknown`. | Ported `normalise_membership_role()` and `membership_role_contract()` to `library_scope.py` with `roles_seen` blank-`parent_id` fix; updated `reliability.py` SQL to accept `('vault', 'destination')` and hold dual-root conflicts explicitly. Files: `library_scope.py`, `reliability.py`. | `test_f11_membership_role_contract_and_reliability_sees_destination_vault_tracks` | **FIXED (Gate 1 PASS)** | Live Drive inventory re-sync not run (read-only snapshot used). |

### 2.1 Revalidated Audit Discrepancies & Real Bugs Found During Implementation

1. **Acoustic Analyzer Currency (`ACOUSTIC_FIELD_MIN_VERSIONS`, `musicvault/core/acoustic_evidence.py:42-49`):** Revalidating against source confirmed `ACOUSTIC_FIELD_MIN_VERSIONS = {"bpm": "2.0.7", "key": "2.2.0"}` (`v2.2.0` modified harmonic key DSP only). Therefore `v2.2.7` enforces per-field currency: `2.0.7` BPM measurements remain eligible when `MEDIUM`/`HIGH` confidence and passing `tempo_resolution`, while `2.0.7` keys (including `49` of `75` durable key rows) and `2.0.6.x` BPMs are held as `stale_acoustic_evidence`.
2. **Real OAuth Callback Bug (`musicvault/auth.py:299`):** Fixing `WSGITimeoutError` collection on `google-auth-oauthlib 1.2.1` exposed that `except (webbrowser.Error, OSError)` caught Python 3 `TimeoutError` (a subclass of `OSError`) and misreported loopback callback timeouts as port-8080 bind errors. Fixed by handling `except TimeoutError` before `OSError`.
3. **Additional `F-03` Subgenre Bug (`musicvault/core/rules.py:1966`):** `_authority_agrees("subgenre")` had the exact same `canonical_genre()` collapse bug as `field_contract.py`. Fixed both.
4. **Advisory Artist-Derived HDRR Hints (`21` rows held):** On the production snapshot, `21` subgenre proposals from `artist_derived` HDRR candidates (where `candidate_field_values()` intentionally withholds recording-level write provenance) are now cleanly held as `empty_structured_provenance` rather than written with blank provenance — preserving `F-02` advisory semantics while `9` `recording_specific` HDRR + `3` `discogs` placeholder replacements carry truthful provenance.

---

## 3. Architecture: Before vs. After & Entry-Point Inventory

```mermaid
flowchart LR
  subgraph BEFORE["Before (v2.2.6.1 — Split Policy & Competing Pipelines)"]
    B_POL["Unfiltered Authority / Multiple Normalizers"]
    B_S1["sheets_sync (v2.2.2.1)"]
    B_S2["master_sheets (v2.2.3)"]
    B_S3["sheet_field_plan (v2.2.5)"]
    B_S4["sheet_live + JSONL queue (v2.2.6.1 deadlock)"]
    B_P1["organizer / routing (dead code)"]
    B_P2["parent_route_batch (<=25 cap, no aliases)"]
    B_P3["master_parent (v2.2.3)"]
    B_P4["parent_planner (v2.2.6, double count)"]
    B_POL --> B_S1 & B_S2 & B_S3 & B_S4
    B_POL --> B_P1 & B_P2 & B_P3 & B_P4
  end

  subgraph AFTER["After (v2.2.7 — Option B Consolidation)"]
    A_POL["Single Policy & Provenance Contract\n(library_authority + licensing + field_contract + tempo_resolution + library_scope)"]
    A_SHEET["Single Sheet Execution Lane\nsheet_live + sheet_batch_queue -> SQLite rollback_manifests\n-> sheets_sync.execute_approved_tracks_writes(metadata_only=True)\n[legacy sheet_batch_journal.jsonl read-only]"]
    A_ROUTE["Single Parent Routing Lane\nparent_route_batch (field_level_eligibility=True, enforce_licensing=True)\n+ FolderInventory.resolve_vault_parent() Vault-only aliases\n[unbounded read-only preview, <=25 bounded execution]"]
    A_MENU["Concise Core Menu (60/61/62/56/25/20/19)\n+ Grouped Advanced/Legacy Catalog (a: 1-63)"]
    A_MENU --> A_POL
    A_POL --> A_SHEET
    A_POL --> A_ROUTE
  end
```

### 3.1 Sheet Pipelines Inventory (All 4)

| Legacy / Existing Pipeline | Module | v2.2.7 Role | Why Retained / Migration Path |
|---|---|---|---|
| **1. `sheets_sync`** (`v2.2.2.1`) | `musicvault/core/sheets_sync.py` | **Canonical low-level write & rollback engine** (`metadata_only=True`, `PreWriteRefusalError`) | Proven exact-cell read-back & rollback engine; now strictly metadata-only (no `Q:AA` writes). |
| **2. `sheet_live` + `sheet_batch_queue` + `sheet_batch_recovery`** | `sheet_live.py`, `sheet_batch_queue.py`, `sheet_batch_recovery.py`, `cli/v225.py` (`sheet-batches`, Menu `60/61/62`) | **Canonical Sheet preview, batching, SQLite durability, recovery & execution lane** | Drives `sheets_sync(..., metadata_only=True)` under one SQLite `rollback_manifests` authority while preserving legacy JSONL read-only. |
| **3. `sheet_field_plan`** (`v2.2.5`) | `musicvault/core/sheet_field_plan.py` (`sheet-field-plan`, Menu `55`) | **Read-only diagnostic summary** | Consumes canonical `load_authority_records()` + `sheet_live`; never writes; directs operators to Menu `60`. |
| **4. `master_sheets`** (`v2.2.3`) | `musicvault/core/master_sheets.py` (`master-sheet-*`, Menu `27/28/29`) | **Legacy compatibility (deprecated in menu)** | Labelled `[legacy -> prefer 60/61/62]` inside `a` Advanced catalog; retained for historical rollback/diagnostic parity only; uses canonical `field_contract` / `sheets_sync`. |

### 3.2 Parent Routing Pipelines Inventory (All 4)

| Legacy / Existing Pipeline | Module | v2.2.7 Role | Why Retained / Migration Path |
|---|---|---|---|
| **1. `parent_route_batch`** (`v2.2.2.1`) | `musicvault/core/parent_route_batch.py` (`parent-route-plan`/`execute`, `parent-plan`, Menu `56` / `25`) | **Canonical parent planner & bounded executor** (`master=True, max_items=0` preview; `<=25` execution; `field_level_eligibility=True`, `enforce_licensing=True`) | Single engine guarantees exact preview/executor parity, Vault-only aliases, verified listing completeness, and SQLite read-back membership updates. |
| **2. `routing` + `drive_moves`** | `musicvault/core/routing.py`, `drive_moves.py` | **Canonical per-track route assessment & move primitive** | Shared helper layer invoked by `parent_route_batch`; unreachable dead code fixed and licensing enforcement added. |
| **3. `parent_planner`** (`v2.2.6`) | `musicvault/core/parent_planner.py`, `folder_inventory.py` | **Offline/unconnected fallback & `FolderInventory` provider** | Supplies `FolderInventory.resolve_vault_parent()` Vault-only alias contract and offline/no-Drive fallback diagnostics when Drive credentials are absent; double-count fixed. |
| **4. `organizer` / `master_parent`** (`v2.0` / `v2.2.3`) | `organizer.py`, `master_parent.py` (Menu `24/38/39/45`) | **Legacy compatibility & rollback/reconcile support** | Retained in `a` Advanced catalog for legacy read-only diagnostics and existing manifest rollback (`38/39`); primary routing workflow uses Menu `56` + `25`. |

### 3.3 Operator Menu & CLI Mapping

- **Primary Core Menu (default landing screen, `<=76` cols):** `60` (Sheets prepare), `61` (Sheets approve & run 1 batch), `62` (Sheets verify/reconcile/recover), `56` (Parent routing preview via `parent_route_batch`), `25` (Parent routing execute `<=25`), `20` (Verified SQLite backup), `19` (Status/licensing/exports), `a` (Grouped Advanced / Legacy catalog `1–63`), `0` (Exit).
- All 90 CLI subcommands and legacy numeric menu shortcuts `1–63` remain directly callable for backward compatibility without bypassing v2.2.7 licensing, provenance, protection, or approval guards.

---

## 4. Quantitative Eligibility Recalculation Baseline (Offline, Zero New Scans)

Recalculated against consistent read-only SQLite backup (`musicvault_snapshot_ro.db`, `2026-12-09T05:39:07Z`) and the `2026-12-09T16:23:47Z` live Sheet snapshot (`2,295` tracks / `9,180` metadata cells) under the owner's unchanged production `.env` policy:
- `PROVIDER_TERMS_CLEARED=False`
- `TERMS_CLEARED_PROVIDERS=discogs`
- `DISABLED_RESEARCH_PROVIDERS=sonovault`
- Cleared families: `artist_rule`, `discogs`, `embedded`, `hdrr`, `local_acoustic`, `manual`, `musicbrainz`

### 4.1 Sheet Eligibility Before (`v2.2.6`) vs. After (`v2.2.7`)

| Metric (Denominator: `2,295` tracks / `9,180` cells) | Before (`v2.2.6` snapshot) | After (`v2.2.7` recalculated) | Net Change / Explanation |
|---|---:|---:|---|
| **Queued Write Cells** | `1,689` (`1,146` rows) | **`706`** (`685` rows) | `-983` cells (`-461` rows): disabled/uncleared providers, stale pre-2.2.0 keys, half-tempo conflicts, and blank-provenance hints removed |
| — BPM writes | — | `661` | Integer BPM only; `0` Hardstyle/Hardcore/DnB half-tempo proposals (19 `<105` BPM writes are genuine Hip-Hop/Pop/Dance/Unclassified) |
| — Key writes | — | `33` | Current `2.2.0` `MEDIUM`/`HIGH` `local_acoustic` only (`2.0.7` stale keys held) |
| — Subgenre writes | — | `12` | All `12` are placeholder replacements (`9` recording-specific `hdrr`, `3` `discogs`) |
| — Genre writes | — | `0` | All `385` cleared genres are already on Sheet (`345 already_correct`) or held (`40 unknown_origin_populated_value`) |
| — Category split | — | `694` fill / `12` placeholder / `0` correction | Zero silent overwrites of populated cells |
| **Empty Structured Provenance in Writes** | `803` | **`0`** | `100%` truthful structured provenance (`694 local_acoustic`, `9 hdrr`, `3 discogs`) |
| **Provider-Blocked Writes (`SonoVault`/`Audiometa`)** | `758` | **`0`** | Enforced via `resolve_cleared_families()` + `DISABLED_RESEARCH_PROVIDERS` |
| **Questionable Acoustic / Stale `2.0.7` Key Writes** | `134` | **`0`** | Held as `stale_acoustic_evidence` (`82`) or below confidence floor |
| **Hardstyle/Hardcore/DnB Half-Tempo BPM Writes** | `12` | **`0`** | Held via `tempo_resolution` (`63 tempo_conflict` holds) |
| **Held Cells (Total)** | `1,865` | **`3,707`** | `provider_disabled_by_policy: 1,874`, `placeholder_without_resolved_value: 1,022`, `provider_terms_not_cleared: 559`, `stale_acoustic_evidence: 82`, `unknown_origin_populated_value: 78`, `tempo_conflict: 63`, `empty_structured_provenance: 21`, `stale_or_unverified_identity: 8` |
| **No-op Cells (Total)** | `5,626` | **`4,767`** | `no_resolved_value: 4,244`, `already_correct: 523` |
| **Reconciliation Check** | `1,689 + 1,865 + 5,626 = 9,180` | **`706 + 3,707 + 4,767 = 9,180`** | Exact zero-drift cell conservation |

### 4.2 Reassessment of Reported `179` False `already_correct` No-Ops (`F-03`)

| v2.2.7 Reclassified Outcome | Count | Explanation |
|---|---:|---|
| `noop:already_correct` (confirmed valid) | `140` | Genuine parent-genre alias matches (e.g., `Hip-Hop & Rap` ↔ `Hip-Hop`, `Pop & Alternative` ↔ `Pop`) |
| `hold:unknown_origin_populated_value` | `30` | Previously masked subgenre conflicts (e.g., `Euphoric` vs `Rawstyle` on *Living Fast*) — now protected from silent no-op/override |
| `hold:empty_structured_provenance` | `9` | Artist-derived HDRR subgenre hints conflicting with existing subgenres — now held instead of falsely matching |

### 4.3 Membership & Parent Routing Recalculation (`F-05`/`F-06`/`F-07`/`F-11`)

- **Membership (`2,295` tracks, mutually exclusive):** `1,453` `vault` (`destination`), `842` `source`, `0` `conflict`, `0` `unknown`. Exact match with baseline (`0` drift).
- **Parent Routing (offline cleared authority + Vault alias map; live Drive verification required before execution):**
  - `v2.2.6` unfiltered metadata-eligible: `323` (included `129` disabled-provider-only).
  - **`v2.2.7` cleared metadata-eligible:** **`385`** (`324` vault, `61` source). Removing disabled SonoVault eliminated false cross-provider conflicts and rescued cleared Discogs/MusicBrainz parent genres.
  - **Held (`1,910` tracks):** `no_eligible_parent_genre: 1,244`, `provider_disabled_by_policy: 487`, `provider_terms_not_cleared: 177`, `unverified_identity: 2`.
  - **Existing Vault folder matches (`361` tracks):** `Hardstyle: 105`, `Pop & Alternative: 83` (via `Pop` alias), `Hardcore: 62`, `House: 32`, `Drum & Bass: 23`, `Country: 20`, `Rock: 13`, `Hip-Hop & Rap: 9` (via `Hip-Hop` alias), `Techno: 9`, `Dubstep & Bass: 5`.
  - **Missing Vault folders requiring separate creation approval (`24` tracks):** `Happy Hardcore: 16`, `Trance: 5`, `Electro: 2`, `Soul: 1`.
- **Gate 2 Clean Cleared Pilot Pool:** `652` single-cell cleared fill rows and `21` two-cell cleared fill rows available for future owner-approved 2-row / 3-cell pilot selection (replacing SonoVault-only *Saving Light*).
- **Isolated Export Artifacts (redacted hashed IDs, zero touches to live Exports):**
  - JSON summary: `<artifact-dir>/scratch/v227_exports/eligibility_recalc_v227_20261210.json`
  - Per-field CSV (`9,180` rows): `<artifact-dir>/scratch/v227_exports/eligibility_recalc_v227_per_field_20261210.csv`

---

## 5. Gate 1 Verification Commands, Timings & Results

| Check | Command (Isolated Clone `worktree_v227`) | Result & Timing |
|---|---|---|
| **Pre-fix baseline reproduction** (`3189d6b`) | `PYTHONPATH=. .venv/bin/python -m pytest tests/test_v227_option_b_regressions.py -q` | **`7 failed, 1 passed`** (`test_f10` passed; `F-01`–`F-09`, `F-11` deterministically reproduced) |
| **Isolated venv editable install & `/tmp` import check** | `cd /tmp && isolated_venv_v227/bin/python -c "import musicvault; print(musicvault.__version__, musicvault.__file__)" && isolated_venv_v227/bin/musicvault --version` | **`2.2.7`** from `worktree_v227/musicvault/__init__.py`; `musicvault 2.2.7` (`exit 0`) |
| **Tooling & native dependencies** | `python3 --version && ffmpeg -version \| head -n 1 && isolated_venv_v227/bin/python -m pytest --version` | `Python 3.13.5`, `ffmpeg version 8.1.2`, `pytest 8.3.5`, `google-auth-oauthlib 1.2.1` |
| **Final Gate 1 full test suite** (`ee7148a`, 8 workers) | All `108` modules in `tests/test_*.py` via `isolated_venv_v227/bin/python -m pytest <file> -q --tb=short` | **`108/108` modules OK — `1,509 passed, 0 failed, 0 errors, 0 skipped` in `307.9s`** (incl. `test_v206_acoustic_licensing_and_orchestration.py` with real `ffmpeg 8.1.2`: `8 passed in 97.3s`; `test_v227_option_b_regressions.py`: `12 passed in 10.8s`) |

### 5.1 Transparent Note on Historical Test Updates (Zero Skipped / Zero Relaxed)

Four existing test modules required surgical updates strictly reflecting intentional `v2.2.7` contract fixes (zero assertions removed or skipped):
1. `tests/test_stage1_installer.py`: updated version banner expectation from `2.2.6.1` to `2.2.7`.
2. `tests/test_v225_rc2_integration.py`: updated default `_track()` helper provider from unlicensed `SonoVault` to cleared CC0 `MusicBrainz` (`F-02`; `SonoVault` blocking is pinned in `test_f02`).
3. `tests/test_v2261_execution_hotfix.py`: updated private `_journal()` helper to read `load_combined_sheet_history(db, path)` (since legacy JSONL is now read-only under `F-01`) and line 391 to assert truthful `"musicbrainz"` provenance instead of empty `""`.
4. `tests/test_v217_cli_wiring.py` & `tests/test_v223_cli_menu.py`: fed `["a", "0"]` instead of `["0"]` so both tests verify the concise `CORE WORKFLOW` landing screen **and** every single legacy heading/option assertion (`<=80` cols, zero writes) inside the grouped `a` catalog (`test_v225_workstreams.py` passed 64/64 unmodified).

---

## 6. Production Integrity Verification (Pre vs. Post SHA-256)

Every production path was hashed before work began (`pre_work_integrity.json`) and re-verified after all commits and full-suite test runs (`post_work_integrity.json`):

| Production Asset | Size (Bytes) | Pre-Work SHA-256 | Post-Work SHA-256 | Diff |
|---|---:|---|---|---|
| Installed repo HEAD (`/root/Music-Organiser-Google-Drive-`) | — | `531426e6938592746b19205c42aeed670a34632b` | `531426e6938592746b19205c42aeed670a34632b` | **NONE** |
| Pre-existing untracked files (`5` files: `35.`, `completion_pre_223.*`, `metadata_report_222.json`, `parent_route_plan_222.json`) | unchanged | exact match (`5/5`) | exact match (`5/5`) | **NONE** |
| `/root/.config/musicvault/musicvault.db` (+ `70` backup files) | `35,786,752` | `c9fbecb34ecb3ab4473613bc94466916a4e5d43e47c5fc1c6a30c8a878096a52` | `c9fbecb34ecb3ab4473613bc94466916a4e5d43e47c5fc1c6a30c8a878096a52` | **NONE** |
| `/sdcard/Download/MusicVault/Exports/sheet_batch_journal.jsonl` | `1,456` | `1379583a0ff55645900a147f6707fba81c317f3efb08bb078c1d9e390c96f183` | `1379583a0ff55645900a147f6707fba81c317f3efb08bb078c1d9e390c96f183` | **NONE** |
| `/sdcard/Download/MusicVault/Exports/export_manifest.json` | `3,643` | `7a91446e84534a6f69948e62eba90e39b5bffb782a9fe0f56622046212d6dac6` | `7a91446e84534a6f69948e62eba90e39b5bffb782a9fe0f56622046212d6dac6` | **NONE** |
| All other `20` files in `/sdcard/Download/MusicVault/Exports/` | unchanged | exact match (`22/22` total) | exact match (`22/22` total) | **NONE** |

**Verified result: `0` bytes modified across all production directories, databases, and exports.**

---

## 7. Migration, Rollback & Termux Installation Guide (Do NOT Run Until Approved)

### 7.1 Zero-Schema-Migration & Rollback Contract

- **Database schema:** Unchanged (`SCHEMA_VERSION = 4`). New Sheet operation/recovery state uses additive namespaced records inside the existing `rollback_manifests` table (`sheet_batch_op_*`, `sheet_batch_recovery_*`). Legacy `sheet_batch_journal.jsonl` is never modified or deleted.
- **Reversible rollback:** Take a verified backup via `.venv/bin/musicvault backup --label pre_v227` before upgrading. Rolling back to `v2.2.6.1` requires only `git checkout 531426e6 && .venv/bin/pip install --no-build-isolation --no-deps -e .` (plus restoring the pre-upgrade SQLite backup if desired).

### 7.2 Important Termux Binary Distinction (`F-10`)

Three `musicvault` executables exist on this Termux/Debian PRoot host:
1. **`/root/Music-Organiser-Google-Drive-/.venv/bin/musicvault`** — **AUTHORITATIVE** PRoot virtualenv with pinned dependencies (`Python 3.13.5`, `google-auth-oauthlib 1.2.1`). **Always use this binary.**
2. `/usr/local/bin/musicvault` — PRoot system Python with stale editable metadata (`musicvault-2.1.7.3.dist-info`) lacking `.venv` dependencies. **Do NOT use.**
3. `/data/data/com.termux/files/usr/bin/musicvault` — outer Termux Python with stale `musicvault-2.0.0.dist-info`. **Do NOT use.**

### 7.3 Exact Termux Deployment & Verification Commands (After Independent Review & Owner Approval)

```bash
# 1. Take verified SQLite backup using current baseline BEFORE changing code
cd /root/Music-Organiser-Google-Drive-
.venv/bin/musicvault backup --label pre_v227

# 2. Fetch and checkout the reviewed candidate tag (preserving untracked files)
git fetch origin --tags
git checkout v2.2.7

# 3. Refresh editable install inside the authoritative .venv ONLY
.venv/bin/pip install --no-build-isolation --no-deps -e .

# 4. Verify installed version and import path from outside the repo directory
cd /tmp
/root/Music-Organiser-Google-Drive-/.venv/bin/musicvault --version
/root/Music-Organiser-Google-Drive-/.venv/bin/python -c "import musicvault; print(musicvault.__version__, musicvault.__file__)"
# Expected: musicvault 2.2.7 and .../Music-Organiser-Google-Drive-/musicvault/__init__.py

# 5. Read-only reconciliation of legacy Dec 9 pilot record (zero writes)
cd /root/Music-Organiser-Google-Drive-
.venv/bin/musicvault sheet-batches --action recover --batch-id pilot-b001
```

---

## 8. Known Issues & Remaining Caveats

1. **Live Production Gates (`Gates 2–4`) Not Run:** All verification to date used isolated fixtures, stateful fake Google APIs, and a read-only SQLite copy. Live Google Sheets API behavior, live Sheet cell protections, and live Google Drive parent ancestry have not yet been executed under `v2.2.7`.
2. **Legacy `v2.2.6` / `v2.2.6.1` Queue Artifacts Held by Design:** Existing Dec 9 queue JSON files in `/sdcard/Download/MusicVault/Exports/` are deliberately blocked from live execution (`incompatible_legacy_queue`) until a fresh `v2.2.7` preview is prepared under enforced licensing/provenance rules.
3. **`main` Branch Divergence:** `origin/main` remains 107 commits behind `v2.2.6.1`. Review `release/v2.2.7` against `release/v2.2.6.1` first; merging into `main` requires explicit owner approval.
4. **Missing Vault Folders (`24` tracks):** `Happy Hardcore` (16), `Trance` (5), `Electro` (2), and `Soul` (1) do not exist under the Vault root in the Dec 9 snapshot and require a separate explicit folder-creation approval after live Drive verification during Gate 4.

---

## 9. Next Action for the Owner

Ask an independent reviewer (e.g., Freebuff) to inspect the PR diff `release/v2.2.6.1...release/v2.2.7` (tag `v2.2.7`) and confirm Gate 1 reproduction; once you approve deployment, run the 5 Termux commands in §7.3 to install `v2.2.7` into `.venv` and run the read-only recovery check before scheduling Gate 2.
