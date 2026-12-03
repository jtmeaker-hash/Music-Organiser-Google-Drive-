# MusicVault v2.1.0 — Targeted Metadata Resolution & Recovery

Builds on the published v2.0.9 full-library validation commit
`b0bc79a1bd2dc0475fe9fbfe97c072e3397037ac` (`freebuff/v2080-progress`). No engine rebuild, no
library reset, no attempt reset, no production mutation in this development cycle.

## What this release fixes

### 1. Acoustic freshness was overstated

`validation.acoustic_state()` compared only `content_version` (the file's version). A stored row
produced by analyzer `2.0.6.2`/`2.0.6.3` could therefore be labelled `analysis_current_version`
while the acoustic audit correctly called it stale. The production smoke plan consequently marked
all ten pilot records acoustic-complete and reported four missing keys that were never queued.

One canonical rule now lives in `musicvault/core/acoustic_evidence.py` and is used by:

* `validation.plan_validation` / `evaluate_track`,
* `acoustic_audit.audit_acoustic_evidence`,
* `scan_orchestrator.build_resumable_scan_plan`,
* `scan_orchestrator.execute_acoustic_batch` (promotion still stamps the current version),
* `sheets_sync._acoustic_evidence_is_current` (live-write gate).

Current evidence requires **all** of:

1. `status == "completed"`,
2. `content_version` matches the current track version (or is unstamped),
3. `analyzer_version == ACOUSTIC_ANALYZER_VERSION` (exact match; no implicit compatibility alias).

### 2. Scheduling and retry policy

| Stored evidence | Planned action |
| --- | --- |
| no row | one targeted analysis (`not_analyzed`) |
| file version changed | one targeted analysis (`version_changed`) |
| analyzer version stale | one targeted analysis (`analyzer_version_stale:<old>->2.0.7`) |
| current-version `decode_error` / `insufficient_audio` | held (`acoustic_analysis_decode_error` / …), not retried |
| current-version completed but field still unresolved | held (`acoustic_evidence_insufficient_no_retry`) |

Additional rules:

* A terminal `no_match` does **not** prevent targeted BPM/key analysis; the acoustic stage is chosen
  before the terminal-genre hold.
* A missing genre alone never schedules audio analysis.
* Acoustic recovery never resets research attempts or re-runs completed research.

### 3. HDRR lookup classification

`HDRRProvider.search_detailed` now records `lookup_result` and `lookup_provenance` on
`ProviderCallOutcome` and on candidate `source_metadata`:

* `track_exact_hit`
* `track_fuzzy_hit`
* `artist_only_no_track_match`
* `negative_cache_hit`
* `no_result`
* `provider_<status>` for incomplete/error outcomes

The researcher persists these in the per-provider audit. Validation derives a conservative
`hdrr_lookup` summary from stored candidates (track-level vs artist-only) and marks history that was
never recorded as `not_recorded` rather than guessing. No live HDRR request was made in this cycle.

### 4. Per-field recovery and counter reconciliation

Each record exports `field_actions` for genre/subgenre/key/BPM:

* `reuse` — already resolved by accepted evidence,
* `research_due` — research stage pending,
* `waiting_provider` — deferred by cooldown/budget,
* `acoustic_due` — eligible targeted analysis,
* `held` — terminal/failed/current-insufficient with an explicit reason.

A consumed research attempt that remains due is now `pending_after_attempt`, so an attempt is never
silently presented as a deferral or a completion.

### 5. Parent-folder route rule (separate from full verification)

`parent_route_eligible` is true when:

* research is terminal at the current version,
* a recording-level candidate is ISRC- or duration-verified at the current file version,
* the parent genre is resolved at HIGH/MEDIUM and is not disputed,
* the canonical taxonomy recognizes the genre.

Subgenre resolution is **not** required: the reason is
`parent_genre_ready_subgenre_review` and `parent_route_subgenre_review=true`. Missing BPM/key does
not block it. Two incompatible parent genres produce `parent_genre_disputed` and hold the route.
This flag never authorizes a move and is reported separately from `verified`.

### 6. Read-only targeted diagnostic

```
musicvault diagnose --file-id <exact Drive ID> [--file-id ...]
musicvault diagnose --ids-file ids.txt
musicvault diagnose --name "Da Tweekaz - Wolves.flac"
```

Flags: `--file-id`, `--ids-file`, `--name`, `--export-json`, `--export-csv`, `--verbose`, `--quiet`.

Contract:

* selects only the requested stable IDs,
* exact-name discovery fails safely on zero or multiple matches,
* never schedules research/hydration/acoustic work,
* never downloads audio, contacts a provider or writes the database,
* reports `network_requests=0` / `db_mutations=0` in the payload.

### 7. Reporting

`validate` CSV/JSON keeps all existing columns and appends: `acoustic_currency`,
`acoustic_content_current`, `acoustic_analyzer_current`, `acoustic_retryable`,
`hdrr_lookup_result`, `parent_route_eligible`, `parent_route_reason`, `genre_action`,
`subgenre_action`, `key_action`, `bpm_action`.

`research-status --scope library` adds:

* `validation_scopes`: separate library/source/Vault verdict totals,
* `providers.*.effective`: configured vs effective state, fresh-call permission, call scope and
  cache usability for SonoVault, HDRR and MusicBrainz.

`analyze-acoustic --audit` prints evidence currency (current / stale analyzer / stale content /
failed / missing).

## Acceptance evidence (fixture DBs, zero network)

`tests/test_v210_targeted_recovery.py` (15 tests):

1. old analyzer version on a missing-key track: not current, planned for acoustic, audit agrees;
2. current analysis reused, no acoustic batch;
3. current LOW evidence held, not retried;
4. current decode failure explicit and not re-queued;
5. genre-only gap does not schedule audio;
6. terminal `no_match` runs targeted acoustic;
7. stale-analyzer recovery runs acoustic only and preserves research counters;
8. interrupted acoustic pass is checkpointed and resumable;
9. stale acoustic candidate blocked from live writes;
10. parent route eligible with unresolved subgenre/missing BPM/key;
11. disputed parent route held;
12. HDRR track/artist-only/negative-cache classification;
13. SonoVault disabled-by-policy vs fallback-only effective state;
14. `diagnose` exact IDs, ambiguous/unknown failures, zero mutations;
15. additive export fields and per-field actions.

Full suite: **365 passed, 0 failed** with `ffmpeg` present (the existing acoustic decode tests ran).

## Versioning and rollback

* Version: **2.1.0** (`musicvault/__init__.py`, `setup.py`, installer).
* Schema: **unchanged at 3**. No new table or column; `validation_runs`/`validation_work` remain the
  additive v2.0.9 tables. An older build can open the same database.
* Rollback is code-only: `git checkout` the previous app version; stored evidence is untouched.
* No production database, Google Sheet, Drive file, provider credential or policy gate was changed.

## Before any production pass (operator)

1. Confirm no process is running (lock free), working tree clean.
2. Create a **new verified** SQLite backup with the documented CLI (`musicvault backup --label …`).
   The existence of a newer pre-live-validation backup is not established by the supplied preflight.
3. `musicvault preflight --remote` and `musicvault research-status --scope library`.
4. `musicvault validate --dry-run --scope library` and compare acoustic currency counts with
   `musicvault analyze-acoustic --audit`.
5. Only then run a bounded `musicvault validate --limit 10`, then review `diagnose` on exact IDs.

Do not run `analyze-acoustic --reanalyze-outdated` over the whole library merely because evidence is
stale; the validation planner queues stale evidence in bounded batches, and the 68 targeted files
from the audit are not the same set as the 509 pending tracks.

## Known limitations

* No live provider/Drive run was performed; HDRR request freshness and real lookup results remain
  unproven until an authorized pilot. Stored-history provenance stays `not_recorded` where absent.
* The parent-route flag is not connected to a live move preview in this release; existing
  `preview`/`move-plan` and all approval gates are unchanged.
* Acoustic values are still not re-scored offline (chroma/onset are not persisted); a new analyzer
  version is required to revisit a current-version insufficient result.
