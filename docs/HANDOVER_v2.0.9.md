# MusicVault v2.0.9 — full-library independent validation

Version: **2.0.9** (minor: new command, additive tables, additive exports)
Branch: `freebuff/v2080-progress` (continues the v2.0.8 commit `956621f`; the v2.0.9 commit is this
branch's tip, `git log -1`). No reset, no force push, `main` untouched.
Base: v2.0.8 (`956621f`) → v2.0.7.1 (`438ccad`).
Tests: **349 passed, 0 failed** (`PATH="$HOME/.local/bin:$PATH" python -m pytest -q`, ~92 s), of
which 10 are new in `tests/test_v209_full_library_validation.py`.

Everything in this cycle is fixture-tested offline. **No production database, Google Sheet cell,
Drive file or audio object was read, written or moved**, no live provider request was made and no
full-library run has been performed. The pilot output below comes from an isolated fixture database
with fake stage runners — it is a policy demonstration, not live validation.

---

## 1. What the problem was

v2.0.8 could explain research over the **live source** cohort, but it had no way to answer "has
MusicVault itself validated this track?" for the whole inventory. A Vault track that was tagged by
hand, imported from a spreadsheet, or organised in an earlier cycle had complete-looking tags and a
destination folder, and nothing distinguished that from engine evidence. That is why inventory
counts (2,295 unique file IDs) and "researched" counts (902 live source records) could not be read as
library readiness.

v2.0.9 adds the missing validation layer **on top of** the existing stages. It does not add a second
classifier and does not treat location, folder name, sheet cell or embedded tag as corroboration.

## 2. What was added

| Area | Change |
|---|---|
| `musicvault/core/validation.py` (new) | Pure policy: location/scope classification, per-stage state from persisted evidence (`hydration_state`, `research_state`, `acoustic_state`), verdicts, field provenance, plan builder, bounded executor, export rows. |
| `musicvault validate` (new command) | `--scope library\|source\|vault`, `--limit`, `--dry-run`, `--max-mib`, `--max-file-mib`, `--resume`, `--quiet`, `--verbose`, `--export-json`, `--export-csv`. |
| `musicvault research-status --scope library` | Whole-library validation counters, pending stages, evidence origin, held reasons, review samples. Default (`source`) output is unchanged apart from the schema tag. |
| `db.py` | Additive `validation_runs` / `validation_work` tables plus `start_validation_run`, `save_validation_work`, `finish_validation_run`, `get_validation_run`, `get_validation_work`. |
| `commands.py` | `run_validate`, library diagnostics section, `_core_fields_readiness` now delegates to the one shared acceptance rule. |
| Reports | Validation JSON (`schema: v2.0.9_full_library_validation`) and a formula-safe CSV (`VALIDATION_CSV_FIELDS`). Research CSV/JSON columns are unchanged. |

### Stage planning (only missing or insufficient work)

For each track, in order:

1. **identity** — `artist` + `title` present. If absent and never inspected, the track is `pending`
   on **hydration**; if inspection already happened and found nothing, it is `held` with
   `missing_identity_after_*` rather than retried forever.
2. **research** — terminal `success`/`partial`/`no_match` **with at least one consumed attempt** at
   the current file version counts as evidence. A status with zero engine attempts is
   `no_engine_attempt` and is re-queued. Version change re-queues.
3. **acoustic** — only when research is terminal but BPM/key are still missing, retained,
   provisional or conflicting, and no current-version analysis exists. Already-corroborated tracks
   are never re-analysed.
4. **verdict** — `verified` only when genre, subgenre, key and BPM are all resolved with HIGH/MEDIUM
   confidence at the current version and no conflict exists. `review_partial` keeps usable but
   incomplete evidence; `held_review` is terminal (`no_match`, retry cap, provider block, conflict,
   insufficient evidence); `pending` means one runnable stage remains; `excluded` covers quarantine,
   stale audio, unmapped IDs and unauthorized-root membership.

### Guarantees

- Same identity, provider order, thresholds, taxonomy, acoustic analyzer and confidence gates for
  both roots — the stages are the existing implementations, called with the selected tracks.
- No new provider or paid API, no extra network call for planning (`--dry-run` is 0 calls, 0 writes),
  no full-library rehydration and no reset of attempts, deferrals, candidates or statuses.
- No move eligibility change: `validate` never writes to Sheets and never moves, renames or deletes
  anything. Unchanged placement stays; wrong placement is only ever a later `preview`/`move-plan`
  proposal. `proposed_destination` is intentionally empty in validation exports.

## 3. Reconciliation

Buckets are keyed by stable Drive file ID and are mutually exclusive:

- **Location** (independent of exclusion): `source_only`, `destination_only`, `both`, `unmapped`,
  `stale_root`. Sum = stored records.
- **Scope**: `included`, `excluded_quarantined`, `excluded_stale`, `excluded_unmapped`,
  `excluded_stale_root`. Sum = stored records.
- **Verdict**: `verified`, `review_partial`, `held_review`, `pending`, `excluded`. Sum = records in
  the selected scope (library scope includes unknown/stale-root IDs so nothing disappears).

The verified report previous run figures remain a snapshot, not constants: 905 source memberships
(902 live + 3 quarantined), 1,390 destination memberships, 2,295 unique IDs with zero overlap. The
new command recomputes all of this from the live database.

## 4. Mixed-root fixture pilot (actual output, fake stage runners)

Scope `library`, six fixture records: previously validated source record, manually populated Vault
record, research-complete but missing BPM/key, conflicting subgenres, quarantined record, and one
record that is a member of **both** roots.

```
  Inventory:   stored_records=6 | unique_library_file_ids=6 = source 5 + destination 2 - overlap 1
  Location:    source_only=4 | destination_only=1 | both=1 | unmapped=0 | stale_root=0
  Scope:       included=5 | excluded_quarantined=1 | excluded_stale=0 | excluded_unmapped=0 | excluded_stale_root=0
  Validation:  verified=2 | review_partial=0 | held_review=1 | pending=2 | excluded=1
  Pending:     hydration=0 | research=1 | acoustic=1
  Held/review: conflict:subgenre=1
  Evidence:    engine_supported=4 | no_engine_evidence=2
  Batch:       selected=2 of pending_total=2 (limit=10)
  Planned batch (read-only plan; no stage was executed, nothing was written):
  [plan] Headhunterz - Dragonborn.flac -> pending:research (destination_only)
    - Unknown - Unknown - Unknown - Unknown
  [plan] Sound Rush - Take Me.flac -> pending:acoustic (source_only)
    - Hardstyle - Euphoric - Unknown - Unknown
```

The manually populated Vault record (`embedded genre=Hardstyle, bpm=150, key=8A`) reports **Unknown**
for all four fields before validation: its own values are not evidence. After the bounded fixture run:

```
  Stage hydration skipped (no_track_needs_stage)
  Stage research  selected=1 attempted=1, attempts_consumed=1, matched_verified=1
  Stage acoustic  selected=1 attempted=1, promoted=1, bytes=0
  [1/2] Headhunterz - Dragonborn.flac -> verified (destination_only)
    - Hardstyle - Euphoric - 8A - 150
  [2/2] Sound Rush - Take Me.flac -> verified (source_only)
    - Hardstyle - Euphoric - 8A - 150

  "verdicts": {"verified": 4, "review_partial": 0, "held_review": 1, "pending": 0, "excluded": 1},
  "pending_stages": {"hydration": 0, "research": 0, "acoustic": 0},
  "reconciles": true
```

`pilot_manual` provenance after validation: `engine_recording_supported` for all four fields.
`pilot_conflict` stays `held_review` (`conflict:subgenre`), `pilot_quarantine` stays `excluded`.

## 5. Migration, backup and rollback

- **No schema-version bump** (stays `SCHEMA_VERSION = 3`). `validation_runs` and `validation_work` are
  created with `CREATE TABLE IF NOT EXISTS` on first execution of `validate` (and by the normal
  additive-extension path). `--dry-run` and plan building never create tables; `research-status`
  still runs the pre-existing additive-extension path that every read-only diagnostic has used since
  v2.0.8.
- **Code-only rollback is safe**: an older build sees schema 3, ignores the two new tables and all
  existing evidence, so it keeps working. This is verified by a test that drops the tables, plans
  (no creation), executes (idempotent creation) and asserts the schema version is unchanged.
- **Backup before updating** (`musicvault backup --label pre-v209`). If a database rollback becomes
  necessary, export the new validation progress first
  (`musicvault validate --dry-run --export-json ...` records current verdicts; accepted provider
  evidence and acoustic rows live in the existing tables) so new valid progress is not silently
  discarded, then restore. Do not auto-restore `MusicVault_Run03_20261203_070026.tar.gz`: it is a
  historical checkpoint, not a database to import.

## 6. Verified CLI surface

`musicvault validate --help` (verified in this build):

```
--scope {library,source,vault}   default library
--limit LIMIT                    default 10; 0 = every pending track
--dry-run                        plan only: 0 network calls, 0 writes
--max-mib MAX_MIB                shared hydration/acoustic budget (default 32)
--max-file-mib MAX_FILE_MIB      per-track ranged cap (default 2)
--resume                         continue the latest interrupted run for this scope
--verbose / --quiet
--export-json / --export-csv
```

`musicvault research-status --help` adds `--scope {source,library}` (default source).
`musicvault preflight --remote --export-json ...` and `musicvault backup --label ...` are unchanged.

## 7. Termux update sequence (`/root/Music-Organiser-Google-Drive-`)

The branch below is **not published yet** (see §8). Termux cannot fetch it until it is pushed.

```bash
cd /root/Music-Organiser-Google-Drive-
source .venv/bin/activate

# 1. No scan/research/validate running
pgrep -af "musicvault" || true
git status --short                 # must be clean; commit or stash your own edits first
musicvault backup --label pre-v209

# 2. Update (only after the branch is published)
git fetch origin
git switch freebuff/v2080-progress      # fails if the remote branch is unpublished
git pull --ff-only origin freebuff/v2080-progress
python -m pip install -e .
musicvault --version                    # must print 2.0.9

# 3. Read-only preflight and plan (no writes, no provider calls)
musicvault preflight --remote --export-json /sdcard/Download/preflight_v209.json
musicvault research-status --scope library --export-json /sdcard/Download/validation_plan_v209.json
musicvault validate --dry-run --scope library --export-json /sdcard/Download/validate_dryrun_v209.json

# 4. Bounded mixed-root smoke (10 tracks; real Drive reads, real providers, local evidence only)
musicvault validate --scope library --limit 10 --export-json /sdcard/Download/validate_smoke_v209.json --export-csv /sdcard/Download/validate_smoke_v209.csv

# 5. Continue later; resumable and idempotent
musicvault validate --scope library --limit 50 --export-json /sdcard/Download/validate_run02_v209.json
musicvault validate --scope library --limit 50 --resume --export-json /sdcard/Download/validate_run02b_v209.json
```

If `/sdcard` is not mounted in proot, write exports to `/root/.config/musicvault/reports/` and copy
them out. Re-running is safe: completed stages are not repeated, deferred positions are not attempts,
and no track is re-queued just because it is a Vault member.

## 8. Publication

Prepared as a clean commit on `freebuff/v2080-progress`. It is **not pushed**: publishing needs your
explicit authorization. The exact command when you approve it:

```bash
git push origin freebuff/v2080-progress
```

Then the Termux `git fetch` above will see the branch. `main` is not merged or pushed.

## 9. Known blockers and limits

- Production MusicBrainz `503` cause is still unproven (shared IP, other clients and multi-request
  tracks all remain possible); SonoVault `400` reason remains unknown, though the v2.0.8
  classification fix means it no longer fabricates a cooldown.
- HDRR/AudioMeta/Discogs zero-call causes can only be confirmed from production
  `research-status`; nothing here enables a new provider.
- `verified` is a metadata-evidence verdict, not a guarantee that a later Sheets write will be
  accepted; sheet safety and move authorization remain their own gates.
- Wrong placement is **not** corrected by `validate`; use the existing read-only preview/move-plan
  workflow (proposal + evidence + confidence, never an automatic move).
- A bounded pass validates only its selected tracks. Library completion has to be demonstrated by
  repeated controlled runs — no fixture test here is live validation.
