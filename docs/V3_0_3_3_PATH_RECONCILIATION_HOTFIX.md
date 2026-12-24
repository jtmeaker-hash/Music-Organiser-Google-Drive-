# MusicVault V3.0.3.3 — Batch 01 Path-Reconciliation Hotfix

Candidate release on v3.0.3.2. No main/ref rewrite, no production install, no live DB write, no
Drive write and no Sheet write are performed by this candidate preparation. Release gate remains
**HOLD** for DB repair apply, installation and live Sheet sync pending separate owner approval.

## Defect and fix

- **Reproduced defect (synthetic fixture)**: after a 50-ID bounded production batch, all Drive
  parents and verified move receipts/journals have full `after_path` values including the actual
  filename, but `organisation_state.observed_path` holds only the folder for those rows.
  `sheet_v2.py` prefers `organisation_state.observed_path`, so column K (`actual_location`)
  projected folder-only while column V (`projected_route`) is folder-only by design.
- **Root cause**: `musicvault/v3/production_batch.py` immediately after `move_file` and readback
  wrote `pitem.get("target_folder_path")` (folder only) to `organisation_state.observed_path`, and
  the in-flight/moved receipt fallback could also fall back to the folder path.
- **Fix**:
  - Added a single full-path helper and invariant:
    `after_path == "<canonical target folder segments>/<actual file_name>"`.
    Missing filename or folder blocks preview/execution (`missing_or_invalid_full_after_path`).
    Filenames come from the actual `files.file_name` row, never from title metadata.
  - Live move readback now verifies exact file ID, `parent_id`, readback `name` (actual filename)
    and full relative path before any DB `verified` write (`readback_parent_mismatch`,
    `readback_filename_mismatch`, `readback_file_missing_or_id_mismatch`).
  - Execution preflight now also rejects an unexpected live filename before the first write
    (`stale_filename_precondition`).
  - `organisation_state.observed_path`, verified journal `after_path`, rollback manifest
    `after_path` and `file_locations` vault `path_json` now all persist the same full path.
  - `reconcile_production_batch` now enforces the same full-path and readback filename invariant
    and upserts the vault `file_locations` row; it still never replays a move.
  - `sheet_control._verify_drive_db_verified` now also requires the full observed path before a
    bounded Sheet sync can close; folder-only DB state is rejected before Sheet writes.
  - Column V (`projected_route`) remains folder-only (`desired_path`); column K
    (`actual_location`) now receives the full relative path with the actual filename.
- **Stale source-membership diagnostic (reported only, not changed)**: for those 50 IDs
  `files.observed_parent_id` can still be the source root, `files.observed_path` the bare filename,
  `files.observed_root_role='source'`, with one old `source` `file_locations` row alongside the
  correct `vault` row. The preview reports this separately in
  `stale_source_membership_diagnostics`; this hotfix does not blindly rewrite it.

## Minimal exact 50-ID repair workflow

New functions in `musicvault/v3/production_batch.py`:
`preview_production_path_repair` (read-only) and `apply_production_path_repair` (guarded apply).
New CLI commands: `production-repair-preview` and `production-repair-apply` (menu 27/28).

No production batch identifiers, digests, paths or receipts are embedded in the source. Callers
must supply the reviewed exact `--job-id`, `--manifest-id`, `--approval-digest` and
`--plan-digest` on both commands; missing, wrong or mismatched identifiers are rejected.

- **Preview validation**: job type/status/stage/counters, rollback manifest status + embedded
  identity/digests, exact 50 unique ordered IDs, 50 verified `move_file` journal rows matching
  receipt `after_path`/`after_parent_id`/`before_path`/approval digest, no conflicting other move
  journal, verified job items, `files.file_name` equals receipt filename, `physical_status='verified'`,
  current parent equals receipt parent, current `observed_path` is either the recorded folder-only
  bug value (repair required) or already the full `after_path` (no-op), vault `file_locations`
  root/parent/path matches the full path. Unexpected paths, parent/filename mismatches or stale
  state hold before any writes. No raw blanket UPDATE.
- **Digest**: `repair_digest = stable_fingerprint("v3033_path_repair_1", canonical_json(digest_input))`
  binds job, manifest, approval digest, plan digest, roots, explicit DB identity
  (`db_path`, `schema_id`, `schema_version`, `db_uuid`) and the ordered 50 intended
  `file_id -> new_observed_path / expected_parent_id / filename` changes. It stays stable after
  repair, so a rerun is a true no-op with the same digest.
- **Apply preconditions**: explicit `--confirm-apply`, typed
  `--owner-repair-confirm "APPLY EXACT PATH RECONCILIATION REPAIR"`, matching reviewed digest,
  exact ordered 50 IDs, verified live read-only Drive ID/parent/filename for all 50, and a valid
  SQLite online backup at a non-existing explicit path (integrity and FK checked, SHA-256/size
  recorded plus `.manifest.json` sidecar).
