# MusicVault v2.2.0 — implementation report

Branch: `freebuff/v220-roadtrip` locally, published as `release/v2.2.0`, based on
`freebuff/v217-full-library` (`22da554`, v2.1.7.3).
Candidate only: nothing was published, merged or installed over the live environment.

## 1. Scope delivered

| Brief | Delivered |
| --- | --- |
| P0 reliability | `core/reliability.py`: stall causes, phantom-run diagnosis with gated reconciliation, revisit guard, honest progress. New `musicvault reliability`. |
| P1 key recovery | `core/camelot.py`, `core/key_recovery.py`, `providers/getsongbpm.py`, `providers/acousticbrainz.py`, `core/provider_registry.py`, tuning-corrected chroma, `musicvault key-recovery`, `musicvault key-override`. |
| P2 metadata | Missing-field provider selection, no repeat of terminal research, HDRR kept as the preferred harder-styles subgenre source, existing BPM/identity safeguards untouched. |
| P3 Vault | `core/vault_folders.py`, `musicvault vault-folder-plan`, `musicvault vault-folder-execute`; canonical destinations, dedupe, approved one-attempt creation with read-back. |
| P4 Sheets | `core/key_sync.py`, opt-in key columns in `sheet-setup --key-columns`, 24-value Camelot dropdown, User Key validation/locks, machine-column preview and gated writes. |
| P5 UX | Rewritten grouped menu (0–22), seven new subcommands, `progress`, previews/approvals/journals, ETAs that can say “unknown”. |
| P6 QA | 36 new offline regressions, schema migration test, provider parsing tests, folder fixtures, override/lock tests. |

## 2. Provider research and verdicts

| Provider | Availability | Licence / persistence | Identity | Hard-dance coverage | Verdict |
| --- | --- | --- | --- | --- | --- |
| GetSongBPM (`https://getsongbpm.com/api`) | Public API key, ~3,000 req/h | Data CC BY 4.0; API requires a visible backlink; persistence allowed with attribution | Exact recording/song entity | Medium (community-sourced) | **Integrated**, key + BPM |
| AcousticBrainz (`https://acousticbrainz.org`) | Public, no key | CC0; persistence allowed | MusicBrainz recording ID | Weak/frozen (2022) | **Integrated**, optional MBID backfill |
| Beatport (`https://api.beatport.com`) | Partner agreement required | API data may not be reproduced or stored | Release/track | High | **Not integrated** (no licence to persist) |
| TuneBat (`https://tunebat.com`) | No public API; values sourced from Spotify | Scraping prohibited | Song | Medium | **Not integrated** (only reachable via paid Songstats) |
| Discogs / MusicBrainz | Public APIs | CC0 core / terms | Release-level | Low for key | Not key sources; unchanged for identity |
| HDRR | Project-configured cache | Terms-gated TTL | Subgenre suggestions | High (harder styles) | Preserved as preferred harder-styles subgenre source, not a key source |

The registry encodes these facts (`provider_registry.PROVIDERS`) and the tests assert that Beatport
and TuneBat are never selected for key work. GetSongBPM candidates carry `licence`, `attribution`,
`persistence` and `raw_key` in `source_metadata`, so any UI that shows a GetSongBPM value can show
the required attribution.

## 3. Key recovery model

States:

- `locked` — explicit manual value (override or Sheet User Key), authoritative.
- `verified` — acoustic HIGH (or a locked equivalent), accepted for downstream use.
- `provisional` — medium/low evidence or an embedded tag used only as a reference hint.
- `conflict` — independent sources disagree (acoustic vs provider, provider vs provider). Both
  values are retained and nothing is applied.
- `missing` — no recording-level evidence.

`routing_blocker` is always `False` and `parent_routing_allowed` always `True` in the serialised
state. Coverage (`usable_total`, `usable_percent`, `missing_percent`, `evidence_percent`) is
explicitly labelled as coverage, with an `accuracy_note` pointing at independent labels.

Apply is gated by: exact preview fingerprint, `DRY_RUN=false`, `KEY_RECOVERY_APPLY_ENABLED=true`,
a journal path, and re-collection of state at apply time. Any disagreement re-appears as a conflict
rather than being force-written.

## 4. Acoustic key detection change and 2.0.7 evidence compatibility

`estimate_tuning_cents()` estimates a global offset from spectral peaks (62 Hz–2 kHz, local maxima,
magnitude-weighted circular mean). Chroma weights are rebuilt per 2-cent bucket and the offset is
removed before folding energy onto a semitone.

A 5-cent dead band is deliberate: on noise-degraded synthetic material the estimator reported
~1 cent, and correcting that split triad energy enough to demote a correct key from MEDIUM to LOW
(“mode undetermined: no complete triad”). With the dead band the noise calibration is unchanged
and genuinely detuned material is corrected.

