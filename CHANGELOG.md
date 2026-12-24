# Changelog

## v3.0.3.3 Batch 01 Path-Reconciliation Hotfix

Candidate on the v3.0.3.2 release. No main/ref rewrite, no live DB/Drive/Sheet write and no
production install. See `docs/V3_0_3_3_PATH_RECONCILIATION_HOTFIX.md`.

### Fixed

- Verified move now persists the full relative path (`folder/actual_filename`) to
  `organisation_state.observed_path`, journal receipt, rollback manifest and vault
  `file_locations.path_json`; live readback verifies parent and actual filename, preflight
  rejects unexpected live filenames, and reconciliation enforces the same full-path invariant.
  Column K receives full path; column V stays folder-only. Drive+DB Sheet verification also
  requires the full observed path before any bounded Sheet sync.

### Added

- Exact 50-ID path-repair workflow: read-only `production-repair-preview` and guarded atomic
  `production-repair-apply` (caller-supplied reviewed job/manifest/approval/plan identifiers,
  repair digest, live ID/parent/filename readback, verified SQLite online backup, guarded
  exact-ID updates, separate `path_repair` journal rows, full re-read/integrity/FK checks,
  idempotent no-op rerun, menu choices 27–28, version `3.0.3.3`). No production batch
  identifiers or operational metadata are embedded in the source.
- Stale source-membership diagnostic reported separately without changing those rows.
- Fail-closed live authorization gates: read-only live repair preview requires explicit
  `V3_LIVE_DRIVE_AUTHORISED=true` and a matching cutover journal `PASS`; repair apply also
  requires `DRY_RUN=false`, `V3_MUTATIONS_ENABLED=true`, exact reviewed identity/digest/IDs and
  typed confirmation. All live Drive write CLI/menu paths (legacy organisation execute/rollback,
  parent-routing pilot, filename rename/rollback, bounded production execute and repair apply)
  enforce this shared strict gate and operational DB identity check; cutover alone never grants
  live Drive mutation permission.

### Verification

- Added offline path-repair and bounded-production regression coverage using a deterministic
  synthetic fixture and fake transports; no live calls and no owner track metadata are included.
- Release gate remains **HOLD** for DB repair apply, installation and live Sheet sync pending
  separate owner approval.

## v3.0.3.2 Bounded Production Batches

Candidate on the v3.0.3.1 hotfix release. No main/ref rewrite, no live Drive/Sheet write, no
config activation and no production install. See `docs/V3_0_3_2_BOUNDED_BATCHES.md`.

### Added

- **Bounded source-only production workflow**: `production-manifest`, `production-preview`,
  `production-execute`, `production-reconcile` with 1–50 unique ordered exact IDs, subset/order/
  parent/folder/plan-bound approval digest, live preflight, journals, rollback manifest, fail-fast
  partial holds and readback-only reconciliation (never replays uncertain moves). Vault corrections
  and held rows remain out of scope; 5-ID canary semantics preserved.
- **Bounded production Sheet workflow**: `production-sheet-preview` / `production-sheet-sync`
  for up to 50 verified moved IDs in independent <=5-row exact chunks; fail-fast, per-chunk
  digests, rows >200, user values, revision/placeholder semantics, outbox/readback and batch
  closed only after Drive+DB+Sheet verification. Legacy Sheet ID remains rejected.
- **Suggested first batch** helper excludes duplicate-review flags, conflicts and manual-lock
  route conflicts; prefers existing verified canonical target folders.
- **Legacy full-run fail-closed** gate (`allow_full_run` plus typed CLI flags), operational config
  `V3_DB_PATH` fallback with `db_source`, menu choices 21–26, and version `3.0.3.2`.
- **Fail-closed authorization defaults**: cutover leaves `V3_LIVE_DRIVE_AUTHORISED=False`,
  `DRY_RUN=True` and `V3_MUTATIONS_ENABLED=False`. Live Drive writes require explicit owner
  opt-in plus cutover journal `PASS` bound to the selected operational DB, exact preview digest
  and IDs, and typed confirmations. Missing, false, malformed or mismatched state fails closed.

### Verification

- Added offline regression coverage using a deterministic fictional production-shaped fixture and
  fake transports, including authorization gate, dry-run/mutations-disabled and cutover-default
  negative/positive tests. No live calls and no owner track metadata are included.
- Release gate for live execution remains **HOLD** pending separate owner approval.

## v3.0.3 Controlled Production Release (`release/v3.0.3`)

Controlled advancement of `release/v3.0.2` (`ba7654770c1ed30fb5d7075e1436acebcbfc4fc3`) including the
verified filename-cleansing candidate (`5027a962092af2ecb88841158bddccb5550cec59`). No published
v3.0.2 tag/branch is rewritten and no main merge is performed.

### Added

- **Guarded metadata recovery**: `plan-recovery` / `execute-recovery` reuse the existing resolver and
  source-permission contract, with deterministic whole-library preview, eligible digest, exact-ID
  allowlist, typed confirmation, default 10/hard max 25 per run, per-ID journal, readback and
  review-only before-state manifest. Manual locks, unresolved conflicts, duplicate-linked files and
  verified-authority downgrades are held.
- **Exact-row Sheet control**: `sheet-preview` / `sheet-exact-sync` and menu choices 15/16 preview
  exact rows against the live V3 Sheet, hash the exact cell plan, refuse out-of-scope/pending
  ambiguity, project only through the existing outbox/CAS/journal path, cap at 5 rows, verify
  non-target cells unchanged and never retry automatically after an ambiguous ACK.
- **Parent routing pilot controls**: `execute-organisation` gains explicit opt-in
  `--allow-canary-folder-creation` for canonical destination folders under the Vault root and
  `--max-canary-moves` up to a hard cap of 5 (default 3 remains fail-closed); rollback and journal
  remain exact-ID. `plan-organisation` continues to cover source and Vault corrections.
- **Duplicate review + subgenre preview**: `duplicate-review` builds a compact read-only review from
  cached ISRC/duplicate evidence with no ingestion/survivor/deletion policy; `sheet-subgenre-preview`
  shows owner-taxonomy dropdown options and current validation metadata without writing.
- **Operating menu**: choices 13-20 expose recovery preview/execute, exact Sheet preview/execute,
  subgenre preview, parent routing pilot, duplicate review export and filename pilot execution;
  menu opening remains read-only and execution choices require exact IDs, reviewed digest and typed
  confirmation. Existing choices 1-12 are preserved (choice 3 is labelled parent routing preview).
- **Read-only token fallback**: isolated V3 config can use the existing owner token path without
  copying secrets when its own token file is absent.

### Verification

- Isolated full v3 suite: **104 passed, 1 warning** (pre-existing Starlette/httpx deprecation);
  targeted V3.0.3 control tests: **6 passed**. Schema 300 remains unchanged and compatible.
- Package/CLI/menu report version **3.0.3**; no acoustic subsystem, no direct SQL policy bypass, and
  no blanket mutation flags are enabled.

## v3.0.2 Operational Hotfix (`release/v3.0.2`)

Hotfix on verified `release/v3.0.1` (`bdd378a998c37649f6f97bcf2fa713e26e43be4a`). No production DB,
production Sheet, Drive audio, legacy install, config or token changes. See `docs/V3_0_2_HOTFIX.md`.

### Fixed

- **P0 Android exports**: central resolver rejects rootfs lookalike paths, verifies the real shared
  Android Downloads mount, preserves private spool fallback with warnings/recovery, and adds
  `verify-export-location` and `recover-pending-exports`. Versioned default results path is
  `Download/MusicVault/3.0.2/results`. Persistent host launcher `~/musicvault-v302.sh` binds Android
  Downloads to `/mnt/android-downloads` without modifying old launchers.
- **P1 Sheet safety**: placeholder versions (`embedded`) and formula-escaped format differences are
  preserved during projection diff/resync instead of being overwritten; same-row outbox flush no
  longer raises a false revision race after writing the revision cell; resume/readback uses the
  requested scratch title.
- **P1 resolver parity**: corrected provider attempt/retry/budget telemetry; preview and persist agree
  on identical existing evidence; deterministic recovery plan and six control traces recorded.
- **P2 duplicate identity**: read-only candidate classifier holds unverified same-title/artist pairs,
  preserves version/remix distinctions, treats different artists as nonduplicates, and keeps exact
  MD5 as byte identity. No automatic delete/move/rename/quarantine/ingest; PCM comparison helper is
  bounded and documented as NOT RUN for the overnight report.
- **SQLite hygiene**: close read-only migration/audit/schema connections deterministically, removing
  test ResourceWarnings.

### Verification

- Targeted v3.0.2 tests pass; full v3 suite: **75 passed, 1 warning** (pre-existing Starlette/httpx deprecation; SQLite ResourceWarnings removed).
- Real scratch Sheet canary and real default menu export verified; production invariants unchanged.

## v2.2.10 RC3 Integration Candidate (`candidate/v2210-rc3-serper-integration`)

Offline integration candidate on the verified Sheet authority repair tree
(`candidate/v229-sheet-authority-repair`, `26ee0abb00840a7e59559d407359004065806557`), which
contains `release/v2.2.9-rc3` (`65688ce3fb0323082fbabb156af7752150c098e5`) and the local v0.3.0
move-review work. The Serper delta from `freebuff/v2210-serper`
(`59d0edfb127c9f6fb047bdff5d9fe53a6c24f315`) is ported onto that tree. Package version remains
`2.2.8.1`; schema remains `4`; no new dependency and no production write. Live Serper validation
is **NOT RUN**; 0 credits were spent. Production gate remains **HOLD**. See
`docs/REPORT_v2210_RC3_SERPER_INTEGRATION.md`.

### Added

- Serper transport, universal extraction, cache/ledger/checkpoint workflow, CLI commands
  `serper-status` / `serper-research` and advanced menu options 71–72, with the same read-only and
  credit-cap rules as the RC2-based candidate.
- RC3 integration tests for the terms gate, typed BPM/key planning, manual key locks and the
  disabled feature flag (`tests/test_v2210_rc3_serper_integration.py`).

### Verification

- Serper focused: 23 passed. RC3+Serper integration: 4 passed. Sheet authority: 8 passed. Local app
  v0.3.0: 8 passed. Acoustic/ffmpeg: 8 passed.
- Full integrated suite: **1726 passed, 0 failed, 1 warning in 285.60s** with ffmpeg 9.0.2. The
  warning is the existing FastAPI/Starlette `httpx` deprecation warning. No test was skipped or
  weakened.

## v2.2.10 Candidate (`freebuff/v2210-serper`) — Serper Google Search Metadata Intelligence

Read-only-first, opt-in universal metadata discovery built on `release/v2.2.9-rc2`
(`7afa690864137fa4c002fb3fea0a6c6cb42cbb7c`). Serper is the first external discovery transport
for missing/disputed catalogue fields when explicitly enabled (`SERPER_ENABLED=True`) and
configured (`SERPER_API_KEY`). Package version intentionally remains `2.2.8.1`; `SCHEMA_VERSION = 4`
and all existing queue/serialization contracts are unchanged. No new dependencies, no live Serper
calls, 0 credits spent and no production/Sheet/Drive/AI/acoustic mutations. Live test NOT RUN.
This is a **candidate**, not a release. See `docs/REPORT_v2.2.10_SERPER.md`.

### Added

- **Serper transport & credit ledger (`musicvault/providers/serper.py`)**: bounded search with
  single-object/array batch contract mapped by `searchParameters.q` echo, explicit per-query
  errors, stop on 401/403/402/429, bounded retries with jitter and `Retry-After`, separate
  reported/estimated/uncertain credit counters, hard per-run cap, secret registration and
  redaction. No live account balance is invented.
- **Universal deterministic extraction (`musicvault/core/serper_extract.py`)**: 14-field public
  inventory; BPM integer rules; 24 Camelot keys with musical↔Camelot cross-check and no mode
  inference; exact title+artist+version identity; source-aware URL/domain boundaries; strict
  deterministic parsers; untrusted-text/HTML neutralization; single exact origin capped at MEDIUM.
- **Cache/replay/resume workflow (`musicvault/core/serper_workflow.py`)**: normalized
  query+locale+options+policy cache key, positive/negative TTL, no caching of transient errors,
  atomic exports/cache/checkpoint under `<export-root>/serper_metadata_ledger/`, offline replay and
  resume, exact file-ID allowlist, membership/quarantine/identity holds, manual locks and
  unresolved conflicts, shared field-contract Sheet-plan eligibility for only `bpm`/`key`/`genre`/
  `subgenre`, evidence-only other fields, progress counters and JSON/CSV export via existing export
  manager.
- **CLI & menu**: `musicvault serper-status` and `musicvault serper-research` (dry-run default,
  explicit `--allow-network`, SQLite `mode=ro`), plus non-colliding advanced menu options 71–72
  (≤76 chars). `musicvault/core/researcher.py` consumes accepted Serper evidence only under
  `SERPER_ENABLED=True`, preserving exact web verification through the existing verifier.
- **Licensing/authority integration**: Serper capability registry entry; explicit clearance-gated
  registry entries for Serper-discovered public sources (`tunebat`, `beatport`, `songbpm`) requiring
  `SERPER_TERMS_CLEARED=True` before permanent Sheet planning; exact-match recording identity
  yields MEDIUM; accepted verification label `Exact title/artist match`.
- **Configuration/docs/tests**: `.env.example` Serper block, `config.py` Serper settings and secret
  redaction, `tests/test_v2210_serper_metadata.py` with 23 offline tests and fixtures A–F
  (observed vs synthetic marked), and `docs/REPORT_v2.2.10_SERPER.md` with owner Stage A/B/C steps.

### Verification

- Focused: 23 passed.
- Full suite: 1658 passed, 2 failed — both pre-existing environment failures in
  `tests/test_v206_acoustic_licensing_and_orchestration.py` requiring an ffmpeg binary absent in
  this VM. No test was skipped or weakened.

## v2.2.9 RC2 (`release/v2.2.9-rc2`) — Targeted Corrections Only

Corrective candidate on RC1 tip `b89a703e61d6d2e9fefa16e9c397a5f849fce9eb`. Two defects from the
RC1 owner-validation report are fixed, and the count definitions behind `528 vs 526` are traced.
Package version remains `2.2.8.1`; `SCHEMA_VERSION = 4`, queue and serialization contracts are
unchanged. No migration, no new provider, no UI change, no live Sheet/Drive/AI call. This is **RC2,
not a published release**; `release/v2.2.9` remains unpublished. See `docs/REPORT_v2.2.9_RC2.md`.

### Fixed

- `completion-report`, `eligibility-compare` and `resolve-preview` no longer seed or upgrade
  `AR-PEYGAN-001` in `artist_rules`/`artist_rules_audit`. The default rule is injected in memory for
  evaluation only, so a read-only surface performs zero database writes and its classification is
  unchanged. Explicit initialization paths still seed as before.
- Placeholder embedded tags (blank, `-`, punctuation-only, `Unknown Artist`, `N/A`) no longer earn
  `verified_embedded` identity in MP3/WAV/FLAC tag extraction or in hydration. Raw tag values stay in
  `raw_artist`/`raw_title`; no replacement identity is fabricated and no stored row is migrated.

### Added

- Focused regression coverage in `tests/test_v229_rc2_corrections.py` for both fixes, real audio
  fixtures in two formats, and read-only parity of the default artist rule.

## v2.2.9 Combined Integration RC1 (`integration/v229-combined-rc1`) — Integration Candidate Only

Isolated integration candidate built on verified `origin/release/v2.2.8.1`
(`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`) that merges both reviewed v2.2.9 candidates:
`freebuff/v229-ai-key-recovery` (`1150676`) and `reconciliation/v229-legacy` (`55961ed`).
Both workstreams are retained unchanged; shared files (`musicvault/__main__.py`,
`musicvault/cli/menu.py`, `CHANGELOG.md`) were resolved by hand. Menu options `1–65` are preserved,
legacy options `66–68` and optional AI options `69–70` coexist in one CLI. Package version remains
`2.2.8.1` until the owner authorizes a release bump. `SCHEMA_VERSION = 4`,
`QUEUE_VERSION = "v2.2.7_sheet_batch_queue"`, and `serialization_contract = "v2.2.8_typed_bpm"` are
unchanged. Zero live provider calls and zero production mutations. This is **RC1, not a published
release**; `release/v2.2.9` remains unpublished. See `docs/REPORT_v2.2.9_COMBINED_RC1.md`.

### Added

- Combined offline acceptance coverage for both command families in one installed CLI, unique menu
  options, legacy/AI evidence isolation, export namespace separation, and zero side effects.

## v2.2.9 Candidate (`freebuff/v229-ai-key-recovery`) — Optional OpenRouter AI Key Recovery

Separable read-only-first candidate branch built on verified `origin/release/v2.2.8.1`
(`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`). Package version intentionally remains `2.2.8.1`
until owner-approved integration. Preserves `SCHEMA_VERSION = 4`, `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"`,
`serialization_contract = "v2.2.8_typed_bpm"`, and all existing CLI/menu/executor contracts.
Zero live OpenRouter calls or production mutations were performed. See `docs/REPORT_v2.2.9_AI_KEY_RECOVERY.md`.

### Added

- **Hardened Free-Only OpenRouter Adapter & Separate Local Ledger (`musicvault/core/openrouter_adapter.py`)**:
  - Default disabled and offline; explicit free-only model allowlist (`:free` variants and `openrouter/free`
    smoke router); blocks paid models, positive pricing, paid web tools, paid fallback on 429, and stops
    immediately if any positive cost is reported.
  - Safe credential loader preferring `OPENROUTER_API_KEY` with validated `0600` non-symlink file fallback,
    redacted diagnostics, opaque correlation IDs, outbound privacy leakage guard, pre-request quota budgeting,
    `429 Retry-After` / timeout unknown-outcome / `401/403` handling, and local cache/ledger/checkpoint storage
    strictly outside production SQLite.
- **Retrieval-First Evidence Assembly, Security Guards & Local Validator (`musicvault/core/ai_key_evidence.py`)**:
  - Strict separation of Mode A (`evidence_review`, `independent_corroboration = false`) vs Mode B
    (`independent_discovery`, allowlisted HTTPS + SSRF guard, explicit `blocked_no_free_retrieval_route` when
    no free retrieval adapter is enabled).
  - Prompt-injection neutralization/detection and deterministic local validation enforcing actual cited
    `evidence_id`s, exact recording/remix/ISRC matching, provider licensing/disabled blocks, Camelot `1A..12A`/`1B..12B`
    strictness (never equating relative/parallel/adjacent keys), manual locks, and populated-value protection.
- **Workflow, 25-Track Frozen Pilot, CLI & Menu (`musicvault/core/ai_key_workflow.py`, `musicvault/cli/ai_verify.py`, `musicvault/__main__.py`, `musicvault/cli/menu.py`)**:
  - Added `musicvault ai-status` and `musicvault ai-verify` (offline preview by default, SQLite `mode=ro`),
    25-track diagnostic + blind held-out pilot builder and metrics evaluator, and non-colliding Termux menu
    options `69–70`.
- **Mandatory Offline Acceptance & Security Tests (`tests/test_v229_ai_key_recovery.py`)**:
  - Added 10 offline acceptance/security tests (`1,571 passed, 0 failed` across all 113 test files).
## v2.2.9 Candidate (`reconciliation/v229-legacy`) — Legacy Metadata Reconciliation & Library Integrity

Separable read-only-first candidate branch built on verified `origin/release/v2.2.8.1`
(`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`). Package version intentionally remains `2.2.8.1`
until release ownership with the parallel `freebuff/v229-ai-key-recovery` workstream is resolved.
Preserves `SCHEMA_VERSION = 4`, `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"`,
`serialization_contract = "v2.2.8_typed_bpm"`, and all existing CLI/menu/executor contracts.
Zero live mutations were performed. See `docs/REPORT_v2.2.9_LEGACY_RECONCILIATION.md`.

### Added

- **Read-Only Multi-Source Inventory & Provenance (`musicvault/core/legacy_inventory.py`)**:
  - SQLite URI read-only (`?mode=ro`) online backup snapshot helper (`create_readonly_sqlite_snapshot`).
  - Full-field `Tracks` reader capturing all metadata, identity, subjective, review, state, lock, and
    user/suggested/sync columns plus formulas, `protectedRanges`, and v2.2.8.1 raw `userEnteredValue`
    BPM types.
  - Read-only discovery and non-authoritative parsing of auxiliary/historical tabs (`Rules`, `Summary`,
    `Move Log`, `Vault Audit*`, `Artist_Rules`) using exact Drive File ID joins only.
  - Complete recursive live Drive walker (supporting real `DriveService.get_children_folders()`
    `Dict[str, List[str]]` maps) and exact-ID union reconciliation with explicit listing completeness,
    orphan, unindexed, stale-path, and duplicate-recording awareness.
