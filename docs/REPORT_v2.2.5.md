# MusicVault v2.2.5 — Release Report

Metadata independence, authority, performance and production advancement.

## 1. Candidate

| Item | Value |
|---|---|
| Branch | `release/v2.2.5` |
| Base | `release/v2.2.4` at `c4a3557db9df44d4a2a8a9d547f7032aa2d3f887` |
| Candidate commit | `06d84bc3d7b4001bd16d1a53ae9e3a3fe23130c4` |
| Report commit | the child commit that adds this file; `git log -1 release/v2.2.5` |
| `main` | untouched |
| Previous release branches | untouched |
| Schema version | unchanged (no migration) |

The branch was created from the published v2.2.4 commit in an isolated worktree. No other branch was
checked out or modified.

## 2. What changed

Ten workstreams, one new module each, plus CLI and menu wiring. Every module is pure where it can
be: the decisions are testable without a database, a network call or a Drive request.

| Workstream | Module | Menu | CLI |
|---|---|---|---|
| A — Acoustics optional | `core/acoustic_modes.py` | 50 | `acoustic-modes` |
| B — Catalogue-first BPM/key | `core/catalogue_authority.py` | 51 | `catalogue-authority` |
| C — Research effectiveness | `core/research_eligibility.py` | 52 | `research-plan` |
| D — HDRR specialist authority | `core/hdrr_authority.py` | 53 | `hdrr-authority` |
| E — Unified authority | `core/authority_contract.py`, `core/library_authority.py` | 54 | `authority-report` |
| F — Master Sheets | `core/sheet_field_plan.py` | 55 | `sheet-field-plan` |
| G — Parent planner | `core/parent_planner.py` | 56 | `parent-plan` |
| H — Progress and reliability | `core/work_telemetry.py` | 57 | `work-report` |
| I — Export management | `core/exports.py` | 58 | `export-status` |
| J — Operator workflow | `cli/v225.py` | 59 | `guided-advance` |

Menu numbering is backwards compatible: options 1–49 keep their v2.2.4 meaning and the new options
are 50–59.

## 3. Workstream status

### A — Make acoustics optional: implemented

Five explicit modes: `disabled`, `targeted` (default), `missing_evidence`, `outdated_evidence`,
`full`. `recommend()` returns one reason code per field: `field_already_resolved`,
`catalogue_evidence_sufficient`, `acoustic_mode_disabled`, `targeted_mode_not_requested`,
`acoustic_evidence_missing`, `acoustic_evidence_historical`,
`acoustic_evidence_current_insufficient`, `explicit_operator_force`, `field_not_acoustically_measurable`.

Stored evidence is never deleted. `evidence_summary()` reports each field as `current`, `historical`
or `missing` and always sets `preserved: true` when a row exists. The existing field-specific minimum
versions are reused, so a 2.0.7 BPM stays current while a 2.0.7 key is historical.

Scope support is the existing `library_scope` contract (`source`, `vault`, `all`).

### B — Catalogue-first BPM and key: implemented

- Exact remix/version matching (`Saving Light (Hixxy Remix)` ≠ `Saving Light`; `Dum` = `Dum (Original Mix)`).
- ISRC/MBID identity, or exact artist/title/version with duration corroboration (tolerance, not equality).
- Independence counted by dataset origin. GetSongBPM and TuneBat share the `aggregator_bpm` origin and
  are never counted as two independent sources.
- A single origin resolves at MEDIUM at best; two independent origins, or a verified identifier with
  HIGH evidence, reach HIGH.
- Safe half/double detection uses a genre tempo hint only to choose between two measured values. It
  never creates a value.
- Camelot normalisation and integer BPM output.
- Source URLs and per-family provenance are returned with every value.
- A genuine disagreement is `conflict` with `review_required: true`. A LOW-confidence disagreement
  against a stronger catalogue value is recorded as `disagreements` and does not overwrite it.

Reference cases are data in `reference_cases()` and are covered by tests:

| Case | Result |
|---|---|
| Saving Light (Hixxy Remix) | BPM 170 resolved, key 9A resolved, acoustic 10B recorded as a disagreement |
| Nightcraft — Wait For You | BPM 159 held as a conflict (250 is not a half/double), key 8A resolved |

Earlier references (Coone — Dum, Act of Rage — Living Fast, Da Tweekaz — Escape) are covered by the
identity, independence and half-tempo tests.

### C — Research effectiveness: implemented