- **Authorization gate**: read-only live preview (`--live`) requires explicit
  `V3_LIVE_DRIVE_AUTHORISED=true` and a matching `cutover_journal.json` preflight `PASS` for the
  selected operational DB. Apply additionally requires `DRY_RUN=false` and
  `V3_MUTATIONS_ENABLED=true`. Missing, false, malformed or mismatched state fails closed.
  Cutover itself leaves live Drive authorization disabled. All live Drive write CLI/menu paths
  (legacy organisation execute/rollback, parent-routing pilot, filename rename/rollback,
  bounded production execute and repair apply) use this same strict write gate and operational
  DB identity check, so no path permits a write while dry-run or mutations-disabled is set.
- **Apply transaction**: one atomic `BEGIN IMMEDIATE` transaction; per-ID guarded UPDATE
  `WHERE file_id=? AND observed_parent_id=? AND observed_path=? AND physical_status='verified' AND revision=?`
  with `observed_path`, `revision=revision+1`, `updated_utc` only; inserts separate
  `operation_journal` rows with `operation='path_repair'` (historical move journal untouched);
  re-reads all 50 and checks `PRAGMA integrity_check`/`foreign_key_check` inside the transaction
  and again after commit. No Drive move, no Sheet access, no field decision, no manual lock, no
  unrelated row.
- **Idempotence**: after successful repair, preview reports `no_op=true`, `change_count=0` with
  the same `repair_digest`; apply returns `no_op_already_repaired` with zero writes, zero journal
  rows and no new backup.

## Preview and metadata effects (synthetic fixture)

The offline fixture exercises a 50-ID repair preview with folder-only `observed_path` values:
50 `repair_required` items, 0 no-op, `blocked=false` when fixture state is consistent. All new
paths are `<folder>/<actual filename>`. Applying increments the 50 `organisation_state` rows
(`observed_path`, `revision`, `updated_utc`) and inserts 50 new `operation_journal` `path_repair`
rows; Drive changes 0, Sheet changes 0, field decisions 0, manual locks 0, and
files/file_locations/historical journal/jobs/manifests 0.

`live_verified=false` means the live Drive ID/parent/filename state was NOT verified by a
non-live preview. Apply requires the live read-only lookup and fails closed without it.

## Sheet scope / metadata decision

A stale Sheet preview can include unrelated metadata cells (for example BPM/key, genre, status,
authority, revision or hold reasons) that were not approved as part of the 50 Drive moves. Do
not execute a stale digest. Do not promote or modify held metadata decisions as part of path
repair; no acoustic, provider or research calls are used.

The existing bounded Sheet projection cannot safely defer BPM/key while keeping
status/authority/revision consistent: `status` is derived from all four field states,
`authority` encodes `genre/subgenre/bpm/key` states in one cell, `hold_reasons` lists held/conflict/
candidate reasons for those fields, and `revision` is the max of field-decision revisions,
manual-lock revisions and `organisation_state.revision` (which this repair increments for all 50).
Projecting K/V/M/N without related metadata cells would leave Sheet status/authority inconsistent
with visible metadata and would require silently filtering cells or adding a new route-only
projection mode — not done here. Decision: **HOLD Sheet sync** until the owner either approves a
full corrected preview or asks separately for an explicit tested route-only mode. Regenerate a
fresh bounded Sheet preview only **after** the verified DB repair; never execute a stale digest.

## Tests

Offline coverage includes: full path persistence with nested folder and punctuation filename;
K full path vs V folder-only projection; live preflight filename mismatch before writes; live
readback parent and filename mismatch holds without DB verified write; exact 50-record repair on
a synthetic production-shaped fixture; no 51st/unrelated row change (table snapshots); wrong
job/manifest/approval/plan/repair digest/order/count/parent/filename/stale-state rejection;
SQLite online backup + integrity/checksum + restore to pre-repair state; idempotent no-op rerun;
no provider/acoustic call; existing 5-row Sheet chunks and 50-row workflow tests still pass.
All tests use fake/offline transports and fictional fixture data.

## Changed files

- `musicvault/v3/production_batch.py`: full-path invariant fix in execute/reconcile/readback plus
  `preview_production_path_repair` / `apply_production_path_repair` with caller-supplied reviewed
  identifiers (no embedded production batch identifiers).
- `musicvault/v3/sheet_control.py`: Drive+DB verification requires full observed path.
- `musicvault/v3/cli.py`: `production-repair-preview` / `production-repair-apply`, menu 27/28,
  version/help 3.0.3.3, explicit identity arguments and strict live authorization gates.
- Version bump to `3.0.3.3` in `musicvault/__init__.py`, `musicvault/v3/__init__.py`,
  `musicvault/__main__.py`, `setup.py`, `musicvault/v3/sheet_v2.py`, `musicvault/v3/sheet_control.py`.
- `tests/test_v3033_path_repair.py` (new); `tests/test_v3032_bounded_production.py` fixture
  transport uses actual filenames; version assertions updated in existing tests.
