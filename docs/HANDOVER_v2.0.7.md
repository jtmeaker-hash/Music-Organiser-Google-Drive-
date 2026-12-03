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
| Sheets apply/rollback lifecycle (patch) | Done | Mocked Sheets: pass | **NOT RUN** (no writes authorized) |
| Read-only preflight + pilot reconciliation (patch) | Done | Fixture DB + mocked clients: pass | **NOT RUN** (no production DB/credentials here) |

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
                         [--rollback-manifest ID] [--accept-manual-edit-overwrite]
musicvault preflight     [--pilot-dir PATH] [--sample-limit N] [--remote] [--export-json PATH]
musicvault reconcile-pilot [--sheets-manifest ID] [--drive-journal ID]
                           [--export-json PATH] [--export-csv PATH]
```

Defaults: plan/execute limit 10, Sheets row limit 25, everything read-only unless the exact approved
artifact and digest are supplied. Sheets approval never authorizes Drive moves, and vice versa.

### 2.8 Sheets apply/rollback lifecycle (safety patch on 2.0.7)

`musicvault/core/sheets_sync.py`

The v2.0.7 apply marker was keyed only on the content digest, so this sequence was possible:
apply → verified rollback → apply again → `already_applied`, with no way to legitimately re-apply.
The marker is now a durable lifecycle keyed on the same content digest, while each generated preview
carries its own `approval_id` (execution identity) that is deliberately excluded from the digest.

| Durable state | Meaning |
| --- | --- |
| *(no marker)* | never attempted |
| `in_progress` | intent recorded before the remote mutation; outcome uncertain until reconciled |
| `applied` | mutation returned; `verification.status` is `verified`, `mismatch` or `unavailable` |
| `rollback_in_progress` | restore request issued; re-running rollback reclassifies from live cells |
| `rolled_back` | restore verified; a *fresh* approval may apply identical content again |
| `rolled_back_unverified` | restored but read-back failed; blocks re-apply until verified manually |
| `rollback_partial` | read-back differs from the pre-write values; blocks re-apply |
| `rollback_failed` | restore request failed; retry the rollback, then re-apply |

Rules now enforced:

* Repeating a standing, verified apply with the **same** approval is a no-op (`already_applied_verified`).
* The same content digest under a **different** approval is refused while the apply stands: a regenerated
  preview cannot duplicate it.
* The **original approval** cannot be replayed after rollback (`already applied and rolled back`).
* A **fresh** preview (new `approval_id`) may apply identical content after a verified rollback.
* A crash after the remote write is reconciled by reading the target cells: all approved values →
  `applied_verified_recovered`; all pre-write values → the write is retried safely; a mix → only the
  missing cells are resumed (`applied_verified_recovered_partial`); any other value → fail closed and
  require review. Intent is journalled before the mutation, so nothing is replayed blindly.
* Rollback never overwrites an intervening manual edit unless `--accept-manual-edit-overwrite` is given
  after review; unreadable pre-rollback state fails closed (nothing is written).
* Historical markers and a bounded transition history are retained; the marker is never deleted.
* Process-level protection is unchanged: the CLI holds the database lock for the whole command, so two
  invocations cannot interleave.

Limitation to know before approving: Tracks review-provenance cells contain a `reviewed_utc`
timestamp, so **regenerating** a preview of unchanged inputs normally produces a different digest (and
a different approval). The optimistic per-cell drift check, not only the digest, is what prevents a
duplicate write in that case.

### 2.9 Read-only production pilot preflight

`musicvault/core/preflight.py` + `musicvault preflight`

Local checks (no network, no write): config directory and DB paths, file size, `PRAGMA quick_check`,
database lock file, `.env`/token/client-secrets presence (never contents), free storage, recent scan
runs and whether one is `in_progress`, inventory counts and distinct file IDs by scope, hydration and
research status counts, unresolved conflicts, stale acoustic evidence and unresolved folds, existing
backups, and every Sheets apply marker / Drive journal by state.

Remote checks are opt-in (`--remote`) and read-only: source/Vault folder reachability, the Tracks
preview counts (up to 25 rows) and the Drive move plan (up to 10 items), including holds and reasons.
The report clearly names the configured `SHEET_ID`, `SOURCE_FOLDER_ID` and `VAULT_FOLDER_ID`, because
an isolated database does **not** isolate Google resources. It always states
`mutations_performed: false` and `live_writes_enabled: false`.

Sections that could not be inspected are reported as `not_checked` with a reason; they are never
rendered as zero. `verdict.blocking_issues`, `warnings` and `not_checked` are explicit.

Durability: apply markers and Drive journals live in `rollback_manifests` inside one database, plus
optional journal file copies. `preflight --pilot-dir PATH` compares an isolated pilot database's marker
ids with the current database and lists ids missing here. Moving pilot results back is a reviewed row
import (see 5.C2); never copy the whole isolated database over production.

Bypass resistance if a pilot's markers never reach production: a duplicate sheet write still fails the
per-cell drift check because the recorded pre-write values no longer match, and an already-moved Drive
file no longer appears in the source folder listing, so it cannot be planned a second time. The
remaining risk is reporting/audit visibility, not a duplicate mutation.

### 2.10 Pilot reconciliation

`musicvault/core/pilot_reconcile.py` + `musicvault reconcile-pilot`

Sheets and Drive are not a shared transaction, so the pilot can end in a mixed state. This read-only
command merges one Sheets write manifest (and its apply marker) with one Drive move journal into one
row per file:

```
file_id | sheets_state | drive_state | organised | next_action
```

`organised` is true only when the sheet write is `applied_verified` **and** the drive state is `moved`
or `already_correct`. Mixed cases get deterministic next actions (`await_sheets_write`,
`await_drive_move`, `verify_or_repair_sheets`, `inspect_drive_state`,
`review_drive_failure_and_replan`, `sheets_rolled_back`). Nothing is retried, moved or compensated.
A move that succeeded but whose journal write failed remains `in_progress`/unknown and is reported
for inspection instead of being labelled organised.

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
* Apply markers and Drive move journals are rows in the existing `rollback_manifests` table. They are
  retained in place (never deleted, never bulk-rewritten) and now carry an explicit lifecycle state,
  approval id and workspace fingerprint. No schema migration and no version bump were needed.
* Nothing in this patch writes to Google during preflight, planning, reconciliation or audit; the only
  mutation paths remain an approved Sheets apply and an approved Drive move execution.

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
| `tests/test_v207_sheets_pilot.py` | 6 | In-memory Sheets fake; no network |
| `tests/test_v207_cli_wiring.py` | 8 | CLI parser + fake Drive API |
| `tests/test_v207_drive_moves.py` | 25 | Fake Drive API (built earlier in this cycle) |
| `tests/test_v207_apply_lifecycle.py` | 11 | Apply/crash/rollback state machine, in-memory Sheets fake |
| `tests/test_v207_preflight_and_reconcile.py` | 9 | Fixture DB, isolated pilot DB, fake clients |
| Rest of the suite | pre-existing | Existing mocked/fixture coverage |

Final run: **300 passed, 0 failed, 0 skipped in 98.37s** (baseline was 280 passed; +20 new tests).
**Real audio was not available**, so no accuracy, precision, octave-error or abstention figure is
claimed; the synthetic results are guard-behaviour evidence only. No live Sheets or Drive call was
made by any test.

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
musicvault preflight --help
musicvault reconcile-pilot --help
musicvault sheets-sync --help | grep -A3 manual-edit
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

### B2. Read-only production pilot preflight (no writes, no moves)

Run this on the database you actually intend to pilot from. It performs no mutation and, without
`--remote`, no network call.

```bash
export MUSICVAULT_CONFIG_DIR=$HOME/mv_isolated          # or ~/.config/musicvault for production
musicvault preflight --export-json ~/mv_isolated/preflight.json