- **Field-Level Legacy Reconciliation Engine (`musicvault/core/legacy_reconciliation.py`)**:
  - Deterministic primary dispositions (`PRESERVE_MANUAL`, `RETAIN_SUPPORTED`, `RETAIN_PROVISIONAL`,
    `PROPOSE_CORRECTION`, `REVIEW_CONFLICT`, `REVIEW_UNSUPPORTED`, `HOLD_INTEGRITY`, plus separate
    `MISSING` backlog) and separated change kinds (`none`, `state_registration_only`,
    `type_only_repair`, `alias_normalization`, `substantive_correction`).
  - Same-lineage deduplication, AI-only assertion rejection, manual lock precedence with disagreement
    tracking, HDRR recording vs artist provenance separation, remix identity conflict checks, Camelot
    mode strictness, acoustic disagreement detection, and read-only subjective field retention.
- **Read-Only Folder Integrity Auditor (`musicvault/core/legacy_folder_integrity.py`)**:
  - Verifies exact root IDs and Drive ancestry across Source and Vault (covering all Vault tracks),
    preserving correct nested subgenre folders as no-ops, distinguishing `verified_missing` vs
    `unknown` destinations, and separating observed placements from executable move candidates.
- **Coherent Legacy Review Workflow, CLI & Menu (`musicvault/core/legacy_workflow.py`, `musicvault/cli/legacy_review.py`, `musicvault/__main__.py`, `musicvault/cli/menu.py`)**:
  - Added `musicvault legacy-audit`, `musicvault legacy-review`, and `musicvault legacy-reconcile-preview`
    plus Termux-width-safe menu options `66–68` (options `1–65` preserved unchanged).
  - Atomic checkpoint/resume (`durable_decision = false`), cross-run delta/regression tracking,
    auto-exported JSON+CSV bundles, stratified pilot selector & blind gate evaluator, public ID/secret
    redaction, standard `v2.2.7_sheet_batch_queue` correction builder, and digest-bound metadata-only
    DB state registration apply + rollback helpers.
- **Mandatory Acceptance & Regression Tests (`tests/test_v229_legacy_reconciliation.py`)**:
  - Added 15 offline acceptance tests (`1,576 passed, 0 failed` across all 113 test files).

## Local App 0.1.0-alpha.1 — Read-Only Mobile-First Local Visual Foundation (Candidate)

Independent local web UI candidate built on verified `origin/release/v2.2.8.1`
(`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`). Engine version (`2.2.8.1`), SQLite schema
(`SCHEMA_VERSION = 4`), queue format (`QUEUE_VERSION = "v2.2.7_sheet_batch_queue"`), typed BPM
serialization contract, and existing `musicvault` CLI behavior remain untouched. Strictly read-only,
localhost-only (`127.0.0.1`), zero cloud writes, zero live Google Sheets/Drive calls, and zero DB
mutations. See `docs/README_LOCAL_APP_v0.1.0.md` and `docs/REPORT_LOCAL_APP_v0.1.0.md`.

### Added

- **Read-Only Local Engine Adapter (`musicvault/local_app/adapter.py`)**:
  - Opens explicit owner-supplied SQLite DB via `?mode=ro` + `PRAGMA query_only = ON` (never creates
    missing DBs, never uses `immutable=1`, WAL-safe concurrent reads, fail-closed schema checks).
  - Delegates authority evaluation to canonical read-only engine contracts (`load_authority_records`,
    `track_authority`, `compute_completion_metrics`, `values_agree`, `canonical_camelot`) with manual
    lock precedence for intended Vault parent placement.
- **Hardened Localhost Web Server & Versioned API (`musicvault/local_app/server.py`)**:
  - FastAPI + Uvicorn server bound exclusively to `127.0.0.1` (`musicvault-local` CLI entrypoint,
    default port `8765`) with Host/Origin validation, `405` on all mutating HTTP methods, CSP and
    security headers, `SameSite=Strict` `HttpOnly` session cookie, `Cache-Control: no-store` on
    `/api/*`, and allowlisted static asset serving.
  - Exposes read-only `/api/v1/{health,overview,coverage,tracks,tracks/{stable_id},reconciliation,reconciliation/{stable_id},routing,sheet-status,history,activity,glossary}` endpoints distinguishing unavailable live capabilities (`null`/`false`) from `0`.
- **Mobile-First Offline PWA Shell (`musicvault/local_app/static/`)**:
  - Zero-build dark UI (`index.html`, `styles.css`, `app.js`, `manifest.webmanifest`, `sw.js`,
    `icon.svg`) with locally bundled pinned Chart.js `4.4.7` (`vendor/chart.umd.min.js`, MIT
    license), zero external CDNs, zero `innerHTML`, and static-shell-only service worker caching.
- **Isolated Optional Packaging & Tests (`setup.py`, `musicvault/local_app/requirements-local-app.txt`, `tests/test_local_app_v010.py`)**:
  - Added `extras_require["local-app"]`, static `package_data`, and `musicvault-local` entrypoint
    without adding web dependencies to CLI `install_requires`.
  - Added 7 offline read-only, parity, WAL, security, live Uvicorn, and packaging tests (`1,568`
    total passed across all 113 test files).

## 2.2.8.1 — Typed BPM Repair Preflight Hotfix

Narrowly scoped hotfix built directly on verified `origin/release/v2.2.8`
(`5bad100ad4d448e11d0d173eb15cdce9d81d0b0c`) fixing the live type-only BPM repair preflight refusal
without disturbing the working supervised numeric BPM fill path, DB schema (`SCHEMA_VERSION = 4`),
`QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` compatibility, acoustic DSP, metadata scoring, routing
policy, trust thresholds, or provider clearance rules. No live Google Sheets writes or Drive moves
were executed by this candidate build. See `docs/REPORT_v2.2.8.1.md` and
`docs/TEST_SUMMARY_v2.2.8.1.txt` for root-cause evidence, before/after preflight classifications,
isolated acceptance tests, and owner handoff commands.

### Fixed

- **Typed BPM Repair Preflight `actual_type=unknown` Refusal (`musicvault/services/sheets.py`, `musicvault/core/sheet_live.py`, `musicvault/core/bpm_type_audit.py`, `musicvault/core/sheet_batch_queue.py`, `musicvault/cli/v225.py`)**:
  - Diagnosed exact live failure: `run_sheet_batches` (`run`/`resume`/`reconcile`/`recover`) resolved
    read-only `SheetsService` (which previously lacked `read_values` and `get_spreadsheet_metadata`)
    and passed it to `read_sheet_snapshot` without querying raw `userEnteredValue`, causing every
    populated BPM cell to receive `raw_type="unknown"` and all 4 repair batches (`25/25/25/14`) to
    fail closed as `unreadable`/`stale` while `bpm-type-audit` explicitly called
    `read_cells_user_entered` and saw all 89 strings.
  - Added read-only `read_values` and `get_spreadsheet_metadata` (including `protectedRanges`) to
    `SheetsService` (and added `protectedRanges` to `ControlledSheetsService.get_spreadsheet_metadata`,
    removing its duplicate `read_cells_user_entered` definition).
  - Hardened `parse_user_entered_value` and `read_cells_user_entered_grid` under one authoritative
    `userEnteredValue` interpretation contract respecting `sheets(properties(title))` tab identity,
    nonzero `startRow`/`startColumn` offsets, sparse `GridData`, distinct `formattedValue` /
    `effectiveValue` / `userEnteredValue`, and strict `empty` vs `unknown` separation.
  - Introduced shared `enrich_snapshot_raw_types()` in `sheet_live.py` and wired it across both
    `audit_bpm_cell_types` and `run_sheet_batches` (`run`, `resume`, `reconcile`, `recover`), failing
    closed on permission/grid errors or missing ranges with structured refusal categories
    (`transport_failure`, `raw_type_unavailable`, `protected`, `manual_locked`, `identity_mismatch`,
    `stale_or_changed_value`) and zero false `started`/`uncertain` journal records.
- **Type-Only Repair Integrity, Rollback Raw-Type Verification & Crash Recovery Hardening (`musicvault/core/sheets_sync.py`, `musicvault/core/sheet_batch_queue.py`, `musicvault/core/sheet_batch_recovery.py`, `musicvault/core/bpm_type_audit.py`)**:
  - Preserved exact original raw strings (not just canonical BPM) through queue preparation, preflight,
    and rollback manifests (`live_before_raw_values`), enforcing BPM-only targets, equal canonical
    BPM `[40, 350]`, DB/Sheet manual-lock exclusion, and `protectedRanges` checks before mutation.
  - Hardened `_read_single_cells_typed`, `_reconcile_apply_cells`, `_verify_applied_cells`,
    `reconcile_batch_recovery`, and `rollback_sheets_manifest` so neither apply verification, crash
    recovery, nor rollback can certify on display equality alone, and both apply readback and
    rollback verify exact row Drive File IDs and raw storage types (`numberValue` on apply,
    `stringValue` on rollback).
  - Explicitly rejected `bool` and non-finite/non-integer values in `serialize_cell_value` and BPM
    classification.

### Improved

- **Repair Preview, Exact-ID Proposal UX & Queue Discovery (`musicvault/core/sheet_live.py`, `musicvault/core/bpm_type_audit.py`, `musicvault/core/sheet_batch_queue.py`, `musicvault/cli/v225.py`, `musicvault/cli/menu.py`)**:
  - Included track filenames in repair queues/previews directly from the already-read verified
    snapshot (`Original Filename` / `Title` header, zero extra network calls).
  - Updated `sheet-batches --action preview` to display original and target raw storage types
    (`'167' (string) -> '167' (number)`) and `canonical_bpm=167` alongside exact file IDs and ranges.
  - Reported ineligible `--file-id` selections explicitly during `bpm-type-audit --propose-repair`,
    added optional comma-separated exact file IDs in menu option `64`, extended
    `discover_sheet_queues` to discover `bpm_type_repair_queue_*.json`, and updated stale `v2.2.7`
    recovery guidance strings.

## 2.2.8 — Metadata Intelligence, Trust Calibration & Typed BPM Sheet Writes

Quality-focused release built directly on verified `origin/release/v2.2.7.1`
(`4f86d43f90917e81446f8109295736699cabd77d`), preserving the operationally validated
v2.2.7.1 execution architecture, single lock-ownership contract, SQLite schema
(`SCHEMA_VERSION = 4`), `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` legacy compatibility,
and provider licensing/disabled-provider boundaries. No live Google Drive/Sheets writes,
folder creations, moves, deletes, tag rewrites, or broad scans were executed by this build.
See `docs/REPORT_v2.2.8.md`, `docs/benchmark_v228_reference.csv`, and
`docs/benchmark_v228_reference.json` for frozen baseline vs candidate metrics, Wilson 95%
calibration intervals, decision diffs, and owner handoff instructions.

### Added

- **Independent Trust Benchmark & Confidence Calibration (`musicvault/core/trust_benchmark.py`, `docs/benchmark_v228_reference.csv`, `docs/benchmark_v228_reference.json`, CLI `trust-benchmark`, menu option `65`)**:
  - Frozen, exact-file-ID 142-track reference dataset separating `held_out_acceptance` (21),
    `dev_calibration` (17), `diagnostic_adversarial` (15), `routing_regression` (5 Gate 4 live moves,
    excluded from independent genre truth), `provisional_user_crosscheck` (24 Gate 3 user cross-checks,
    excluded from independent ground truth), and `stratified_library_sample` (60 fixed-seed `20261210`
    Source/Vault tracks).
  - Read-only, zero-network scoring per field, split, and confidence tier with Wilson 95% confidence
    intervals, leakage guard (refusing same-family predictor/truth overlap), confusion matrices,
    BPM exact / `±1` / half-double breakdowns, Key exact / relative / parallel / adjacent Camelot
    mismatch diagnostics, and honest acceptance gates (`BLOCKED` for unattended BPM when `<100`
    independent labels or `<98%` exact; `BLOCKED / SUPERVISED_ONLY` for key/genre/subgenre).
- **Explicit BPM-Only Field Filter & Fill-Only Policy (`musicvault/core/sheet_live.py`, `musicvault/core/sheet_batch_queue.py`, `musicvault/cli/v225.py`, `musicvault/__main__.py`, `musicvault/cli/menu.py`)**:
  - Added repeatable `--field` (`bpm`, `key`, `genre`, `subgenre`) and `--fill-only` to `sheet-batches`
    and made BPM-only fill-only the recommended default path in menu option `60`.
  - Filtering runs strictly before batching and SHA-256 digest generation while preserving the
    complete 4-field ledger in `full_ledger` / `full_counts`. Mixed-field rows contribute ONLY
    allowed field cells.
  - Added `verify_queue_integrity()` and batch-digest approval binding in `classify_batches` and
    `run_sheet_batches` to reject tampered queues or batch digests before any write.
- **True Integer Numeric BPM Serialization & Raw Cell Type Verification (`musicvault/services/sheets.py`, `musicvault/core/sheets_sync.py`, `musicvault/core/sheet_live.py`)**:
  - v2.2.8 BPM cell writes carry `value_type="number"` and serialize as true Python `int` under
    `valueInputOption="RAW"`, so Google Sheets stores `userEnteredValue.numberValue` instead of
    `stringValue`. Camelot keys, genres, subgenres, headers, and empty cells remain text `str`.
  - Added `read_cells_user_entered` (`spreadsheets.get(includeGridData=True)`) and
    `UNFORMATTED_VALUE` support on `SheetsService` / `ControlledSheetsService`; post-write read-back
    verifies BOTH canonical value and raw `numberValue` type (reporting `type_mismatch` on string
    storage). Rollback preserves original raw cell types (`empty` / `number` / `string`).
  - Legacy v2.2.7 string-BPM queues and rollback manifests remain compatible without mutating
    legacy queue/approval bytes.
- **Read-Only BPM Raw Cell Type Audit & Optional Digest-Bound Type-Only Repair Proposal (`musicvault/core/bpm_type_audit.py`, CLI `bpm-type-audit`, menu option `64`)**:
  - Read-only audit classifying every Tracks BPM cell (`numeric_integer`, `string_integer`,
    `numeric_float`, `string_non_integer`, `empty`, `formula`, `protected`, `other`).
  - Optional `--propose-repair` generates a bounded (`<=25` rows/batch), digest-bound type-only
    repair queue targeting ONLY unprotected non-formula `string_integer` cells while preserving
    exact integer values and restoring original `stringValue` on rollback. Never auto-executed.
- **Drive Per-Invocation vs Historical/Cumulative Move Counts (`musicvault/core/parent_route_batch.py`, `musicvault/core/master_parent.py`, `musicvault/cli/commands.py`, `musicvault/cli/v223.py`)**:
  - Explicitly labels cumulative journal totals as `Historical/cumulative` and reports safe
    per-invocation `invocation_counts` (`moved_this_run`, `attempted_this_run`,
    `skipped_already_moved`, `already_correct_this_run`, `held_or_failed_this_run`) without
    altering journal semantics or resetting progress.

### Fixed

- **Parent Genre Disputed vs Unresolved Misattribution (`musicvault/core/rules.py`, `musicvault/core/eligibility.py`, `musicvault/core/validation.py`)**:
  - Separated empty-evidence reason `"no recording-supported evidence"` from `"conflicting evidence"`
    and replaced naive `"conflict" in reason_text` matching on `"missing or conflicting"`.
  - Reduced false `parent_genre_disputed` Source routing holds from `251` to `51` (`200` tracks
    with broad/empty tags honestly reclassified to `parent_genre_unresolved` / `parent_evidence_pending_provider`),
    while ensuring genuine multi-parent Discogs releases (`Happy Hardcore + Hardcore`) remain
    accurately classified as `parent_genre_disputed`.
- **Wrong-Recording HDRR `ISRC conflict` Subgenre Leakage (`musicvault/core/rules.py`)**:
  - Enforced `candidate_identity_rejected(c)` inside both `candidate_field_values()` and
    `evaluate_hdrr_subgenre_policy()`, eliminating 6 wrong-recording HDRR subgenre promotions
    (including `Hyperverb & Bumloco - Is This A Dream (Bumloco Remix)`).
- **Local Acoustic Self-Identity & Cleared MusicBrainz ISRC Reuse (`musicvault/core/rules.py`, `musicvault/core/library_authority.py`)**:
  - Prevented non-stale `Local Acoustic DSP` candidates from being rejected by legacy filename-in-title
    `Identity mismatch` stamps while keeping stale (`is_stale=True`) and external mismatches rejected.
  - Added cleared-provider-only `MusicBrainz` verified ISRC cross-verification for `HDRR` `Text only`
    candidates without ever promoting disabled `SonoVault` or uncleared `Audiometa` ISRCs.
- **Tempo Resolution 10ms-Quantized Tag False Holds & Non-DJ Octave Doubling Guards (`musicvault/core/tempo_resolution.py`, `musicvault/core/library_authority.py`, `musicvault/core/acoustic.py`)**:
  - Recognized exact 10ms beat-period quantization exclusively on `embedded_tag` BPMs (e.g. `153.8`
    for `155 BPM`, `171.4` for `170 BPM`), reducing false `tempo_conflict` holds from `50` to `12`
    (`+2` benchmark improvements, `0` regressions) without weakening real or catalogue disagreements.
  - Passed `octave_corrected` into `resolve_tempo()` so uncorroborated Pop/Country octave jumps
    (`77 -> 154`, `80 -> 160`) hold honestly as `half_double_ambiguity` rather than `rounding_only`,
    and guarded `acoustic.py` 2x pulse-subdivision doubling for slow/non-DJ parent genres.
- **Key Diagnostics, Enharmonics & Version Matching (`musicvault/core/key_benchmark.py`, `musicvault/core/matcher.py`)**:
  - Added `adjacent_camelot` diagnostic mismatch class (never counted as correct), spelled-out
    sharp/flat normalization (`C sharp minor`, `F-sharp major`), and `Radio Mix` edition matching
    without breaking `Extended Club Mix`.

## 2.2.7.1 — Surgical database self-lock hotfix

Unblocks real production CLI and interactive-menu execution of the approved Gate 2 Sheet pilot
(and sibling guarded CLI executors) by fixing a deterministic same-process `fcntl.flock` self-lock.
Built directly on verified `origin/release/v2.2.7` (`b5ef263534d6494b256f68d0853995abcf9851f3`).
No database schema change (`SCHEMA_VERSION = 4`), no eligibility/licensing/provenance policy change,
no queue format change (`QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` preserved so unchanged v2.2.7
queues and approvals remain compatible after read-only reconciliation), and no live Google Drive or
Sheets writes performed by this release build. See `docs/REPORT_v2.2.7.1.md` for root cause,
red/green Termux PRoot reproduction, lock contract proof, test results, and owner-only deployment
and Gate 2 recovery commands.

### Fixed

- **Database self-lock across CLI and interactive menu (`musicvault/db_lock.py`, `musicvault/__main__.py`, `musicvault/cli/v225.py`, `musicvault/cli/v223.py`, `musicvault/cli/commands.py`)**:
  - Root cause: `musicvault/__main__.py:main()` acquires `database_lock(config.db_path)` around all
    CLI dispatch and `main_menu()`, while `run_sheet_batches` (`run`/`resume` and `rollback`) and
    the `v223` CLI wrappers (`run_master_parent_execute`, `run_master_sheet_execute`,
    `run_subgenre_execute`, `run_subgenre_rollback`) re-acquired `database_lock(...)`. On Linux /
    Termux PRoot, each `os.open()` creates an independent open file description, so the nested
    `fcntl.flock(fd, LOCK_EX | LOCK_NB)` raised `BlockingIOError` ->
    `RuntimeError("Another MusicVault process holds the database lock.")` before any journal record
    or external mutation.
  - Established a single lock-ownership contract in `musicvault/db_lock.py`:
    - `database_lock(path)` remains strictly non-reentrant with real OS `fcntl.flock(LOCK_EX | LOCK_NB)`
      and `O_CLOEXEC` (preserving all direct exclusion checks and existing lock-contention tests).
    - `database_lock(path, register_owner=True)` (used by the outer CLI entrypoint in `__main__.py`
      and outermost direct-call `ensure_database_lock`) records ownership keyed by
      `(os.getpid(), threading.get_ident(), str(canonical_lock_path(path)))` while the OS lock fd
      is open, with `os.register_at_fork(after_in_child=...)` clearing inherited ownership and
      closing duplicated child fds without releasing the parent's flock.
    - `ensure_database_lock(path)` reuses an active owned lock held by the same process and thread
      for the exact canonical lock path, or acquires a real OS lock for direct Python callers. Lock
      files are never unlinked.
  - Updated `run_sheet_batches` (`run`/`resume`, `rollback`, `recover`), `run_sheet_field_plan`
    (`live=True, apply=True`), `run_parent_route_batch_execute`, `run_parent_route_batch_rollback`,
    `run_master_parent_execute`, `run_master_sheet_execute`, `run_subgenre_execute`, and
    `run_subgenre_rollback` to use `ensure_database_lock(...)` continuously across preconditions,
    execution, journal persistence, and read-back with zero lock gaps.
