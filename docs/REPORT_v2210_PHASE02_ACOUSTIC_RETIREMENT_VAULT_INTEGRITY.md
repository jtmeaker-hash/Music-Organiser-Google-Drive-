# MusicVault v2.2.10 — Phase 02: Acoustic Retirement, Authority and Vault Integrity

Date: 2026-12-16
Branch (candidate only): `candidate/v2210-phase02-vault-integrity`
Base worktree HEAD before Phase 02 edits: `cb76ef193a45c6aa58ea04e93fe01f7c8805a841`
(merge of `26ee0abb00840a7e59559d407359004065806557` + owner-taxonomy `16b86944bce0a4d432522e0cb79c7fc193e4b00e`).

Production status: **HOLD**. No production mutation, Sheet write, Drive move, folder creation,
registration, migration, provider/AI/paid query, or acoustic analysis was executed.
This is an implementation candidate for owner review and a small approved pilot.

## Owner-friendly verdict

- **Acoustic evidence is hard-retired centrally** (not just excluded from new scans). Retired/unknown
  evidence is held before candidate resolution, durable authority selection, replay/import, planning,
  execution and Local views. Legacy acoustic commands are explicit RETIRED no-ops and never read
  audio or create jobs. Stored acoustic rows/candidates/decisions and backups remain intact as history.
- **One canonical per-field decision contract** is applied with explicit trust labels: manual owner
  lock, independent recording evidence, provisional suggestion, legacy populated unverified, conflict,
  retired evidence, and unknown. Folder agreement and existing Sheet cells never grant trust.
- **Vault classification/placement is separated from metadata verification.** All required
  classification statuses and readiness labels exist; Bumloco `Bumloco & THRYZE - endless days.flac`
  (legacy Hardstyle / Euphoric - Classic, provisional parent, unsupported/alias subgenre, legacy
  `vault_correct_nested`) is routed to owner review as `wrong_subgenre_suspect` /
  `review_required`, never `verified_correct`, with no invented replacement genre or subgenre.
  Nested Vault relocation keeps outside-root protection; missing destination folders are proposals
  only; no folders or moves are executed.
- **Inventory and historical recovery** use one exact-ID union of DB/Sheet/Drive inputs with
  explicit completeness. Missing Sheet-row registrations are a preview separate from metadata
  eligibility/research. Stale cached path/status is not treated as wrong placement; DB-only refresh
  is proposed only after verified ancestry. Old state registrations and BPM proposals are re-audited
  offline against non-acoustic authority and never converted to trusted durable decisions.
- **One read-only owner flow** (`musicvault owner-reconcile` or menu option `63`) prints progress,
  counts, holds, separate approval surfaces and exact export paths. Automatic JSON, CSV and summary
  exports go directly to `/sdcard/Download` (or `/storage/emulated/0/Download` on Debian PRoot), with
  timestamp+nonce run names, manifest, atomic non-overwriting writes, existence/size/SHA-256
  verification, secret redaction, explicit override, and loud failure when Download is inaccessible.
- **Local app**: preserves the v0.3.0 app and fixes Ready-filter parity with canonical executor.
  Acoustic evidence/queries/controls are removed; the Local app gets the same retired notice,
  trust/evidence fields, and read-only owner reconciliation preview + separately gated export.

## Implementation vs proposed / NOT RUN

Implemented in this candidate:
- Central retirement module and enforcement hooks across field/authority contract, routing, rules,
  coverage, library authority, Sheets sync/executor, parent-route batch/master parent/master Sheets,
  legacy reconciliation, legacy folder integrity, scan orchestrator/process/CLI/menu/install, Local app.
- Canonical Vault placement module integrated into legacy folder integrity, owner flow and CLI.
- Owner export utility + exact-ID inventory/owner reconciliation engine, CLI and menu entry.
- Local bounded parity: canonical Ready semantics, retired acoustic views, owner preview/export gates.
- New Phase 02 tests: `tests/test_v2210_phase02_retirement_vault.py` (14 passed).

Proposed / not executed (requires owner approval):
- Actual owner Sheet writes, Drive moves, Vault folder creation, registration execution, DB migration
  or refresh execution, and live provider/Serper/AI calls. No pilot was run.
- Full interactive Local review UI scope beyond the bounded parity/read-only reconciliation/export
  additions remains a follow-up; no claim of complete replacement UI is made.

NOT RUN / not verifiable here:
- Owner Phase 01 exports (`audit_reconcile.*`, `phase01_20261216T082758Z_legacy_*`,
  `master_sheets_plan.json`) are absent from this environment. **Real-data replay is NOT RUN**; all
  verification used synthetic/offline fixtures. Baseline counts from the brief were not independently
  replayed against owner data.