- `docs/V3_0_3_3_PATH_RECONCILIATION_HOTFIX.md`, `CHANGELOG.md`.

## Copyable Termux/Debian runbook (generic placeholders)

The operational DB is always passed explicitly. Set placeholders once; never commit real values.

```bash
DB=<path-to-reviewed-operational-db>
CFG=<path-to-isolated-v3-config-dir>
OUT=<accessible-export-directory>
JOB_ID=<reviewed-job-id>
MANIFEST_ID=<reviewed-rollback-manifest-id>
APPROVAL_DIGEST=<reviewed-approval-digest>
PLAN_DIGEST=<reviewed-plan-digest>
BACKUP=<path-for-new-verified-sqlite-backup>
```

1. Read-only identity check and repair preview (no live DB write, no Drive/Sheet write):
   ```bash
   python -m musicvault --version
   python -m musicvault v3 status --config-dir "$CFG" --db "$DB" --json
   python -m musicvault v3 production-repair-preview \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --job-id "$JOB_ID" --manifest-id "$MANIFEST_ID" \
     --approval-digest "$APPROVAL_DIGEST" --plan-digest "$PLAN_DIGEST" \
     --out-dir "$OUT" --run-stamp owner_review --export
   ```
   Confirm `blocked=false`, `item_count=50`, `db_identity.db_path` equals `$DB`, and
   `live_verified=false` until step 2. Record the reviewed `repair_digest`.
2. Read-only live Drive verification preview (requires explicit owner live-drive authorization,
   matching cutover journal `PASS` for `$DB`, and token; never writes Drive):
   ```bash
   REPAIR_DIGEST=<reviewed-repair-digest>
   V3_LIVE_DRIVE_AUTHORISED=true python -m musicvault v3 production-repair-preview \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --job-id "$JOB_ID" --manifest-id "$MANIFEST_ID" \
     --approval-digest "$APPROVAL_DIGEST" --plan-digest "$PLAN_DIGEST" \
     --live --out-dir "$OUT" --run-stamp owner_live_check --export
   ```
   Confirm `live_verified=true`, `blocked=false`, `apply_ready=true` and the same
   `repair_digest` before requesting separate owner approval.
3. **Apply only after separate owner approval** (cutover leaves live mutation disabled; owner
   must explicitly set `V3_LIVE_DRIVE_AUTHORISED=true`, `DRY_RUN=false`,
   `V3_MUTATIONS_ENABLED=true` and have a matching cutover journal `PASS` for `$DB`). The apply
   creates a verified SQLite online backup, requires live ID/parent/filename readback, one atomic
   guarded transaction, re-reads all 50 and verifies integrity/FKs:
   ```bash
   IDS=$(python -c "import json; print(','.join(json.load(open('<reviewed-preview.json>'))['ordered_file_ids']))")
   python -m musicvault v3 production-repair-apply \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --job-id "$JOB_ID" --manifest-id "$MANIFEST_ID" \
     --approval-digest "$APPROVAL_DIGEST" --plan-digest "$PLAN_DIGEST" \
     --repair-digest "$REPAIR_DIGEST" --exact-file-ids "$IDS" \
     --backup-path "$BACKUP" \
     --confirm-apply --owner-repair-confirm "APPLY EXACT PATH RECONCILIATION REPAIR" \
     --out-dir "$OUT" --run-stamp owner_apply --export
   ```
   Confirm `status=completed_path_repair`, `changed=50`, recorded backup path/sha256,
   `verified_after.observed_path_matches=50`, integrity/FK ok.
4. Rerun check (must be a no-op; no write, no new backup, no extra journal rows):
   ```bash
   python -m musicvault v3 production-repair-apply \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --job-id "$JOB_ID" --manifest-id "$MANIFEST_ID" \
     --approval-digest "$APPROVAL_DIGEST" --plan-digest "$PLAN_DIGEST" \
     --repair-digest "$REPAIR_DIGEST" --exact-file-ids "$IDS" \
     --backup-path "$BACKUP" \
     --confirm-apply --owner-repair-confirm "APPLY EXACT PATH RECONCILIATION REPAIR"
   ```
   Expect `status=no_op_already_repaired`, `changed=0`, `no_op=true`.
5. Emergency restore only on separate owner approval (verified pre-repair backup):
   ```bash
   python -m musicvault v3 restore --config-dir "$CFG" --db "$DB" \
     --backup-path "$BACKUP" --confirm-restore
   ```
6. Fresh Sheet preview only after verified DB repair (read-only, live V3 Sheet; never the legacy
   Sheet or a stale digest):
   ```bash
   python -m musicvault v3 production-sheet-preview \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --sheet-id <target-v3-sheet-id> \
     --exact-file-ids "$IDS" --live \
     --out-dir "$OUT" --run-stamp after_path_repair --export
   ```
   Review every chunk digest and the metadata cells; never execute a stale digest.
7. Release gate remains **HOLD** for DB repair apply, installation and live Sheet sync until the
   owner approves the repair digest and the corrected Sheet preview separately.