- **Real entry-point & cross-process lock regressions (`tests/test_v2271_database_self_lock_hotfix.py`)**:
  - Added 20 regression tests exercising the real installed `musicvault` console script,
    `python -m musicvault`, `musicvault.__main__.main(...)`, interactive menu options `61`/`62`
    under `main([])`, real cross-process `flock` exclusion and post-release recovery, thread and
    forked-child rejection, canonical symlink/alias resolution, exception release, sibling CLI
    executors, and unchanged synthetic v2.2.7 queue/approval compatibility under `2.2.7.1`.

## 2.2.7 — Architecture consolidation & production recovery (Option B)

Consolidates MusicVault's competing policy, Sheet execution, and parent routing paths onto a single
verified policy/provenance contract, a single SQLite-backed metadata-only Sheet execution lane, and a
single parent routing engine (`parent_route_batch`). Built cleanly from verified `v2.2.6.1`
(`531426e6`) — no database schema change (`SCHEMA_VERSION = 4`), no database reset, no journal
deletion or truncation, no licensing policy override, and no live Google Drive/Sheets writes executed
by this release build. See `docs/REPORT_v2.2.7.md` for the full `F-01`–`F-11` verification matrix,
recalculated eligibility baseline, and explicit release gate status (Gate 1 offline/isolated vs
Gates 2–4 NOT AUTHORIZED).

### Consolidated & Fixed (`F-01`–`F-11`)

- **`F-01` — Durable SQLite Sheet operation & recovery authority (`sheet_batch_queue.py`, `sheet_batch_recovery.py`, `sheets_sync.py`, `cli/v225.py`)**:
  - Eliminated cross-queue legacy JSONL record adoption deadlock; Sheet execution and recovery
    authority now lives in SQLite `rollback_manifests` (`SCHEMA_VERSION = 4`, zero migration) while
    preserving legacy `sheet_batch_journal.jsonl` strictly byte-for-byte read-only.
  - Read-only recovery (`action="recover"`) writes fingerprint-bound `not_written` clearance records
    into SQLite so fresh approved queues can execute cleanly after verified zero-effect failures,
    while verified `after_observed_unproven`, `partial_or_conflicting`, and unreadable states remain
    strictly blocked (`retry_allowed=False`).
  - Pre-write drift/refusal errors now raise `PreWriteRefusalError` and record `pre_write_refused`
    (never tainting SQLite as `uncertain`), eliminate spurious `content_mismatch` on non-empty
    manifests, export machine-readable refusal diagnostics on every hold/refusal, and enforce
    SQLite `database_lock` concurrency protection.
- **`F-02` — Shared licensing, truthful provenance, tempo & acoustic currency (`library_authority.py`, `sheet_live.py`, `authority_contract.py`)**:
  - Enforced `licensing.resolve_cleared_families()`, `DISABLED_RESEARCH_PROVIDERS`, and
    `is_provider_field_permitted()` across every Sheet and parent routing preview/executor;
    disabled/uncleared sources (`SonoVault`, `Audiometa`) are blocked unless rescued by an
    independent eligible source.
  - Enforced per-field acoustic analyzer currency (`bpm >= 2.0.7`, `key >= 2.2.0`) and `MEDIUM`/`HIGH`
    confidence floor; stale pre-2.2.0 keys and LOW acoustic rows are held (`stale_acoustic_evidence`)
    instead of promoted as reliable `local_acoustic`.
  - Wired `tempo_resolution.resolve_tempo()` directly into authority resolution (integer BPM only,
    holding uncorroborated Hardstyle/Hardcore/DnB half-tempo proposals as `tempo_conflict`).
  - Held proposals lacking truthful structured provenance (`empty_structured_provenance`, keeping
    artist-derived HDRR hints advisory) instead of writing blank provenance.
- **`F-03` — Subgenre normalization & manual lock enforcement (`field_contract.py`, `rules.py`)**:
  - Fixed `_norm_value("subgenre")` and `_authority_agrees("subgenre")` to use `canonical_subgenre()`
    instead of collapsing subgenres to parent genre via `canonical_genre()`. `Euphoric` and
    `Rawstyle` are now strictly distinct; manual locks and populated user cells can no longer be
    silently bypassed as false `already_correct`.
- **`F-04` — Chronological/semver queue discovery & simplified core menu (`cli/v225.py`, `cli/menu.py`)**:
  - Replaced lexicographic `files[-1]` filename sorting with `discover_sheet_queues()` sorted by
    validated manifest timestamp and parsed semantic version; skips corrupt JSON files with per-file
    diagnostics and holds pre-`v2.2.7` queues from live execution until re-previewed.
  - Simplified the default menu landing screen to a concise 7-item Core Workflow (`60/61/62/56/25/20/19`)
    with all legacy/advanced options (`1–63`) grouped cleanly behind `a` while preserving direct
    numeric dispatch and Termux `<=76`-column readability.
- **`F-05` / `F-06` / `F-07` — Unified parent routing lane (`parent_route_batch.py`, `folder_inventory.py`, `parent_planner.py`, `routing.py`, `cli/v225.py`)**:
  - Consolidated `parent-plan` / menu `56` (when live Drive is connected) onto `parent_route_batch`
    with `master=True, max_items=0, field_level_eligibility=True, enforce_licensing=True` for
    unbounded read-only previews (`>25` tracks without crashing) and exact preview/executor parity,
    while keeping execution bounded to `<=25` explicitly approved file IDs.
  - Added Vault-only alias resolution (`Pop -> Pop & Alternative`, `Hip-Hop -> Hip-Hop & Rap`) via
    `FolderInventory.resolve_vault_parent()`, verified listing completeness checks (incomplete
    listings hold as `destination_folder_unknown`, never `verified_missing`), and `membership_conflict`
    holds.
  - Fixed unreachable post-`return` dead code in `routing.py:decision_digest()`, added licensing
    enforcement to `routing.assess_route()`, and eliminated double-counted `requires_live_verification`
    in `parent_planner.py`.
- **`F-08` — Unique per-approval operation lifecycle (`sheet_batch_queue.py`, `cli/v225.py`)**:
  - Issued unique `approval_id` values per approval (`approval-<utc>-<uuid8>`) so repeated execution
    of the same approval stays idempotent while verified rollback followed by fresh approved reapply
    of identical payload content succeeds cleanly with full audit lineage.
- **`F-09` — Metadata-only Sheet writes & fail-closed protections (`sheets_sync.py`, `sheet_live.py`, `manual_state.py`)**:
  - Reused `sheets_sync.execute_approved_tracks_writes(..., metadata_only=True)` so live Sheet
    batches modify ONLY explicitly approved metadata cells (`Genre`/`Subgenre`/`BPM`/`Key`) — zero
    `Q:AA` audit columns written.
  - Fixed whole-sheet `protectedRanges` (omitted `endRowIndex`/`endColumnIndex`), conservative
    `unprotectedRanges` exception semantics, fail-closed protection metadata read errors,
    2D header unwrapping, and arbitrary `drive_id_col_0` (including column index `0`).
- **`F-10` — Test isolation & OAuth 1.2.1 compatibility (`tests/conftest.py`, `core/exports.py`, `auth.py`)**:
  - Isolated default export/config/DB/journal paths before pytest collection (including child
    subprocesses via `MUSICVAULT_DEFAULT_EXPORT_DIR`) so tests never touch production exports.
  - Added compatibility shim for `google-auth-oauthlib 1.2.1` (`WSGITimeoutError`) and fixed
    `auth.py` catching `TimeoutError` inside `except OSError`.
- **`F-11` — Canonical Vault membership contract (`library_scope.py`, `reliability.py`)**:
  - Selectively ported `normalise_membership_role()` and `membership_role_contract()` (fixing blank
    `parent_id` edge cases) so stored `destination` and `vault` both canonicalize to Vault while
    conflicting dual-root rows hold explicitly. Fixed `reliability.py` SQL filter that dropped
    1,453 `destination` Vault tracks.

## 2.2.6.1 — Sheet batch execution hotfix

- Fix: the v2.2.6 batch entry point called `execute_live_field_plan` without importing it and raised
  `NameError` after the operator approved the pilot batch. The production executor is now bound in
  `run_sheet_batches`, and the transport and payload are validated before any journal line.
- Replace the whole-Sheet fingerprint stale gate with per-batch cell preconditions
  (`expected_before` / `expected_after` / `other` / `unknown`). The queue's own writes no longer stale
  later batches; an unrelated edit no longer blocks the queue.
- Scope every journal record and lookup to spreadsheet, tab, queue digest, batch digest and payload.
  Reconcile and rollback no longer count or touch another queue's verified rows, and ambiguous legacy
  records are held.
- Approval requires the exact digest and one named batch; the approval file is SHA-256 verified before
  execution. Menu 61 shows pilot vs bulk, the queue, the batch list and the exact payload, and
  defaults to NO.
- Add read-only pilot recovery (`sheet-batches --action recover`, menu 62): exact cell classification,
  manifest and journal evidence, a durable decision file and a `recovery_decision` journal line.
  No replay, no journal deletion, no `uncertain` downgrade.
- Batch preview keeps before/after, field, confidence, category, provenance, evidence source and the
  missing-provenance flag per exact cell. Add `--action preview`.
- Menu 62 reconciles before it resumes. Version is 2.2.6.1; queue format stays v2.2.6 compatible.
- No production write, bulk approval or parent movement is claimed or authorised by this release.

## 2.2.6 — Production execution and integration recovery

Turns the v2.2.5 read-only planners into a resumable, bounded execution path and fixes the three
defects that blocked it. No schema change, no database reset, no acoustic run, no automatic
provider sweep, and no live Google write from the development environment. See
`docs/REPORT_v2.2.6.md` for the gate status and the exact unrun production checks.

### Fixed

- **Absent folder ID is unknown, not missing** (`musicvault/core/folder_inventory.py`, new):
  `exists`, `verified_missing`, `ambiguous`, `unknown` and `error` stay separate. Folder creation is
  planned once per root and path, and only after a complete read proves the folder absent. A partial
  or failed read never authorises a duplicate.
- **No ready move without verification** (`musicvault/core/parent_planner.py`): a missing verifier
  yields `requires_live_verification`; a missing or trashed file is rejected; a Sheet/parent genre
  contradiction holds the move. Outcomes are mutually exclusive and reconciled with a source/Vault
  split.
- **Honest benchmark**: `modelled_before_calls` and `observed_after_calls` are named separately, and
  a run without a real verifier is labelled a fixture. The synthetic always-true verifier is gone.
- **Real parent preview wiring** (`musicvault/cli/v225.py`): configured source/Vault roots, a real
  read-only folder inventory, stored current parents and a bounded `--verify-limit`. No hardcoded
  destination IDs or paths.
- **Manual locks compared exactly** (`musicvault/core/authority_contract.py`): a lock of `Rawstyle`
  is not satisfied by a resolved `Hardstyle`, so automation can no longer overwrite a family-adjacent
  user choice.

### Added

- **Bounded Sheet batch queue** (`musicvault/core/sheet_batch_queue.py`, menu 60–62,
  `sheet-batches`): the full ledger becomes a deterministic queue of at most 25 changed rows per
  batch, one entry per exact file ID, with a per-batch digest, a queue digest, a manifest, a
  snapshot fingerprint, a resume journal, stale-approval refusal and verified read-back. Reuses
  `execute_approved_tracks_writes`; rollback reuses `rollback_sheets_manifest`.
- **Placeholder replacement category** (`musicvault/core/sheet_live.py`,
  `musicvault/core/sheet_field_plan.py`): Genre `Unclassified` and Subgenre `Needs Review` /
  `pending` are separate reviewable writes. A manual lock, conflict, formula or protected cell still
  wins; a substantive genre or unknown token is never treated as a placeholder.
- **Genre and HDRR diagnostics** (`musicvault/core/genre_diagnostics.py`, menu 63,
  `genre-quality`): named unknown-subgenre reasons with raw payload and freshness, specialist
  conflicts against generic labels, Sheet/authority parent agreement, and suggestions without a
  parent listed by exact ID with no auto-routing claim.
- **Headless OAuth fallback** (`musicvault/auth.py`): the real authorization URL is printed before
  the loopback callback, `BROWSER` is respected, a busy port falls back to an ephemeral one, failure
  causes are named, and the old token is kept until a successful replacement.

## 2.2.5 — Metadata independence, authority and production advancement

Makes acoustics optional, rebuilds field authority around recording identity, and gives every
consumer one contract. No schema change, no database reset, no mass reanalysis and no live Google
write. See `docs/REPORT_v2.2.5.md` for the workstream status and the measured results.

### Added

- **Acoustic operating modes** (`musicvault/core/acoustic_modes.py`, menu 50, `acoustic-modes`):
  `disabled`, `targeted` (default), `missing_evidence`, `outdated_evidence`, `full`. Every
  recommendation carries one reason code. Stored evidence is preserved and reported as current or
  historical; a missing acoustic row never vetoes a catalogue decision.
- **Catalogue-first BPM/key authority** (`musicvault/core/catalogue_authority.py`, menu 51,
  `catalogue-authority`): exact remix/version matching, ISRC/MBID identity, duration corroboration,
  independence counted by dataset origin, safe half/double tempo resolution, Camelot keys, integer
  BPM, source URLs and a provider permission register (Beatport and TuneBat disabled).
- **Field-specific research eligibility** (`musicvault/core/research_eligibility.py`, menu 52,
  `research-plan`): eleven outcomes, whole-library scope including the Vault, targeted provider
  fallback, and fresh requests counted separately from cache reuse and from newly resolved fields.
- **HDRR specialist authority** (`musicvault/core/hdrr_authority.py`, menu 53, `hdrr-authority`):
  artist-derived stays MEDIUM and advisory, self-corroboration is not independence, LOW is never
  persisted, a parent mismatch triggers reassessment, and the six operator-confirmed fixtures are
  regression data.
- **Unified authority contract** (`musicvault/core/authority_contract.py`, menu 54,
  `authority-report`): nine separate facts per field, independent field decisions, consumer
  reconciliation, and an auditable, reversible acoustic-key provenance correction.
- **Field-level Master Sheet plan** (`musicvault/core/sheet_field_plan.py`, menu 55,
  `sheet-field-plan`): independent eligibility per field, machine values corrected rather than
  treated as locks, manual overrides preserved, duplicate writes impossible, digest-bound approval
  with rollback, advisory Suggested Subgenre columns, and a Sheet readback diagnostic.
- **Local-first parent planner** (`musicvault/core/parent_planner.py`, menu 56, `parent-plan`):
  inventory → manual authority → local eligibility → candidates → cached folder structure → live
  verification only where required → proposals, with a measured Drive request count.
- **Work telemetry** (`musicvault/core/work_telemetry.py`, menu 57, `work-report`): stage, real
  counts, remaining work, provider requests, network wait, cooldown, outcomes, elapsed time and a
  measured ETA. A heartbeat never resets the stall timer.
- **Automatic exports** (`musicvault/core/exports.py`, menu 58, `export-status`):
  `/sdcard/Download/MusicVault/Exports/` by default with writable fallbacks, descriptive names,
  JSON and CSV together, no overwrite, and a manifest.
- **Guided workflow v2.2.5** (menu 59, `guided-advance`): assess → actionable decisions → read-only
  plan → approval digest → authorised local apply → Sheet preview → parent preview → report.

### Fixed

- A missing or historical acoustic row no longer blocks a catalogue decision.
- A low-confidence acoustic key no longer overwrites a stronger catalogue key (Saving Light).
- A genuine tempo disagreement is held for review instead of being folded (Nightcraft).
- A parent route no longer waits for BPM, key, subgenre or an unrelated provider.
- An existing populated machine value is no longer read as a manual lock.
- Acoustic key decisions are no longer reported as catalogue provenance.
- Completed runs with zero processed work are no longer reported as completed.
- Counts that exceed the library size are clamped and flagged.
- Exports no longer need a typed path and no longer overwrite an earlier export.

## 2.2.4 — Metadata integration and production readiness

Turns accumulated evidence into durable, usable metadata. One shared field contract decides every
write; durable decisions are consumed by the Sheet planner, the completion dashboard, the tempo audit
and the key audits. No schema change, no research reset, no live Google or production run.

### Added

- **Guided advancement** (`musicvault/core/advance.py`, menu 46): assess → safe cached recoveries →
  digest-bound approval → local apply → revalidate → next plan → measured before/after by exact file
  ID, with checkpoint resume and a tampered-checkpoint refusal. External Google steps are refused and
  named, never executed.
- **Recovery classes** (`field_contract.classify_recovery`, `summarize_recovery`): `existing_ready`,
  `newly_resolved`, `confidence_upgrade`, `value_correction`, `already_persisted`, `conflict_review`,
  `provider_restricted`. Only the first three are safe to approve on their own.
- **Provenance classes** (`provenance_class`, `provenance_classes`): acoustic, catalogue, embedded,
  artist-rule, mixed. An acoustic reading and a catalogue value are no longer one anonymous label.
- **Key provenance audit and remediation** (`musicvault/core/key_provenance.py`, menu 47): read-only
  audit of stored key decisions (`valid`, `provenance_correction_required`, `reanalysis_required`,
  `unresolved`) plus a separately approved, journalled, reason-only remediation plan.
- **Tempo resolution** (`musicvault/core/tempo_resolution.py`): one ambiguity class per track — weak
  rhythmic evidence, half/double ambiguity, genre-assumption conflict, independent-source
  disagreement, variable tempo, rounding, analyzer limitation. A Pop label can no longer hold a
  strong 160 BPM hardstyle measurement.
- **Parent routing audit** (`musicvault/core/parent_routing_audit.py`, menu 48): every track in
  exactly one category that sums to the track count, a cause breakdown for resolved-but-not-routable
  genres, and an opt-in safe route plan with folder proposals.
- **Suggested Subgenre workflow** (`musicvault/core/suggested_subgenre.py`, menu 49): evidence kinds
  `recording_specific`, `artist_derived`, `self_corroborated`, `manual_user`; artist-derived hints
  can never reach HIGH; subgenre stays optional and editable.
- **Core completion definition** (`completion.core_completion`): BPM + key + parent genre only. Tests
  passed, research attempts, review cells, optional subgenre and folder membership are excluded by
  name.
- **Per-field Sheet approval plans**: `outcomes.field_plans` gives each field its own rows, cells and
  advisory digest, so BPM can be approved without genre.

### Fixed

- **Existing metadata was counted as a discovery.** The planner read only the Sheet row. Durable
  decisions, manual locks and unresolved conflicts are now read once and decide every field. A
  repeated resolved value is `existing_transferred`; a disagreeing proposal is held.
- **Durable decisions were invisible to the planner.** A durable key with no fresh candidate is now
  proposed as a transfer with its own state, instead of a "missing evidence" review state.
- **A first-party acoustic key was recorded as recording-verified catalogue evidence.** It is now
  `exact_file` evidence; provenance names the class, family, verification and level.
- **A failed authority lookup was read as "no locks, no conflicts".** It now fails closed with
  `authority_lookup_failed` and the failing table name.
- **Progress accounting.** Stage-scoped counters and denominators, `refused` as a terminal state,
  apply denominators from approved actions, and real per-row progress in completion and Sheet
  planning. `0/2295` reports `percent: null`, never 100%.
- **A broad genre label could hold or double a strong BPM.** Specialist categories now outrank broad
  labels, and no value is snapped to 150/155/160.

### Changed behaviour to note

- The live-progress record schema is now `v2.2.4_live_progress`. A reader ignores records written by
  an older process; it does not misread them.
- `percent` and `eta_seconds` are `null` while nothing has been processed.

## 2.2.3.1 — BPM measurement contract hotfix

Production hotfix for menu 6 ("Targeted metadata recovery plan") crashing with
`TypeError: float() argument must be a string or a real number, not 'dict'` on scope `all`.
No schema change, no research reset, no Sheet write, no Drive movement.

### Fixed

- **BPM measurement contract.** `cluster_bpm_candidates` stores structured measurements
  (`{"family", "raw_bpm", "verification"}`), but `evidence_recovery._disagreement_values` coerced
  each entry with `float(entry)`. It now reads the number through the documented
  `rules.bpm_measurement_value()` accessor, so conflicting BPM candidates are classified instead
  of crashing the whole preview.
- **Malformed evidence is excluded, never invented.** A measurement with no usable numeric
  `raw_bpm` is skipped and reported (`excluded_measurements`, `counts.excluded_bpm_measurements`,
  `blocks: malformed_bpm_measurement`); it can never become a proposed value.
- **One bad record cannot abort a plan.** A track whose stored evidence cannot be evaluated at all
  is excluded and named in `errors` / `counts.excluded_tracks`; the rest of the library is still
  classified and planned.
- **Consumer audit.** `coverage._resolve_col_provenance` credits a BPM family only when its
  measurement carries a numeric `raw_bpm`. No other module coerces a measurement entry.

