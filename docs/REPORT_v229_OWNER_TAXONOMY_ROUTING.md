# MusicVault v2.2.9 RC3 Follow-Up — Owner Taxonomy Routing Candidate Report

**Date:** 2026-12-15  
**Candidate Branch:** `routing/v229-rc3-owner-taxonomy`  
**Pinned Base:** `origin/release/v2.2.9-rc3` (`65688ce3fb0323082fbabb156af7752150c098e5`)  
**Protected `origin/main`:** `1c9499000e89a5f502452a2d9f4dcf382be50b4e` (untouched)  
**Package Version / Schema:** `2.2.8.1` / SQLite schema `4` (unchanged; zero schema migration required)  
**Verdict:** **Candidate ready for owner read-only preflight** | **Production execution: HOLD**

---

## 1. Mission & Summary

This isolated candidate adds an opt-in owner organisation taxonomy routing policy (`hardstyle_happy_hardcore`, default `default` preserving existing behaviour for all other users) so that exact whole-label `Happy Hardcore` and `UK Hardcore` tracks route physically to `Music Vault/Hardstyle/Happy Hardcore` while keeping musical classification and raw provider evidence completely untouched.

Key guarantees implemented and verified:

1. **Opt-In Owner Organisation Policy (`musicvault/core/owner_taxonomy.py`):**
   - `OWNER_TAXONOMY_POLICY` / `--owner-taxonomy-policy` supports `default` (existing behaviour) and `hardstyle_happy_hardcore` (`owner_taxonomy_v1`).
   - Exact whole-label alias matching ONLY via established `musicvault.core.matcher.norm()`: `happyhardcore` and `ukhardcore`. Zero substring matching on `Hardcore`, `Hardstyle`, `Mainstream Hardcore`, `Deep Happy Hardcore`, or hybrids.
   - Alias agreement (`Happy Hardcore` + `UK Hardcore`) resolves consistently as musical parent `Happy Hardcore` (never treated as disagreement).
   - Musical classification (`metadata.genre`, `parent_route.parent`, `candidates` table) is never relabeled as `Hardstyle`; organisation routing (`organisation.org_parent`, `organisation.org_subgenre`, `organisation.org_path`, `destination_path`) is kept strictly separate in diagnostics and plan exports.
   - Weak, text-only, ineligible, or conflicting evidence never triggers the override; explicit manual locks and ambiguous/conflicting manual Sheet intent are respected and held closed; subgenre is never made mandatory for unrelated tracks.
2. **Strict Live Nested Destination Resolution (`musicvault/core/routing.py`, `musicvault/core/vault_folders.py`):**
   - Resolves `Hardstyle/Happy Hardcore` ONLY after proving `Hardstyle` is a unique live direct child of configured Vault, `Happy Hardcore` is a unique live non-trashed direct child of that `Hardstyle` folder, both Vault and nested folder listings are complete, and ancestry is non-overlapping.
   - Missing, ambiguous, incomplete, or mismatched folders fail closed (`held_missing_custom_nested_destination`, `held_ambiguous_destination`, `held_incomplete_nested_listing`, `destination_folder_unknown`). Never falls back to Vault root, `Hardstyle` alone, or legacy `Hardcore/Happy Hardcore`, and never proposes creating a top-level `Happy Hardcore` or `UK Hardcore` folder.
   - Execution preflight re-verifies live destination identity and parent ancestry (`Hardstyle` direct child of Vault, `Happy Hardcore` direct child of `Hardstyle`) before any Drive PATCH; trashed or reparented destinations refuse execution with zero moves.
   - Approval digest (`decision_digest` and `plan_sha256`) binds organisation policy version, destination path, parent folder ID, ancestry, evidence/authority, and licensing policy; legacy/default plans and tampered policy plans cannot cross-execute.
3. **Read-Only Legacy Folder Audit (`audit-legacy-nested-folder`):**
   - Separate read-only inspection of `Hardcore/Happy Hardcore` (`audit_legacy_nested_folder`) reporting exact folder IDs, direct files, and subfolders with zero relocations or Drive writes.
4. **Narrow Exact-ID Parent Genre Confirmation (`manual-parent-confirm` & `manual-classify --file-id`):**
   - Adds exact-ID allowlisting to `manual-classify` (explicitly skipping unrelated pending manual Sheet rows and reporting `skipped_unselected_intent_rows`).
   - Adds narrow `manual-parent-confirm` preview/apply workflow (`plan_manual_parent_confirmation` / `apply_manual_parent_confirmation`) verifying exact Tracks sheet row and `expected_before_genre`, requiring exact allowlist, matching `preview_hash`, JSONL journal, `DRY_RUN=false`, and `MANUAL_CLASSIFY_APPLY_ENABLED=true` (or `SUBGENRE_SYNC_APPLY_ENABLED=true`). Writes ONLY `field_decisions` `USER_LOCKED` `genre` for allowlisted IDs; preserves all raw provider evidence, unrelated fields, Sheet cells, and Drive locations.