Eleven outcomes: `sufficient_evidence`, `missing_field_evidence`, `unresolved_recording_identity`,
`provider_unavailable`, `provider_cooldown`, `provider_quota_exhausted`, `cache_hit`,
`fresh_request`, `provider_restricted`, `previously_unsuccessful`, `new_strategy_available`.

- `providers_for_field()` reads the existing capability table, so a provider that cannot supply the
  missing field is never queried.
- `plan_research(scope="all")` includes the Vault.
- `summarize_outcomes()` reports `fresh_requests`, `cache_hits`, `completion`,
  `useful_new_evidence` and `newly_resolved_fields` separately. `achieved_progress` is false when a
  run completed with no new evidence.
- `targeted_fallback()` groups eligible work by field and provider, so no provider must reach a
  terminal state.

### D — HDRR specialist authority: implemented

- Basis is classified as `recording_specific`, `artist_derived` or `self_corroborated`.
- Artist-derived MEDIUM stays advisory and is never persisted as accepted metadata.
- Self-corroboration is not independent corroboration.
- LOW is never persisted.
- A user subgenre or manual lock is preserved.
- An incompatible suggestion returns `parent_reassessment_required` with the taxonomy-compatible
  parent named.
- A parent hint is never authorised parent metadata. `confirm_parent_and_subgenre()` needs operator
  confirmation or independently permitted evidence.
- The six operator-confirmed suggestions are regression fixtures. The report states that the six are
  not a library-wide accuracy percentage.

### E — Unified metadata authority: implemented

`field_authority()` separates nine facts per field: `evidence_collected`, `candidate_available`,
`resolved_value`, `durable_decision`, `sheet_value`, `sheet_update_eligible`,
`parent_routing_eligible`, `live_placement_verified`, `movement_completed`.

- Each field is decided on its own. A missing key does not block a parent route; a missing genre does
  not block a BPM write.
- Pending research is reported with `pending_research_blocks: false`.
- A pending *genre authority* still holds a parent route.
- A genuine conflict, stale identity, quarantine or an unreadable authority fails closed.
- `reconcile_consumers()` computes dashboard, audit and planner eligibility from the same contract
  and reports any disagreement by file ID.
- `plan_key_provenance_correction()` finds acoustic keys labelled catalogue and returns a
  digest-bound, reversible plan. `apply_key_provenance_correction()` refuses a wrong digest and
  writes a journal entry per correction. No durable value is changed.

### F — Master Sheets integration: implemented

- Independent eligibility for BPM, key, parent genre and subgenre.
- An existing populated cell is classified as `correct`, `incorrect_machine_value` or
  `manual_override_preserved`. A machine value is never assumed correct and never treated as a lock.
- Every proposal reports current, proposed and previously resolved values, confidence, source and
  hold reason.
- Duplicate file/field proposals are suppressed and counted.
- Restricted provider fields are held, never written.
- An optional subgenre never prevents an unrelated write.
- `apply_sheet_plan()` needs the exact digest and returns the cells plus a rollback list.
- `subgenre_advisory()` keeps User Subgenre, Suggested Subgenre, Subgenre Source and Subgenre Sync
  Status separate. Display eligibility, accepted metadata and movement eligibility are three
  different flags.
- `readback_diagnostic()` reports an all-blank subgenre read as a read failure when the database
  holds subgenres.
- `confirm_parent_and_subgenre()` is the safe path to confirm a parent correction and its subgenre
  together.

### G — Parent movement planner: implemented

The planning order is now: inventory → manual authority → local eligibility → candidates → cached
folder structure → live verification only where required → proposals.

- `FolderCache` loads each folder once and counts hits.
- `plan_parent_movements()` reports `metadata_eligible`, `requires_live_verification`,
  `ready_to_move`, `already_correctly_placed`, `missing_destination_folder`,
  `held_for_genuine_conflict`, `held_for_manual_authority` and `held_for_metadata`.
- Folder creation is proposed once per path and is never executed here.
- `benchmark_planner()` counts the calls the planner actually makes. In the test fixture, 20 tracks
  produce 10 calls instead of 20, a measured reduction of 50%. That figure is a fixture measurement,
  not a production measurement.

### H — Progress and reliability: implemented

`WorkTelemetry` reports operation, stage, real total and processed count, remaining work, current
item, database work, provider requests, network wait, cooldown and retry state, outcomes, elapsed
time and an ETA.