### Fixed (key audit → key-only plan reconciliation)

- **Menu 35 and menu 36 disagreed (75 recoverable vs 1 proposed).** The key-only plan dropped every
  candidate whose *transient resolver status* was `verified` with the same key
  (`key_recovery_audit.plan_key_only_recovery`). That status is recomputed from candidates and
  acoustic rows on every run; it is not proof that a key is stored. The plan now uses the durable
  metadata authority instead.
- **Durable-authority verification.** "Already verified / no change required" now requires the key
  to exist in `field_decisions(key)` (or `manual_field_locks(key)`) at an equal or stronger authority
  level. A key the resolver reports but the authority does not hold is proposed as
  `persist_verified_key`, not silently skipped. A stored equal-level but different key is a
  correction (`correct_key`); a stored weaker row is an authority upgrade (`upgrade_authority`).
- **Five explicit, reconciled buckets.** `cached_evidence_available` = `already_verified_no_change_required`
  + `authority_upgrade_available` + `actual_key_correction_available` + `excluded_candidates`, by
  exact file ID (`recovery_buckets`, `recovery_bucket_file_ids`, `recovery_reconciliation`,
  `durable_authority`, `excluded_candidate_reasons`; the plan adds `reconciliation` with the same
  file-ID lists and a `reconciled` flag). Options 35 and 36 print the same numbers.
- **Safeguards preserved, not relaxed.** Manual locks and `USER_LOCKED` decisions remain protected
  and are excluded with an explicit reason (`manual_lock_preserved`,
  `existing_user_locked_decision`); an existing *stronger* durable authority is never overwritten or
  downgraded (`existing_stronger_durable_authority`); disagreements, identity and terms holds stay
  out of the plan; validated BPM decisions and acoustic BPM measurements are never touched.

### Added — universal live progress reporting

Production testing showed long previews and audits with no meaningful feedback: normal processing was
indistinguishable from a frozen engine. Every long-running CLI and interactive-menu operation now
reports through one shared system (`musicvault/core/live_progress.py`).

- **What is reported:** immediate start confirmation, the current stage, processed/total and
  percentage, the current track/provider/API operation, elapsed time, measured rate, ETA, a periodic
  heartbeat (it keeps firing while the main thread is inside a slow network call), and explicit
  `RETRY` / `RATE LIMITED` / `TIMEOUT` / `STALLED` indicators, plus live eligible/held/recovered/
  skipped/failed counters where the operation has them.
- **No fabricated numbers.** When the denominator is unknown, percentage and ETA render as
  `unknown`; a rate appears only after a measurable interval. Nothing is estimated from assumptions.
- **Termux-friendly:** one compact line per event, `flush=True` on every write, no ANSI redraws.
- **Second terminal:** `musicvault progress --live [--watch] [--once] [--export-json FILE]` shows every
  active operation (stage, current item, counts, rate, ETA, heartbeat age, stall flag) and exports the
  same machine-readable status. Menu 4 now shows live operations and can watch until they finish;
  menu 5 shows the live block beside the execution-journal snapshot.
- **Accurate states, no phantoms:** `running`, `completed`, `failed`, `interrupted` (Ctrl+C) and
  `cancelled` (operator declined) are recorded exactly. A record whose process is gone is reported as
  `interrupted`, never `running`; a live process with no progress for the stall window is flagged
  `STALLED`.
- **Read-only by construction:** progress records are plain JSON files under
  `<config_dir>/live_progress/`, written atomically. Monitoring opens no database connection and
  performs no write, so a preview can be watched from a second terminal without touching the library.
- **Coverage:** scan, hydration, research, acoustic analysis, metadata recovery plan/apply, key audit,
  key-only recovery plan/apply, eligibility comparison, parent planning/execution/reconciliation/
  rollback, Sheet planning/execution/rollback, subgenre plan/execute/rollback, tempo/HDRR/library/
  completion/inventory audits and the full-library pass. Provider HTTP retries, 429 windows and
  timeouts are reported from the provider layer itself.
- **Unchanged safeguards:** approval gates, plan digests, journals, checkpoints, manual locks and
  read-only previews behave exactly as before; no schema change and no new database writes.

### Fixed — Master Sheet preview reconciled with durable metadata authority

The first whole-library Master Sheet preview (2,295 rows) proposed 712 BPM writes, all
`MEDIUM_PROVISIONAL` / `local_acoustic`. 706 of them repeated a value the database had already
resolved, and six contradicted the completion dashboard's decision state. The preview could not say
which was which, and it proposed zero key, parent-genre and subgenre writes without explaining
already-populated fields apart from genuinely held ones.

- **Root cause:** the write planner read only the Sheet row (locks, cell value, placeholder). It
  never read `field_decisions`, `manual_field_locks` or `metadata_conflicts`, so an empty cell hid a
  resolved value and a contradicting MEDIUM acoustic value became eligible.
- **One shared contract** (`musicvault/core/field_contract.py`), used by the Sheet writer, the
  completion dashboard and the tempo audit:
  - `manual_lock`, `durable_conflict`, `unresolved_metadata_conflict`,
    `unresolved_recording_identity` and `tempo_conflict` hold a field; a hold never writes;
  - a MEDIUM `local_acoustic` BPM/key needs a resolved recording identity, and a MEDIUM acoustic BPM
    needs a tempo result of `keep` with the same integer (an unexplained independent disagreement is
    a tempo conflict, not a write);
  - an allowed write is classified as `existing_metadata_transferred`, `newly_resolved_metadata`,
    `confidence_upgrade` or `correction`; supporting review cells stay outside all four;
  - a durable decision that already holds the value keeps its own level and state, so a transferred
    `HIGH_LOCKED` value is not downgraded to MEDIUM.
- **The preview now explains every field:** `field_outcomes` separates `proposed`, `sheet_populated`
  and `blocked` by reason per field; 768 stale acoustic key fields (analyzer older than 2.2.0) are
  reported as skipped evidence, and the 310 terms-held candidates split by family
  (`terms_held_by_family`: 286 AudioMeta, 24 HDRR). Held changes are listed in `authority_held` with
  the durable value and state, and are absent from the plan and its digest.
- **Dashboard and audit agree:** `completion-report` adds a per-field `field_authority` block
  (durable resolved, populated in database, conflict review, manual locked, unresolved conflicts),
  and the tempo audit reports `decision_agrees` / `decision_conflict` with summary counts.
- **Unchanged:** manual overrides, existing Sheet values, provider retention terms, integer BPM,
  approval gates, plan digests, journals, rollback manifests and read-only previews. No schema change.
- **Tests:** `tests/test_v2231_field_contract.py` (17 production-shaped cases),
  `tests/test_v2231_completion_authority.py` (6) and `tests/test_v2231_tempo_authority.py` (7);
  full suite `1,240 passed`. Operator note: `docs/FINDINGS_v2.2.3_production.md`.

### Unchanged

- Integer BPM display, half/double-tempo corroboration, confidence levels and provenance.
- The plan digest basis (`mode`, `version`, `scope`, `fields`, proposed values) and the
  local-only apply gate: existing v2.2.3 plans still validate and apply.
- Manual locks, verified decisions, journals, cached candidates and completed research.
- Option 36 (key-only recovery) does not share this path: it never reads BPM measurements.

## 2.2.3 — Full-library execution and metadata recovery

Turns the verified v2.2.2.1 engines into a whole-library workbench. No schema change, no
production Drive/Sheet mutation during development, no cache deletion and no reset of completed
research. Every existing database, journal, backup, artist rule and manual override is preserved.

### Whole-library parent organisation (menu 24 → 25)

- **Master plan over the entire library.** `master-parent-plan` evaluates Source and existing Vault
tracks together and lists every proposed destination with one digest bound to the exact file IDs.
Pilot (10), custom (`--limit`) and all-eligible modes; the 25-file safety batch stays, the repeated
per-batch approval does not.
- **Automatic internal batches.** `execute_master_parent_plan` slices the approved plan into ≤25-file
batches, revalidates each file immediately before its single mutation, journals before the attempt,
verifies the destination by read-back and commits local membership only after success.
- **Resume, reconcile, rollback.** A journaled run resumes at the first untouched file; an unknown
transport outcome is reconciled from read-back and never retried; every confirmed batch is
rollback-able from its journal (`master-parent-rollback`).
- **Missing destinations (22 in the last preview).** Canonical folder proposals ride in the same
master preview, are created only on explicit `--approve-folder-key`, verified by read-back, and only
then do the associated movements run. Previews never create folders.

### Whole-library Sheet writes (menu 27 → 28)

- `master-sheets-plan` builds one immutable preview for the whole library (2,295 indexed rows in the
last production preview) with before/after values for every approved cell and no 50-row approval cap.
- `master-sheets-execute` writes automatic internal batches of ≤50 rows with drift/lock checks,
journal-before-write, read-back verification, a per-batch rollback manifest and resumable progress.
- Field selection: `all`, `bpm`, `key`, `parent_genre`, `subgenre` or any combination. Supporting
review cells are reported separately and are never counted as recovered metadata fields.

### Field-level eligibility (requirement 5)

- `musicvault/core/eligibility.py` separates parent-genre eligibility from unrelated incomplete
fields. A track with reliable identity and sufficient parent-genre evidence can route to its parent
folder while BPM, key or subgenre are still incomplete.
- Legacy behaviour is the default for the old digest; the new contract is opt-in and its digest key
only appears when used. Identity, conflict, provider-authority and owner-approval safeguards remain.
- `eligibility-compare` prints before/after totals and explicit exclusion attribution.

### Metadata and key recovery (requirements 6–7)

- `metadata-recovery-plan` / `metadata-recovery-apply`: deterministic reuse of evidence already
collected (research results, deferred/accepted fields, Sheet-vs-local gaps) with 0 provider calls
and no cache deletion; reports exactly how many previously unusable fields become usable.
- `key-hold-audit` attributes every key hold (missing evidence, stale acoustic exclusion, low
confidence, catalogue disagreement, identity mismatch, provider retention, protected key).
- `key-only-recovery` recovers keys from reusable evidence and never touches a validated BPM.

### Acoustic BPM audit (requirement 8)

- `tempo-audit` measures half/double-tempo confusion, 160-BPM clustering, genre-conditioned mix and
candidate separation, with an integer-BPM recommendation and explicit "insufficient evidence"
holds instead of forcing hard-dance tracks into an expected range.

### HDRR policy (requirement 9)

- `hdrr-policy-audit` explains per-field licensing versus metadata confidence, separates
recording-specific evidence from artist-derived hints, flags self-corroboration and preserves
conflict/manual holds. Includes the Killshot, Galactixx & Stef Classens, RVAGE & Diandra Faye, Riot
Shift and Sefa investigations.

### Manual subgenre workflow (requirement 12)

- `subgenre-dropdown` installs the editable User Subgenre validation, `subgenre-plan` previews the
folder movements from the operator's own selections, `subgenre-execute` creates approved missing
folders first and moves in resumable batches, and `subgenre-rollback` restores them.
User authority is never overwritten by a machine suggestion and the parent genre is never changed.

### Operations (requirements 13–15)

- **Menu rebuilt around the work.** Library processing / Metadata and Sheets / Organisation / System
groups, options 1-26 keep their old meaning, every new workflow lives at 27-45, and the layout stays
readable on a narrow Termux screen. The earlier menu → command wiring audit still runs over the
whole file.
- **Live progress.** `master-progress` reports operation, track, provider, completed/total, moved,
held, failed, skipped, current/total batch, elapsed, throughput, ETA, last success and resume
availability; a stale record is reported as *stale*, never as an active process.
- **Unified completion dashboard.** `completion-report` reports inventory/root membership, movement,
correct organisation, parent and subgenre eligibility, research and acoustic completion, evidence
collected vs accepted, Sheet presence, proposed and written metadata, protected cells and review
holds, with independent BPM/key/parent/subgenre counts and JSON + CSV exports.

### Reliability fixes found during the release

- `sheets_tracks_<timestamp>` rollback manifests collided for two batches finished in the same second,
losing rollback data; a colliding ID is now suffixed with the preview digest.
- The Sheet preview cap is gone for master previews without changing the executor's 50-row cap.

## 2.2.2.1 — Interactive parent-route execution hotfix

Fixes the confirmed production failure on Termux where menu option **25** (execute an approved
parent plan) stopped with `TypeError: run_parent_route_batch_execute() got an unexpected keyword
argument 'journal'` after the operator had already confirmed the batch.

- **Menu option 25 executes again.** `musicvault/cli/menu.py` now passes `journal_path=`, the name
  the command has always declared (`run_parent_route_batch_execute` in `musicvault/cli/commands.py`,
  and `musicvault/__main__.py` already did). An approved plan resumes organisation without
  re-scanning, re-hydrating, re-researching or re-planning.
- **Every interactive action audited against its command signature.** A regression test binds every
  resolvable call in `menu.py` — including the lambdas inside `main_menu` — to the real function
  signature, and asserts that every command the menu imports is covered by the audit. Running it
  against the v2.2.2 code reproduces the production `TypeError`; the audit also found one command
  imported by the menu but never wired to an action (`run_subgenre_sync`), which is now removed
  from the menu imports. The CLI `subgenre-sync` command is unchanged.
- **End-to-end regression coverage.** Menu confirmation, journal creation, exact digest approval,
  per-ID approval, execution and local membership read-back are exercised through the real menu →
  command → executor path with local Drive/Sheet fakes.
- **No routing protection changed.** Preview-first planning, digest binding, journal-before-attempt,
  one attempt per file, holds/deferred handling, reconciliation, rollback and the 10/25 batch caps
  are untouched. No classification policy, safety check, database content or metadata decision was
  modified, and no schema migration is involved.

## 2.2.2 — Execution and organisation

Turns existing evidence into controlled Sheet and Drive work. No schema change, no broad research
expansion, no production writes during development.

- **Independent acoustic field acceptance.** BPM and key now carry separate eligibility reports.
  A held, stale or failed key cannot discard an independently validated BPM (and vice versa).
  HIGH/MEDIUM BPM remains writable when the key detector is below its certainty gate; a 2.0.7 BPM
  stays reusable while its key requires 2.2.0. LOW/conflicting fields stay in review. The Sheet
  preview gate now reports the field-scoped policy instead of a blanket acoustic NO-GO.
- **Reference tempo regressions.** The real DSP path is exercised against independently known
  reference tempos for Hardstyle (150), Hardcore (180), Uptempo (200), Frenchcore (200),
  Slowtempo (95) and Techno (128), including a held key alongside an eligible BPM.
- **Automatic Vault folders.** Database planning uses the shared `destination` membership role and
  the shared classification resolver, so an empty `field_decisions` table no longer hides usable
  classifications. Routing exports using `parent_genre` are understood, identity-verified records
  held only by a missing folder become creation work, and canonical parent/subgenre folders are
  proposed automatically. Existing/duplicate/ambiguous destinations remain explicit, and creation
  still needs the exact digest, journal and apply switch.
- **Permanent manual subgenre protection.** New general `manual-subgenre-confirm` workflow (also in
  the menu) writes only a `USER_LOCKED` subgenre decision, leaves genre and unrelated fields
  untouched, and overrides automated suggestions. `Frenchtempo / Hybrid` is a configured Hardcore
  subgenre; the historical `Frenchtempo / Hybrid (review)` label is retained as review state until
  the operator confirms it. The two rejected Hyperverb cases are acceptance tests, not resolver
  exceptions.
- **Full-library routing.** The 400-ID candidate window is gone. Every track in the selected scope
  is evaluated before the bounded batch is chosen (default 10, hard cap 25). Consecutive plans
  advance through remaining eligible work; already-correct descendants stay no-ops.
- **Shared metadata reconciliation.** New read-only `metadata-report` (menu option 23) attributes
  per-field accepted, provisional, conflicting, retained-lock, write-ready and routing-ready
  counts, and cross-tabulates audit-resolved keys against dedicated recovery states instead of
  forcing the counters to agree.
- **Sheet execution.** `--batch-size` aliases the reviewed row cap (default 25, hard cap 50);
  remainder is reported as deferred. Existing field selection (`--fields bpm,key,genre,subgenre`),
  `--catalogue-only`, rollback manifests, read-back verification, duplicate-ID protection, drift
  checks and manual-lock protection are unchanged.
- **HDRR provenance.** HDRR decisions now carry non-empty structured provenance, keeping
  artist-derived and recording-level evidence distinct. Non-manual sources cannot overwrite a
  user-confirmed subgenre.
- **Operator menu.** New entries for metadata reconciliation, full-library parent preview and
  execution, and manual subgenre confirmation. Folder and parent execution read the digest and
  approved IDs from the reviewed plan, so routine work no longer needs hand-assembled ID lists.

## 2.2.1 — Live recovery corrections

Focused correction release on schema 4. No schema change, no acoustic rescan, no Sheet/Drive writes.

- **Full-library scope.** Key recovery now uses the shared `root_membership` contract, whose Vault role
  is `destination`. The previous `vault` literal excluded every Vault-only track (production: 900 of
  2,295 assessed, 1,395 excluded). `source`, `vault`/`destination` and `all` now reconcile exactly.
- **Provider history reuse.** A provider lookup already completed by general research at the current
  content version is skipped by the dedicated key engine instead of being repeated. Failed and
  budget-exhausted work remains eligible for retry.
- **MusicBrainz recording identity.** AcousticBrainz lookups now discover an identity-verified
  MusicBrainz recording ID (ISRC or duration match) when no cached ID exists, persist it with the
  candidate provenance, and reuse it on later runs. Text-only/title-only IDs are never used.
- **Resolver parity.** A MEDIUM-confidence key is usable when it comes from the exact file or a
  recording with verified identity and its persistence is licensed, matching the library resolver.
  Confidence is not inflated. Text-only identity, terms-gated SonoVault/AudioMeta persistence and
  genuine disagreements remain provisional/conflict, and conflicts are never auto-applied.
- **Conflict diagnostics.** Conflicting evidence now carries the competing Camelot values, provider,
  recording identity, confidence, content version, verification and explicit accept/reject reason.
- **Bounded advancement.** Research reads the whole scope before applying `--limit`, excludes only
  completed work, and orders never-attempted then least-recently-attempted files. A later 25-track run
  advances instead of selecting the same first 25 IDs; retry and budget-exhaustion state is retained.
- **Research-only execution.** `key-recovery --execute-research` performs bounded provider lookups and
  candidate persistence while global `DRY_RUN=true`; it does not apply field decisions, write a Sheet
  or move files. `--apply` keeps its separate gates.
- **Provider reconciliation.** Provider reporting includes GetSongBPM and AcousticBrainz; disabled
  providers are excluded from key research; SonoVault free-tier results are queryable for preview but
  are not accepted as durable keys without cleared terms or a paid plan. GetSongBPM remains optional
  and may stay unconfigured.

## 2.2.0 — Roadtrip: key recovery, metadata intelligence, Vault routing and CLI overhaul

A substantial feature release. Schema moves **3 -> 4** (additive tables only, verified backup first),
the acoustic analyzer moves **2.0.7 -> 2.2.0** (tuning-corrected chroma), and
`SHEET_SETUP_VERSION` moves to **v2.2.0**. The live v2.1.7.3 environment is untouched; this candidate
must be reviewed before any install or publish.

- **P0 — engine reliability.** New `musicvault reliability` diagnostics classify every hydration row
  (`pending_never_attempted`, `past_retry_without_attempt`, `deferral_loop`, `version_mismatch`),
  prove which `process_runs` rows are phantom by reading the process table, and report progress with
  `None` rather than a fabricated zero when no denominator or throughput exists. Phantom runs are
  only marked abandoned by an explicit, journaled `--abandon-run` after the process table proves them
  dead; no process is signalled and no research row is touched. `research_revisit_guard` keeps
  terminal research at the current content version from being re-queried unless a provider enrichment
  is due, the content version changed, or `--force` is explicit.
- **P1 — dedicated key recovery.** New `camelot.py` owns the 24-value vocabulary (canonicalisation,
  musical conversion, relations, conflicts). New `key_recovery.py` resolves each track to locked /
  verified / provisional / conflict / missing, retains provenance and confidence, reports conflicts
  instead of silently tie-breaking, and exposes gated `plan` -> `apply` with an exact fingerprint and
  a JSONL journal. A missing key is contractually never a parent-routing blocker. Manual overrides
  (`musicvault key-override`) lock a value against later runs and can be cleared without deleting
  research.
- **P1 — providers, verified before integration.** `provider_registry.py` records availability,
  licence, persistence permission, identity level, hard-dance coverage and attribution per provider.
  Integrated: **GetSongBPM** (CC BY 4.0 data, visible backlink required, persistence permitted with
  attribution, exact recording/song identity) and **AcousticBrainz** (CC0, optional MBID-keyed
  backfill; frozen 2022, weak hard-dance coverage). **Beatport** requires a partner agreement and
  forbids storing API data, and **TuneBat** has no public API (values are Spotify-sourced), so
  neither is integrated or contacted. Each key provider supplies only the fields it actually has;
  provider selection follows the missing field, never a fixed list, and local acoustic analysis
  always leads because it measures the actual file.
