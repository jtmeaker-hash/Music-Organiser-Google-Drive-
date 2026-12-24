# MusicVault V3.0.3.2 — Bounded Production Batches Candidate

Candidate on the v3.0.3.1 hotfix release. No main/ref rewrite, no published tag, no production
install, and no live Drive or Sheet write in this candidate preparation. Release gate for live
execution: **HOLD** until separate owner approval.

## What was implemented

- **Explicit bounded source-only workflow** (`musicvault/v3/production_batch.py`):
  - Read-only manifest (`production-manifest`) for the full library, explicitly scoped
    `source_only`. Vault corrections remain out of scope and held rows stay held.
  - Ordered exact-ID preview (`production-preview`) for 1–50 unique IDs. Never selects an
    implicit first 50 or "all". Approval digest binds the ordered subset, plan identity, expected
    parent IDs/paths, target paths/folder IDs, roots, scope and folder-creation authorisation.
  - Execution (`production-execute`) rejects empty/duplicate/>50/unknown/held/out-of-scope/
    already-moved/stale/changed-parent/wrong-digest/unauthorised-folder-creation requests before
    the first write. It revalidates live parent/folder IDs, fails closed on duplicate/conflicting
    canonical folders and journals chunk checkpoints, rollback manifest, per-ID results and
    remaining IDs. Partial failures stop fail-fast with `partial_hold`.
  - Reconciliation (`production-reconcile`) is readback-only for uncertain/in-flight entries; it
    never replays an uncertain move. A fresh execute also refuses an existing uncertain in-flight
    journal entry.
  - Suggested first-batch helper excludes duplicate-review flags, unresolved metadata conflicts,
    field-decision conflicts and manual-lock route conflicts; prefers verified existing canonical
    Vault target folders and does not include folder-creation-required items by default.
- **Bounded production Sheet workflow** (`musicvault/v3/sheet_control.py`):
  - `production-sheet-preview` / `production-sheet-sync` accept up to 50 Drive+DB verified moved
    IDs, split into independent <=5-row exact chunks with per-chunk plan digests.
  - Each chunk uses the existing exact-ID preview/outbox/CAS/journal/readback path, preserves
    dynamic headers, rows beyond 200, user values, revision semantics and placeholder versions;
    no appended/unrelated rows, no broad sync and legacy Sheet ID is always rejected.
  - Fail-fast chunks report per-phase receipts and remaining reconciliation IDs. A batch closes
    only after final Drive+DB re-verification, Sheet readback and applied outbox checks.
- **Legacy full-run hardening** (`musicvault/v3/organise.py`):
  - `execute_organisation` now fails closed unless `allow_full_run=True`; CLI requires
    `--allow-full-run --full-run-confirm "EXECUTE FULL ORGANISATION RUN"`.
  - Existing 3/5-ID canary semantics (`--canary-file-ids`, `--max-canary-moves` hard cap 5) are
    preserved.
- **Operational DB selection** (`musicvault/v3/config.py`, `service.py`):
  - Resolution order is explicit `--db` → `MUSICVAULT_V3_DB` → existing config `V3_DB_PATH` →
    default; `db_source` is reported. The validated operational DB path is selected instead of
    silently falling back to an unavailable default.
- **CLI/menu** (`musicvault/v3/cli.py`):
  - New commands `production-manifest`, `production-preview`, `production-execute`,
    `production-reconcile`, `production-sheet-preview`, `production-sheet-sync`; menu choices
    21–26. Execution and bounded Sheet sync require schema identity 300, explicit operational DB
    guards, explicit owner live-Drive authorisation (`V3_LIVE_DRIVE_AUTHORISED=true`),
    `cutover_journal.json` preflight `PASS` bound to the selected DB, `DRY_RUN=false`,
    `V3_MUTATIONS_ENABLED=true`, and typed confirmations. Read-only commands do not touch
    Drive/Sheet/network.