# Also verify the remote targets and compute the two bounded plans (still read-only):
musicvault preflight --remote --export-json ~/mv_isolated/preflight_remote.json
python3 - <<'PY'
import json, os
p = json.load(open(os.path.expanduser("~/mv_isolated/preflight_remote.json")))
print("targets:", p["remote_targets"])
print("sheets:", {k: v for k, v in p["sheets_pilot"].items() if k != "deferred_row_nums"})
print("drive:", p["drive_pilot"].get("counts"), p["drive_pilot"].get("holds_by_reason"))
print("verdict:", p["verdict"])
PY
```

Read `verdict.blocking_issues`, `warnings` and `not_checked` before continuing. `not_checked` means the
section was **not inspected** (for example no credentials); it never means zero eligible work. Confirm
that `remote_targets.spreadsheet_id`, `source_folder.id` and `vault_folder.id` are the production
targets you expect: an isolated database still points at the real Google resources named in its config.
`mutations_performed` and `live_writes_enabled` are always false here.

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

**Pre-registered acceptance criteria (decide before running; apply to the verified subset only):**

| Measure | Required |
| --- | --- |
| Exact key match | ≥ 85% |
| Relative major/minor only (same Camelot number) | reported separately, never counted as exact; must remain MEDIUM with the ambiguity marker |
| Confidently wrong key (MEDIUM/HIGH, different Camelot number than verified) | ≤ 5% of accepted key outputs |
| Key abstentions (LOW/blank) | ≤ 20% |
| Integer BPM exact | ≥ 80% |
| BPM within ±1 | ≥ 90% |
| Octave errors | ≤ 10% |
| Confidently wrong BPM (MEDIUM/HIGH, off by > 2) | ≤ 5% of accepted BPM outputs |
| Guard invariants | 0 LOW-confidence values written; 0 stale-analyzer values written; every accepted acoustic value carries the current `analyzer_version` |

Tracks without a credible reference are **excluded from the denominators and counted as unverified**.
Do not drop failures from the sample to meet a threshold. Any failed criterion means **NO-GO** for the
live Sheets/Drive pilots until the batch is re-analysed or the cause is understood. These are proposed
acceptance thresholds for this pilot, not measured accuracy; a synthetic fixture passing is only
evidence that the guard behaves, never that real-world key/BPM is accurate.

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

The run prints `status`, the manifest ID and the verification counts. Possible statuses:
`applied_verified`, `applied_verification_mismatch`, `applied` (read-back unavailable),
`applied_verified_recovered` / `applied_verified_recovered_partial` (a crash was reconciled from the
cells), or `already_applied*` (this approval already stands; nothing was written).

* Do not re-run to "fix" a mismatch: inspect `verification.mismatched_cells` in the manifest/backup.
* Do not regenerate a preview to "fix" an apply either: a different approval for content that still
  stands is refused (`already applied under a different approval`). Roll back first if the write was
  wrong.
* Keep the approved preview JSON. It is the approval artifact; the same file is safe to re-run and is
  the only way to resume an interrupted attempt.

Rollback (uses the manifest ID printed by the apply):

```bash
musicvault sheets-sync --rollback-manifest sheets_tracks_<timestamp>
```

Expected results: `rolled_back` + `verification.status=verified` (safe to re-apply with a **fresh**
preview), `already_rolled_back` (idempotent no-op), `rolled_back_unverified` (read-back failed; verify
manually — re-apply is blocked), `rolled_back_verification_mismatch` (partial; inspect and resolve),
or a refusal listing cells edited after the apply. Only after an explicit review of those edits:

```bash
musicvault sheets-sync --rollback-manifest sheets_tracks_<timestamp> --accept-manual-edit-overwrite
```

After a verified rollback, re-applying requires a **new** preview and its approval; the original
approval is refused (`already applied and rolled back`). This is intentional: approval identity is not
the content digest. Apply markers are retained in `rollback_manifests` for audit.

### C2. Reconcile, retain journals, resume without a full scan

After a Sheets apply and a Drive execution (or after a sheet-only step), reconcile per file:

```bash
musicvault reconcile-pilot \
  --sheets-manifest sheets_tracks_<timestamp> \
  --drive-journal drive_move_<sha12> \
  --export-json ~/mv_isolated/reconcile.json \
  --export-csv  ~/mv_isolated/reconcile.csv
