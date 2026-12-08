# MusicVault v2.2.0 — Roadtrip handover

Status: **candidate on `freebuff/v220-roadtrip`**, built from `freebuff/v217-full-library` at
`22da554` (v2.1.7.3). Not published, not merged, not installed over the live environment.

## What changed

| Area | Module | Notes |
| --- | --- | --- |
| Camelot vocabulary | `musicvault/core/camelot.py` | 24 values, canonicalisation, musical conversion, relations, conflicts |
| Key recovery | `musicvault/core/key_recovery.py` | locked/verified/provisional/conflict/missing, provenance, gated apply, overrides |
| Provider registry | `musicvault/core/provider_registry.py` | licence/persistence/identity/coverage/availability per provider |
| GetSongBPM | `musicvault/providers/getsongbpm.py` | CC BY 4.0, attribution metadata, exact-identity gate |
| AcousticBrainz | `musicvault/providers/acousticbrainz.py` | CC0, MBID-keyed, optional backfill |
| Sheet key sync | `musicvault/core/key_sync.py` | User Key validation, holds, locks, machine-column updates |
| Vault folders | `musicvault/core/vault_folders.py` | canonical destinations, dedupe, gated creation |
| Reliability | `musicvault/core/reliability.py` | stall causes, revisit guard, honest progress, phantom-run reconciliation |
| Acoustic key | `musicvault/core/acoustic.py` | tuning-corrected chroma, analyzer 2.2.0 |
| Schema | `musicvault/db.py` | version 4, additive tables, verified `pre_v220_schema4` backup |
| CLI | `musicvault/cli/commands.py`, `cli/menu.py`, `__main__.py` | new commands and regrouped menu |
| Sheet setup | `musicvault/core/sheet_setup.py` | opt-in key headers + 24-value dropdown |

## Schema 4

New tables, additive only:

- `manual_field_locks` — one row per explicitly locked field (key first), source/note/actor.
- `key_research_runs` — one row per key research plan/run with scope and counts.
- `key_research_work` — per-file attempt telemetry (provider, outcome, evidence version).
- `vault_folder_creations` — folder key, parent, folder id, status (`created`, `exists`, `unknown`).

A v3 database is migrated in one `BEGIN IMMEDIATE` transaction after `create_verified_backup`
writes and verifies `pre_v220_schema4`. No existing table is dropped or rewritten. A failed
migration rolls back and raises `DatabaseMigrationError` with the database still at v3.

Two existing test files asserted `SCHEMA_VERSION == 3` / `get_schema_version() == 3`; those
assertions were updated to 4 because schema 4 is the deliberate v2.2.0 contract.

## Configuration

| Setting | Default | Purpose |
| --- | --- | --- |
| `GETSONGBPM_API_KEY` | empty | Enables GetSongBPM key/BPM research |
| `ACOUSTICBRAINZ_ENABLED` | false | Opt-in CC0 MBID backfill |
| `KEY_RECOVERY_APPLY_ENABLED` | false | Gate for persisting key recovery decisions |
| `KEY_SYNC_APPLY_ENABLED` | false | Gate for User Key locks and machine key columns |
| `VAULT_FOLDER_APPLY_ENABLED` | false | Gate for approved folder creation |

All apply paths additionally require `DRY_RUN=false`, an exact preview fingerprint and a journal
path. Credentials are registered as secrets and redacted in reports; `registry_report()` never
prints a key.

## New commands

```
musicvault providers                      # registry, licence and configuration verdicts
musicvault reliability                    # stalls, phantom runs, progress honesty, revisit guard
musicvault key-recovery [--apply ...]     # plan / apply key recovery
musicvault key-override --file-id ... --key 8A | --clear
musicvault key-sync [--apply ...]         # User Key validation and locks
musicvault vault-folder-plan              # canonical folder plan (read-only)
musicvault vault-folder-execute --apply ... # create approved missing folders
musicvault sheet-setup [--key-columns]    # opt-in key headers + Camelot dropdown
musicvault progress                       # read-only live monitor
```

`sheet-setup` without `--key-columns` behaves exactly like v2.1.7.3: eight manual-classification
headers and two dropdowns. The key columns are never added to a live sheet implicitly.

## Safety properties

- A missing key never blocks verified parent-genre routing (`routing_blocker` is always `False`).
- Conflicting acoustic and provider keys produce `conflict`, apply nothing and keep both values.
- Manual locks are authoritative and are never overwritten by a run.
- Acoustic 2.0.7 evidence is marked stale for reanalysis, never deleted.
- Folder creation touches only the Vault root, never moves files, and is one attempt per folder;
  an ambiguous create is recorded as `unknown` and is not retried automatically.
- Generic `DriveService.ensure_folder()` still raises, so folder creation cannot bypass the plan.
- Every write is journaled; every apply is fingerprint-gated.

## Verification performed

- Baseline v2.1.7.3 suite in this worktree: 811 passed, 3 failed.
- Final v2.2.0 suite: **847 passed, 3 failed** (see below).
- New v2.2.0 regressions: 36 passed (`tests/test_v220_roadtrip.py`).
- Functional smoke run earlier in development: v3->v4 migration, conflict held (acoustic 8A vs
  provider 8B), manual lock applied, folder alias dedupe, stall classification.

The three failures are the same environment-bound failures as the untouched baseline, not silent
passes:

1. `test_stage1_installer.py::test_installer_dry_run_system_editable_and_preserves_config` —
   editable-install path in this sandbox.
2. `test_v206_acoustic_licensing_and_orchestration.py` — two tests need a working `ffmpeg` to build
   FLAC fixtures; no ffmpeg is installed here.

There are no ffmpeg-dependent tests in the new file, and no behavioural assertion was weakened.

## Known issues

- Real hardstyle/hardcore accuracy is **not measured**. No labelled reference audio was supplied and
  no ffmpeg is available to decode any; only synthetic detuned/kick-heavy fixtures and the existing
  synthetic benchmark were run. See `docs/REPORT_v2.2.0.md`.
- GetSongBPM's data is CC BY 4.0 and requires a visible backlink; the UI/report must display the
  attribution stored in candidate metadata wherever a GetSongBPM key/BPM is shown.
- AcousticBrainz is frozen at 2022 and its hard-dance coverage is weak; it is an optional backfill,
  not a primary key source.
- Bumping the analyzer to 2.2.0 marks all stored acoustic evidence for reanalysis. That is correct
  but costly on a full library; run it as a bounded, resumable job.
- `vault-folder-execute` creates only direct children of the Vault root (parent and subgenre
  segments are not nested inside each other). That matches the existing routing model.
- `key-sync` machine-column writes are implemented but the live Sheet does not have the key columns
  until someone runs `sheet-setup --key-columns`, which is deliberately not automatic.

## Rollback

1. Stop the candidate process.
2. Restore the verified `pre_v220_schema4` backup if schema 4 must be undone; v2.1.7.3 reads
   schema 3 and will refuse a schema-4 database rather than corrupt it.
3. Reinstall the v2.1.7.3 package from `freebuff/v217-full-library`.
4. Journals from key recovery, key sync and folder creation are append-only and remain readable.