5. **Planner Parity, Real Progress Heartbeat & Licensing Disclosure:**
   - Integrated consistently across `routing.py`, `parent_route_batch.py`, `master_parent.py`, `vault_folders.py`, `manual_classify.py`, `cli/v223.py`, `cli/commands.py`, and `__main__.py`.
   - Preserves 25-item internal batch cap, journal-before-mutation, one attempt per ID, readback-before-local-finalization, no retry of uncertain outcomes, no flattening of already-correct descendants, and journal-bound rollback.
   - Emits real, non-fabricated per-ID progress telemetry (`evaluated/total`, `ready`, `held`, `already_correct`, actual `elapsed_seconds` and `throughput_per_minute`).
   - Supports manifest-driven ID loading (`--manifest` + `--manifest-disposition`) and flat UTF-8 CSV export (`--export-csv`) directly to `/sdcard/Download`.
   - Explicitly discloses `enforce_licensing` on every preview (default `false` matching prior RC3 previews unless `--enforce-licensing` is passed; licensing safeguards preserved and tested).

---

## 2. Verified Evidence Anchors (Read-Only)

| Artifact | Path | Verified SHA-256 | Match |
|---|---|---|---|
| Owner Approval Manifest v4 | `/storage/emulated/0/Download/RC3_Approved87_v4_Manifest_20261213T094911Z.json` | `2aad062aa3667f93e22ec6d4ecd03f5b7d3d9c84e2c36a739bc1816cd2f9493b` | Exact |
| Original Master Plan | `/storage/emulated/0/Download/RC3_Full_Master_Plan_20261213T090511Z.json` | `6b1d399f01f17ef93158df294b0ad40ea8801045921be719fa0d9b152bcf4767` | Exact |
| Completed 63 Journal | `/storage/emulated/0/Download/RC3_Reviewed63_Journal_20261213T095350Z.jsonl` | `d3429fdb95382b275f831789acfdf6d9b421d42d719769fe6c8407452aa5aff9` | Verified |

Manifest record breakdown confirmed: `preview=63` (completed), `unselected=26` (must remain excluded), `hold_custom_nested_route=23` (22 source + 1 Vault correction `1R9ulqPEHWIcOLFNEVhGWw1bXvnOmAB12` `01 Like a Drug.wav`), `hold_genre_correction=1` (`17UJ1PxWmXridEArHBVAt0wA8Qrd7alRX` `Tunnel Vision - Restricted, Nik Sitz.flac`, `Hardstyle -> Techno`).

---

## 3. Offline Read-Only Snapshot Replay (Not a Live Gate)

> **Important disclosure:** Executed offline against an isolated read-only copy of the owner's snapshot DB (`chmod 0444`) with a synthetic folder map matching the observed folder IDs (`Vault=1qqzURCAV4CYCs1xmYHQv0nZXhmfLCxmi`, `Hardstyle=1y8iA93f05HJZLT07MKKi3b8-n_J-tl96`, `Hardstyle/Happy Hardcore=19LXSZguwzK3r_Hn8wlhNVi4onSyZA0Dz`, `Techno=185RuCfbk7I0r_IpQhdwm9FoC14FTSIhY`, `Trance=1v6OVFQEppxbc1oRFtvHYGOvL2cLEQy55`) and **without** contacting live Google Drive or Google Sheets. This does **not** satisfy live preflight gates.

- **23 Happy Hardcore IDs (`hold_custom_nested_route`):** `23/23` resolved with `parent_route.eligible=True`, `metadata.genre='Happy Hardcore'` (unchanged), `organisation.override_applied=True`, and `destination_path='Hardstyle/Happy Hardcore'` (`19LXSZguwzK3r_Hn8wlhNVi4onSyZA0Dz`).
- **1 Tunnel Vision ID (`17UJ1PxWmXridEArHBVAt0wA8Qrd7alRX`, `hold_genre_correction`):** currently resolves to `metadata.genre='Hardstyle'` -> `Hardstyle`, confirming it requires the owner's separate `manual-parent-confirm` (`Hardstyle -> Techno`) before planning its route to `Techno`.
- **26 unselected IDs & 63 already-verified moved IDs:** excluded by `--manifest-disposition hold_custom_nested_route` (and already-moved Vault tracks are additionally detected as `already_correct` by live parent ancestry).

---

## 4. Test Verification Summary

