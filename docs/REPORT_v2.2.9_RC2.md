# MusicVault v2.2.9 RC2 — Targeted Corrections and Owner Validation Handover

Date: 2026-12-11 | Agent: Freebuff | Scope: release candidate only

**This is RC2, not a stable release.** Package version stays `2.2.8.1`.
`release/v2.2.9`, tags, deployment, Sheet writes, Drive moves and metadata promotion are **HOLD**.
`main`, `app/local-v0.1.1` and every previous release are untouched.

## 1. Baseline and isolation

| Item | Value | Evidence |
|---|---|---|
| Base commit | `b89a703e61d6d2e9fefa16e9c397a5f849fce9eb` (RC1 tip, unchanged) | `git rev-parse integration/v229-combined-rc1` |
| Candidate branch | `release/v2.2.9-rc2` | created from the base in a separate worktree |
| Candidate code commit | `7a82e5704aba9fdf765fa3a399bd5867aa49b8c0` | first commit on the branch |
| Stable ancestor | `5b3f10f631d4d7c42e17c70fc23b158fc2705f27` (v2.2.8.1) | ancestor of base |
| Legacy ancestor | `55961ed10a7851c8d895fa9ae9c1be5732b53395` | ancestor of base |
| AI ancestor | `1150676d887de1439c42fa911fa6409c26bd6214` | ancestor of base |
| `release/v2.2.9` | absent | `git branch -a` |
| Package / schema / queue / serialization | `2.2.8.1` / `4` / `v2.2.7_sheet_batch_queue` / `v2.2.8_typed_bpm` | unchanged |

The tip did not move, so no base switch was needed. All work used an isolated worktree, a new venv,
an isolated fixture database, a temporary config dir and separate export dirs. No production
database, token, `.env` or app checkout was opened or copied.

## 2. Fix A — read-only surfaces no longer write artist rules

Reported cause was correct but incomplete. Three commands seeded `AR-PEYGAN-001`:

| Command | Call path | Defect |
|---|---|---|
| `completion-report` | `core/completion.py` → `core/validation.py:plan_validation` → `load_artist_rules(seed_defaults=True)` | inserts rule + audit row |
| `eligibility-compare` | `cli/v223.py:_eligibility_records` | inserts rule + audit row |
| `resolve-preview` | `cli/commands.py:run_resolve_preview` (documented "0 database write") | inserts rule + audit row |

`library-audit` and `legacy-*` already used `seed_defaults=False` and were clean.

Change:
- `load_artist_rules()` gained `ephemeral_defaults`. With `seed_defaults=False,
  ephemeral_defaults=True` the default rule is injected in memory only: absent rules are added for
  evaluation, and a persisted `seed_default` rule with the pre-v2.2.2 `confidence_boost=0` is
  replaced in memory. No insert, no update, no audit row.
- The three read-only call sites now use that pair. Explicit initialization paths
  (`load_artist_rules()` default, `ensure_default_artist_rules`) are unchanged.

Semantics are preserved, not silently changed: on a fresh database the default rule still affects
evaluation, and RC2 output is byte-identical to a seeded database (see §6 parity and
`test_plan_validation_is_read_only_and_keeps_default_rule_semantics`).

### Mutation evidence (real CLI, isolated copies, closed/checkpointed hash + logical table dump)

| State | RC1 mutating commands | RC2 mutating commands |
|---|---|---|
| Unseeded DB | `completion-report`, `eligibility-compare`, `resolve-preview` (+1 rule, +1 audit) | none |
| Seeded DB (`seed_default`, boost 0) | same three (+1 audit row, rule upgraded) | none |

18 runs on RC2 (9 commands × 2 DB states): 0 `db_mutated`, 0 table changes, exit 0 for all.

## 3. Fix B — placeholder tags are not verified identity

A real MP3 with artist `The AssassinZ Archives` and title `-` earned `verified_embedded`; a
punctuation-only title did too. A `title_only` result was then re-promoted by the hydrator.

Policy (conservative, evidence-based):
- Normalize surrounding whitespace and zero-width padding.
- Reject only: blank, punctuation-only (`-`, `--`, `???`, `_`), and the explicit placeholder words
  `unknown`, `unknown artist`, `unknown title`, `no artist`, `no title`, `N/A`/`n.a.`, `tba`.
