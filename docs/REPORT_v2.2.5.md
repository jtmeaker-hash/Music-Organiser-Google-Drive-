# MusicVault v2.2.5 — Release Report

Metadata independence, authority, performance and production advancement.

## 1. Candidate

| Item | Value |
|---|---|
| Branch | `release/v2.2.5` |
| Base | `release/v2.2.4` at `c4a3557db9df44d4a2a8a9d547f7032aa2d3f887` |
| Candidate commit (RC1) | `06d84bc3d7b4001bd16d1a53ae9e3a3fe23130c4` |
| RC2 integration commit | the child commit that adds `sheet_live.py`, `hdrr_store.py`, the RC2 tests and these sections; `git log --oneline release/v2.2.5` |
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
| F (RC2) — Live Sheet read/plan/write | `core/sheet_live.py` | 55 | `sheet-field-plan --live` / `--apply` |
| D (RC2) — Stored HDRR adapter | `core/hdrr_store.py` | 53 | `hdrr-authority` (default) |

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

RC2 connects this plan to the real `Tracks` tab through `core/sheet_live.py`; see section 3.1.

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

### 3.1 RC2 production integration: implemented

RC1 proved the rules in isolation. RC2 connects them to the production readers and writers.

**Live Sheet path (`core/sheet_live.py`, menu 55, `sheet-field-plan --live`).**

`read_sheet_snapshot()` reads `Tracks!1:1` and `Tracks!A2:AA<n>` through the existing Sheets service,
validates the layout with the production header contract, reads the same range a second time with
`FORMULA` render, reads protected ranges from spreadsheet metadata, and records one fact per cell:
`confirmed_empty`, `present`, `formula`, `protected` or `unknown`.

| Fact | Meaning | Write allowed |
|---|---|---|
| `confirmed_empty` | a successful bounded read returned no value | yes |
| `present` | a value that equals the resolved value | no (no-op) |
| `present` | a value that equals a durable machine decision | yes (correction) |
| `present` | any other populated value | no (held: unknown origin) |
| `formula` | the formula render starts with `=` | no |
| `protected` | the cell is inside a protected range | no |
| `unknown` | the row, range or formula render could not be read | no |

Nothing treats a failed read as empty: a failed header or row read sets the plan status to
`read_failed` and proposes zero writes. A populated cell whose formula state could not be read is
`unknown`, never `present`.

Rows are matched by the exact Drive file ID in the header-contract ID column. A duplicate ID holds
that row; a row without an ID is counted in `missing_id_rows` and never matched by title.

`build_live_field_plan()` emits the exact payload shape the v2.2.4 executor already validates
(`schema_valid`, `spreadsheet_id`, `proposed_row_updates[].cell_writes{range,col_index_0,before,after}`,
`header_writes`, `approval_id`, `selected_file_ids`, `pilot_fields`, `max_row_updates`,
`catalogue_only`) plus a digest over the spreadsheet ID, the cell writes and the scope.

`execute_live_field_plan()` delegates to `execute_approved_tracks_writes`. The digest gate, the
optimistic re-read of every target row and `before` value, the bounded batch, the pre-write JSON
journal, the durable apply marker, the read-back verification and the rollback manifest are the
v2.2.3/v2.2.4 code, not a copy. A concurrent edit between preview and apply fails closed.

`--apply` also needs `--confirm-sha256`. Without the digest the command stops before it resolves a
write-capable service.

**Stored HDRR adapter (`core/hdrr_store.py`, menu 53, `hdrr-authority`).**

`load_hdrr_suggestions()` reads `hdrr_tracks`, `hdrr_artists` and `hdrr_artist_tracks` and matches
each library track in this order:

1. ISRC → recording-specific, HIGH;
2. normalized artist + title with a version signature match → recording-specific, MEDIUM;
3. artist match only → `artist_derived`, MEDIUM, advisory.

An artist-only hint carries **no** recording identifier (`recording_id`, `isrc`, `source_url` are
empty), because `hdrr_authority.classify_basis()` reads a recording identifier as recording-specific
evidence. Each suggestion also reports `freshness` (`fresh` ≤ 30 days, `stale`, `unknown_age`) from
`updated_utc` and the count of library tracks with no stored HDRR row is reported as
`no_hdrr_evidence`, never as a suggestion. The adapter makes no network call: it only reads SQLite.