- **P1 — acoustic key detection.** `estimate_tuning_cents()` measures a global offset from spectral
  peaks and the chroma weights are rebuilt per window, so a detuned master is folded onto the correct
  semitone instead of splitting one pitch class across two. A 5-cent dead band means estimator noise
  on degraded material is never "corrected" (that regressed the noise calibration by a tier in
  testing). Analyzer compatibility is now **per field**: 2.2.0 changed only the key path, so a 2.0.7
  BPM stays current while only its key is marked for targeted reanalysis. Sheet writes keep the BPM
  and drop the stale key from a new Sheet write (`stale_acoustic_key_fields_skipped`); key recovery
  retains the previously accepted key with its confidence and provenance and separately flags
  `key_reanalysis_eligible`; a 2.2.0 run with no promotable key preserves an already accepted BPM
  instead of invalidating it. Old acoustic results are never deleted or downgraded.
- **P2 — metadata intelligence.** Provider plans are built from missing fields and capabilities;
  completed research is not repeated; HDRR remains the preferred harder-styles subgenre suggestion
  source; integer BPM, half-time and recording-identity safeguards are untouched. Coverage is
  reported per field, separately from accuracy.
- **P3 — Vault routing.** New `vault_folders.py` derives canonical destinations, drops subgenres that
  do not belong to the parent, treats a subgenre as optional, deduplicates by case/alias and refuses
  when two existing folders share a canonical name. Missing folders are created by a separate,
  explicitly approved `vault-folder-plan` -> `vault-folder-execute` step with `create_folder_once`,
  read-back verification and one attempt per folder. Nested destinations are created parent-first
  inside the resolved parent id (a same-named root folder does not satisfy them), and an
  operator-approved `--mapping` resolves ambiguous aliases into the plan and its preview hash.
  Moves remain a separate approved route execution, so folder creation can never move a file. The
  batch mover resolves an existing nested `Vault/<Parent>/<Subgenre>` and moves into it, falling
  back to the verified parent folder when the optional subgenre folder is absent; mapping is bound
  into the plan digest and re-applied at execution.
- **P4 — Google Sheets.** Key columns (User Key, Suggested Key, Key Source, Key Sync State) and the
  24-value Camelot `User Key` dropdown are **opt-in** via `musicvault sheet-setup --key-columns`, so
  the running v2.1.7.3 scan's sheet is not widened by default. `key_sync.py` validates explicit User
  Key cells, holds invalid or duplicate-header rows, previews machine-column suggestions, and only
  writes User Key locks or machine columns through a separate gated, journaled apply. Manual edits and
  locks are preserved; unresolved, suggested and verified values stay distinct.
- **P5 — CLI and menu.** The interactive menu was rewritten into grouped, numbered sections (pipeline,
  research, key recovery, acoustic, Sheets, Vault, reliability, providers, progress) and the old `S`
  collision is gone. New commands: `providers`, `reliability`, `key-recovery`, `key-override`,
  `key-sync`, `vault-folder-plan`, `vault-folder-execute`, `progress`. Every routine operation has a
  native entry point; no external Python script is required.
- **P1 — licensing verified from official pages.** GetSongBPM and GetSongKEY are treated as one
  provider family sharing the `api.getsong.co` credential: CC BY 4.0 data, visible backlink
  mandatory, 3,000 requests/hour, key blocked for one hour on excess. The client enforces a 1.25 s
  delay, persists only fields it is permitted to store, records the attribution requirement and
  redacts the credential from diagnostics. A provider with no completed work at the current content
  version is queried once; completed work is not repeated.
- **P4 — environment-bound tests resolved.** `imageio-ffmpeg` supplies the decoder used by the
  acoustic tests, and `install.sh --dry-run` now verifies only the interpreter instead of importing
  packages it has deliberately not installed. The complete offline suite passes.
- **P3 — progress and migration safety.** `progress` now reports current-analyzer, older-analyzer,
  failed and missing acoustic evidence separately and checks that the categories sum to the library,
  matching `library-audit` for the same rows instead of printing `failed 0`. `migrate --preview`
  prints the read-only 3 -> 4 impact (tables, row counts, analyzer mix, projected BPM/key work)
  without a lock, backup or schema change. GetSongBPM is now a first-class research capability, so a
  terminal track whose audit recorded it as `not_configured` gets one recovery attempt while
  completed provider work is still never repeated.
- **P6 — tests and docs.** 59 new offline regressions cover Camelot, provider licensing/selection,
  provider parsing, key states/conflicts/locks, Sheet key sync holds, folder dedupe/creation gating,
  nested destination routing and mapping, field-specific evidence compatibility, progress
  reconciliation against the exact 2,295-track production mix, migration
  preview/backup/idempotency, new-provider recovery, historical-key retention vs optional
  reanalysis, Sheet-locked subgenre routing into an existing nested folder, and detuned kick-heavy
  key detection.
  `docs/BENCHMARK_v2.2.0.md` defines the exact-ID 2.0.7 vs 2.2.0 comparison. See
  `docs/REPORT_v2.2.0.md` for the full report, provider links, benchmark caveats and known issues, and
  `docs/WORKFLOW_v2.2.0.md` for the device acceptance runbook.

## 2.1.7.3 — research telemetry, eligibility and progress correction (local candidate)

Run #5 reported "immediate eligible research: 0" while 1,240 tracks held overdue retry stamps, a
"next retry" five days in the past, 93 terminal records no engine attempt ever produced and 114
phantom `all_core_fields_resolved` holds. This release corrects reporting, eligibility and scope;
schema stays **3**, the analyzer stays **2.0.7**, `SHEET_SETUP_VERSION` stays `v2.1.6.1` and
`SHEET_ROW_RECOVERY_VERSION` stays `v1`.

- **P1 — telemetry and scheduling.** `run_process` now reports epoch-inspected, actual attempts,
  inspected/terminal outcomes, globally due work and future deferrals separately, so a finished
  epoch can no longer look like "nothing eligible". `next_retry_utc` is computed from future stamps
  only (a past deadline is reported as `ignored_past_retry_utc`, never as the next retry), the
  backlog query splits due-now from future, and `classify_pause_state()` gained
  `deferred_enrichment_due_now` so "due now" can never be described as "none are due now".
- **P1 — legacy zero-attempt eligibility.** A terminal status with `research_attempts = 0` (the
  v2.1 backfill) is not engine evidence. A third, mutually exclusive queue class `unattempted`
  makes those records eligible for one real attempt, considered last so they cannot starve the
  first-pass/retry fairness queue. No forced refresh, and no other record is re-queried.
- **P1 — resume.** A resume bumps the epoch and reopens overdue deferred records; terminal research
  stays excluded, so two consecutive resume epochs never repeat a completed lookup. Covered by
  regression tests.
- **P2 — full-library scope.** One canonical scope now drives hydration, research, the next-track
  selector, diagnostics and audit: `run --scope all` treats source and Vault records identically,
  `--scope source` no longer researches Vault records silently, and
  `get_research_queue_diagnostics()` resolves scope through the same predicate as the scheduler
  instead of a hard-coded `is_live_source = 1`. New `get_research_work_breakdown()` reconciles each
  record into exactly one bucket and reports source and Vault separately with completion
  percentages. Vault placement is never counted as metadata completeness; completed engine evidence
  is preserved wherever the file lives.
- **P3 — audit.** The readiness success token `all_core_fields_resolved` was parsed as a
  `field:detail` hold, inventing a metadata check on every resolved record. It is dropped only when
  `core_fields_readiness()` says the record is ready. Identity, confidence, conflict, manual-lock and
  routing safeguards are unchanged.
- **P4 — `musicvault progress`.** New native read-only monitor: run id, phase, epoch, stage state
  and elapsed time; inspected vs actual attempts; terminal completion and remaining workload;
  acoustic coverage, failures and BPM/key confidence yields; measured transfer and average analysis
  time; research and acoustic ETA with their basis; provider cooldowns and the next eligible retry;
  source/Vault completion. It opens SQLite with `mode=ro` and never takes the writer lock, so it
  runs beside an engine process; unmeasurable values are printed as `unknown`, never `0`.
- **P5 — provider policy.** `effective_provider_policy()` is derived from the predicates the engine
  uses: `allows_fresh_calls` mirrors `ProviderPolicy.permits()` (terms do not gate transient
  queries), `allows_persistent_cache` mirrors `BaseProvider.can_persist_cache()`, and
  `_OPEN_CACHE_FAMILIES` is asserted equal to each provider class's own
  `ALLOWS_OPEN_PERSISTENT_CACHE`. No terms, restriction, quota, cooldown, breaker or hard block is
  bypassed.
- **Tests.** `tests/test_v2173_research_telemetry_and_progress.py` (17, all offline) covers the
  Run #5 shape, consecutive resume epochs, mixed Source/Vault populations, legacy zero-attempt
  records, past and future retry stamps, concurrent read-only monitoring, the phantom hold and
  provider-policy agreement. The existing 797 tests are preserved.
- **Version `2.1.7.3`** in `musicvault/__init__.py`, `setup.py` and every `install.sh` banner.

See `docs/HANDOVER_v2.1.7.3.md`.

## 2.1.7.2 — row-recovery apply reaches the controlled writer (local candidate)

The first live `sheet-row-repair --apply` was refused by the executor's own guard: the command
resolved a read-only `SheetsService` for the preview *and* for the approved append, so
`write_values_raw` was never available. Previews were already correct; only the write path was
mis-wired. This hotfix changes no plan, payload, digest or journal contract — schema stays **3**, the
analyzer stays **2.0.7**, `SHEET_SETUP_VERSION` stays `v2.1.6.1` and `SHEET_ROW_RECOVERY_VERSION`
stays `v1`, so every v2.1.7.1 preview digest and fingerprint remains valid.

- **P0 — the approved append resolves `ControlledSheetsService`.** New
  `_resolve_controlled_sheets_service()` is called only inside the `--apply` branch, after the
  journal path and approval digest are present and after `DRY_RUN=false` is confirmed. Previews keep
  the read-only service, so no preview path can reach a write-capable client. An explicit
  `controlled_sheets_override`, or an injected `sheets_override` that itself provides
  `write_values_raw`, still wins where a caller supplies one.
- **The refusal guard is unchanged.** `execute_row_recovery_plan` still refuses any service without
  `write_values_raw`; the fix supplies the correct service instead of relaxing the check.
- **P1 — the one-attempt transport is now real.** `ControlledSheetsService.write_values_raw` asks
  the client for `num_retries=3`, so a 429/5xx would have been retried transparently while the
  journal claimed `write_requests=1, retried=false`. New `write_values_raw_once()` performs exactly
  one attempt (the range write itself is an idempotent overwrite, so retries were a reporting
  inaccuracy rather than a duplicate-row risk); the executor prefers it, and the journal plus the
  apply report record `write_transport=single_attempt` — or `service_default` when an older writer
  is supplied. Every other caller keeps the retrying method.
- **Tests.** `tests/test_v2172_row_recovery_cli_apply.py` (5) drives the real command handler with
  the default service resolution and no injected writer: preview constructs no write-capable client;
  the approved apply appends exactly once through the controlled writer and returns an apply report;
  `DRY_RUN=true`, a missing journal, a missing or wrong digest, and an incomplete or over-broad ID
  set each cannot write; the executor still refuses a read-only service; and the single-attempt
  method sends no `num_retries`.
- **Version `2.1.7.2`** in `musicvault/__init__.py`, `setup.py` and every `install.sh` banner.

See `docs/HANDOVER_v2.1.7.2.md`.

## 2.1.7.1 — live full-library audit correction (local candidate)

The first live full-library audit exposed defects that synthetic fixtures had not covered. This patch
corrects the *reporting and decision-consistency* layer only: schema stays **3**, the analyzer stays
**2.0.7**, the sheet-setup contract stays `v2.1.6.1`, and no scan, download, provider call, Sheet
write, Drive move or production database change was performed while developing it. Live counts below
are the **input evidence**, not this release's results.

- **P0 — readiness reasons were iterated as characters.** `readiness_reasons` is a comma-joined
  string; the audit's outstanding-check builder walked it as a sequence, producing 123,623
  single-character `metadata:` holds over 2,270 tracks. Reasons are now parsed into complete
  `field:detail` tokens, one structured hold per failing field (with `field`, `action`, `reason` and
  `code`), de-duplicated per track. The verdict hold uses the first complete token instead of the raw
  comma string.
- **P0 — a blank optional subgenre is not a failure.** `subgenre` was treated as required:
  `subgenre:missing` alone made `core_fields_ready` false, blocked `verdict=verified`, and produced a
  `held` field action that the audit counted as outstanding metadata — while the audit already
  declared `optional_subgenre_blank_is_not_a_failure`. New `OPTIONAL_CORE_FIELDS`/
  `optional_field_gaps()`; a blank optional field is reported as `subgenre:missing_optional` and gets
  the `optional_blank` action in every research state. Genuine subgenre `conflict`, `provisional` and
  `retained_unverified` values still block, manual authority is unchanged, and incompatible
  `(genre, subgenre)` pairs still hold.
- **P0 — classification-ready separated from route-ready.** 108 source tracks were reported ready but
  only 76 had a resolved destination (16 unresolved parents, 16 missing folders), while 208 held
  tracks already had an accepted parent and a destination. The audit now resolves the destination
  from the parent the decision actually used (routing contract → `accepted_parent` → display
  resolver, recorded as `route_parent_source`), and reports `classification_ready`, `route_ready`, a
  single `route_blocker` and an explicit `routing.source` reconciliation (including
  `held_with_resolved_destination`). No hold is bypassed and no confidence rule changed.
- **P1 — one destination contract.** The audit's private folder normaliser ignored the router's
  taxonomy spelling aliases, so `DnB`/`Drum and Bass`/`Drum & Bass` were different strings and an
  existing folder read as missing (221 unresolved destinations). `_destination_status` now delegates
  to `routing.destination_layer()` and separates the audit status from the contract status; the
  bounded Vault map also exposes second-level folder names so a nested genre folder resolves. No
  folder is created, renamed or guessed.
- **P1 — a nested destination is no longer reported as executable readiness.** Second-level folder
  names are still resolved so an existing genre folder one level deeper is described instead of
  reported missing, but that resolution is read-only: `classify_placement` marks it
  `destination.nested_only` with `executor_supported = false`, `route_ready` now requires
  `executor_supported`, and such a record reports
  `route_blocker = destination_nested_not_executor_supported`. The report separates
  `routing.destination_resolved_read_only`, `routing.destination_executor_supported` and
  `routing.nested_destination_only`. The executors always read top-level Vault folders, so a nested
  resolution can no longer flatter the readiness count.
- **P1 — acoustic workload is the work that is required.** Missing `acoustic_analyses` rows were
  counted as outstanding BPM/key work even when both fields were already resolved. Records are now
  classified as `no_work_fields_resolved`, `analysis_due_missing_evidence`,
  `reanalysis_due_stale_analyzer`, `reanalysis_due_stale_content`, `blocked_current_failure` or
  `blocked_current_insufficient`, with per-field resolution, retained embedded values and a
  `required_total`. The automated path already avoided redundant downloads (the acoustic stage only
  receives `pending_stage=acoustic` tracks); no DSP, threshold, budget or retry rule changed.
- **P1 — filename false positives.** `\b_?final_?(mix|master)?\b` matched the English word "final",
  flagging titles such as **Final Call**, **Final Impact** and **Final Verdict**. Detection now
  requires a genuine marker (`_final`/`-final`, `(final)`/`[Final Master]`, or `final mix`/`final
  master`). Titles and mix/remix/edit information are preserved; cleanup remains a separate plan.
- **P1 — completion reporting.** New `progress.axes` (numerator/denominator/percent for placement,
  metadata core, route readiness, research terminal, acoustic fields resolved, filename, manual Sheet
  measured, destination and fully verified) and `progress.by_scope` for source/Vault/overlap
  separately; `research` separates terminal outcomes from `core_metadata_resolved`; `manual` states
  measured vs unmeasured; new `library-audit --export-summary` writes a compact JSON beside the
  detailed JSON/CSV. The terminal summary prints route readiness, blockers, acoustic workload,
  optional gaps and the key axes.
- **P0 — row recovery now writes the live sheet's real columns.** `sheet-row-repair` refused with
  `sheet_identity_columns_missing` on the live Tracks sheet, which has **no Title or Artist columns**
  (2,295 inventory IDs, 2,268 Sheet IDs, exactly 27 missing source rows, 3,100 × 35 grid). It was the
  only path requiring Title/Artist at canonical indices 0/1. A positional fallback is unsafe — A is
  `Original Filename` and B is `Source Folder` — so it was withdrawn, not shipped: new
  `services.sheets.resolve_row_payload_columns()` maps every role from its **own explicit header**
  (Original Filename, Source Folder, Drive File URL, Drive File ID, Title, Artist), and recovery
  writes only those cells. On the live layout a row carries A = the original filename with its
  extension, B = the verified source folder from the source membership path (blank when there is
  none), N = `Drive File URL` (blank: no established URL source exists), O = the exact Drive ID —
  never a title or artist in A/B, and no invented metadata. Title/Artist are written only when those
  headers exist; missing, duplicated or overlapping headers still refuse, now with `identity_columns`
  diagnostics naming the actual headers. 25-item cap, holds, journal, read-back, exact-digest/ID
  approval, existing cells, formulas, formatting, validation, dropdowns and metadata locks are all
  unchanged.
- **Tests/docs.** New offline suite `tests/test_v2171_live_audit_corrections.py` (16 regressions built
  from the live evidence shapes, sanitised IDs) plus 9 v2.1.7.1 row-recovery fixtures in
  `tests/test_v217_sheet_row_recovery.py` built from the **exact 35 live headers**: legacy
  filename/folder payload, explicit no-leak assertions for A/B, verified-or-blank source folder,
  explicit Title/Artist layout, missing/duplicate-header refusals with actual-header diagnostics, the
  27-row two-batch flow with fresh digests, and formula/metadata-lock/dropdown preservation.
  `docs/HANDOVER_v2.1.7.1.md` (including the verified remote ancestry and the three publication
  review points); runbook updated with the payload-column diagnostics and the two-batch procedure.
  Version `2.1.7.1`; previous approval fingerprints, `SHEET_ROW_RECOVERY_VERSION = v1`, schema and
  analyzer stay valid.

## 2.1.7 — full-library organisation and practical workflow (local candidate)

The library is not a source folder plus an assumed-complete Vault. v2.1.7 adds one explicit scope
contract, a read-only audit that covers **both** populations, a separately approved missing-Sheet-row
recovery path, and a bounded bulk parent-route workflow that can also correct a wrong **internal**
Vault parent. Schema stays **3**, the acoustic analyzer stays **2.0.7**, and the sheet-setup contract
version stays `v2.1.6.1`, so previously approved setup fingerprints remain valid. No live scan,
provider call, download, Sheet write, Drive move, credential change or production DB change was made
while developing this release.

- **P0A — one library-scope contract.** New `musicvault/core/library_scope.py` normalises every
existing spelling (`source`, `vault`/`destination`, `all`/`library`/`both`) onto three roles and
rejects an unknown value instead of widening scope silently. `validation._scope_filter` now delegates
to it (`library` stays a working alias for `all`).
- **Source-only filters traced and made explicit.** `Database._work_scope` returned `is_live_source = 1`
  whenever no process run was claimed, which quietly restricted hydration and research to the source
  root. `get_live_tracks_for_hydration` and `get_live_tracks_for_research` now accept an explicit
  `scope=` argument; the default stays `source`, so no legacy mutating command changed behaviour. An
  explicit `vault`/`all` uses `root_membership` (role-based, deduplicated) and remains additive to the
  quarantine/staleness/version predicates.
- **P0A — read-only full-library audit.** `musicvault/core/library_audit.py` (`library-audit`)
  reports every exact ID with root/path, current parent, suggested parent/subgenre with confidence and
  provenance, identity, manual authority (locks-only unless a Sheet snapshot is supplied),
  destination status, placement decision, outstanding metadata/BPM/key/filename checks and hold
  reasons. Axes stay separate: `parent_correct`, `parent_correct_nested` (a correct subgenre folder,
  never flattened), `parent_correction_needed`, `source_ready`, `source_held`,
  `overlap_source_and_vault`, `outside_authorized_roots`, `unknown_placement`. Unknown Vault
  placement is never reported as correct, overlaps are reported once and never double-counted, and
  completion is stated against an explicit denominator. JSON + CSV export and a compact summary.
- **Read-only rule loading.** `load_artist_rules(..., seed_defaults=False)` lets the audit read
  existing rules without inserting the default rule, so the audit genuinely performs zero database
  writes on a fresh database.
