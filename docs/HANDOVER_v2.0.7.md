# MusicVault v2.0.7 — Production Pilot Readiness Handover

Branch: `freebuff/v2064-dev` (no reset, no force push, no production mutation in this cycle).

## 1. Status

| Area | Implementation | Tests | Live verification |
| --- | --- | --- | --- |
| Acoustic reliability + mode ambiguity | Done | Synthetic DSP: pass | **NOT RUN** (no real audio here) |
| Analyzer provenance / stale evidence | Done | Fixture DB: pass | **NOT RUN** (no production DB here) |
| Sheets bounded pilot (10–25 rows) | Done | Mocked Sheets: pass | **NOT RUN** (no writes authorized) |
| Drive move plan + execution + rollback | Done (new module) | Mocked Drive: pass | **NOT RUN** (no moves authorized) |
| Offline replay accounting | Existing, extended | Existing suite: pass | **NOT RUN** (snapshot not reachable) |

This release is **implementation- and test-ready**. It is **not** production-verified: the real
library snapshot, real audio and Google credentials are not available to this environment, and the
development brief explicitly withholds authorization for live writes and moves.

## 2. What was implemented and why

### 2.1 Acoustic: noise-degraded reliability (regression close)

`musicvault/core/acoustic.py`

* Triad pitch-class presence is now "strictly above the mean" (`_TRIAD_COMPLETE_MIN_RELATIVE = 0.0`)
  instead of a large relative threshold. Measured context: a noise-degraded A-minor third sits at
  +0.005 / +0.051 of peak across noise levels 0.05–0.10, while a power chord's absent third measures
  −0.34 of peak. The old threshold rejected the first and the new rule still rejects the second.
* Consequence: previously *correct but LOW* noise-degraded keys reach at least MEDIUM, as required.
  Clean triads still reach HIGH; extended chords and power chords still return LOW.
* No accepted metadata is forced from an extended chord, and a chord is never treated as the key of
  an entire track by itself (existing harmonic-form checks unchanged).

### 2.2 Acoustic: relative major/minor mode ambiguity

* A relative pair (same Camelot number) is capped at MEDIUM with
  `_MODE_AMBIGUOUS_MARKER = "relative major/minor mode ambiguous"` plus
  `(... ; key position proposed for review, mode unconfirmed)`.
* New `AcousticAnalysisResult.key_mode_ambiguous` (exported in `to_dict()` and
  `to_candidate().source_metadata`), so downstream review queues can see it.
* Disagreements with *different* Camelot numbers remain LOW.

### 2.3 Acoustic: versioned evidence and stale blocking

* `ACOUSTIC_ANALYZER_VERSION = "2.0.7"`; version is stamped into every candidate's
  `source_metadata["analyzer_version"]`.
* `sheets_sync._acoustic_evidence_is_current()` — a `local_acoustic` candidate is live-writable only
  when its analyzer version equals the current one. Older/missing versions are excluded from the
  Tracks write preview and counted in `summary.stale_acoustic_candidates_skipped`. Catalogue
  (MusicBrainz/Discogs/HDRR) candidates are unaffected, and no manually reviewed value is touched.
* `library_report` (`coverage.py`) now emits `acoustic_evidence_stale` in `states`, in `detail`
  (with `acoustic_analyzer_version`) and in `double_check_flags` as `acoustic_evidence_stale`.

### 2.4 New read-only `acoustic-audit`

`musicvault/core/acoustic_audit.py` + `musicvault acoustic-audit`

Reports: stored analyses by analyzer version / status / key confidence / BPM confidence, stale
analysis count, unresolved-fold samples, acoustic candidates by version, stale candidates blocked
from live writes, files needing targeted reanalysis and the batch count (25 per batch). No network,
no writes. It states explicitly that stored rows cannot be re-scored offline because chroma/onset
envelopes are not persisted — only re-analysis can re-derive mode/fold decisions.