- Never reject legitimate hyphenated or punctuation-bearing names (`A-RIZE`,
  `D-Block & S-te-Fan`, `NV'D`, `Mr. Traxx`).
- Raw tag values stay in `raw_artist` / `raw_title`. No replacement identity is fabricated.

Applied in:
- `core/matcher.py`: shared `is_placeholder_identity_component` / `identity_components_complete`.
- `core/audio.py`: stream and local-file extraction (MP3, WAV, AIFF, MP4, Ogg).
- `core/acoustic.py`: FLAC `STREAMINFO`/`VORBIS_COMMENT` path (same rule, second format).
- `core/hydrator.py`: embedded promotion now requires an embedded origin plus complete components;
  a stored placeholder row is no longer trusted as "already hydrated"; filename-derived identity is
  never re-labelled `verified_embedded`.

### Before/after, real audio fixtures (same files, RC1 vs RC2)

| Tag case | RC1 extract / hydrate | RC2 extract / hydrate |
|---|---|---|
| artist real, title `-` | `verified_embedded` / `verified_embedded` | `title_only` / `filename_ambiguous` |
| artist real, title blank | `title_only` / `verified_embedded` | `title_only` / `filename_ambiguous` |
| artist real, title `   ` | `title_only` / `verified_embedded` | `title_only` / `filename_ambiguous` |
| artist real, title `???` | `verified_embedded` / `verified_embedded` | `title_only` / `filename_ambiguous` |
| artist `-`, title real | `verified_embedded` / `verified_embedded` | `title_only` / `filename_ambiguous` |
| `A-RIZE` / `Some - Title` | `verified_embedded` | `verified_embedded` (unchanged) |
| `D-Block & S-te-Fan` / `Ghost (Radio Edit)` | `verified_embedded` | `verified_embedded` (unchanged) |
| `Headhunterz` / `Dragonborn` | `verified_embedded` | `verified_embedded` (unchanged) |

Downstream guards confirmed: `verify_recording_candidate` returns `Title-only review` for a
title-only query and never verifies a placeholder; exact-ID sheet identity still wins
(`sheet_exact_id`); manual locks, approved decisions and existing Sheet values are untouched.

### Impact on old stored rows (no migration, no promotion)

- Rows already stored as `verified_embedded` from a placeholder tag keep that value until they are
  re-hydrated. RC2 does not rewrite or invalidate them. A read-only audit is the next step.