- **P0B — missing Sheet row recovery.** `musicvault/core/sheet_row_recovery.py`
  (`sheet-row-repair`) previews additive identity rows for genuinely missing exact IDs across source
  and Vault, bound to a digest of the exact IDs, payloads, header/state digests and grid. `--apply`
  needs the exact hash, a journal, per-ID approval and `DRY_RUN=false`; it re-reads first (a newly
  present ID is held, never duplicated), writes one bounded append, and reconciles an unknown outcome
  instead of retrying.
- **P0C — bounded bulk parent routing.** `musicvault/core/parent_route_batch.py`
  (`parent-route-batch-plan/execute/rollback`) is a distinct workflow from the 2-ID pilot, which is
  unchanged. It supports direct/nested source → existing Vault parent and verified wrong internal
  Vault parent → correct existing Vault parent, treats a correctly nested descendant as a no-op,
  defaults to a 10-item batch with a 25-item hard cap, revalidates each item immediately before its
  single PATCH, journals before the attempt, verifies ID/name/exact parent on read-back, commits local
  membership, leaves `needs_local_repair` when the local commit fails, and rolls back exactly the
  journal-bound moves (internal Vault moves restore the original Vault parent, never relabelling the
  file as a source track).
- **Reporting corrections.** `move-repair-membership` no longer reports `would_update` for an
  already-converged file: it compares stored role/parent/membership rows against the verified remote
  parent and reports `already_consistent`, `would_update` only for a genuine local repair, and
  `conflict`/`unknown_state` when ambiguous (apply stays local-only and idempotent). Inventory
  reconciliation now states recursive vs direct listing semantics and raw-vs-unique counts, and
  `route-compare` separates `validation_not_eligible` from real divergence.
- **P2 — menu surface.** The menu gains `L` (whole-library audit), `M` (missing-row preview) and `K`
  (bulk parent-route plan). All three are read-only and no menu choice launches a scan or a write.
- **Deferred (explicitly, not silently).** Filename-cleanup plans, the manual-subgenre relocation
  plan, suggestion writing for Vault-heavy libraries, and the full seven-item workflow menu remain
  v2.1.8 work; each needs its own digest/journal/read-back and a reviewed device acceptance step.

## 2.1.6.1 — dropdown read-back hotfix

The live v2.1.6 apply wrote both dropdown columns but its journal recorded `outcome=unknown`. The
read-back fetched a whole 3,099-row column in one `spreadsheets.get`/`includeGridData` response:
14,473,125 decoded bytes from 131,072 compressed bytes, rejected by httplib2's decompression guard
(`Amplification ratio 110.4 (14473125/131072) exceeds limit 100`). The write itself was strongly
corroborated by the Sheet UI, so nothing is rewritten, reapplied or reclassified as missing.

- **Bounded, full-coverage rule reads.** New `read_validation_span()` in
  `musicvault/services/sheets.py` reads per-row `dataValidation` for one in-grid range and maps every
  `rowData` entry through the response's `startRow`/`startColumn`. New `_verify_user_columns()` in
  `sheet_setup.py` is the single implementation behind the preview, the apply preconditions and the
  post-apply read-back. It reads 500-row chunks across rows 2..grid end, keeping each response under
  the transport's 10 MiB decompression floor, and verifies the exact rule (type, values, strictness,
  custom UI) on **every** data row.
- **No transport protection is relaxed.** The guard's ratio and absolute limits,
  `read_only_request` and `controlled_sheets_request` are unchanged. A chunk that still trips the
  guard is halved down to a 25-row floor; a permanent failure holds as
  `validation_read_limit_exceeded` within a finite 40-request budget instead of retrying forever.
- **Conservative states.** `already_installed` requires the expected rule on every data row. States
  are `missing`, `already_installed`, `different_rule`, `incomplete_coverage` (the rule stops short
  of the last row or is absent on some rows) and `unknown`. Both `different_rule` and
  `incomplete_coverage` are holds and are never overwritten.
- **Diagnostics without payload dumps.** Each column reports `rows_expected`, `rows_verified`,
  `rows_returned`, chunk/request counts, up to 10 divergent row numbers and an `error_category`
  (`decode_limit_exceeded`, `read_error`, `unexpected_span_offsets`, `request_budget_exhausted`).
- **Recovery is read-only.** A verified 8/8-header, 35-column sheet with both rules installed
  previews as a zero-hold, zero-write no-op: no new approval hash and no apply are needed. The
  historical journal is not rewritten; a fresh verification establishes current state only.
- Version `2.1.6.1`; schema **3** and analyzer **2.0.7** unchanged.

## 2.1.6 — practical execution and one routing contract

Practical organisation release built on the v2.1.5.1 hotfix. Schema stays **3**, the acoustic
analyzer stays **2.0.7**, and no provider request, audio download, live scan, Drive/Sheet write or
production database change was performed during development.

- **P0 — one routing contract (`musicvault/core/routing.py`).** `validate`/`diagnose` resolved a
  parent from all stored candidates while `move-plan` filtered candidates by provider policy and
  content version before resolving, then reported the result as a generic `missing_genre_evidence`.
  The filter was legitimate; dropping the evidence silently was not. `assess_route()` now returns seven
  separated layers (metadata, identity, manual, parent route, destination, approval, execution) and
  lists every excluded candidate with a reason. All evidence excluded by policy/version/staleness
  reports `parent_evidence_excluded`, never a misleading identity error. `decision_digest` binds
  contract version, content version, parent, confidence, provenance, identity, the manual snapshot,
  destination and exclusions. `validate` now takes its route fields from the same contract whenever a
  candidate was excluded (keeping the old claim as `parent_route_descriptive_*`), so an export can no
  longer call a record eligible on evidence the planner must reject.
- **P0 — manual Sheet authority is actually consumed.** New `musicvault/core/manual_state.py` reads the
  Tracks `User Genre`/`User Subgenre` cells through the read-only service and joins them by exact Drive
  ID, together with durable `USER_LOCKED` decisions. Before this, `move-plan` passed an empty manual map
  (so a lock was ignored) and `parent-route-plan` read neither source. A valid explicit parent is now
  authoritative; a compatible subgenre is preserved and never rewritten; `manual_conflict`,
  `manual_pair_conflict`, `manual_row_missing`, `manual_row_duplicate`, `manual_parent_invalid`,
  `manual_subgenre_invalid`, `manual_intent_not_applied` and `manual_sheet_unavailable` are distinct
  holds. Parent-route plans hold every ID when the Sheet cannot be read, store the per-file manual
  snapshot in the plan and digest, and re-read it immediately before each move (`stale_plan` /
  `held_recheck`, no move).
- **P0 — opt-in bounded parent-only plan/executor.** New `parent-route-plan` / `parent-route-execute`
  (distinct `drive_parent_route_plan` mode) accept at most two exact Drive IDs, require an existing
  single Vault folder, carry `move_authorized=false`/`executable=false`, and bind each item to its
  decision digest. A single-source MEDIUM parent is executable only here, marked
  `explicit_review_required`. Execution requires the exact plan digest, a journal, and a per-ID
  `--approve-file-id` set equal to the planned items; it re-reads membership/destination, recomputes
  the   decision, fails closed as `stale_plan` on any change, and makes one attempt per file (unknown
  outcomes are reconciled, never retried). Normal `move-plan` keeps its corroboration gate and its
  prior scope, but now honours durable user locks instead of discarding them.
- **P0 — dropdowns installed by sheet-setup.** Apply now installs the two flat `ONE_OF_LIST` rules for
  `User Genre` and `User Subgenre` (rows 2..end) in the same ordered atomic `batchUpdate` as the column
  expansion and header cells.   Rules are read with `spreadsheets.get`/`includeGridData` (bounded chunks; see 2.1.6.1); a column with a
  different rule is a `validation_conflict` hold and is never overwritten; an unreadable rule refuses.
  A repair run installs only missing rules, the second run is a verified no-op, and read-back verifies
  grid size, header text and both rule value sets. The fingerprint now covers the rules, so v2.1.5.1
  approvals cannot authorise a validation write.
- **P1 — read-only source reconciliation (`inventory-reconcile`).** Paginated direct and recursive
  listings classify unlisted stored source IDs as recursive-only, elsewhere under Vault, trashed,
  inaccessible (404/403), non-audio/filtered or unknown, with observed evidence. Nothing is inferred
  as deleted, nothing is marked stale and no inventory is mutated.
- **P1 — machine-owned suggestion writer (`suggestion-sync`).** Preview or gated apply for the six
  Suggested*/State columns only, joined by exact Drive ID. User columns, legacy fields and formulas are
  never touched; duplicate/missing IDs and formula targets are holds; states distinguish
  suggested/confirmed/conflict/unavailable/pending/held. Apply requires
  `SUGGESTION_SYNC_APPLY_ENABLED=true`, `DRY_RUN=false`, the exact preview hash, a journal and a
  ≤25-row cap, then reads every written cell back.
- **Diagnostics.** `routing-explain` prints the seven layers and exclusion reasons for exact IDs offline;
  `route-compare` joins a validation export and a move-plan export by exact ID and attributes every
  difference to a specific planner hold or to live-plan scope. Missing records are scoped out, never
  called contradictions.
- **P2 — menu.** Read-only `S` (suggestions preview), `V` (source reconciliation) and `P`
  (parent-route plan from exact IDs), with the existing no-automatic-apply rule.
- **Tests/docs.** New offline suites for the routing contract and parent-route executor (21), dropdown
  installation (17), source reconciliation (9), suggestion writing (18) and manual authority/parity
  (26). The full suite is **638 passed, 0 failed, 0 skipped**. Version 2.1.6;
  `docs/HANDOVER_v2.1.6.md` and the staged device runbook `docs/WORKFLOW_v2.1.6.md`. Live setup,
  suggestions, reconciliation and a parent-only move remain **NOT RUN** until separately approved on
  the device.

## 2.1.5.1 — sheet-setup live apply hotfix

Targeted maintenance fix for the live Tracks setup failure. Schema stays **3**, the acoustic
analyzer stays **2.0.7**, and no resolver, provider, research, scan, migration or production
Google/DB write was performed. **547 tests pass, 0 failed, 0 skipped** (518 baseline + 29 new).

- **Fixed — apply read a not-yet-existing target cell.** `apply_sheet_setup` probed `'Tracks'!AB1`
  before expanding a 27-column grid, so the live Sheets API rejected the read with
  `HTTP 400: Range (Tracks!AB1) exceeds grid limits` and the broad exception handler reported
  `target_read_failed`. Reproduced first with a fake Sheets API that rejects out-of-grid reads.
- **Preconditions are now grid-aware.** Apply re-fetches spreadsheet metadata, verifies the real
  numeric Tracks `sheetId`, grid dimensions and the unchanged header snapshot, reads the header row
  only up to the grid's last column, and scans values/formulas only in target columns that already
  exist. Out-of-grid targets are known to be blank because they do not exist yet. A genuine read
  error is reported, never treated as empty; changed state is `stale_preview`.
- **One ordered, atomic write.** The needed `appendDimension` and one `updateCells` for the exact
  owned header cells are sent in a single `spreadsheets.batchUpdate`. Google validates and applies
  subrequests in order and atomically, so a rejected request writes nothing. No automatic transport
  retry is used. Existing columns, data, formulas, formatting and validations outside the written
  header cells are untouched.
- **Outcomes and read-back.** Apply returns `completed`, `partial`, `refused` or `unknown`, and
  verifies grid dimensions and the exact header text/position after the write. A refused, partial
  or unknown result is `applied: false` and the CLI exits nonzero. The journal records the intended
  request set, the failure/outcome and the observed read-back, with no spreadsheet identifier.
- **Dropdowns remain a separate blocker.** Apply is header-only. The preview now lists the exact
  `ONE_OF_LIST` ranges/values for `User Genre` and `User Subgenre` derived from header lookup, and
  states that they are not installed. No machine suggestion/status writer was added.
- **Version.** `2.1.5.1`; `sheet-setup` fingerprints change with the version, so an old v2.1.5
  fingerprint is rejected and a fresh preview + approval is required.

## 2.1.5

Practical organisation and manual-classification release. Schema stays **3**, the acoustic analyzer
stays **2.0.7** (no DSP change), and no provider request, audio download, full scan, migration,
Drive/Sheet write or production data change was performed during development. **518 tests pass, 0
failed, 0 skipped.**

- **P0 — a provisional value is not an accepted parent.** The resolver previously fell back to an
  embedded/artist hint when no recording-specific parent resolved, so a LOW `Hardcore` value could be
  treated as accepted by the HDRR policy while `genre_resolution` said no recording evidence. A
  parent is now trusted only when recording evidence resolved it or an explicit rule/user lock
  supplied it; `accepted_parent` and `accepted_parent_trusted` are exported, and HDRR cannot select a
  subgenre from a provisional value. The reason names the provisional value explicitly.
- **P0 — labelled parent hints.** New `parent_hints` (independent source families, no double-counting
  of multi-label releases; broad `Hardcore` beside specific `Happy Hardcore` explained as a
  compatible umbrella without changing the taxonomy; House/Electro remains unresolved). Genuine
  independent conflicts stay conflicts and are never tie-broken. Unselected HDRR suggestions expose
  raw label, canonical subgenre/parent, provenance, identity provenance and source URL. Every hint
  carries `move_authorized=false` and never raises a field confidence.
- **P0 — documented edition tolerance.** A same-work catalogue entry with only a benign duration
  difference (`max(2 s, 2%)`) may contribute a genre hint; it never transfers BPM/key and never
  authorizes identity. 216.83 s vs 271 s and 166 s vs 191 s remain rejected.
- **P1 — safe additive Sheet setup.** `musicvault sheet-setup` reads the real numeric Tracks
  `sheetId` from metadata (never placeholder 0), resolves owned headers by text, appends only missing
  headers after the last occupied column, holds on duplicates/data below/stale state, and writes only
  missing header cells after an exact-fingerprint, switch-and-journal-gated approval. The second run
  is an idempotent no-op. Exact-ID reconciliation remains read-only and reports net gaps rather than
  expecting rows to add.
- **P2 — unified manual parent + subgenre classification.** `musicvault manual-classify` previews
  explicit `User Genre`/`User Subgenre` intent atomically: blank means no change, unknown or
  incompatible values are holds, a parent change that would orphan an accepted/locked subgenre is a
  hold unless the same row supplies a compatible subgenre, and out-of-scope/duplicate/missing rows are
  holds. Apply persists only `USER_LOCKED` genre/subgenre decisions in one transaction with a journal
  and identity/version binding; it never writes a Sheet cell, creates a folder or moves a file.
  Destination previews show `Vault/<Parent>/` and `Vault/<Parent>/<Subgenre>/` but authorize no move.
- **P3 — menu.** Read-only `G` (manual classification preview), `I` (ID-set reconciliation) and `T`
  (safe column setup preview), with an honest write-gate header and no automatic apply.
- **Tests/docs.** +42 offline regressions, `docs/HANDOVER_v2.1.5.md`, `docs/WORKFLOW_v2.1.5.md`;
  version 2.1.5. Live Sheet setup, manual locks and relocation remain **NOT RUN** until separately
  approved on the device.

## 2.1.4

Resolver-parity and routing/UX release. Schema stays **3**, the acoustic analyzer stays **2.0.7**
(no DSP change), and no provider request, audio download, full scan, migration, Drive/Sheet write or
production data change was performed during development. **476 tests pass, 0 failed**, with no skipped
or xfailed tests.

- **P0 — one resolver decision object.** `resolve-preview` used to apply the research-provider
  disable list to *stored* evidence and rebuild its own evidence list, so SonoVault candidates showed
  in `diagnose` but vanished from preview, and "resolved from Discogs" appeared beside an empty
  `evidence_used`. It now consumes the same `validation.plan_validation` record as `diagnose`; only
  the legacy *before* decision is recomputed. New `musicvault resolver-parity` compares every field,
  confidence, reason, parent resolution and evidence fingerprint and exits non-zero on any drift.
- **P0 — identity-rejected candidates cannot vote.** A stored `Duration conflict` / `ISRC conflict` /
  `Identity mismatch` candidate is still shown in `evidence_rejected`, but is excluded from the
  parent-genre vote and per-field acceptance. This is the shared gate used by parent resolution,
  field evidence, coverage and sheet previews.
- **P1 — HDRR-first subgenre policy (hard dance only).** A new configurable policy
  (`HDRR_SUBGENRE_MODE=off|suggest|hold`, default `suggest`; `HDRR_ARTIST_EXCEPTIONS`) may stage a
  MEDIUM preferred subgenre only when all gates pass: exact HDRR track page, accepted and compatible
  hard-dance parent, specific configured subgenre, no material conflict, no artist exception.
  Artist-derived provenance is reported as such; a missing response is never guessed. Artist-only,
  fuzzy, ambiguous and conflicting cases stay LOW/review. No write is authorized by a suggestion.
- **P1 — labelled review workflow.** `review-export` writes blank-label rows joined by stable Drive
  ID (prediction, confidence, identity/genre provenance, source); `review-score` reports coverage,
  abstentions, exact and parent-level agreement, stratified by exact-track artist-derived /
  recording-specific / artist-only. Blank labels are never imputed.
- **P4 — consolidated resumable entrypoint.** `musicvault run` reuses the existing stage
  orchestration (inventory → hydrate → acoustic → research → preview) with resume and the bounded
  acoustic stage on by default, and no automatic apply. `status` now distinguishes live engine jobs
  from tmux sessions by inspecting argv, and reports `unknown` (never a false "idle") when procfs is
  unreadable.
- **P3 — preview-first manual subgenre sync.** `subgenre-sync` joins Tracks rows by exact Drive ID
  and compares an explicit `User Subgenre` selection (additive column; legacy `Subgenre` tags are
  never treated as user intent) with the accepted parent/subgenre. Unmapped values and
  parent-incompatible selections are held, not guessed; compatible selections are confirmations or
  overrides, and a second run proposes nothing. `--apply` requires the exact preview hash,
  `SUBGENRE_SYNC_APPLY_ENABLED=true`, `DRY_RUN=false` and a journal path, then persists only
  `USER_LOCKED` decisions (never Tracks cells, moves or deletions). Locks supersede automatic
  suggestions and report `user_confirmed` provenance. A flat `ONE_OF_LIST` dropdown template is
  emitted with an explicit note that Sheets has no native dependent dropdown.
- **Portable ffmpeg discovery.** Acoustic decoding and the FLAC fixture tests no longer assume
  `/usr/local/bin/ffmpeg`; candidates (`FFMPEG_BINARY`, `PATH`, the `imageio-ffmpeg` wheel, common
  install locations) are accepted only after a real `-version` capability probe.
- **Export verification.** `tools/verify_v213_exports.py` performs the normalized 10-track × 4-field
  diagnose/preview comparison, flags "resolved with empty evidence_used", and fails when the
  expected 7 differing tracks / 40 fields do not match. Offline logic is unit-tested; the real
  exports must be supplied as files on the device (they were chat attachments here).
- **Version:** 2.1.4. No schema or migration change; rollback is a branch/commit revert.

## 2.1.3

Metadata-quality release: trustworthy genre reconciliation, visible raw acoustic evidence, and an
offline key/BPM benchmark harness. Schema stays 3, the acoustic analyzer stays **2.0.7** (no DSP
change was justified without matched reference audio), and no migration, provider call, audio
download, Drive/Sheet write or production data change was performed during development. **420 tests
pass** (396 baseline + 24 new).