### 2.5 Sheets: bounded, idempotent, verified pilot

`musicvault/core/sheets_sync.py`

* `PILOT_MAX_ROW_UPDATES = 25`; `build_tracks_write_preview(..., max_row_updates=25)` and
  `execute_approved_tracks_writes(..., max_row_updates=25)`, CLI `--max-row-updates`.
* Preview plans at most the limit; the rest is reported as `rows_deferred_by_limit` +
  `truncated_by_limit` + `deferred_row_nums`, so a later batch is a separate approved plan. The
  existing `preview_sha256` is computed over the *planned* rows only.
* Execution refuses an approved preview wider than the limit (`limit is N`), instead of writing part
  of it.
* Idempotency: durable `sheets_apply_<sha[:16]>` marker. A repeat invocation returns
  `already_applied_verified` / `already_applied_verification_mismatch` / `already_applied` and writes
  nothing.
* Before/after verification: written cells are read back and compared. Status is
  `applied_verified`, `applied_verification_mismatch` (with `mismatched_cells`, never auto-retried) or
  `applied` when the service cannot return single-cell reads. Nothing is re-written to "fix" a
  mismatch.
* Unchanged safeguards still apply: exact SHA, payload recomputation, per-row Drive-ID and
  before-value drift checks, pre-write backup, rollback manifests, protected manual/formula values.

### 2.6 Drive: the missing move execution workflow

`musicvault/core/drive_moves.py` (new) + `musicvault/services/drive.py`

* `build_move_plan(db, config, drive, source_folder_id=..., vault_folder_id=..., max_items=10,
  allowlist_folder_ids=None)` produces an immutable plan with `plan_sha256`, `move_authorized=False`,
  `executable=False`.
* Eligibility: stable Drive file ID, expected source parent, an unambiguous existing destination
  folder inside the Vault, corroborated destination-level genre evidence, ISRC/duration-supported
  identity, no conflict, no stale route. Single-source MEDIUM HDRR is a hold
  (`provisional_requires_track_review`), never an item. Already-correct files are auditable no-ops.
  Missing/duplicate/ambiguous folder IDs, unexpected parents, non-audio and scope escapes are holds.
* `execute_move_plan(config, db, drive, plan, confirm_sha256, max_items=10, journal_path=None)`
  revalidates digest, configuration scope, item count (≤ min(max_items, 10)), uniqueness, identity,
  current parents, destination existence, and trashed state immediately before each mutation. It
  never renames, copies, trashes, deletes or creates folders. Ambiguous transport outcomes are
  re-inspected and recorded (`unknown_needs_reconcile`) rather than retried blindly.
* Durable journal (`drive_move_<sha12>`) with per-file states: `planned`, `attempted`, `moved`,
  `already_correct`, `held`, `conflict`, `failed`, `unknown_needs_reconcile`, `held_systemic_error`.
  Resume is idempotent; systemic auth/permission errors stop the run.
* `build_rollback_plan(db, journal_id)` / `rollback_move_plan(...)` — a separate digest-bound plan
  using recorded original parents, refusing files whose current state no longer matches (never
  undoes unrelated user changes, never deletes audio).

### 2.7 CLI surface (verified against `--help`)

```
musicvault acoustic-audit [--sample-limit N] [--export-json PATH]
musicvault move-plan     [--max-items N] [--allow-folder-id ID ...] [--export-json PATH] [--verbose]
musicvault move-execute  --plan PATH --confirm-sha256 SHA [--max-items N] [--journal PATH]
musicvault move-rollback --manifest JOURNAL_ID [--export-json PATH]
musicvault move-rollback --plan PATH --confirm-sha256 SHA
musicvault sheets-sync   [--max-row-updates N] [--approved-preview PATH] [--confirm-sha256 SHA]
```

Defaults: plan/execute limit 10, Sheets row limit 25, everything read-only unless the exact approved
artifact and digest are supplied. Sheets approval never authorizes Drive moves, and vice versa.