Measured on this implementation (synthetic, deterministic):

| Fixture | Result |
| --- | --- |
| Clean triad, 24 keys | 24/24 correct; r ≈ 0.85–0.91, margin ≈ 0.27–0.32 (existing v2.0.6.4 benchmark) |
| Noise-degraded (0.08/0.10), correct key | MEDIUM retained, r ≈ 0.77–0.80 (existing calibration) |
| Detuned +30–35 cents, kick-overlaid minor/major triads | Correct Camelot key, HIGH/MEDIUM; tuning estimate 20–50 cents |
| Heavy noise (0.15) | May abstain to LOW; never promoted to a wrong key |

**Accuracy on real hardstyle/hardcore is not measured.** No independently labelled reference audio
was supplied. The synthetic fixtures prove the estimator and the conflict safeguards work; they are
not evidence of real-world accuracy. `docs/BENCHMARK_v2.2.0.md` and
`docs/benchmark_reference_template.csv` define the exact-ID, read-only comparison against 2.0.7 and
2.2.0 measurements; the result remains provisional until that runs on labelled device tracks.

### Field-specific compatibility

Analyzer 2.2.0 changed only the key path, so evidence compatibility is per field:

| Field | Minimum analyzer | 2.0.7 row | 2.2.0 row |
| --- | --- | --- | --- |
| BPM | 2.0.7 | current | current |
| Key | 2.2.0 | retained + reanalysis flag | current |

Consequences implemented and tested:

- Sheet write previews keep a 2.0.7 BPM and drop only its key (`stale_acoustic_key_fields_skipped`).
- Key recovery **retains** a pre-2.2.0 acoustic key with its confidence and provenance, sets
  `acoustic_key_current=false` and flags `key_reanalysis_eligible=true`
  (`acoustic_key_older_analyzer_reanalysis_available`). Acceptance is historical; improved
  reanalysis is a separate option.
- A completed 2.2.0 analysis with no promotable key preserves a previously accepted BPM instead of
  invalidating it (`bpm_evidence_preserved`).
- `acoustic-audit` reports `bpm_stale_analyzer_version` and `key_stale_analyzer_version` separately,
  plus `files_requiring_targeted_key_reanalysis`.
- `library-audit` only schedules work for the unresolved field whose own currency is stale/missing;
  a compatible BPM gap is held, not reanalyzed.

No stored evidence is deleted. Schema 3 -> 4 migration is tested with populated candidates, field
decisions and tracks; the pre-migration backup is verified with `PRAGMA integrity_check`, and a
second open does not migrate again or create a second backup.

## 5. Coverage vs accuracy vs eligibility

- Coverage is now per field and per scope, computed from stored evidence only.
- Accuracy requires labelled references; the report never converts coverage into an accuracy claim.
- Eligibility (what a run may attempt) is separate again: terminal research at the current content
  version is not revisited, manual locks are never re-researched, and provider choice follows the
  missing field.
- Development targets (inventory 100%, parent genre 95%+, BPM 95%+, key 85%+) are **not claimed**.
  They cannot be verified without the live library and labelled references; the acceptance runbook
  records the measured values on the device.

## 6. Vault routing and folder creation

`plan_folder_creation` canonicalises parent/subgenre, drops a subgenre that does not belong to the
parent, deduplicates case/alias variants, detects two existing folders with the same canonical name,
and never proposes a move. Nested destinations are planned as parent + child items, and an
operator-approved `folder_mapping` resolves ambiguous aliases; the mapping is echoed into the plan
and bound into its preview hash. `execute_folder_creation` requires:

- exact plan fingerprint and an explicit `approved_folder_keys` set equal to the plan’s create set;
- `DRY_RUN=false` and `VAULT_FOLDER_APPLY_ENABLED=true`;
- a journal path and a per-run folder cap;
- one `create_folder_once` attempt per folder, with parent listing before and read-back after;
- parents created first, then children inside the resolved parent id (a same-named root folder does
  not satisfy a nested destination); a child whose parent could not be resolved is held as
  `unknown`, never created under the root by accident.

An exception during create is recorded as `unknown` and is **not** retried automatically. Moves stay
in the existing approved route execution, so creating a folder cannot move a file.

## 7. Google Sheets

- `sheet-setup` without `--key-columns` is byte-for-byte the v2.1.7.3 contract (8 headers, 2
  dropdowns); all 119 existing sheet/menu/wiring tests pass.
- `--key-columns` adds User Key, Suggested Key, Key Source and Key Sync State plus the 24-value
  `User Key` dropdown, still in one atomic batchUpdate with read-back.