- **New acceptance & regression suite (`tests/test_v229_owner_taxonomy_routing.py`):** **11 passed, 0 failed** (`18.89s`) covering exact aliases (`Happy Hardcore`, `UK Hardcore`, case/spacing variants), zero substring matching (`Hardcore`, `Hardstyle`, `Mainstream Hardcore`, `Deep Happy Hardcore`, hybrids), alias agreement, raw evidence & musical classification preservation, weak/conflicting/manual-drift holds, strict nested folder resolution (ignoring root-only `Happy Hardcore` and legacy `Hardcore/Happy Hardcore`, holding absent/ambiguous/incomplete/reparented folders), source -> nested Vault, wrong Vault parent -> nested Vault, already-correct direct & descendant no-ops (never flattened), digest binding across policy/path/ancestry, stale Sheet fail-closed, unknown transport (1 attempt, never retried), journal-bound rollback, licensing disclosure & enforcement, unchanged ordinary routes (`Hardstyle`, `Techno`, `Trance`, `Hardcore`), narrow exact-ID `manual-parent-confirm` & allowlisted `manual-classify --file-id`, read-only legacy `Hardcore/Happy Hardcore` audit, real non-fabricated per-ID planner progress counters, and real CLI entrypoint smoke (`--version` and `--help` across all subcommands).
- **Full candidate RC3 regression suite (`pytest -q --tb=short` in `/root/mv_owner_taxonomy_venv`):** **1,662 passed, 0 failed, 0 warnings** (`1,651` RC3 baseline tests + `11` new acceptance tests; wall time `28m13s` / pytest `3098.03s` while sharing CPU during part of run).
- **Production integrity:** Owner checkout (`~/mv_local_v030`), existing venvs, production DB, `.env`, `token.json`, `origin/main`, `origin/release/v2.2.9-rc3`, and `origin/app/local-v0.3.0-move-review-candidate` remain completely untouched.

---

## 5. Copy-Paste Termux Commands (Backup, Isolated Install & Read-Only Owner Preflights)

> **Safety reminder:** All commands below run strictly in an **isolated** virtualenv (`~/mv_owner_taxonomy_val_venv`) against a **read-only backup snapshot** of your production DB (`VAL_CFG`) or strictly read-only preview modes. Production `.venv`, production DB, Google Drive, and Google Sheets are **never mutated**. Live execution gate remains **HOLD** until you inspect the fresh exports and approve explicitly.

### Step 1: Backup Current Production State & Install Isolated Candidate

```bash
set -euo pipefail
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT_DIR="/sdcard/Download"
BACKUP_DIR="$HOME/mv_backups/pre_owner_taxonomy_${TS}"
mkdir -p "$BACKUP_DIR"

# 1. Back up current DB & .env (never modify originals)
cp -p "$HOME/.config/musicvault/musicvault.db" "$BACKUP_DIR/musicvault.db"
cp -p "$HOME/.config/musicvault/.env" "$BACKUP_DIR/.env"
sha256sum "$BACKUP_DIR/musicvault.db" > "$OUT_DIR/MV_DB_Backup_${TS}.sha256"

# 2. Clone isolated candidate checkout + venv (production .venv untouched)
git clone --branch routing/v229-rc3-owner-taxonomy --single-branch \
  https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git \
  "$HOME/mv_owner_taxonomy_val_${TS}"
python3 -m venv "$HOME/mv_owner_taxonomy_val_venv"
"$HOME/mv_owner_taxonomy_val_venv/bin/pip" install --no-deps -e "$HOME/mv_owner_taxonomy_val_${TS}"

# 3. Verify installed commit & CLI entrypoint
git -C "$HOME/mv_owner_taxonomy_val_${TS}" rev-parse HEAD
"$HOME/mv_owner_taxonomy_val_venv/bin/musicvault" --version

# 4. Prepare isolated read-only validation config dir using DB snapshot + live read-only OAuth
VAL_CFG="$HOME/mv_owner_taxonomy_cfg_${TS}"
mkdir -p "$VAL_CFG"
cp -p "$BACKUP_DIR/musicvault.db" "$VAL_CFG/musicvault.db"
cp -p "$HOME/.config/musicvault/.env" "$VAL_CFG/.env"
cp -p "$HOME/.config/musicvault/token.json" "$VAL_CFG/token.json"
[ -f "$HOME/.config/musicvault/credentials.json" ] && cp -p "$HOME/.config/musicvault/credentials.json" "$VAL_CFG/credentials.json"
```

### Step 2: Manifest-Driven Read-Only Preflight for the 23 Happy Hardcore IDs (Source + Vault Scope)

*(Supplies exact IDs directly from `RC3_Approved87_v4_Manifest_20261213T094911Z.json` via `--manifest` + `--manifest-disposition hold_custom_nested_route`; excludes the 26 unselected IDs and never touches the 63 already-moved tracks. Exports timestamped JSON + CSV directly into `/sdcard/Download`.)*