- No live Google credentials/network; zero live Sheet/Drive calls, zero live writes/mutations.
- Actual owner device `/sdcard/Download` path could not be exercised in this Linux VM. Synthetic tests
  verified explicit directories, unique collisions, verification, redaction and loud failure.
- Remote candidate branch SHA after publishing: see final owner report / git remote verification.

## Verification summary

- `python3 -m py_compile` passed for all changed `musicvault/**/*.py` and new tests.
- CLI smoke: `--version`, `--help`, `owner-reconcile --help`, `vault-integrity --help`,
  `analyze-acoustic --help`, `acoustic-audit --help`, `acoustic-modes --help` exit 0; legacy
  acoustic entry points return RETIRED no-op.
- New Phase 02 test file: **14 passed**, covering retirement/provenance/unknown holds/manual/independent
  audit, retired CLI no-ops, historical plan refusal, Bumloco regression, classifications, nested
  relocation/outside-root, direct export uniqueness/atomic/verified/redacted/fail-loud, exact-ID
  inventory, owner flow/repeat-run/CLI/vault CLI, Local parity/API/acoustic absence/export gate.
- Full offline regression split runs: **819 + 836 passed**, **26 + 43 failed** (69 failures).
  No skips reported. Failures are pre-existing tests asserting the old acoustic-active policy or
  superseded plan format/version: acoustic executor/CLI/analyzer tests (`test_v206*`, `test_v207*`,
  `test_v212_acoustic_executor*`, `test_v213*`, `test_v2231*`, `test_v224*`, `test_v227*`,
  `test_v225_rc2 disabled acoustic` status string), old typed plan `typed_v2`/acoustic-seeded Sheet
  write tests (`test_v228*`, `test_v2281 F1/E2`, `test_v229_sheet_authority_repair*`), old acoustic
  conflict expectations (`test_v229_legacy_reconciliation key/bpm conflict`), and unknown-provenance
  expectations now intentionally held. These were not weakened or deleted; they document superseded
  pre-retirement behavior.
- Real owner data replay: NOT RUN (exports absent).

## Changed files

New:
- `musicvault/core/acoustic_retirement.py`
- `musicvault/core/vault_placement.py`
- `musicvault/core/owner_reconcile.py`
- `tests/test_v2210_phase02_retirement_vault.py`
- `docs/REPORT_v2210_PHASE02_ACOUSTIC_RETIREMENT_VAULT_INTEGRITY.md`

Modified:
- `musicvault/__main__.py`, `musicvault/cli/commands.py`, `musicvault/cli/menu.py`,
  `musicvault/cli/v225.py`, `install.sh`
- `musicvault/core/authority_contract.py`, `coverage.py`, `exports.py`, `field_contract.py`,
  `legacy_folder_integrity.py`, `legacy_reconciliation.py`, `library_authority.py`,
  `master_parent.py`, `master_sheets.py`, `parent_route_batch.py`, `process.py`, `routing.py`,
  `rules.py`, `scan_orchestrator.py`, `sheets_sync.py`
- `musicvault/local_app/adapter.py`, `metrics.py`, `move_review_service.py`, `server.py`,
  `static/app.js`

## Single read-only owner acceptance flow

```bash
musicvault owner-reconcile
```

or interactive menu option **63** ("Owner: ONE read-only reconciliation + automatic verified
Download exports"). Optional explicit writable output folder:

```bash
musicvault owner-reconcile --export-dir /sdcard/Download
```

Vault report (read-only, optional pre-collected records JSON):

```bash
musicvault vault-integrity
```

Default export files are created directly in the owner Download folder with names:
`MusicVault_owner_reconcile_2210_<UTCtimestamp>_<nonce>.json`,
`MusicVault_owner_reconcile_2210_<UTCtimestamp>_<nonce>.csv`,
`MusicVault_owner_reconcile_2210_<UTCtimestamp>_<nonce>_summary.txt`, and the manifest
`MusicVault_owner_export_manifest.json`. Real owner run names: **NOT RUN** (no owner data/exports
available here); synthetic verification covered unique names such as
`MusicVault_owner_reconcile_2210_20261216T092707Z_ee82c39f` in a temporary test directory.

## Remaining holds / next owner decision

Remaining holds: production stays HOLD; no live mutation, move, folder creation, registration,
migration or paid/provider call is approved by this candidate. Next owner decision: review this
candidate branch and choose a small explicit pilot with fresh live checks before any execution.