## 3. Preserved state and reanalysis scope

* No database reset, no schema bump, no cache invalidation, no scan, no re-download.
* Existing analyses remain readable; `acoustic_analyses` and `rollback_manifests` are additive
  tables that already existed.
* Evidence that is in scope for targeted reanalysis: (a) acoustic candidates with a missing or older
  `analyzer_version`, (b) stored analyses with `bpm_reason` containing `fold unresolved`. Both sets
  are listed by `acoustic-audit`. Nothing is re-analysed automatically; the pilot uses explicit,
  file-scoped batches (see 5.2).
* Verified catalogue data and manually reviewed fields are never overwritten because acoustic
  evidence is stale.

## 4. Test evidence (what actually ran)

Command (unchanged from the previous cycle, isolated HOME):

```bash
TMP_CI_HOME=$(mktemp -d)
HOME=$TMP_CI_HOME MUSICVAULT_CONFIG_DIR=$TMP_CI_HOME/.config/musicvault \
  PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest tests/ -q -p no:cacheprovider
```

| Module | Tests | Nature |
| --- | --- | --- |
| `tests/test_v207_acoustic_and_stale_evidence.py` | 10 | Synthetic DSP fixtures + fixture SQLite DB |
| `tests/test_v207_sheets_pilot.py` | 10 | In-memory Sheets fake; no network |
| `tests/test_v207_cli_wiring.py` | 8 | CLI parser + fake Drive API |
| `tests/test_v207_drive_moves.py` | 25 | Fake Drive API (built earlier in this cycle) |
| Rest of the suite | pre-existing | Existing mocked/fixture coverage |

The whole suite is green (see section 9 for the exact count of the final run). **Real audio was not
available**, so no accuracy, precision, octave-error or abstention figure is claimed; the synthetic
results are guard-behaviour evidence only.

CLI help for every new/changed command was executed and matches section 2.7.

## 5. Termux runbook (copy-paste; flags verified against this build)

### A. Back up, update, verify

```bash
cd ~/Music-Organiser-Google-Drive-
git status --short && git branch --show-current && git log -1 --oneline
musicvault backup --label pre207          # verified timestamped SQLite backup
sha256sum ~/.config/musicvault/musicvault.db | tee ~/prod_db.sha256

git fetch origin
git checkout freebuff/v2064-dev
git pull --ff-only origin freebuff/v2064-dev
python3 -m pip install -e . --upgrade        # or your existing install step
musicvault --version                          # expect 2.0.7
musicvault acoustic-audit --help
```

### B. Isolated replay, audit and bounded real-audio check (no writes, no moves)

```bash
mkdir -p ~/mv_isolated
cp ~/.config/musicvault/.env        ~/mv_isolated/.env
cp ~/.config/musicvault/token.json  ~/mv_isolated/token.json 2>/dev/null || true
chmod 600 ~/mv_isolated/.env ~/mv_isolated/token.json 2>/dev/null || true
python3 - <<'PY'
import os, sqlite3
src = os.path.expanduser("~/.config/musicvault/musicvault.db")
dst = os.path.expanduser("~/mv_isolated/musicvault.db")
with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as s, sqlite3.connect(dst) as d:
    s.backup(d)
with sqlite3.connect(dst) as c:
    print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0])
PY

export MUSICVAULT_CONFIG_DIR=$HOME/mv_isolated
musicvault status
musicvault replay-research --offline --scope all \
  --export-json ~/mv_isolated/replay_before.json \
  --export-csv  ~/mv_isolated/field_before_after.csv
musicvault acoustic-audit --export-json ~/mv_isolated/acoustic_audit.json
```

`replay-research` without `--apply` mutates nothing and the offline guard enforces 0 HTTP calls.
`--apply` (only on the clone) is:

```bash
musicvault replay-research --offline --scope all --apply --create-backup --batch-size 100
```

Bounded real-audio validation (20–30 tracks: euphoric hardstyle, rawstyle, happy hardcore,
uptempo/Frenchcore plus a small non-hardstyle control; include halftime-prone kicks, breakdowns,
extended harmonies and older/slower material). Run in file-scoped batches so the download budget is
explicit:

```bash
# pick the file IDs from acoustic_audit.json (stale/current) or the audit CSV first
musicvault analyze-acoustic --file-id FILE_ID_1 --file-id FILE_ID_2 \
  --reanalyze-outdated --limit 10 --max-mib 64 --max-file-mib 10 \
  --export-json ~/mv_isolated/acoustic_batch1.json
musicvault acoustic-audit --export-json ~/mv_isolated/acoustic_audit_after.json
```

For each track compare against a user-reviewed reference (trusted Rekordbox result plus independent
listening/catalogue evidence). Record: exact key match, relative-key-only match, integer BPM error,
octave errors, abstentions, incorrect MEDIUM/HIGH acceptances, sample size. If Rekordbox data is not
available for a track, mark it unverified instead of assuming it is ground truth.

### C. Sheets pilot (10–25 reviewed tracks) — generate, do not execute here

```bash
export MUSICVAULT_CONFIG_DIR=$HOME/mv_isolated
musicvault sheets-sync --max-row-updates 25 \
  --export-json ~/mv_isolated/sheet_write_preview.json \
  --export-csv  ~/mv_isolated/sheet_write_changes.csv

python3 - <<'PY'
import json, os
p = json.load(open(os.path.expanduser("~/mv_isolated/sheet_write_preview.json")))
print("sha256:", p["preview_sha256"])
print("eligible:", p["summary"]["eligible_row_updates"], "planned:", p["summary"]["planned_row_updates"])
print("deferred:", p["summary"]["rows_deferred_by_limit"], p["deferred_row_nums"])
print("stale acoustic skipped:", p["summary"].get("stale_acoustic_candidates_skipped"))
for item in p["proposed_row_updates"]:
    for c in item["field_changes"]:
        print(item["row_num"], item["file_id"], c["field"], repr(c["before"]), "->", repr(c["after"]), c["confidence"])
PY
```

Review the printed diffs and the CSV. Then, **separately authorized**, execute exactly that artifact:

```bash
musicvault sheets-sync --apply-tracks \
  --approved-preview ~/mv_isolated/sheet_write_preview.json \
  --confirm-sha256 <preview_sha256> \
  --max-row-updates 25
```

The run prints `status` (`applied_verified` / `applied_verification_mismatch` / `applied`), the
manifest ID, and the verification counts. Do not re-run to "fix" a mismatch: inspect
`verification.mismatched_cells` in the backup/manifest first. Rollback, if needed:

```bash
musicvault sheets-sync --rollback-manifest sheets_tracks_<timestamp>
```

### D. Drive pilot (5–10 strongly evidenced tracks) — generate, do not execute here

```bash
musicvault move-plan --max-items 10 --export-json ~/mv_isolated/move_plan.json --verbose

python3 - <<'PY'
import json, os
p = json.load(open(os.path.expanduser("~/mv_isolated/move_plan.json")))
print("sha256:", p["plan_sha256"], "authorized:", p["move_authorized"], "executable:", p["executable"])
print("counts:", p["counts"])
for i in p["items"]:
    print(i["file_id"], i["name"], i["source_parent_id"], "->", i["destination_parent_id"], i["evidence"])
for h in p["holds"]:
    print("HOLD", h["file_id"], h["reason"])
PY
```

Approve only items you have reviewed (evidence, source parent, destination folder ID). Then,
**separately authorized**:

```bash
musicvault move-execute --plan ~/mv_isolated/move_plan.json \
  --confirm-sha256 <plan_sha256> --max-items 10 --journal ~/mv_isolated/move_journal.json
```