- `key_sync.build_key_sync_plan` validates explicit User Key cells, holds duplicate headers, missing
  Drive IDs and invalid values, and keeps unresolved/suggested/verified distinct.
- `apply_key_locks` writes only local locks, never Sheet cells. `apply_key_sheet_updates` writes only
  machine columns through a controlled writer, never User Key or a formula, and is fingerprint-,
  journal- and switch-gated.

## 8. Tests and verification

- Baseline (v2.1.7.3, untouched): 811 passed, 3 failed.
- Candidate: **875 passed, 0 failed** (`pytest -q`, 168 s). The three baseline failures were
  environment-bound, not product defects, and are resolved:
  - the two `test_v206_acoustic_*` FLAC cases now decode with `imageio-ffmpeg`;
  - `test_stage1_installer.py::test_installer_dry_run_system_editable_and_preserves_config` passes
    because `install.sh --dry-run` verifies only the interpreter, not packages it has not installed.
  The sandbox also needs `safe.directory` supplied to child Git processes for the `.gitignore` probe;
  that is a worktree-ownership quirk of this VM, not a code change (the test passes on a normal
  checkout).
- New: `tests/test_v220_roadtrip.py` (36 tests) covering Camelot, registry licensing/selection,
  GetSongBPM/AcousticBrainz parsing, key states/conflicts/locks, Sheet key sync holds, folder
  dedupe/creation, reliability, schema 3→4 migration, tuning correction and detuned key detection.
- New: `tests/test_v220_acceptance.py` (24 tests) covering field-specific 2.0.7/2.2.0 evidence,
  BPM-only Sheet candidates, preserved BPM after a keyless reanalysis, migration-level retention of
  an accepted HIGH 2.0.7 key with `key_reanalysis_eligible=true`, provider-family unification and
  pacing, one-time recovery for terminal records with no GetSongBPM audit entry, transient-failure
  retries, no-repeat provider work, independent HIGH/MEDIUM field writes, parent-first nested
  folder creation, mapping-hash binding, backup verification and migration idempotency, read-only
  `migrate --preview` at the CLI, and every documented CLI command.
- Superseded assertions changed deliberately: schema version 3→4, analyzer version 2.0.7→2.2.0,
  `SHEET_SETUP_VERSION` v2.1.6.1→v2.2.0, menu labels, version 2.2.0. No behavioural assertion was
  weakened.

## 9. Known issues / follow-ups

1. Real hardstyle/hardcore accuracy unmeasured (see §4).
2. GetSongBPM attribution must be visible wherever its values are displayed.
3. AcousticBrainz coverage is weak for hard dance and frozen since 2022.
4. Analyzer 2.2.0 flags stored 2.0.7 keys for optional improved reanalysis; the accepted key and
   BPM are preserved meanwhile. Reanalysis still decodes audio, so run it bounded and resumable.
5. Nested destination **routing is supported** when the `Vault/<Parent>/<Subgenre>` folder already
   exists; the optional subgenre falls back to the verified parent folder when it is absent. Missing
   nested folders are still created by the separate approved folder-creation step.
6. Real accuracy remains unmeasured until `docs/BENCHMARK_v2.2.0.md` runs with independent labels.
7. Sheet-driven subgenre sync still persists explicit `User Genre`/`User Subgenre` cells as
   `USER_LOCKED` decisions through `subgenre-sync`/`manual-classify`; that step is **not** a Drive
   move. Routing then consumes the durable lock and moves into the existing nested subgenre folder.
   If that folder is missing, run the approved folder-creation step first; a move never creates or
   flattens a folder automatically.
8. Machine key columns require an explicit `sheet-setup --key-columns` before `key-sync` can write
   them.
9. Published as `release/v2.2.0`; `freebuff/v220-roadtrip` on the remote was not overwritten
   because it points at `main` and replacing it would require a force update.

## 11. Production baseline reconciliation

The device reported 2,295 tracks, 1,066 current-version analyses, 45 older analyses, 43 failed
analyses and 1,141 tracks with no acoustic evidence (`1,066 + 45 + 43 + 1,141 = 2,295`). Progress
previously printed only `done 1,111 / failed 0`, because it counted every completed row together and
only the literal status `failed`. `musicvault progress` now reports `current`, `older`, `failed`,
`missing`, `library` and `categories_reconcile` from one query, so its categories sum to the library
and match `library-audit` for the same database. `library-audit` remains the per-field/per-ID source
of truth; both read the same `acoustic_analyses` rows without writing.

Routing readiness is reported separately from classification readiness. With nested destinations
executable, a classification-ready track whose subgenre folder exists is routable; an ambiguous
folder still needs an approved `--mapping`, and a missing folder still needs the approved creation
step. No folder is merged, deleted or flattened by any of these paths.

## 10. Device handover — upgrade and rollback