```

A file is `organised: true` only when the sheet is `applied_verified` and the file is `moved` or
`already_correct`. Every other row carries a deterministic `next_action`. Nothing is retried or
compensated automatically; replan from current evidence.

Journal retention and safe restore:

* Keep `rollback_manifests` rows (and any `--journal` file copies) until the pilot is accepted and a
  fresh verified backup exists. They are the only record of original parents and pre-write cells.
* To restore: `sheets-sync --rollback-manifest …` for the sheet, and the separately approved
  `move-rollback` plan for Drive. Never restore by copying an old database over the live one.
* If a pilot ran against an isolated database and must be recorded in production, import only the
  relevant `rollback_manifests` rows (reviewed SQL `INSERT OR IGNORE` of the marker/manifest rows),
  never the whole database. Even without the import, an already-applied sheet cell fails the next
  preview's per-cell drift check, so it cannot be written twice.
* Resume without a full scan: `preflight`, `acoustic-audit`, `sheets-sync`, `move-plan` and
  `reconcile-pilot` read existing state only. Re-run file-scoped `analyze-acoustic` batches or a
  bounded `process --resume`; no `scan` and no cache invalidation are required.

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
`unknown_needs_reconcile`) and then reconcile the sheet and the moves per file
(`reconcile-pilot`, section C2). A file is not fully organised until both sides verify. A move that
returned a transport error but whose read-back confirmed the destination is journalled as `moved`;
a move whose journal write failed stays `in_progress`/unknown and must be inspected (not retried
blindly). The journal (`drive_move_<sha12>`) is durable in the database; keep the file copy too.

Rollback is a separate review:

```bash
musicvault move-rollback --manifest drive_move_<sha12> --export-json ~/mv_isolated/move_rollback.json
# review, then:
musicvault move-rollback --plan ~/mv_isolated/move_rollback.json --confirm-sha256 <rollback_sha256>
```

### E. After verified pilot results only (guarded scale-up)

The pilot caps are unchanged and remain the gate: 25 Tracks rows per approved apply and 10 Drive
items per approved plan. For a 50–100 row rollout, the current CLI supports it in two different ways:

* **Sheets:** `--max-row-updates` is a flag, not a hard clamp, so `sheets-sync --max-row-updates 100`
  produces a 100-row approved artifact. This is a deliberate scale-up, not a bypass: the artifact must
  still be saved, reviewed and confirmed by its exact digest, and execution refuses a plan wider than
  the limit it was approved with. Keep to 25 until the pilot verifies.
* **Drive:** the 10-item cap is hard in `build_move_plan` and `execute_move_plan`. A 50–100 item
  rollout therefore requires 5–10 separately generated, reviewed and approved plans; there is no
  flag that widens a single plan.

For each batch: regenerate the preview, confirm the digest, review, execute, verify, then run
`reconcile-pilot`. Hold conflicts and low-confidence tracks for human review; do not block clean
tracks behind them. Sheets and Drive are not atomic together — after moves, the verified file
locations and the sheet state are reconciled per file, and partial states remain recoverable from the
journals.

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
| Read-only preflight (workspace, evidence, artifact durability) | Implemented, suite pass | **GO for read-only validation** after a local run |
| Sheets apply/rollback lifecycle (patch) | Implemented, mocked pass | Local dry run required; live **NO-GO** |
| Pilot reconciliation (Sheets × Drive) | Implemented, fixture pass | Available after a live pilot |
| Live Sheets verification | Not executed (no authorization) | **NO-GO** |
| Live Drive verification | Not executed (no authorization) | **NO-GO** |
| Full rollout (50–100 rows / >10 moves) | Not attempted; caps unchanged | **NO-GO** until both pilots verify |

## 7. Blockers / limitations

1. No production DB snapshot, no real audio and no Google credentials in the development
   environment: every live gate is NOT RUN.
2. Stored acoustic rows cannot be re-scored offline (chroma is not persisted); the only correct path
   is file-scoped `analyze-acoustic --reanalyze-outdated`.
3. Accuracy figures for real audio remain uncalibrated in this release; acoustic output stays
   review-gated for the pilot until the bounded check is reported.
4. Sheets read-back verification is `unavailable` for any client that cannot return single-cell
   reads; the write still happens and the status says so. Rollback in that case is
   `rolled_back_unverified` and blocks re-apply until a human verifies the cells.
5. Sheets and Drive execution are independent atomic units; there is no cross-system transaction.
   `reconcile-pilot` reports the per-file truth but never retries or compensates.
6. A Tracks preview includes `reviewed_utc` in its review-provenance cells, so regenerating a preview
   of unchanged inputs normally changes the digest and therefore the approval. The per-cell drift
   check (not only the digest) prevents a duplicate write in that case.
7. The Drive cap is hard at 10 items per plan; the 50–100 item rollout needs multiple separately
   approved plans. The Sheets 25-row cap is the default, and exceeding it requires the explicit
   `--max-row-updates` flag. Neither is changed by this patch.
8. Google account identity cannot be checked by this client (no account endpoint); preflight reports
   `account_identity: not_checked` and the operator must confirm the signed-in account in the browser.

## 8. Files changed

* `musicvault/core/acoustic.py` — version 2.0.7, presence rule, mode-ambiguity marker, provenance.
* `musicvault/core/acoustic_audit.py` — new read-only audit.
* `musicvault/core/sheets_sync.py` — pilot row bound, stale-acoustic exclusion, durable
  apply/rollback lifecycle (`in_progress`/`applied`/`rolled_back*`/`rollback_*`), approval ids,
  crash reconciliation, verified rollback with manual-edit protection, read-back verification.
* `musicvault/core/preflight.py` — new read-only production pilot preflight.
* `musicvault/core/pilot_reconcile.py` — new read-only Sheets × Drive per-file reconciliation.
* `musicvault/core/drive_moves.py` — new plan/execute/rollback (created earlier in this cycle).
* `musicvault/services/drive.py` — real `move_file` behind `allow_live_writes`, `list_audio_children`.
* `musicvault/core/coverage.py` — `acoustic_evidence_stale` state/detail/flag + CSV columns.
* `musicvault/cli/commands.py` — `run_acoustic_audit`, `run_move_plan`, `run_move_execute`,
  `run_move_rollback`, `run_preflight`, `run_pilot_reconcile`, `max_row_updates` and
  `accept_manual_edit_overwrite` plumbing.
* `musicvault/__main__.py` — new subcommands (`preflight`, `reconcile-pilot`) and
  `--max-row-updates` / `--accept-manual-edit-overwrite`; `__version__ = 2.0.7` (no bump).
* Tests: `tests/test_v207_apply_lifecycle.py` (10), `tests/test_v207_preflight_and_reconcile.py` (8),
  plus the existing v2.0.7 suites; version assertions unchanged.
* Docs: this file, `CHANGELOG.md`.

Backward compatibility: no schema migration, no removed CLI flags, no changed preview JSON keys
except additive fields (`approval_id`, `approval_created_utc`). Existing v2.0.7 apply markers without
`state` are treated as `applied`, so upgrading cannot replay a previous write. `sheets-sync` still
defaults to a read-only preview; `preflight` and `reconcile-pilot` are new and read-only.

## 9. Final verification run

* Branch: `freebuff/v2064-dev`; baseline before this patch: `a70585f`.
* Full suite: 300 passed, 0 failed, 0 skipped (98.37s), isolated `HOME` as in section 4.
* No production database, real audio, Google credentials, live Sheets write or live Drive move was
  used. Every live gate above remains **NO-GO**.

## 10. Stop condition

Code, tests and documentation only. Live writes are not enabled by this work; no production rollout
is authorized. The next action is local read-only execution of section 5 (preflight → audio check →
separately approved Sheets pilot → separately approved Drive pilot).