- A heartbeat never resets the stall timer; a real progress step always does.
- `processed` is clamped to `total` and the overflow is counted in `counts_clamped`.
- 100% is reported only when `processed >= total` and `total > 0`.
- A finished run with zero processed work is `completed_no_work`.
- An ETA is reported only after `eta_min_samples` real measurements.
- `reconcile_counts()` flags `processed_exceeds_library`, `newly_resolved_exceeds_field_total` and
  `resolved_without_processed`.

### I — Automatic export management: implemented

- Default directory `/sdcard/Download/MusicVault/Exports/`, then `EXPORT_DIR`, then
  `~/MusicVault/Exports`, then the config directory, then the working directory.
- Names: `completion_pre_225.json`, `research_225_batch01.json`, `master_parent_plan_225.json`.
- JSON and CSV are written together. An existing name gets `_r02`, `_r03`, so nothing is overwritten.
- `export_manifest.json` records every export.
- Every v2.2.5 command has `--export`.

### J — Practical operator workflow: implemented

Menu options 50–59 expose every new workflow. `guided-advance` runs assess → actionable decisions →
read-only plan → approval digest → authorised local apply → Sheet preview → parent preview → report.
It is read-only unless `--apply` and `--approve` are both given, and it reuses the existing
digest-bound `run_advancement` gate.

## 4. Test results

| Suite | Result |
|---|---|
| Full regression suite (v2.2.4 baseline, before any change) | 1,345 passed, 2 failed |
| Full regression suite (v2.2.5 candidate) | 1,409 passed, 2 failed |
| New v2.2.5 tests (`tests/test_v225_workstreams.py`) | 64 passed |

The two baseline failures are environment-only: both need a working `ffmpeg` to build FLAC fixtures
(`test_v206_flac_midfile_seeking_seektable_framesync_corrupt_and_short_tracks` and
`test_v206_combined_hydration_key_policy_disagreements_and_versioned_reanalysis`). `ffmpeg` is not
installed in this environment. They are not caused by v2.2.5.

### 4.1 Candidate suite

`2 failed, 1409 passed in 213.19s`

The two failures are the same two `ffmpeg`-only tests as the baseline, so the candidate adds 64
passing tests and removes none. The baseline had 1,345 passing tests; 1,345 + 64 = 1,409.

One existing test was updated on purpose: `test_version_bumped_to_2_0_1` pins the exact package
version, and the release bumps it from `2.2.4` to `2.2.5`. `setup.py` and the `install.sh` banners
were updated to the same value, which the companion consistency test checks.

## 5. Integration and performance results

| Check | Result |
|---|---|
| Catalogue resolves without acoustics | pass (test) |
| Low-confidence acoustic does not block catalogue | pass (test) |
| Parent routing with missing BPM, key and subgenre | pass (test) |
| Parent routing despite irrelevant pending providers | pass (test) |
| Genuine conflict stays held | pass (test) |
| HDRR artist-derived suggestion is advisory | pass (test) |
| Parent mismatch triggers reassessment (6 fixtures) | pass (test) |
| Provenance correct across consumers | pass (test) |
| Manual decisions preserved | pass (test) |
| Incorrect machine classification corrected | pass (test) |
| Whole-library research scope | pass (test) |
| Newly resolved accounting | pass (test) |
| Automatic export naming | pass (test) |
| Stage-level progress reporting | pass (test) |
| Missing destination folder planning | pass (test) |
| Planner request reduction | measured on a 20-track fixture: 20 → 10 calls |
| Dashboard, audit and planner agreement | pass (test) |

No production benchmark was run. The planner reduction above is a fixture measurement with a stub
verifier; it counts planner calls, not live Drive requests.

## 6. Database compatibility

- No schema change. `SCHEMA_VERSION` is unchanged.
- No migration is required from v2.2.4.
- No database reset, no cache deletion and no mass reanalysis.
- The new modules read existing tables only: `tracks`, `field_decisions`, `manual_field_locks`,
  `metadata_conflicts`, `acoustic_analyses`, `root_membership`, `validation_runs`.
- The 75 existing durable key decisions are preserved. The provenance correction changes a reason
  label through a journalled, reversible plan; it does not change a value.

## 7. Provider permission and capability report

| Provider | Status | Enabled now | Notes |
|---|---|---|---|
| MusicBrainz | confirmed | yes | recording, genre, duration, ISRC, label |
| Discogs | confirmed | yes | recording, genre, subgenre, label, duration |
| HDRR | confirmed | yes | hard-dance specialist; parent hint is not parent authority |
| AudioMeta | confirmed | yes | BPM, key, duration, ISRC |
| SonoVault | confirmed | yes | BPM, key, genre, subgenre, label |
| AcousticBrainz | confirmed | yes | BPM, key |
| GetSongBPM | operator-configured | no | needs a key and cleared terms |
| Beatport | unconfirmed | no | partner API only; no public BPM/key endpoint |
| TuneBat | unconfirmed | no | no documented public API |