`hdrr-authority` now defaults to stored evidence. An import file still works through
`--suggestions`; the six operator-confirmed fixtures are used only when no database is supplied or
with `--include-fixtures`. An empty store therefore reports zero suggestions instead of six-fixture
success.

**Research and parent inputs.** `research-plan` now loads two stored inputs per track:
the provider audit from `tracks.provider_calls_json` and reusable cached values from non-stale
`candidates` rows. `parent-plan` now reads the current destination folder from `root_membership`
instead of assuming none.

**Exports.** The JSON and CSV of one export share a stem, the JSON is written through an atomic
replace, the manifest records the version, batch, run, both paths, the row count and the SHA-256 of
the JSON, and an existing name still gets `_r02`, `_r03`. No temporary file is left behind.

## 4. Test results

| Suite | Result |
|---|---|
| Full regression suite (v2.2.4 baseline, before any change) | 1,345 passed, 2 failed |
| Full suite, RC1 candidate (no `ffmpeg`) | 1,409 passed, 2 failed |
| Full suite, RC2 candidate, with `ffmpeg` | **1,434 passed, 0 failed** |
| New v2.2.5 tests (`tests/test_v225_workstreams.py`) | 64 passed |
| New RC2 integration tests (`tests/test_v225_rc2_integration.py`) | 23 passed |

The two RC1 failures were environment-only: both need a working `ffmpeg` to build FLAC fixtures
(`test_v206_flac_midfile_seeking_seektable_framesync_corrupt_and_short_tracks` and
`test_v206_combined_hydration_key_policy_disagreements_and_versioned_reanalysis`). RC2 ran the suite
with `FFMPEG_BINARY` set to the `imageio-ffmpeg` build, and both now pass. `ffprobe` is not provided
by that package; no test in the suite needs it.

### 4.1 Candidate suite

`1434 passed in 218.21s (0:03:38)`, exit status 0.

The count reconciles exactly: 1,409 RC1 passes + 23 RC2 tests + the 2 `ffmpeg`-only tests that now
run = 1,434. No test was deleted, skipped or weakened.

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
| Live Sheet read → plan → production executor | pass (test, fake transport) |
| Stored HDRR evidence → specialist authority | pass (test, seeded `hdrr_*` tables) |
| Disabled acoustic mode: zero audio calls | pass (test, `subprocess` patched to raise) |

No production benchmark was run. The planner reduction above is a fixture measurement with a stub
verifier; it counts planner calls, not live Drive requests.

### 5.1 Read-only parity run on a seeded snapshot

A three-track SQLite snapshot (`FID_A` ISRC match, `FID_B` with a manual `genre` lock, `FID_C` with
no evidence) plus two stored HDRR rows was seeded in this environment. Five commands ran against it
with `--export`:

```bash
MUSICVAULT_CONFIG_DIR=/tmp/rc2snap/musicvault python -m musicvault authority-report --export
MUSICVAULT_CONFIG_DIR=/tmp/rc2snap/musicvault python -m musicvault sheet-field-plan --export
MUSICVAULT_CONFIG_DIR=/tmp/rc2snap/musicvault python -m musicvault hdrr-authority --export
MUSICVAULT_CONFIG_DIR=/tmp/rc2snap/musicvault python -m musicvault research-plan --export
MUSICVAULT_CONFIG_DIR=/tmp/rc2snap/musicvault python -m musicvault parent-plan --export
```

Reconciliation of the exact IDs and the per-field decisions:

| Fact | `authority-report` | `sheet-field-plan` |
|---|---|---|
| Tracks | 3 | 3 |
| bpm | resolved 2 / sheet-eligible 2 / held 1 | write 2 / none 1 |
| key | resolved 2 / sheet-eligible 2 / held 1 | write 2 / none 1 |
| genre | resolved 2 / sheet-eligible 1 / held 2 | write 1 / none 2 |
| subgenre | resolved 2 / sheet-eligible 2 / held 1 | write 2 / none 1 |
| Consumer agreement | `True` | — |

`FID_C` is the single unresolved field per column. `FID_B`'s `genre` is the one extra hold: the
manual lock disagrees with the resolved value, so the report counts it held and the plan proposes no
write. The plan's 7 writes are exactly the report's 7 sheet-eligible fields.

The other three commands agreed on the same three file IDs: `hdrr-authority` used the stored rows
(`isrc=1`, 1 accepted, 0 network requests), `research-plan` planned 4 provider requests for the one
track with missing field evidence, and `parent-plan` held 1 for manual authority, 1 for metadata and
1 for a missing destination folder with 0 Drive requests.