- **Fail-closed authorization defaults**:
  - Cutover activates the isolated V3 configuration only. It leaves `V3_LIVE_DRIVE_AUTHORISED`
    disabled (`False`), `DRY_RUN=True` and `V3_MUTATIONS_ENABLED=False`. Merely installing or
    cutting over never grants live Drive mutation permission. The owner must explicitly provide
    the documented live-mutation opt-in after separate approval, and per-action safeguards still
    apply.
  - Missing, false, malformed or mismatched authorization/gate state fails closed.
  - The shared strict write gate also covers legacy live Drive organisation/rollback,
    parent-routing pilot, and filename rename/rollback CLI/menu paths, so no path permits a
    write while `DRY_RUN` is enabled or `V3_MUTATIONS_ENABLED` is disabled.
- Version bumped to `3.0.3.2` across package, CLI, setup, Sheet metadata and help.

## Changed files

- `musicvault/v3/production_batch.py` (new): manifest, preview, execution, reconciliation,
  folder-capture index loader, CSV rows, digest binding.
- `musicvault/v3/sheet_control.py`: bounded production Sheet preview/sync and CSV rows.
- `musicvault/v3/organise.py`: full-run fail-closed gate/constants.
- `musicvault/v3/cli.py`: production commands/menu/export helpers/live gates/DB validation and
  strict authorization flag handling.
- `musicvault/v3/config.py`, `musicvault/v3/service.py`: config `V3_DB_PATH` fallback,
  `db_source` identity and strict explicit boolean parsing.
- `musicvault/__init__.py`, `musicvault/v3/__init__.py`, `musicvault/__main__.py`,
  `setup.py`, `musicvault/v3/sheet_v2.py`: version 3.0.3.2.
- `tests/test_v3032_bounded_production.py` (new): deterministic synthetic fixture tests, including
  authorization gate regressions.
- `tests/test_v303_controls.py`, `tests/test_v3_operational_safety.py`,
  `tests/test_v3_sheet_org_local.py`: version/full-run approval adaptations.
- `docs/V3_0_3_2_BOUNDED_BATCHES.md`, `CHANGELOG.md`: documentation.

## Synthetic verification fixture

The regression suite uses a deterministic fictional production-shaped fixture and fake offline
transports. It does not embed owner track metadata, real Drive or Sheet resource IDs, real batch
IDs/digests, credential data or operational DB snapshots. The fixture covers bounded 50-ID
batches, rejection paths before writes, partial failure/reconcile/uncertain guards, bounded Sheet
row chunks with rows beyond 200 and preserved user notes, and zero acoustic or provider calls.

## Tests and release gate

Run the full offline suite with `python -m pytest -q tests`. The suite uses fake/offline
transports only; no live API behavior, Google throttling, or real Sheet/Docs formatting is claimed
tested.

Gate remains **HOLD** for live execution until the owner separately approves live Drive moves
and Sheet writes.

## Known limitations

- The suggested first batch is a reviewed candidate subset only; the owner must review the
  exported preview digest and exact ordered IDs before any live authorization. Items requiring
  new canonical folders and excluded review items are intentionally not in the first batch.
- Vault corrections and held items remain out of scope by design. No automatic duplicate
  deletion/merge/survivor selection is introduced.
- Live Drive/Sheet transport paths are code-gated but were not exercised live; Sheet tests use
  `FakeSheetTransport` and Drive tests use `SimulatedDriveTransport`/fault-injecting subclasses.
- Existing config/OAuth token files were not modified or activated; legacy Sheet ID remains
  rejected everywhere.
- Full-run legacy path now requires explicit approval; it remains unbounded and is not the
  recommended production path.

## Operator runbook (generic; no real identifiers or paths)

Set explicit placeholders once. The operational DB is always passed explicitly; never rely on the
unavailable default config DB.

```bash
DB=<path-to-reviewed-operational-db>
CFG=<path-to-isolated-v3-config-dir>
VAULT_ROOT=<vault-root-id>
SOURCE_ROOT=<source-root-id>
CAP=<path-to-read-only-drive-capture.json>
OUT=<accessible-export-directory>
SHEET_ID=<target-v3-sheet-id>
```

1. Verify candidate version and explicit operational DB identity (read-only):
   ```bash
   python -m musicvault --version
   python -m musicvault v3 status \
     --config-dir "$CFG" --db "$DB" --json
   ```
   Confirm version `3.0.3.2`, `db_path` equals `$DB`, `db_source=explicit_db_path`, schema 300,
   and available integrity/identity.