Check the journaled per-file states (`moved`, `already_correct`, `conflict`, `failed`,
`unknown_needs_reconcile`). Rollback is a separate review:

```bash
musicvault move-rollback --manifest drive_move_<sha12> --export-json ~/mv_isolated/move_rollback.json
# review, then:
musicvault move-rollback --plan ~/mv_isolated/move_rollback.json --confirm-sha256 <rollback_sha256>
```

### E. After verified pilot results only

Use the same two commands with larger, still explicit batches (`--max-row-updates 50` … `100`,
`move-plan --max-items 10` per plan for Drive). For each batch: regenerate the preview, confirm the
digest changed, review, execute, verify. Hold conflicts and low-confidence tracks for human review;
do not block clean tracks behind them. Sheets and Drive are not atomic together — after moves, the
verified file locations and the sheet state are reconciled on the next preview, and partial states
remain recoverable from the journals.

### F. Prove production was untouched

```bash
sha256sum -c ~/prod_db.sha256       # must report OK (clone work happened elsewhere)
rm -rf ~/mv_isolated
```

## 6. Production gate table

| Gate | Readiness | State |
| --- | --- | --- |
| Read-only offline replay | Implemented, suite pass | Local run required |
| Acoustic reliability on real audio | Implemented, synthetic pass | **NOT RUN / NO-GO** until the 20–30 track check is reported |
| Sheets pilot readiness (bounded preview) | Implemented, mocked pass | Generate + review locally |
| Move execution readiness | Implemented, mocked pass | Generate + review locally |
| Live Sheets verification | Not executed (no authorization) | **NO-GO** |
| Live Drive verification | Not executed (no authorization) | **NO-GO** |
| Full rollout | Not attempted | **NO-GO** until both pilots verify |

## 7. Blockers / limitations

1. No production DB snapshot, no real audio and no Google credentials in the development
   environment: every live gate is NOT RUN.
2. Stored acoustic rows cannot be re-scored offline (chroma is not persisted); the only correct path
   is file-scoped `analyze-acoustic --reanalyze-outdated`.
3. Accuracy figures for real audio remain uncalibrated in this release; acoustic output stays
   review-gated for the pilot until the bounded check is reported.
4. Sheets read-back verification is `unavailable` for any client that cannot return single-cell
   reads; the write still happens and the status says so.
5. Sheets and Drive execution are independent atomic units; there is no cross-system transaction.

## 8. Files changed

* `musicvault/core/acoustic.py` — version 2.0.7, presence rule, mode-ambiguity marker, provenance.
* `musicvault/core/acoustic_audit.py` — new read-only audit.
* `musicvault/core/sheets_sync.py` — pilot row bound, stale-acoustic exclusion, apply marker,
  read-back verification, `already_applied*` statuses.
* `musicvault/core/drive_moves.py` — new plan/execute/rollback (created earlier in this cycle).
* `musicvault/services/drive.py` — real `move_file` behind `allow_live_writes`, `list_audio_children`.
* `musicvault/core/coverage.py` — `acoustic_evidence_stale` state/detail/flag + CSV columns.
* `musicvault/cli/commands.py` — `run_acoustic_audit`, `run_move_plan`, `run_move_execute`,
  `run_move_rollback`, `max_row_updates` plumbing.
* `musicvault/__main__.py` — new subcommands and `--max-row-updates`; `__version__ = 2.0.7`.
* Tests: `tests/test_v207_acoustic_and_stale_evidence.py`, `tests/test_v207_sheets_pilot.py`,
  `tests/test_v207_cli_wiring.py`, `tests/test_v207_drive_moves.py`; version assertions updated.
* Docs: this file, `CHANGELOG.md`.

Backward compatibility: no schema migration, no removed CLI flags, no changed preview JSON keys
except additive fields. `sheets-sync` still defaults to a read-only preview; `move-*` are new.