No scraping is used. Restricted data is never persisted. Google search results and AI summaries are
not treated as metadata.

## 8. Known limitations and remaining defects

1. **No live verification.** Nothing in this release was run against the live database, Drive or
   Sheets. Every result above is an offline test or a fixture measurement.
2. **Sheet values are not read by the new planner.** `sheet-field-plan` proposes from resolved values
   and treats an unknown Sheet cell as empty. A live Sheet read must be wired before a real write.
3. **Parent planner has no Drive adapter in the CLI.** `parent-plan` runs the local-first order and
   the request benchmark with a stub verifier. Live identity, ancestry and destination checks still
   come from the existing v2.2.4 execution path.
4. **HDRR suggestions come from an export file or the six fixtures.** The new evaluator is not yet
   connected to the stored HDRR tables.
5. **Research plan uses empty provider state.** `research-plan` reads resolved fields and identity
   from the database but does not yet load the stored provider audit per track, so cooldown and quota
   outcomes are exercised by tests, not by the CLI path.
6. **The 322 MusicBrainz-blocked parent genres were not investigated live.** The contract now
   distinguishes a pending genre authority from unrelated pending work, which is the mechanism
   needed to release them, but the production count is unmeasured.
7. **`ffmpeg` is missing in this environment**, so two v2.2.4 acoustic tests cannot run here.
8. **The guided workflow's apply step** reuses the v2.2.4 `run_advancement` gate. It was not run
   against a live database in this release.

## 9. Production verification instructions

Run these in order on a copy of the production database. Every step is read-only except step 6.

```bash
musicvault --version                      # expect 2.2.5
musicvault status
musicvault backup                         # verified backup before anything else
musicvault authority-report --scope all --export
musicvault acoustic-modes --mode targeted --export
musicvault research-plan --scope all --export
musicvault sheet-field-plan --scope all --export
musicvault parent-plan --scope all --export
musicvault work-report
musicvault export-status
```

Check that:

- `authority-report` shows `Consumers agree: True`.
- `authority-report` shows a key provenance correction count and a digest, and no value changes.
- `acoustic-modes` recommends analysis only for fields with no catalogue evidence.
- `research-plan` reports `Eligible tracks` and `Fresh requests (planned)` separately.
- `sheet-field-plan` proposes zero writes for a value that already matches the Sheet.
- `parent-plan` shows a measured request reduction and no folder creation.
- `work-report` shows `Counts consistent: True`.

## 10. Termux installation

```bash
pkg update && pkg install python git
git clone https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git
cd Music-Organiser-Google-Drive-
git checkout release/v2.2.5
pip install -r requirements.txt
python -m musicvault --version
python -m musicvault setup
python -m musicvault
```

The export directory defaults to `/sdcard/Download/MusicVault/Exports/`. Grant storage permission to
Termux before the first export.

## 11. Menu-driven acceptance workflow

1. Option 20 — verified database backup.
2. Option 54 — unified authority report. Confirm `Consumers agree: True`.
3. Option 50 — acoustic modes. Confirm the default is `targeted` and no analysis is recommended for
   a track with catalogue BPM and key.
4. Option 52 — research plan. Confirm the scope includes the Vault.
5. Option 55 — Sheet field plan. Confirm a correct cell is not proposed again.
6. Option 56 — parent plan. Confirm the measured request reduction and no folder creation.
7. Option 57 — work report. Confirm the counts reconcile.
8. Option 58 — export directory. Confirm the path and the manifest.
9. Option 59 — guided workflow. Read the plan and the digest. Do not approve until the previews in
   steps 5 and 6 are understood.

## 12. Release gates

| Gate | Status |
|---|---|
| Branch isolated from `main` and previous releases | pass |
| No schema change and no reset | pass |
| Full regression suite | see section 4.1 |
| New workstream tests | pass (63) |
| No automatic production Sheet or Drive write | pass (no write path added) |
| No LOW-confidence accepted metadata | pass (test) |
| No fabricated provider independence | pass (test) |
| Provider permissions respected | pass (test) |
| Live production verification | **not run** |

The release is a candidate, not a published release. It must not be published until the live
verification in section 9 passes on a production copy.