These are the commands to use on the device. They were **not** executed here (no device checkout, no
live database, no Drive access); the offline equivalents in this worktree were tested.

### Before upgrading

1. Let the running acoustic scan finish: `musicvault progress` should show it idle, or stop it
   cleanly and let it resume later. Do not install over the active checkout.
2. Capture the benchmark baseline for the labelled IDs (see `docs/BENCHMARK_v2.2.0.md`):
   `musicvault validate --scope all --export-json measurements_207.json`.
3. Read the impact without touching anything: `musicvault migrate --preview` (no lock, no backup,
   no schema change).
4. The verified production backup `v2173_final_pre_v220` already exists. Confirm it once more
   immediately before any migrating command with:
   `musicvault backup --label v2173_final_pre_v220_confirm`. `musicvault migrate` also creates and
   verifies its own `pre_v220_schema4` copy and aborts before schema change if either the source or
   backup fails `PRAGMA integrity_check` or a row-count check.

### Upgrade the existing installation

Use the existing checkout and environment; do not create a second clone, venv or config path. The
installed `ffmpeg` is already present and is not reinstalled.

```bash
cd /root/Music-Organiser-Google-Drive-.
git fetch origin
git checkout release/v2.2.0
git pull --ff-only origin release/v2.2.0
source .venv/bin/activate          # the existing environment; no dependency reinstall
python -m musicvault --version     # must print 2.2.0
python -m musicvault status        # reads the existing DB; no network, no writes
python -m musicvault migrate --preview   # read-only 3 -> 4 impact, no lock
python -m musicvault backup --label v2173_final_pre_v220_confirm
python -m musicvault migrate --confirm-stopped   # verified backup first, then schema 3 -> 4
python -m musicvault status        # confirm schema 4 and intact counts
```

Use the module form so the existing editable/console entry point cannot mask the checked-out code.
Configuration and the database stay under the existing MusicVault config path; nothing is moved.

Then, still without touching Drive:

```bash
python -m musicvault acoustic-audit --export-json acoustic_audit_220.json
python -m musicvault library-audit --export-json library_audit_220.json
```

The audit must show BPM as current for 2.0.7 rows, older keys retained with
`key_reanalysis_eligible=true`, and no accepted key silently removed. Improved key reanalysis is
optional and bounded (`musicvault analyze-acoustic --scope all --limit N --apply`); then export the
2.2.0 measurements and score both runs.

Only after the audit and the benchmark review: switch the live install to the candidate, then use
`musicvault sheet-setup --key-columns` (opt-in), `vault-folder-plan --mapping ...`, and the approved
apply steps. Nothing is written to the Sheet or Drive without its own preview hash and journal.

### Post-installation read-only acceptance

```bash
python -m musicvault status
python -m musicvault progress --once
python -m musicvault reliability
python -m musicvault acoustic-audit --export-json acoustic_audit_220.json
python -m musicvault library-audit --scope all --export-json library_audit_220.json --export-summary audit_summary_220.json
python -m musicvault providers
```

Acceptance: `progress` categories sum to the library and agree with `library-audit`; BPM is current
for 2.0.7 rows; older keys are retained and merely flagged for optional improved reanalysis; no
failed count disappears; provider licensing shows the CC BY 4.0 attribution requirement. Compare
exact file IDs, never just totals.

### Recommended execution order

1. Online metadata recovery first (`musicvault research` / key recovery research) — it is cheap and
   may resolve fields without any audio decode.
2. Optional targeted acoustic key reanalysis, bounded and resumable; historical keys remain accepted
   meanwhile, and BPM is reused, not re-measured.
3. `key-recovery plan` -> approved `apply` for accepted HIGH/MEDIUM keys.
4. `sheet-setup --key-columns` once, then `key-sync` preview -> approved apply.
5. `vault-folder-plan --mapping ...` -> approved `vault-folder-execute` for missing folders.
6. `parent-route-batch-plan` -> review the exact digest/IDs -> `parent-route-batch-execute`.
7. Re-run `library-audit` and `progress` to confirm the new state; never re-run a step whose
   journal already records success.

### Rollback preserving evidence

1. Stop the candidate process; leave `musicvault.db`, `-wal`, `-shm` untouched.
2. Keep the schema-4 database and every journal (`key_recovery_*.jsonl`, `key_sync_*.jsonl`,
   folder-creation journals) as evidence.
3. Restore the verified backup (`musicvault.db.pre_v220_schema4_<timestamp>.sqlite`) as
   `musicvault.db`, or reinstall v2.1.7.3 and let it open the schema-3 copy. v2.1.7.3 refuses a
   schema-4 database rather than corrupting it.
4. Research candidates, manual locks and accepted metadata remain in the restored copy; nothing is
   reconstructed from logs.