No table changed. A before/after hash of every row of every table was identical, and the
`authority-report` scope, hold and eligibility numbers did not move. `sqlite` rewrote the file header
on open, so the file-level hash changes; the content hash per table does not.

This run used a seeded local snapshot, not the operator's production database. It is gate B, not
gate C.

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

1. **No live verification.** Nothing in this release was run against the live Google Sheet, Drive or
the operator's production database. Every result above is an offline test, a fake transport or a
seeded local snapshot. Gate C is therefore NOT RUN.
2. **The live Sheet path was exercised through a fake A1 transport, not the Google API.** The fake
implements the same `fetch_header_row` / `read_values(…, value_render_option)` /
`batch_read_values` / `batch_write_values_raw` / `get_spreadsheet_metadata` protocol, including
protected ranges and `FORMULA` render. Real API behaviour (quota, JSON shape, 429 responses) is
unproven until gate C.
3. **Parent planner has no Drive adapter in the CLI.** `parent-plan` runs the local-first order and
   the request benchmark with a stub verifier. Live identity, ancestry and destination checks still
   come from the existing v2.2.4 execution path.
4. **HDRR freshness is a fixed 30-day window** (`ttl_days`), not the per-artist `ttl_seconds`
   stored in `hdrr_artists`. The adapter reports it as a diagnostic and never deletes a row.
5. **Research cache hits depend on non-stale `candidates` rows.** A track whose only candidate is
   stale is planned as a fresh request, which is correct but may be more work than the operator
   expects.
6. **The 322 MusicBrainz-blocked parent genres were not investigated live.** The contract now
   distinguishes a pending genre authority from unrelated pending work, which is the mechanism
   needed to release them, but the production count is unmeasured.
7. **`ffmpeg` is missing in this environment**, so two v2.2.4 acoustic tests cannot run here.
8. **The guided workflow's apply step** reuses the v2.2.4 `run_advancement` gate. It was not run
   against a live database in this release.

## 9. Production verification instructions

Run these in order on a copy of the production database. Every step is read-only. No step writes to
the Sheet or to Drive; a Sheet apply is a separate, digest-bound decision that this list does not
make for you.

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
musicvault hdrr-authority
musicvault sheet-field-plan --scope all --live   # read-only; prints the digest, writes nothing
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
| A — code gates: full suite, no weakened assertion | **pass** — 1,434 passed, 0 failed |
| B — read-only parity on a seeded snapshot | **pass** — see section 5.1 |
| C — live read-only audit of the operator's Sheet and Drive | **NOT RUN** — no Google credentials in this environment |
| Branch isolated from `main` and previous releases | pass |
| No schema change and no reset | pass |
| New workstream tests | pass (87 = 64 RC1 + 23 RC2) |
| No LOW-confidence accepted metadata | pass (test) |
| No fabricated provider independence | pass (test) |
| Provider permissions respected | pass (test) |
| No live write executed by this release preparation | pass — every write test used a fake transport |

Gate C needs the operator's Google account: run section 9 on a copy of the production database and
view the Sheet read-only. Until then this is a candidate, and the live Sheet write path stays
unproven against the real API.

## 13. RC2 operator steps

1. `musicvault sheet-field-plan --live` — read-only. Confirm `Rows indexed by exact ID`, the cell
   state line, `Held cells/rows`, and the plan digest. If `Read status` is not `ok`, stop.
2. Copy the digest and run `musicvault sheet-field-plan --live --apply --confirm-sha256 <digest>`
   only when every hold has been read. Expect `Apply status: applied_verified` and
   `Mismatched cells: 0`.
3. Confirm the journal file exists under `<config>/sheets_write_backups/` and that
   `musicvault` reports the same `manifest_id` in the rollback manifest.
4. Re-run step 1. The same cells must now show as no-ops (`Cells to write: 0`).
5. `musicvault hdrr-authority` — expect `Evidence source: stored_hdrr` and
   `Zero network requests`. Compare `isrc` / `artist+title` / `artist-only` counts with the size of
   the HDRR tables.
6. `musicvault export-status` — the directory must be the one the operator chose, and the manifest
   must list a `sha256` for every export.

If step 2 raises `Pre-flight Drift Detected`, the Sheet changed after the preview: do not retry with
the old digest. Re-run step 1 and approve the new digest.