2. Generate the read-only full source manifest and suggested batch:
   ```bash
   python -m musicvault v3 production-manifest \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --vault-root-id "$VAULT_ROOT" --source-root-id "$SOURCE_ROOT" \
     --drive-capture "$CAP" --out-dir "$OUT" --run-stamp owner_review --export
   ```
3. Copy the reviewed `suggested_first_batch.ordered_file_ids` from the manifest JSON into an
   explicit comma-separated list, then preview exactly that ordered subset (never implicit
   first-50):
   ```bash
   IDS='<paste exact ordered IDs from reviewed manifest>'
   python -m musicvault v3 production-preview \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --vault-root-id "$VAULT_ROOT" --source-root-id "$SOURCE_ROOT" \
     --drive-capture "$CAP" --exact-file-ids "$IDS" \
     --out-dir "$OUT" --run-stamp owner_review --export
   ```
   Review the JSON/CSV exports; record `approval_digest`. Stop here unless the owner separately
   approves live execution.
4. **Live execution only after separate owner approval** (not part of candidate preparation).
   Cutover leaves live mutation disabled. After separate approval, the owner must explicitly set
   all required values in the isolated config or environment: `V3_LIVE_DRIVE_AUTHORISED=true`,
   `DRY_RUN=false`, `V3_MUTATIONS_ENABLED=true`, with a matching `cutover_journal.json` preflight
   `PASS` for `$DB` and an authorised token:
   ```bash
   APPROVAL='<reviewed approval_digest>'
   python -m musicvault v3 production-execute \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --vault-root-id "$VAULT_ROOT" --source-root-id "$SOURCE_ROOT" \
     --drive-capture "$CAP" --approval-digest "$APPROVAL" --exact-file-ids "$IDS" \
     --confirm-execute --owner-batch-confirm "EXECUTE BOUNDED PRODUCTION BATCH" \
     --transport-chunk-size 10 --out-dir "$OUT" --export
   ```
   Record `job_id`; a return of `drive_verified_sheet_pending` means Drive/DB are verified but
   the batch is **not** closed until bounded Sheet sync completes. On any `partial_hold`, do not
   rerun blindly: use `production-reconcile` below and read back.
5. If a partial/uncertain result occurs, reconcile readback only (never replays moves):
   ```bash
   JOB='<job_id from production-execute>'
   python -m musicvault v3 production-reconcile \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --job-id "$JOB" --confirm-reconcile --out-dir "$OUT" --export
   ```
6. After Drive+DB verification and a reviewed Sheet batch, preview <=5-row exact chunks
   (read-only, live Sheet; never legacy Sheet):
   ```bash
   python -m musicvault v3 production-sheet-preview \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --sheet-id "$SHEET_ID" --exact-file-ids "$IDS" --live \
     --out-dir "$OUT" --run-stamp owner_review --export
   ```
   Review every `chunk_digests` entry; every chunk has at most 5 rows and an independent digest.
7. **Live bounded Sheet sync only after separate owner approval** (fails fast per chunk; batch
   closes only when Drive+DB+Sheet recheck and outbox all verify). The same explicit owner flags
   and cutover PASS gate must be present:
   ```bash
   DIGESTS='<JSON chunk_digests array/object from reviewed production-sheet-preview>'
   python -m musicvault v3 production-sheet-sync \
     --config-dir "$CFG" --db "$DB" --expected-db "$DB" \
     --sheet-id "$SHEET_ID" --exact-file-ids "$IDS" --chunk-digests "$DIGESTS" \
     --confirm-sync --owner-sheet-confirm "SYNC EXACT SHEET ROWS" \
     --live --drive-job-id "$JOB" --out-dir "$OUT" --export
   ```
8. Release gate remains **HOLD** if any export is missing/unreadable, any digest/count/ID does
   not match the reviewed preview, any chunk/Drive/DB/Sheet readback fails, or owner approval is
   absent. Do not install, activate config, or touch the legacy Sheet without separate approval.