- **Recording-specific parent-genre resolution (root cause).** The v2.1.2 resolver summed weight per
parent genre and broke ties lexicographically, so a release entry tagged
`Happy Hardcore / Hardcore / Electronic` produced an arbitrary `Hardcore` proposal, and `_non_promoted_genre_reason`
reported the weak HDRR artist hint as the reason instead of the real recording-evidence conflict.
The resolver now resolves exactly one parent supported by recording-specific evidence, leaves
several genuinely different parents unresolved with the conflict named
(`parent_conflict`, "multiple parent genres (Happy Hardcore, Hardcore)"), and never lets an
artist-derived, unknown-provenance or fuzzy hint veto accepted recording evidence. Repeated
Discogs entries remain one source family.
- **HDRR hint vs accepted parent.** A weak HDRR artist-profile genre (even with ISRC-supported
identity) no longer turns an accepted single-family parent into a "cross-source disagreement"; the
parent stays MEDIUM and the hint is retained as a separate non-promotion hint. Track identity
acceptance and genre provenance remain separate decisions.
- **Raw LOW acoustic evidence is visible, never accepted.** The stored `acoustic_analyses` row
(`raw_key`, Camelot `key`, confidence, reason, correlation, margin, windows, decode method,
analyzer/content version) is now exported as `acoustic_evidence.raw_prediction` and as
`acoustic_raw_key`/`acoustic_predicted_key`/`acoustic_key_*` CSV columns, separately from
`acoustic_accepted_key`. LOW keys that previously appeared only in execution output
(Alaguan 8A, Dr. Rude 12B, Home 8B in the supplied diagnostics) are now diagnosable. No schema
change was needed: the values were already persisted.
- **Offline benchmark harness.** New `musicvault benchmark-key --labels expected.csv --measurements run.json`
scores existing measurements against independent reference labels: coverage, raw and accepted exact
accuracy, wrong-accepted count, unresolved count, relative/parallel/other error patterns, BPM
exact/within-1/octave errors, bytes and runtime. It refuses duplicate/blank labels, flags an
undeclared `label_source`, and never tunes or invents labels. Accuracy is **unverified** until real
reference audio and labels are supplied.
- **Read-only resolution preview.** New `musicvault resolve-preview --file-id ...` re-runs the stored
candidates under the v2.1.2 and v2.1.3 policies and reports before/after value, confidence, reason,
evidence used/rejected and raw acoustic prediction. Zero provider calls, zero audio bytes, zero DB
writes; applying a change still requires the existing authorized write paths.
- **Sequential budget telemetry.** `budget_remaining_before` is now snapshotted immediately before
each attempt (the planning-time value is `budget_remaining_at_plan`), so run-5 entries report
134217728, 123784192, 113350656 instead of three copies of the cap. The single-request overrun is
bounded by one range chunk and still reported as `over_cap_bytes`; the per-file cap is enforced
during the stream (HTTP 200/oversized bodies abort, not counted).
- **Local acoustic identity provenance.** A local acoustic candidate now records
`identity_origin`, `identity_trusted` and `identity_source` (`hydrated_metadata` vs
`filename_or_partial_identity`) plus `key_reason`, so a filename-derived title/empty artist is
explainable rather than silently mismatched. Identity checks for external candidates are unchanged
and stale/mismatched evidence is still never promoted.

## 2.1.2

Targeted repair of the acoustic executor after the v2.1.1 exact-ID pilot showed
`selected=1, attempted=0, bytes=0` with an empty acoustic skip reason. Schema stays 3; the change is
code-only and additive. No production database, Drive file, Sheet cell, provider request or audio
download was touched during development. **396 tests pass** with ffmpeg present.

- **Root cause (planner/executor divergence).** The validation planner scheduled stale-analyzer
evidence for a bounded re-analysis (`analyzer_version_stale:2.0.6.2->2.0.7`), but
`execute_acoustic_batch` selected work with a legacy SQL filter that treated *any* completed row at
the current content version as "already analysed", regardless of `analyzer_version`. The stage queue
was therefore empty while the planner reported the track as pending, so the stage returned
`selected=1, attempted=0, bytes=0` and no ID-level reason. No range request was made, so the byte
budget and file size were never exercised on that run.
- **One eligibility rule.** Selection now uses `acoustic_evidence.acoustic_work_gate` (the same
canonical currency rule as the planner): missing, stale-analyzer and stale-content evidence is due;
current evidence is skipped (`existing_current_evidence`); a current-version failure is held
(`current_version_failure:<status>`) and is not retried automatically. The `limit` is applied after
eligibility, and `--reanalyze-outdated`/`only_missing_acoustic` use the same gate instead of a
version-blind `NOT EXISTS` subquery.
- **Per-ID execution telemetry.** Every requested/planned ID now reports `attempted`, `skipped` or
`deferred` with an explicit reason (`existing_current_evidence`, `current_version_failure:*`,
`missing_audio_source`, `total_byte_budget_exhausted`, `run_limit_reached`), plus known file size,
`size_over_per_file_cap`, analyzer/confidence before and after, evidence currency after, bytes and
budget remaining. Aggregate counters (`requested/planned/eligible/attempted/completed/failed/
skipped/deferred`) must reconcile; a no-op is printed and exported as such, never as an empty skip.
- **Byte allowances exported.** The validation run and every acoustic stage now report configured and
effective `--max-mib`/`--max-file-mib` caps, bytes used, remaining budget and any single-request
overrun; the plan/CSV rows carry `file_size_bytes` and `size_known` so a live pilot can be diagnosed
without guessing the Drive size.
- **Evidence handling.** A stale completed row is superseded by exactly one current-analyzer analysis.
A completed but non-promotable (LOW) re-analysis marks any prior `local_acoustic` candidate
`is_stale=1` (retained for audit, never promoted) instead of deleting it; acquisition/decode failures
leave prior acoustic candidates untouched. Research attempts, other providers' candidates and the
rest of the library are untouched.
- **Contract changes.** A stale-analyzer completed row is now reanalysed by a normal `validate` run
without `--reanalyze-outdated` (the old skip was the defect), and a current-version `decode_error`
row is held instead of silently retried; `--force` remains the explicit operator override. Two
assertions in the v2.0.6 orchestration test that encoded the legacy behaviour were updated.
- **Tests.** New `tests/test_v212_acoustic_executor.py` reproduces the 2.0.6.2 -> 2.0.7 case through
the real `run_validate` CLI function and the real executor with a temporary database and a ranged
in-memory Drive double, and covers current evidence, current-version failure, missing/changed
content, source and Vault tracks, unknown/out-of-scope IDs, per-file and total byte limits, missing
size and missing audio source, 4-selected/0-attempted reason reconciliation, idempotence and no
unrelated work.

## 2.1.1

Targeted completion check on top of v2.1.0. The v2.1.0 engine is unchanged: this patch closes the
gaps found while auditing the truncated brief against the actual code. Additive only: schema stays 3,
no evidence or research attempts are reset, no live provider/Drive/Sheet call and no full-library run
occurred. **380 tests pass** with ffmpeg present.

- **Exact-ID execution allowlist.** `musicvault validate` now accepts repeatable `--file-id` and
  `--ids-file`. The allowlist is strict: only those stable IDs are planned and executed, unknown IDs
  are reported, and a run with no known ID exits before any stage. `--dry-run` still performs zero
  network calls and zero writes. JSON output gains a `selection` block and stage/provider aggregates.
- **HDRR ISRC and edition evidence.** A recording ISRC is now used during matching: equal ISRCs are
  exact recording evidence; a conflicting ISRC or incompatible edition is rejected and counted instead
  of becoming a candidate. Lookup outcomes add `track_rejected_edition`, `empty` and explicit
  `skipped_missing_identity`, provenance adds `mixed`, and `lookup_detail` records rejected-edition
  counts. HDRR publishes no duration, so duration is reported as unavailable, not invented. The
  artist-profile genre path remains artist-derived LOW review evidence and never authorizes routing.
- **Taxonomy correction.** HDRR `Classic Hardstyle` / `Early Hardstyle` labels no longer invent the
  `Reverse Bass` subgenre; the parent stays Hardstyle and the optional subgenre stays unresolved.
  Compatible parent/child pairs (House/Progressive House, Happy Hardcore/UK Hardcore,
  Hardstyle/Euphoric, Hardstyle/Rawstyle) are tested as compatible; genuinely incompatible pairs
  still fail closed.
- **Targeted diagnostic evidence.** `musicvault diagnose` now exports per-candidate title/artist,
  ISRC, duration, edition tokens, remixer, verification and rejection reason, plus the persisted
  per-provider audit (lookup result/provenance/detail, cache vs request, retry state). It remains
  strictly read-only with zero network calls and zero DB mutations.
- **Parent-only move preview.** `move-plan` now reports `parent_route_preview` separately from
  executable items. Proposals are explicitly `parent_only`, `fully_verified=false`,
  `move_authorized=false`, `executable=false`, and carry `subgenre_review_outstanding` plus the
  existing-folder destination status. Disputed parents, artist-only hints, quarantined tracks and
  missing destinations are never executable. No folder is created and no move is authorized.
- **Recovery evidence kept explicit.** The existing offline `replay-research` path is covered by a
  test that recovers a terminal `partial` track from the local HDRR catalogue with zero network
  requests; an exhausted track with no new evidence stays held. Acoustic benchmark instructions are
  in `docs/BENCHMARK_KEY_BPM.md`.

## 2.1.0

Targeted metadata resolution and recovery. The v2.0.9 validation engine is kept; this release fixes
the acoustic-freshness defect exposed by the first mixed-folder smoke test, adds track-vs-artist
lookup classification, per-field recovery actions and a read-only targeted diagnostic, and reports
parent-folder route eligibility separately from full verification. Additive only: no schema bump
(schema stays 3), no research attempts reset, no evidence discarded, no live provider request, no
Google Sheet cell and no Drive move in this cycle.

- **Analyzer freshness is now part of current evidence.** A stored analysis is current only when its
  status is `completed`, its `content_version` matches the file, **and** its `analyzer_version`
  equals `ACOUSTIC_ANALYZER_VERSION` (2.0.7). Previously the validation planner compared only the file
  version, so v2.0.6.2/v2.0.6.3 rows were labelled `analysis_current_version` while the audit called
  them stale. One canonical rule (`musicvault/core/acoustic_evidence.py`) now serves the planner,
  audit, scan stage plan, candidate write gate and executor. There is no implicit version alias.
- **Bounded targeted acoustic scheduling, no same-version retry loop.** Missing rows, a changed file
  version, or a stale analyzer version are eligible for one targeted re-analysis. A current-version
  decode/permanent failure or a current LOW/insufficient measurement is reported as held
  (`acoustic_analysis_decode_error`, `acoustic_evidence_insufficient_no_retry`) and is not queued
  again automatically. Stale acoustic candidates remain blocked from live write previews.
- **Audio work is no longer starved or over-triggered.** A terminal `no_match` no longer prevents a
  targeted BPM/key analysis when audio evidence is eligible; a missing genre alone never starts
  audio analysis. Research is not reset to recover an acoustic field.
- **HDRR per-lookup classification.** `search_detailed` now records `lookup_result`
  (`track_exact_hit`, `track_fuzzy_hit`, `artist_only_no_track_match`, `negative_cache_hit`,
  `no_result`, or a provider error state) and `lookup_provenance` (`cache`/`live`/`unknown`) on the
  provider outcome and candidate metadata. `validate` exports classify stored HDRR evidence as
  track-level vs artist-only, explicitly marking unrecorded history instead of inferring it.
- **Per-field recovery plan.** Every validation record now carries `field_actions` for
  genre/subgenre/key/BPM: `reuse`, `research_due`, `waiting_provider`, `acoustic_due` or `held` with a
  reason. A consumed research attempt that stays due reports `pending_after_attempt`, making counter
  reconciliation explicit instead of inventing a deferral.
- **Parent-folder route eligibility, reported separately.** An exact recording with a reliable,
  undisputed parent genre is `parent_route_eligible` even when the subgenre needs review; missing BPM
  or key does not block it. Two incompatible parent genres hold the route as `parent_genre_disputed`.
  This is a read-only eligibility flag: it is not verification, not a write authorization and not a
  move. Summary output reports parent-route eligibility separately from `verified`.
- **New read-only `musicvault diagnose`.** Accepts exact `--file-id` (repeatable or `--ids-file`),
  or exact `--name` / `Artist - Title` discovery that fails safely when ambiguous. It selects only
  those IDs, reports stages, fields, acoustic currency, HDRR lookup, per-field actions and parent-route
  status, and can export JSON/CSV. It never schedules a stage, downloads audio, contacts a provider or
  mutates the database; scope never expands.
- **Additive exports and diagnostics.** `validate` CSV/JSON gains acoustic currency/bits, per-field
  actions, parent-route fields and HDRR lookup result without changing existing columns.
  `research-status --scope library` adds separate library/source/Vault verdict totals, and provider
  entries now show effective state (configured vs disabled/fallback/terms) for SonoVault, HDRR and
  MusicBrainz. `sonovault-cleanup`/policy gates are unchanged; a disabled provider is reported as
  unable to make fresh calls, never enabled implicitly.

## 2.0.9

Full-library independent validation. One shared policy now decides whether every track in both
authorized roots is engine-validated, needs another existing stage, or must be held. Additive only:
an existing v2.0.8 database opens unchanged (schema stays 3), no track evidence is reset, no Google
Sheet cell or Drive file is written, and every test runs against isolated fixture databases. **No
production database, Sheet or Drive mutation occurred in this cycle**, and no live provider or
full-library run was performed.

- **New `musicvault validate` command.** `--scope library|source|vault`, `--limit` (default 10, 0 for
every pending track), `--dry-run`, `--max-mib`, `--max-file-mib`, `--resume`, `--quiet`, `--verbose`,
`--export-json`, `--export-csv`. It plans per track and runs only the missing stages in the existing
implementations — hydration (`hydrate_live_inventory`), provider research (`execute_research_batch`)
and first-party acoustic analysis (`execute_acoustic_batch`) — then re-plans from persisted evidence.
A fully populated manual/legacy Vault track is not verified by its own tags or folder: it is queued
for research and earns `verified` only through the same resolver and HIGH/MEDIUM acceptance rule as
an equivalent source track.
- **Mutually exclusive location and validation buckets.** Location: `source_only`, `destination_only`,
`both` (overlap), `unmapped`, `stale_root` (membership references a root outside this configuration).
Scope: `included`, `excluded_quarantined`, `excluded_stale`, `excluded_unmapped`,
`excluded_stale_root`. Verdicts: `verified`, `review_partial`, `held_review`, `pending`, `excluded`.
Location/scope buckets reconcile to stored records; verdicts reconcile to records in scope. Buckets
are keyed by stable Drive file ID, never by filename.
- **Distinct terminal states, no false completion.** `research_no_match`, `research_retry_limit`,
`research_provider_blocked`, `conflict:<field>`, `insufficient_recording_evidence`,
`acoustic_decode_error` and `missing_identity_after_*` are separate held reasons. A `no_match` or
excluded record never contributes to a 100% figure. A copied/imported `success` status with zero
engine attempts is treated as `no_engine_attempt` and re-queued instead of trusted.
- **Field-level provenance.** Each core field exports value, confidence, state and provenance
(`engine_recording_supported`, `engine_acoustic`, `artist_rule`, `embedded_tag_unverified`,
`engine_low_confidence`, `missing`, `conflict`). Legacy/embedded values remain
`embedded_tag_unverified` and are never promoted to verified by their presence.
- **Durable, resumable ledger.** Additive `validation_runs` and `validation_work` tables record
per-track/per-stage checkpoints (`running`/`ran`/`interrupted`) and the final verdict. `--resume`
reopens the latest interrupted run for the same scope; a repeated run performs no duplicate work
because stage need is derived from existing evidence.
- **Read-only diagnostics extended.** `musicvault research-status --scope library` adds whole-library
inventory, location, scope, validation, pending-stage, evidence-origin and held-reason counters plus
review samples; `validate --dry-run` is the same plan with zero network calls and zero writes. Both
share the acceptance rule with the research export (`_core_fields_readiness` delegates to it).
- **Reports keep the v2.0.8 progress contract.** `run_validate` prints the existing compact status
line and, immediately beneath it, `Genre - Subgenre - Key - BPM` from resolved evidence only, with
`Unknown`/`Conflict` and `~`/`*` markers; deferrals are reported separately from attempts.

## 2.0.8

Research visibility, additive exports, scope reconciliation and provider-reliability fixes. No schema
migration, no engine redesign, no blanket retry or rehydration. Every test is offline; **no production
database, Google Sheet cell or Drive file was touched in this cycle**, and no live provider load test
was run.

- **Live research progress now shows resolved metadata.** `musicvault research` keeps the existing
  `[current/total] filename -> status (N candidates, Xs)` line and prints a second line underneath
  every attempted position: `Genre - Subgenre - Key - BPM`. Values come from the existing resolver
  (`build_track_proposal`) over already-stored candidates only: HIGH/MEDIUM/LOW confidence, orientation
  and provenance are unchanged, no candidate is presented as final, and unresolved values print
  `Unknown` with unresolved contradictions printing `Conflict`. BPM is displayed as an integer (stored
  measurements are not rewritten), keys use Camelot when reliably convertible, and an unparseable key is
  left `Unknown` rather than guessed. Retained embedded values carry a `~` marker, provisional
  low-confidence values a `*` marker, with a one-line legend when ANSI colour is unavailable.
- **Deferrals are visible and machine-readable.** A queue position skipped for a provider cooldown,
  request budget, hard block or missing applicable provider prints
  `-> deferred (reason) , retry_after=... | reason=<code>` with the same metadata line (retained values
  shown where known) and is counted separately from attempts. Non-verbose runs add a contiguous
  `[start-end]` deferral digest. The original `[current/total]` semantics are unchanged.
- **Honest counters.** New `attempts_consumed` and `attempted_with_deferral` split the existing
  `attempted` count so `attempted = attempts_consumed + attempted_with_deferral` and
  `eligible = attempted + deferred_without_attempt + unattempted` reconcile. `attempted_with_deferral`
  is the previously implicit case behind observed "JSON attempted +3 vs CSV attempt counter +2"
  differences: a position whose providers answered (call or cache) but whose lookup stayed incomplete,
  so it recorded a deferral instead of consuming a track attempt. `run_exit_reason`,
  `deferred_reason_counts` and per-provider `provider_outcome_counts` were added. Compact running totals
  and an ETA for **the current pass only** are printed periodically (ETA requires measured throughput
  and is never presented as library completion).
- **Deferral persistence fix.** An untimed cooldown deferral is now recorded even when no provider
  policy is active (plain `musicvault research`), so the persisted `research_deferrals` counter
  reconciles with the reported deferral total. Research status, attempts, candidates and scheduling
  order are untouched; the track stays eligible.
- **Additive exports.** Research JSON keeps every existing summary key and adds `schema`,
  `counting_semantics`, `scope_reconciliation` and a per-track `tracks` array; CSV keeps its existing
  columns and appends resolved `genre/subgenre/key/bpm`, per-field confidence/state/provenance,
  `core_fields_ready` + `readiness_reasons`, `resolution_status`, `queue_state`,
  `run_attempt_state`/`run_defer_reason_code` and `research_error`. Unknown structured values are
  `null`/empty (never a fabricated `Unknown`), and CSV formula-injection protection is unchanged. Both
  exports now read candidates in bulk (`Database.get_candidates_map`) instead of one query per track.
- **New read-only `musicvault research-status`** (`--samples`, `--export-json`): inventory scope and
  mutually exclusive reconciling buckets, live-source research outcomes, queue buckets, next retry and
  active cooldowns, per-provider configured/disabled/fallback/offline state with persisted operational
  status, the last batch's per-provider answers, and a plain-language reason why work remains. Sample
  file IDs are exposed for legitimate exclusions/ambiguity. Zero network calls, zero writes, no
  automatic re-queue of anything.
- **Provider fixes.** HTTP 4xx client/request errors are no longer converted into a timed provider
  cooldown from unrelated rate-limit headers; the new `ProviderStatus.REQUEST_ERROR` is non-retryable,
  keeps the provider available, and is counted as `request_errors` (this is the code path that produced
  the reported SonoVault "HTTP 400 cooldown"). 429/503/quota/auth handling is unchanged. MusicBrainz now
  applies a bounded, run-scoped 2.0 s pacing floor after it has actually rate-limited this client
  (`RATE_LIMIT_RECOVERY_DELAY_SECONDS`, never below the published 1.1 s floor) and its configured delay
  is settable via `MUSICBRAINZ_REQUEST_DELAY_SECONDS`. HDRR counts local SQLite catalogue lookups/hits
  and negative-cache hits separately from HTTP, so a local-only or zero-HTTP run is no longer
  indistinguishable from "provider never ran". Telemetry gained `empty`, `request_errors`,
  `adaptive_rate_limit_backoff` and the HDRR local counters.
- Version metadata is consistent at **2.0.8** (`musicvault.__version__`, `setup.py`, installer banner).
  New tests: `tests/test_v208_research_progress.py` (20). Full suite: **339 passed, 0 failed**. No schema
  migration; rollback is a git revert plus `pip install -e .` (no database change to undo).


## 2.0.7.1

Production integration patch: exact one-track Sheets selection, taxonomy-pair holds, post-move local
membership with crash recovery, an explicit catalogue-only gate, and read-only coverage diagnostics.
No production pilot, live Sheets write or Drive move was performed in this cycle.

- `sheets-sync` accepts repeatable `--file-id FILE_ID` for exact full Drive IDs, applied **before**
  the row cap across source and destination inventory. Empty, unknown, duplicate or ambiguous
  selections fail closed (never fall back to all rows); the preview reports requested, matched,
  missing, ambiguous, held, no-change, planned and deferred IDs. The digest now binds the selected
  IDs, pilot fields and catalogue-only flag, and execution refuses rows/fields outside that scope.
- Final `(genre, subgenre)` pair validation uses the existing configured `SUBGENRE_PARENT` mapping.
  If a proposed genre and subgenre would form an unknown or contradictory pair, both changed halves
  are held (`PAIR_INCOMPATIBLE_HOLD`) and prior provisional/conflict flags are restored. Compatible
  pairs (for example Hardstyle + Rawstyle) still pass; no confidence is promoted by compatibility.