- The legacy `_migrate_v1_to_v3` backfill (`musicvault/db.py`, "non-empty artist and title →
  verified_embedded") still has the old rule. It runs only during the one-time v1→v3 migration.
- `import_json_checkpoint` (`musicvault/db.py`, `has_id = bool(cp_artist and cp_title)`) can still
  label a placeholder checkpoint row `verified_embedded`. **Reported, not changed** (out of scope).
  New scan/checkpoint output carries empty placeholder components, so the leak is closed for new
  data; imported legacy checkpoint JSON keeps the old behaviour.

## 4. Count reconciliation — evidence, not cosmetics

Numbers come from the RC1 owner report and cannot be re-read here (owner device unreachable). The
code-level definitions were traced, and a diagnostic was written to name every dropped field.

| Unit | Count | Source | Status |
|---|---|---|---|
| Track-field rows | 9180 | 2295 tracks × 4 core fields (BPM, key, genre, subgenre) | arithmetic confirmed from the supplied numbers |
| Present fields | 2359 | legacy baseline manifest (2026-12-10/11) | owner-reported, not re-read |
| Missing backlog | 6821 | 9180 − 2359 = 6821 | arithmetic consistent |
| App UI "5387" | 5387 | app local snapshot | **UNVERIFIED**: the app definition is not in this repo; 5387 − 2359 = 3028 unexplained |
| Registration-needed fields | 528 = 77 BPM + 346 genre + 2 key + 103 subgenre | reconciliation tracker, `registration_proposal_needed` per field | owner-reported; reproducible |
| Eligible registration items | 526 | `proposal_counts.state_registration_proposals` = plan `total_eligible` | owner-reported |

`528` and `526` are **different units**. `528` counts every field flagged
`registration_proposal_needed`. `526` counts the fields that then pass all six gates in
`build_state_registration_plan`: `RETAIN_SUPPORTED`, not manual-locked, valid Drive ID, confidence
HIGH/MEDIUM, independent provenance present, and no durable decision that already agrees. The
2-field gap is therefore a filter result, not a lost or duplicated record. **Which two fields and
which bucket is UNVERIFIED until the diagnostic runs on the owner export.**

`docs/rc2_counts_bridge.csv` records the definitions and the gate buckets. `tools/count_bridge.py`
recomputes the bridge from a `field_reconciliation.json` export and names every dropped field
(file ID, field, bucket). Its self-test proves all six buckets:

```
pass: eligible=2, one exclusion per bucket, residual=0, status=PASS
```

On the 8-track fixture the bridge reports 0 flagged fields, because the fixture has no live Sheet
snapshot. The owner numbers stay UNVERIFIED until the owner runs it on their export.

## 5. Regression and acceptance

Environment: Python 3.12.3, pytest 9.2.0, isolated venv per worktree. No system ffmpeg is needed by
this change; the new audio fixtures are built in-process (MPEG frames, WAV PCM, mutagen tags).

| Check | Command | Result |
|---|---|---|
| New focused tests | `.venv/bin/python -m pytest tests/test_v229_rc2_corrections.py -q` | **43 passed**, 0 failed |
| Full suite, shard 1 (58 modules) | `.venv/bin/python -m pytest -q <files 1,3,5,…>` | **840 passed** in 98.10 s |
| Full suite, shard 2 (58 modules) | `.venv/bin/python -m pytest -q <files 2,4,6,…>` | **797 passed** in 101.61 s |
| Full total | 116 test modules | **1637 passed, 0 failed, 0 skipped** |
| RC1 baseline | earlier session | 1594 passed; 1594 + 43 new = 1637, exact |
| 3-way fixture parity | `python3 parity_check.py` (session workspace) | stable / RC1 / RC2: 0 differences in `completion.json` and `library.json`, 8/8 identical CSV IDs |
| Mutation probe RC1 | `mutation_probe_rc2.py --repo rc1` (session workspace) | 3 mutating commands in both DB states |
| Mutation probe RC2 | `mutation_probe_rc2.py --repo rc2` (session workspace) | 0 of 18 mutated |
| Failing-first evidence | `repro_rc1.py --repo rc1` then `--repo rc2` (session workspace) | RC1 mutates and verifies placeholders; RC2 does neither |
| Owner Stage A script | fixture database, full run | 11/11 commands exit 0, snapshot byte-identical, `artist_rules` 0→0, `result=PASS` |

The reproduction, mutation and parity scripts above ran from the agent session workspace; the
candidate ships `tools/count_bridge.py` and `tools/stage_a_snapshot.py` for the owner path.

Safety contracts preserved: typed integer BPM writes, per-batch preconditions and journaling,
exact-ID scoping, Vault-only destinations and membership holds, planner parity, manual locks and
field trust, user subgenre overrides, optional acoustics, no low-confidence promotion. No schema,
queue or serialization change; no new provider; no UI change.

## 6. Owner handover — prepare, do not execute live

Stage A is **NOT RUN**. The owner must run it on the device. Script:
`docs/OWNER_STAGE_A_v2.2.9_RC2.sh` (pins code commit `7a82e57`, uses the SQLite backup API through
the pinned `tools/stage_a_snapshot.py`, so no `sqlite3` CLI is required).

```
# in Termux, after: pkg install git python
export MUSICVAULT_DB="$HOME/.config/musicvault/musicvault.db"   # if not the default
bash OWNER_STAGE_A_v2.2.9_RC2.sh
```

What it does:
1. Refuses to start if the database is missing, unreadable, or its `.lock` is held by a running job.
2. Clones the candidate branch into `$HOME/mv229_rc2_validation`, checks out the pinned SHA,
   builds its own venv.
3. Copies the database with the SQLite online backup API (never a bare WAL copy), runs
   `quick_check`/`integrity_check`, and records `tracks`, `artist_rules`, `artist_rules_audit`.
4. Binds an isolated config dir with no credentials and unsets every provider key.
5. Runs 11 read-only commands: `status`, `library-audit`, `completion-report`, `eligibility-compare`,
   `legacy-audit`, `legacy-review`, three `legacy-reconcile-preview` surfaces (including
   `metadata-corrections`), `ai-status`, `ai-verify`. Stops on the first non-zero exit.
6. Re-hashes the snapshot and compares the logical counts. PASS requires byte-identical output and
   unchanged `artist_rules`/`artist_rules_audit`.
7. Writes `stage_a_summary.txt`, `exit_codes.txt`, `console_<stamp>.log` and version/run-specific
   JSON/CSV exports to `/sdcard/Download/MusicVault/Exports/mv229_rc2_stage_a_<stamp>/`, with a
   timestamped folder so nothing is overwritten silently.

Send back: `stage_a_summary.txt`, `exit_codes.txt`, `console_<stamp>.log`,
`legacy_reconciliation_<stamp>/` (`audit_manifest.json`, `field_reconciliation.csv/json`,
`stratified_pilot_selection.json`), `completion_rc2.json`, `library_audit.json`,
`snapshot_before.sha256`.

Stage B (live Sheet/Drive) and Stage C (AI) are **NOT RUN** and not authorized. The RC1 read-only
eligibility audit and the small exact-ID BPM/move pilots remain the plan; subgenre stays optional;
no parent routing is blocked for absent subgenre or acoustics.

App: `app/local-v0.1.1` is not moved or deployed. No device timing was measured, so cold/warm
start and UI/CLI parity remain unverified. App figures must carry their snapshot definition before
they are compared with audit figures.

## 7. Gates

| Gate | State | Reason |
|---|---|---|
| Software regression (RC2) | **PASS** | 1637 passed, 0 failed; focused tests pass |
| Read-only integrity | **PASS** | 0 of 18 mutation runs changed the database |
| Stable parity | **PASS** | 3-way fixture parity, 0 differences |
| Count reconciliation | **UNVERIFIED** | owner exports unavailable; diagnostic ready, self-test PASS |
| Metadata trust (legacy) | **ADVISORY** | unchanged from RC1; 0 blind labels |
| AI metadata trust | **ADVISORY** | no live inference tested |
| Owner Stage A | **NOT RUN** | script tested on a fixture only; owner must execute |
| Stage B Sheet/Drive | **NOT RUN / HOLD** | separate owner approval |
| Stage C AI | **NOT RUN / HOLD** | separate owner approval |
| Stable release / tag / deploy / promotion | **HOLD** | RC2 is a candidate, version stays 2.2.8.1 |

## 8. Changed files

| File | Change |
|---|---|
| `musicvault/core/artist_rules.py` | `ephemeral_defaults` in-memory default rule |
| `musicvault/core/validation.py` | read-only artist rules in `plan_validation` |
| `musicvault/cli/v223.py` | read-only artist rules in `eligibility-compare` |
| `musicvault/cli/commands.py` | read-only artist rules in `resolve-preview` |
| `musicvault/core/matcher.py` | placeholder identity helpers |
| `musicvault/core/audio.py`, `core/acoustic.py` | reject placeholder identity in tag extraction |
| `musicvault/core/hydrator.py` | no placeholder/filename promotion to verified embedded |
| `tools/stage_a_snapshot.py` | portable SQLite backup/check/count helper for the owner path |
| `tests/test_v229_rc2_corrections.py` | 43 focused tests |
| `docs/OWNER_STAGE_A_v2.2.9_RC2.sh`, `docs/rc2_counts_bridge.csv`, `docs/rc2_regression_evidence.json` | handover |

## 9. Next action

1. Owner runs `bash OWNER_STAGE_A_v2.2.9_RC2.sh` on the device and sends the artifacts in §6.
2. Owner runs the bridge with the Stage A venv (it imports the `musicvault` package):

   ```
   "$HOME/mv229_rc2_validation/.venv/bin/python" \
     "$HOME/mv229_rc2_validation/tools/count_bridge.py" \
     --field-reconciliation <export>/field_reconciliation.json \
     --manifest <export>/audit_manifest.json \
     --out-json <export>/count_bridge.json
   ```

   Send `count_bridge.json` and `count_bridge_dropped.csv` so the 2-field gap is named.
3. Decide the replacement of the placeholder-tag `verified_embedded` rows after a read-only audit
   (no migration in this candidate).