```bash
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT_DIR="/sdcard/Download"
MANIFEST="$OUT_DIR/RC3_Approved87_v4_Manifest_20261213T094911Z.json"

# Read-only preview (licensing policy disclosed as off to match RC3 baseline; add --enforce-licensing to test strict licensing)
MUSICVAULT_CONFIG_DIR="$VAL_CFG" "$HOME/mv_owner_taxonomy_val_venv/bin/musicvault" \
  master-parent-plan \
  --mode all \
  --scope all \
  --manifest "$MANIFEST" \
  --manifest-disposition hold_custom_nested_route \
  --owner-taxonomy-policy hardstyle_happy_hardcore \
  --verbose \
  --export-json "$OUT_DIR/RC3_OwnerTax_23HH_Plan_${TS}.json" \
  --export-csv  "$OUT_DIR/RC3_OwnerTax_23HH_Plan_${TS}.csv"
```

### Step 3: Separate Read-Only Audit of Legacy `Hardcore/Happy Hardcore` (Zero Relocations)

```bash
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT_DIR="/sdcard/Download"

MUSICVAULT_CONFIG_DIR="$VAL_CFG" "$HOME/mv_owner_taxonomy_val_venv/bin/musicvault" \
  audit-legacy-nested-folder \
  --parent-name "Hardcore" \
  --child-name "Happy Hardcore" \
  --export-json "$OUT_DIR/RC3_Legacy_Hardcore_HH_Audit_${TS}.json" \
  --export-csv  "$OUT_DIR/RC3_Legacy_Hardcore_HH_Audit_${TS}.csv"
```

### Step 4: Separate Read-Only Preview for Tunnel Vision (`17UJ1PxWmXridEArHBVAt0wA8Qrd7alRX`, `Hardstyle -> Techno`)

*(Reads the live Tracks sheet to verify exact row and `Hardstyle` before-value; NEVER silently applies any other pending manual Sheet choices; NEVER writes DB/Sheet/Drive in preview mode.)*

```bash
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT_DIR="/sdcard/Download"
TV_ID="17UJ1PxWmXridEArHBVAt0wA8Qrd7alRX"

# 4a. Preview-only exact-ID parent confirmation (checks exact Tracks row & before-value)
MUSICVAULT_CONFIG_DIR="$VAL_CFG" "$HOME/mv_owner_taxonomy_val_venv/bin/musicvault" \
  manual-parent-confirm \
  --file-id "$TV_ID" \
  --genre "Techno" \
  --expected-before-genre "Hardstyle" \
  --export-json "$OUT_DIR/RC3_TunnelVision_ParentConfirm_Preview_${TS}.json"

# 4b. Verify snapshot DB remained byte-identical across all read-only previews
sha256sum "$BACKUP_DIR/musicvault.db" "$VAL_CFG/musicvault.db"
```

*(Only AFTER you independently review `RC3_TunnelVision_ParentConfirm_Preview_*.json` and explicitly approve its exact `preview_hash`, you would apply the single-ID `USER_LOCKED` `genre=Techno` lock with `--apply --approval-hash <EXACT_HASH> --journal /sdcard/Download/RC3_TunnelVision_Lock_${TS}.jsonl` under `DRY_RUN=false MANUAL_CLASSIFY_APPLY_ENABLED=true`, and then run a separate read-only `master-parent-plan --mode all --scope all --file-id 17UJ1PxWmXridEArHBVAt0wA8Qrd7alRX --owner-taxonomy-policy hardstyle_happy_hardcore` to verify its fresh `Techno` destination digest.)*

---

## 6. Remaining Blockers Before Live Execution (Gate: HOLD)

1. **Live Owner Preflight Required:** Live Drive ancestry of `Hardstyle` (`1y8iA93f05HJZLT07MKKi3b8-n_J-tl96`) and `Hardstyle/Happy Hardcore` (`19LXSZguwzK3r_Hn8wlhNVi4onSyZA0Dz`), live origins/MD5 versions of all 23 Happy Hardcore IDs (including `01 Like a Drug.wav` in Vault), and live Tracks sheet manual authority must be verified by running Step 2 above on your real credentials.
2. **Licensing Policy Decision:** Previous RC3 plans ran with `enforce_licensing=False`. Fresh previews explicitly disclose `enforce_licensing`; decide whether to run with default (`false`, matching RC3 baseline) or pass `--enforce-licensing` before approving execution.
3. **Tunnel Vision Two-Stage Approval:** Tunnel Vision (`17UJ1PxWmXridEArHBVAt0wA8Qrd7alRX`) requires explicit review and apply of its single-ID `manual-parent-confirm` lock first, followed by a fresh read-only `master-parent-plan` preview and separate move approval.
4. **Legacy `Hardcore/Happy Hardcore` Review:** Review the Step 3 read-only audit output separately before deciding whether any legacy files should ever be planned in a future workflow.
5. **Production Gate:** Remains **HOLD** — zero live moves, zero folder creations, zero Sheet writes, and zero production installs were performed by this candidate preparation.