- Verified Drive moves now update local `tracks` and `root_membership` by stable file ID, preserving
  identity, candidates, hydration/research evidence and review state. The journal records
  `local_membership=pending/updated/failed` before the local commit; new
  `musicvault move-repair-membership --manifest ID [--apply]` reads live parents and converges local
  membership idempotently without re-issuing a move. Verified rollback reconciles in reverse.
  `move-plan` also reports inventory-vs-live-listing scope diagnostics.
- New `--fields` and `--catalogue-only` pilot flags. Catalogue-only previews remove acoustic
  candidates before proposal and report `pilot_gates` (catalogue GO, acoustic NO-GO, provider terms
  and approval requirements). Execution rejects any acoustic provenance in a catalogue-only plan.
  No thresholds, provider restrictions or acoustic validation requirements were relaxed.
- New read-only `musicvault reconcile-id-sets` reports local-vs-Tracks missing, Sheets-only,
  duplicate, no-ID and excluded sets without assuming the observed net difference. `reconcile-pilot
  --expectations FILE` can mark a file `already_correct_verified` only from explicit per-ID field
  expectations read this run. A missing manifest or no planned change is still not proof of
  completion. Preflight backup status now distinguishes verified / verified-on-disk /
  present-unverified / missing via read-only `quick_check` instead of reporting a false `NO`.
- Version metadata is consistent at **2.0.7.1** (`musicvault.__version__`, `setup.py`, installer
  banner). New tests: `tests/test_v2071_integration.py` (19). No schema migration.

## 2.0.7

Production pilot readiness: noise-degraded acoustic reliability, explicit analyzer provenance,
bounded Sheets writes and the missing Drive move execution workflow. Every new command defaults to
read-only; no production DB, Drive or Sheets mutation was performed in this cycle.

- Acoustic key scoring no longer requires a triad pitch class to be *materially* above the noise
  floor. Presence is measured strictly above the mean, so noise-degraded minor thirds (measured at
  +0.5% to +5% of peak) count while a power chord's absent third (−34%) still does not. Correct
  noise-degraded fixtures now reach MEDIUM instead of LOW.
- A relative major/minor pair (same Camelot number, different mode) is capped at MEDIUM with an
  explicit `relative major/minor mode ambiguous ... mode unconfirmed` reason and a
  `key_mode_ambiguous` field, instead of claiming a confident exact key. Different-number
  disagreements stay LOW.
- `ACOUSTIC_ANALYZER_VERSION` is `2.0.7`; every acoustic candidate now records `analyzer_version` in
  `source_metadata`, and `sheets_sync` excludes acoustic candidates without the current version from
  live Tracks write previews (`stale_acoustic_candidates_skipped`).
- New read-only `musicvault acoustic-audit` reports stored analyses by analyzer version/status/
  confidence, stale acoustic candidates blocked from writes, unresolved-fold samples and the bounded
  targeted-reanalysis batch count. It never re-scores stored rows: chroma is not persisted.
- `sheets-sync` gains a bounded pilot: `--max-row-updates` (default and hard pilot bound 25). The
  preview reports `planned_row_updates`, `rows_deferred_by_limit`, `truncated_by_limit` and the
  deferred row numbers; execution refuses an approved preview wider than the limit. Each approved
  preview applies at most once (durable `sheets_apply_<sha16>` marker, `already_applied*` statuses),
  and written cells are read back and reported as `applied_verified` / `applied_verification_mismatch`
  (never silently retried); services that cannot return single-cell reads report `unavailable`.
- New Drive move workflow in `musicvault/core/drive_moves.py` with CLI `move-plan`, `move-execute`
  and `move-rollback`. Plans are digest-bound, read-only (`move_authorized=False`, `executable=False`),
  capped at 10 items, restricted to corroborated destination-level evidence with ISRC/duration
  identity, and exclude provisional single-source routes, unexpected parents, ambiguous destinations
  and already-correct files (recorded as verified no-ops). Execution revalidates identity and
  destination immediately before each parent change, journals every per-file state, reconciles
  ambiguous transport outcomes before retrying, and never renames, copies, trashes or creates folders.
  Rollback is a separately approved plan built from the journal's recorded original parents.
- `musicvault/core/coverage.py` now exposes `acoustic_evidence_stale` per track (state, detail and
  `double_check_flags`), so stale acoustic evidence is visible in offline accounting.
- New tests: `tests/test_v207_acoustic_and_stale_evidence.py` (10),
  `tests/test_v207_sheets_pilot.py` (10), `tests/test_v207_cli_wiring.py` (8); the pre-existing
  `tests/test_v207_drive_moves.py` (25) covers the mocked Drive API surface.

### 2.0.7 safety patch — apply/rollback lifecycle, preflight, reconciliation

Fixes the reported apply → rollback → re-apply defect and adds the read-only readiness tooling needed
before a production pilot. No schema bump, no version bump, no live mutation.

- The durable Sheets apply marker is now a lifecycle (`in_progress`, `applied`, `rollback_in_progress`,
  `rolled_back`, `rolled_back_unverified`, `rollback_partial`, `rollback_failed`) keyed on the content
  digest, with a per-preview `approval_id` as execution identity. A verified rollback releases the
  content for a **fresh** approval; the consumed approval is refused, and a regenerated preview cannot
  duplicate an apply that still stands. v2.0.7 markers without a state are read as `applied`, so
  upgrading cannot replay a write.
- Crash safety: intent is journalled before the remote mutation. A retry reconciles the target cells —
  all approved values → `applied_verified_recovered`, a partial write resumes only the missing cells
  (`applied_verified_recovered_partial`), anything else fails closed for review. Nothing is replayed
  blindly.
- Rollback is verified and idempotent, refuses to overwrite intervening manual edits unless
  `--accept-manual-edit-overwrite` is given after review, and reports
  `rolled_back_unverified` / `rolled_back_verification_mismatch` instead of false success.
- New read-only `musicvault preflight`: workspace/config/DB integrity, lock and scan state, storage,
  backups, remote target ids, inventory and distinct file IDs, hydration/research, stale acoustic
  evidence, conflicts, eligible/held Sheets rows (≤25) and Drive items (≤10), plus every apply marker
  and move journal by state. Uninspected sections report `not_checked`, never zero. `--pilot-dir`
  compares an isolated pilot database's marker ids with the current one. Always zero writes.
- New read-only `musicvault reconcile-pilot`: merges a Sheets write manifest and a Drive move journal
  into per-file `sheets_state`/`drive_state`/`organised`/`next_action` rows. Fully organised requires
  both verified outcomes; nothing is retried or compensated.
- Tests: `tests/test_v207_apply_lifecycle.py` (11) and
  `tests/test_v207_preflight_and_reconcile.py` (9); full suite 300 passed, 0 failed, 0 skipped.

## 2.0.6.4

Offline verification, routing diagnostics, resume reporting, and the approved classification,
acoustic and provider-pacing changes. No production DB, Drive or Sheets mutation is performed.

- Fixed `verify_candidate` (`musicvault/core/matcher.py`) evaluating duration before ISRC equality,
  which rejected an exact-ISRC identity match as `Duration conflict` whenever the local runtime
  diverged by more than 3s / 2%. Exact ISRC equality now returns `ISRC supported`; a differing
  ISRC still returns `ISRC conflict`; the 3s / 2% `Duration supported` / `Duration conflict` rule is
  unchanged when no ISRC is available, so no acceptance threshold was lowered.
- Added edition-aware conflict labelling in `verify_recording_candidate`: a local `Extended Mix` /
  `Radio Edit` marker against a candidate that does not repeat it, combined with a runtime
  divergence, now reports `Version conflict` instead of `Duration conflict`. Both states remain
  non-accepted, so this separates "wrong edition" from "wrong recording" for diagnostics only.
- Added a `routing` section to the coverage summary (`musicvault/core/coverage.py`) with per-scope
  route counts and, for every non-ready route, the blocking field breakdown bucketed as
  `missing_evidence`, `conflict`, `candidate_only` or `terms_hold`. Each scope is labelled
  `full_folder_inventory` or `degraded_no_folder_inventory` so an offline run without Drive folder
  inventory cannot be misread as a real destination-side blocker count.
- Replaced the single generic pause reason in `musicvault/core/process.py` with
  `classify_pause_state`, and added `progress_breakdown` to the process summary. A `paused` run now
  states whether it stopped for immediately eligible hydration/research, for a provider-deferred
  enrichment backlog (with next due time), or for an all-provider outage, instead of reporting
  `paused` alongside `work_remaining=False` without explanation.
- Added `tests/test_v2064_verification_routing_reporting.py` (12 tests) covering ISRC precedence,
  unchanged duration tolerance, edition-vs-duration labelling, routing route/blocker counts,
  blocker-bucket integrity, and all four pause states.


### Approved classification, acoustic and pacing changes

- HDRR provenance is now split. `HDRRProvider._build_candidate` marks an item's own per-track
  catalogue genre as `genre_evidence_kind="recording_specific"` with
  `genre_provenance_status="track_level_catalogue_genre"` only when the item is an **exact**
  recording match. A fuzzy match records `track_level_fuzzy_match_hold`, and a genre known only from
  the artist profile records `artist_level_genre_only`; both stay `artist_derived` and LOW.
- `classify_track_genres` admits exact track-level HDRR genre as a weighted
  `catalogue_track_level` vote (30) - above artist-profile hints (20), below a recording-verified
  MusicBrainz track (40). `candidate_field_values` admits track-level HDRR genre/subgenre for
  genre fields only, and never for BPM, key or duration.
- `field_decision` now proposes a track-level catalogue genre at MEDIUM even when an artist rule
  discourages it, instead of holding it at LOW. An explicit `blocked` rule still forces LOW, and an
  explicit artist override is still only applied when no recording evidence exists, so track-level
  evidence takes precedence while human review is preserved.
- Standalone acoustic musical key promotion. `_score_chroma_to_camelot` gains calibrated standalone
  certainty tiers: HIGH requires >=2 agreeing windows, high template correlation and a large margin
  over non-adjacent keys; MEDIUM covers solid single-window evidence. The catalogue-corroborated
  path keeps its original thresholds, a contradicting embedded tag still forces LOW, and an agreeing
  embedded tag never promotes on its own. `to_candidate` promotes HIGH and MEDIUM keys.
- Genre-aware BPM octave correction for hardstyle. A hardstyle-family reading below 150 BPM is
  corrected to 2x when that hypothesis is supported by autocorrelation and lands inside the
  genre/subgenre band, so most hardstyle resolves to >=150 BPM. `Slowtempo` is exempt and genuine
  slow readings are preserved. Promoted BPM is always an integer.
- Provider pacing, cooldown and resumability. `providers/base.py` now enforces a per-provider
  minimum request interval floor that a caller cannot lower, applies exponential backoff with jitter
  to transient transport/5xx failures only (429/503 server waits are never shortened or jittered),
  and exposes `provider_usability()`, `pacing_telemetry()` and `next_allowed_request_utc()` so a
  resumed run can report provider work as deferred with a concrete retry instant.
  `provider_policy.provider_report` now surfaces cooldown remaining seconds, last request/status and
  rate-limit state per provider.
- Offline reconciliation now re-evaluates previously rejected `Duration conflict` candidates through
  the corrected verifier. An exactly equal ISRC no longer merges editions that are explicitly
  labelled differently (`Extended Mix` / `Radio Edit`), preserving edition conflicts; and
  cross-candidate ISRC confirmation now requires an agreeing base title **and** a compatible edition,
  so a provider's reused or shared ISRC cannot promote a different recording.
- Added `tests/test_v2064_acoustic_key_and_tempo.py`, `tests/test_v2064_provider_pacing.py` and
  `tests/test_v2064_genre_routing_reconciliation.py`. Updated three assertions that encoded the
  superseded policies (HDRR is always artist-derived; a standalone key can never be HIGH).
- CI now installs `ffmpeg`, so the compressed-stream acoustic decode tests run in CI instead of
  being skipped by a missing binary. Full suite: 189 passed.

### Audit follow-up fixes

Four defects found in independent review of the 2fc08c4 build. No engine redesign; no production
DB, Drive or Sheets mutation.

- **Extended-chord keys are no longer asserted with false confidence.** A single voicing cannot
  establish a track key, and seventh/sixth harmony is the dangerous case: Cmaj7 (C E G B) contains
  the E-minor triad, so template correlation promoted `9A` at MEDIUM (and, once a second window
  agreed, at HIGH) with a large margin that the margin gate could not see. `_score_chroma_to_camelot`
  now reconstructs which triads the observed pitch-class set actually contains: sparse harmony that
  fits more than one complete triad, or none, stays `LOW` for review instead of being promoted, and
  is never silently rewritten to a root. Relative major/minor pairs (C6/Am7, Cmaj7 vs its relative)
  still collapse to one Camelot number, so genuine triads and multi-chord material keep their
  accepted output. Power chords without a third report `mode undetermined`. Ambiguous `LOW` keys
  remain internal and can never reach `Tracks`.
- **The hardstyle fold now covers the documented 140-149 BPM overlap.** The genre band starts at 142
  while the fold guard required a doubled tempo >= 150, so a 74 BPM reading that should be 148 was
  left at 74 with MEDIUM confidence. Doubling into 140-149 now additionally requires independent
  tempo evidence (a corroborating catalogue BPM or an embedded tag); otherwise the raw tempo is
  retained and explicitly held for review instead of being forced. Slowtempo stays exempt,
  `75 -> 150`, `78 -> 156` and 150-170 BPM material are unchanged, and out-of-window readings (for
  example 100 BPM) are not treated as folds.
- **Routing distinguishes provisional from corroborated previews.** `preview_ready_provisional` is a
  new route for a single-source MEDIUM parent genre (one exact track-level HDRR label, or an
  approved artist rule). It still reports its proposed destination so it is useful as a read-only
  preview, but it is machine-readable (`routing_confidence`, `routing_provisional`,
  `genre_confidence`, `genre_provenance`, `genre_source_families`, `genre_corroborated`,
  `identity_verification`, `conflict_reasons`) and counted separately
  (`routing.<scope>.ready_by_confidence`, `provisional_tracks`). `move_authorized` and `executable`
  stay `False` everywhere; `routing_ready` remains the corroborated-only counter and
  `routing_preview_ready` covers both. Syndicated Spotify-ecosystem families count as one
  corroboration bucket, not several.
- **Restart pacing respects the provider floor.** `_load_persisted_operational_state` replayed
  `last_request_utc` against the raw configured delay, so a client configured below the provider
  floor could pace faster than the provider allows after a restart. It now uses
  `_effective_pacing_delay()`. Older saved rows (only `last_request_utc`) remain compatible.

Test suite: **227 passed, 0 failed** (38 new regression tests across the four areas).

## 2.0.6

- Added first-party local acoustic BPM and Camelot musical key analyzer (`musicvault/core/acoustic.py`, `musicvault analyze-acoustic`, and `process --acoustic`) using bounded HTTP 206 Range WAV PCM seeking and `ffmpeg` compressed stream decoding, dual-window stability validation, genre/Slowtempo-aware half-time/double-time correction, and tonal certainty gating (`LOW` results retained internally in `acoustic_analyses`, `MEDIUM`/`HIGH` promoted as `local_acoustic`).
- Replaced global-only provider clearance with per-provider licensing verification (`TERMS_CLEARED_PROVIDERS` and `PROVIDER_LICENSING_REGISTRY` in `musicvault/core/licensing.py`), verifying Discogs zero-raw-cache CC0 compliance, blocking unverified aggregators (`AudioMeta`), and gating `SonoVault` by plan tier.
- Added independent CC0 / first-party evidence sufficiency (`evaluate_cleared_field_sufficiency`) so restricted corroborating sources (`Discogs`, `AudioMeta`) never block fields independently supported by open CC0 (`MusicBrainz`) or first-party (`local_acoustic`) evidence.
- Added `musicvault sonovault-cleanup` auditing and transactional cleanup for SonoVault API ToS Section 7 rolling 30-day free-tier cache expiration and derived metadata provenance.
- Expanded `SUBGENRE_PARENT` and `_SUBGENRE_ALIASES` (`Drift Phonk`, `Melodic Dubstep`, `Peak Time Techno`, `Electro House`, `Deep House`, `Euro House`, `Big Room`, `Tribal House`, `Psytrance`, `Hard Trance`, `Uplifting Trance`, `Tech Trance`, `Progressive Trance`, `Dance Pop`, `Alt Pop`, `Indie Rock`, `Metalcore`, `Hardcore Hip-Hop`, `East Coast Hip-Hop`, `Pop Rap`, `Riddim`, `Brostep`) without inflating confidence, and enforced strict precedence of track-specific recording-verified evidence over artist-level rule defaults.
- Added single-folder (`--folder-id`) pipeline scoping and resumable multi-stage readiness planning (`inventory -> hydrate -> acoustic -> research -> preview`).

## 2.0.5

- Added field-specific evidence provenance model separating recording identity confidence (`ISRC supported`, `Duration supported`, cross-candidate ISRC verification) from genre provenance (`recording_specific`, `artist_derived`, `unknown_provenance`) and field confidence (`HIGH`, `MEDIUM`, `LOW`).
- Retained HDRR classifications as `artist_derived` (`LOW` on their own, preserved in `hdrr_raw_genres` and hints unless independently supported) after empirical verification against HDRR `llms.txt` and 2,228 cached track records; prevented inferring unavailable BPM, key, or duration from HDRR while allowing exact HDRR recording ISRC/identity corroboration.
- Enforced exact version-aware identity checks and held fuzzy/unknown-provenance genre matches at `LOW` across proposal, coverage, organizer, and Google Sheets sync paths.
- Extended `Artist_Rules` with artist alias matching (`aliases` and pipe-delimited sheet aliases) and version/edition-specific track exceptions (`version:`, `edition:`, and version-compatible title overrides).
- Added documented `musicvault replay-research` offline cached research recovery command (dry-run by default, strict `0`-network-request guard, resumable `replay_runs`/`replay_work` batch checkpoints, per-track failure isolation, idempotent reruns, and 4 structured review queues).
- Fixed provider coverage attribution and expanded diagnostics across all 10 fields (`artist`, `title`, `edition`, `duration`, `bpm`, `key`, `genre`, `subgenre`, `label`, `isrc`), separating local/locked values, `MEDIUM`/`HIGH` provider proposals, `TERMS_HOLD` items, mapping holds, and live writes (`0` without approval).

## 2.0.4

- Added full-vault spreadsheet intelligence honoring human verification locks and deliberate holds in `Tracks` columns `L` (`Processing Status`), `M` (`Analysis Confidence`), and `P` (`Notes / Override`, stripping automated `[Vault audit ...]` footers) alongside `Q:AA`.
- Treated `"Unclassified"`, `"Needs Review"`, and `"*Subgenre pending"` / `"*(review)"` cells as upgradable placeholders while strictly preserving existing text when evidence is `LOW`, `MISSING`, `CONFLICT`, or held under `TERMS_HOLD`.
- Added evidence-backed `"Dance / Club"` & `"Dance & Club"` $\to$ `"Hardstyle"` upgrades requiring recording-verified catalogue support without blanket club rewrites, artist-only inference, or BPM-only inference, while preserving genuine slow-tempo Hardstyle (`Slowtempo`).
- Re-enabled recording-verified granular subgenre classification (`Euphoric`, `Rawstyle`, `Rawphoric`, `Xtra Raw`, `Reverse Bass`, `Slowtempo`, `Uptempo`, `Frenchcore`, `Hard Techno`, `Liquid`, `Neurofunk`, `Jump Up`, `Dancefloor`, etc.) under the approved `SUBGENRE_PARENT` taxonomy.
- Normalized verified/proposed BPM display to rounded integers while retaining raw float measurements, provenance, same-integer clustering (`<= 0.5 BPM` spread), and track-corroborated `0.5x`/`2x` octave reconciliation.
- Strengthened edition matching across `original`, `remix`, `edit`, and `extended` versions.

## 2.0.3

- Added source and vault inventory by Drive file ID with folder-level resume checkpoints and atomic publication per root.
- Added explicit schema 3 migration (supporting both WAL and rollback-journal DBs), verified online backups, and per-database CLI locking.
- Added a resumable full-library processor with bounded hydration, essential-field SonoVault fallback protection (deferring on primary cooldowns/quotas without burning fallback credits), per-batch budget replenishment, bounded enrichment retries, persisted quota blocks (`clear-quota`), and circuit breakers with server deadline tracking.
- Restored v2.0.2-consistent `PROVIDER_TERMS_CLEARED=False` in-session research and candidate/coverage visibility while gating restricted `provider_cache` persistence and holding spreadsheet proposals under `TERMS_HOLD`.
- Added local coverage and Sheets/routing previews (decoupling parent-genre routing readiness from optional 10-field completeness, recognizing nested Vault genre subfolders, and holding overlapping roots across both unified and standalone previews).
- Blocked Drive and Sheets mutations unconditionally at the API request boundary.
