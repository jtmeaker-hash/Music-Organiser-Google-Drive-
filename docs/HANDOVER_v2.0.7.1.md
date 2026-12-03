# MusicVault v2.0.7.1 — Production Integration Handover

Branch: `freebuff/v2064-dev` (developed from `3938f05`; no reset, no force push, no production
mutation in this cycle). Development environment: Debian proot on Termux, repository
`/root/Music-Organiser-Google-Drive-`, config `/root/.config/musicvault`.

## 1. Status

| Area | Implementation | Offline tests | Live verification |
| --- | --- | --- | --- |
| Exact `--file-id` Sheets selection + digest scope | Done | Mocked Sheets: pass | **NOT RUN** |
| Final genre/subgenre pair holds | Done | Fixture rows: pass | **NOT RUN** |
| Post-move local membership + repair + rollback | Done | Mocked Drive/DB: pass | **NOT RUN** |
| Catalogue-only gate and provenance rejection | Done | Mocked candidates: pass | **NOT RUN** |
| ID-set / already-correct reconciliation | Done | Fixture DB + index: pass | **NOT RUN** |
| Preflight backup status (no false `NO`) | Done | Code path + suite | **NOT RUN** |
| Full regression suite | — | **319 passed, 0 failed** | — |

This release is implementation- and test-ready. It is **not** production-verified: this environment
has no production database, real audio, Google credentials or permission to perform a live pilot.
No Sheets cell was written and no Drive file was moved here. Do not claim real-audio acoustic
validation from these fake/mocked tests.

## 2. What changed

### 2.1 Stage 1 — exact track selection

`musicvault sheets-sync` now accepts:

```
--file-id FILE_ID        repeatable; exact full Drive IDs
--fields genre,subgenre  optional core-field allowlist (bpm,key,genre,subgenre)
--catalogue-only         exclude acoustic candidates before proposal
```

Selection is resolved by exact Drive ID against the indexed Tracks sheet **before** the row cap.
Source and destination inventory files are both selectable because both are indexed by ID. The
preview returns a `selection` block with `requested_file_ids`, `matched_file_ids`,
`missing_from_sheet`, `ambiguous_in_sheet`, `not_in_inventory`,
`held_quarantined_or_stale`, `no_change`, `planned_file_ids` and `deferred_by_limit`.

Fail-closed behaviour: an empty selection, a duplicate requested ID, an unknown ID, or an ID present
in more than one Tracks row raises before producing a plan. A partial miss proceeds only for matched
IDs and is reported explicitly; it never becomes an all-rows preview.

The `preview_sha256` now binds `selected_file_ids`, `pilot_fields` and `catalogue_only` (plus the
existing rows/header writes). Execution recomputes that digest and refuses:

* a row outside the approved selection;
* a field outside the approved pilot fields;
* acoustic provenance in a catalogue-only plan;
* any payload whose digest no longer matches.

There is intentionally no execution flag that widens scope. A live write still requires the exact
`--approved-preview` file and its `--confirm-sha256`. Existing backup, approval lifecycle, locks,
drift checks, row caps, crash recovery and readback verification are unchanged. A verified rollback
still requires a fresh approval for re-apply.

### 2.2 Stage 2 — taxonomy consistency

`genre.validate_effective_pair()` validates the **final** pair against the existing configured
`SUBGENRE_PARENT` mapping. Blank/placeholder subgenres impose no constraint. An unknown subgenre, an
unknown parent, or a configured-parent mismatch holds both changed halves (`PAIR_INCOMPATIBLE_HOLD`),
restores their prior lock/provisional state and flags the row for review. Existing protected values
are never cleared. Compatibility does not promote confidence.

Regression examples verified by tests:

* `Dance & Club` + `Hands Up - Dancecore` → Hardstyle is held (unmapped subgenre).
* `House` + proposed `Dance Pop` is held (parent mismatch).
* `Hardcore` + proposed `Rawstyle` is held (parent mismatch).
* `Hardstyle` + `Rawstyle` passes when evidence/locks/terms permit.

The destination routing check in `drive_moves` uses the same validator and reports
`incompatible_genre_subgenre_pair` instead of routing an inconsistent pair.

### 2.3 Stage 3 — post-move inventory and recovery

A verified move now calls `Database.mark_track_moved(file_id, ...)`:

* removes source-root and destination-root membership for the file;
* inserts destination membership under the Vault root;
* sets `is_live_source=0`, `configured_source_id=''`, `parent_id`/`observed_parent_id` to the
  destination folder;
* leaves identity, metadata, candidates, hydration, research, review and history untouched.

A verified rollback calls `mark_track_restored()` in the opposite direction. Both are idempotent and
transactional. The journal records `local_membership=pending` **before** the local commit, then
`updated` or `failed` with the redacted error. A crash after the remote move therefore leaves durable
recovery state, never a silent divergence.

```
musicvault move-repair-membership --manifest drive_move_...          # read-only report
musicvault move-repair-membership --manifest drive_move_... --apply  # local-only convergence
```

The repair reads live parents and updates only when the server state matches the journal's verified
destination (or original parent for a rollback journal). It never calls `move_file`, so it cannot
repeat, reverse or widen a move. The existing pilot journal
`drive_move_0e566c8fabc4` remains usable: re-executing that plan skips items already
`moved`/`already_correct`, and the repair path can reconcile any missing local membership.

`move-plan` now reports `scope_diagnostics`: inventory source IDs, live listing count,
inventory-not-listed and listed-not-in-inventory samples. The historical 740-vs-908 gap cannot be
reconstructed from this environment; use the new per-reason hold counts plus these diagnostics on
the production database.

### 2.4 Stage 4 — catalogue and acoustic gates

`--catalogue-only` removes every `local_acoustic` candidate before proposals are built, so acoustic
evidence cannot influence fields indirectly through merges or tie-breaks. A defence-in-depth check
also rejects a catalogue-only execution payload whose field provenance contains `local_acoustic`.
`--fields genre,subgenre` prevents BPM/key writes in this pilot.

The preview reports `pilot_gates`:

| Gate | Status |
| --- | --- |
| catalogue provenance | GO when `--catalogue-only` |
| acoustic validation | NO-GO (real-audio acceptance gate not met) |
| provider terms | GO / RESTRICTED per config, unchanged |
| identity and locks | ENFORCED |
| explicit approval | REQUIRED (exact digest) |

No confidence threshold, provider restriction, integer-BPM/half-time safeguard or DSP setting was
changed. No acoustic-derived metadata may be written or used for routing until its gate is met.

### 2.5 Stage 5 — reconciliation and coverage

New read-only command:

```
musicvault reconcile-id-sets --export-json ...
```

It compares local source/destination membership against indexed Tracks rows and reports:
local counts by scope, indexed unique IDs, duplicate physical rows, rows without a Drive ID,
missing-from-Sheets by scope, Sheets-only IDs, excluded (quarantined/stale) missing IDs and the net
difference. It never inserts, deletes or edits a row and never assumes the observed net difference
is the number of files to add.

`reconcile-pilot --expectations FILE` adds an `already_correct_verified` state only when an explicit
JSON expectation supplies the exact Drive ID and fields and the sheet values read this run match.
Format:

```json
{
  "rows": {
    "<DRIVE_FILE_ID>": {"genre": "Hardstyle", "subgenre": "Rawstyle"}
  }
}
```

A missing manifest or “no proposed change” is still not proof of completion. `organised` requires a
verified Sheets outcome (apply or explicit already-correct expectation) **and** a verified Drive
state. Parent-genre routing, subgenre routing and full BPM/key enrichment remain separate.

Preview summaries now aggregate held fields by field and reason (`held_by_field`,
`terms_held_by_field`, `terms_held_hdrr_fields`), so a count of held *field candidates* is not
confused with a count of tracks. HDRR provenance held despite appearing in a cleared-provider list
remains visible; restrictions are not relaxed.

Preflight backup reporting now uses a read-only SQLite `quick_check` and reports
`backup_status` as `verified`, `verified_on_disk`, `present_unverified`, `present_failed_integrity`
or `missing`, with `latest_backup_integrity`. It no longer prints a false `last_verified=NO` merely
because a new process has no in-memory backup record.

## 3. Tests

Run offline with isolated temp config/DB and in-memory Google fakes:

```
cd /root/Music-Organiser-Google-Drive-
source .venv/bin/activate
python -m pytest -q
```

Observed in the development environment: **319 passed, 0 failed**. New file
`tests/test_v2071_integration.py` contains 19 tests covering:

* selection scoping, destination scope, partial/unknown/duplicate/ambiguous fail-closed;
* digest tampering and execution scope widening;
* compatible/incompatible pair holds and the A+/Audien regression shapes;
* membership preservation, crash repair without a second move, rollback convergence, legacy journal;
* catalogue-only acoustic exclusion and mixed-provenance rejection;
* ID-set both directions, duplicates/no-ID rows, explicit already-correct expectations, CLI flags.

Environment-only notes: the cloud VM had no system `ffmpeg` and no system Python Google packages.
`ffmpeg` was supplied from a temporary static build and packages installed for the interpreter to
run the existing acoustic/installer tests; this is a test-host setup issue, not a product change.
Tests that require real audio, production credentials or a production database were **not run** and
real-audio acoustic validation is **not claimed**.

## 4. Exact production pilot sequence (copy-paste, in order)

Run these from a Termux shell. Do **not** use bash process substitution (`< <(...)`) in proot, and do
not print `.env` or credentials.

### 4.1 Confirm no active writer and inspect config

```bash
cd /root/Music-Organiser-Google-Drive-
source .venv/bin/activate
pgrep -af "musicvault" || true
ls -l /root/.config/musicvault/.env
musicvault status
```

If another `musicvault process`, `scan`, `research`, `hydrate` or `sheets-sync` is running, wait for
it to finish; do not kill it blindly.

### 4.2 Create and verify a pre-pilot backup

```bash
musicvault backup --label pre-v2071-pilot
musicvault status
```

Preserve the existing pre-live-pilot and post-drive backups. Do not restore an older database over
the current one.

### 4.3 Update the branch and environment without deleting untracked reports

```bash
git fetch origin
git status --short
git switch freebuff/v2064-dev
git pull --ff-only origin freebuff/v2064-dev
python -m pip install -e .
musicvault --version
python -c "import musicvault; print(musicvault.__version__)"
```

Both version outputs must be `2.0.7.1`. If local untracked report files exist, leave them in place;
`git pull --ff-only` does not remove them.

### 4.4 Read-only preflight (including remote checks)

```bash
musicvault preflight --remote --export-json /sdcard/Download/preflight_v2071.json
```

Confirm `Backups: status=verified` (or `verified_on_disk`), database integrity `ok`, and the expected
905 source / 1,390 destination / 2,295 unique inventory. Preflight performs no writes.

### 4.5 Generate the exact one-track catalogue-only preview

```bash
musicvault sheets-sync \
  --file-id 1FZGR7lvYzA6aVt_Anxj7udejCaViCctu \
  --fields genre,subgenre \
  --catalogue-only \
  --max-row-updates 1 \
  --verbose \
  --export-json /sdcard/Download/sheets_preview_virtual_reality_v2071.json \
  --export-csv /sdcard/Download/sheets_preview_virtual_reality_v2071.csv
```

If `/sdcard` is not mounted inside proot, export to the config directory and copy it out:

```bash
mkdir -p /root/.config/musicvault/reports
musicvault sheets-sync \
  --file-id 1FZGR7lvYzA6aVt_Anxj7udejCaViCctu \
  --fields genre,subgenre \
  --catalogue-only \
  --max-row-updates 1 \
  --verbose \
  --export-json /root/.config/musicvault/reports/sheets_preview_virtual_reality_v2071.json \
  --export-csv /root/.config/musicvault/reports/sheets_preview_virtual_reality_v2071.csv
```

Review the JSON and CSV. The expected shape is **only** the intended Rawstyle subgenre change plus
valid supporting review cells; Hardstyle parent is preserved, the review star is retained, and no
BPM/key or unrelated row is written. `selection.missing_from_sheet` must not contain the target ID.
Treat any changed live identity, parent, lock, values or approval scope as drift and hold.

**STOP HERE. Do not run a live apply until the exact preview digest has been reviewed and explicitly
approved.** Do not hand-edit the JSON or compute a replacement digest to bypass the planner.

### 4.6 Later, only after approval: execute the exact preview

Use the `preview_sha256` printed by the **new** preview, not a guessed or old hash:

```bash
musicvault sheets-sync \
  --apply-tracks \
  --approved-preview /sdcard/Download/sheets_preview_virtual_reality_v2071.json \
  --confirm-sha256 "<preview_sha256 from the reviewed JSON>" \
  --max-row-updates 1
```

Expected result: one row updated, verified readback status `applied_verified`, a
`sheets_tracks_<utc>` manifest, and a pre-write backup under
`/root/.config/musicvault/sheets_write_backups/`. If readback is a mismatch, do not retry; inspect
the sheet and use the rollback manifest if appropriate.

### 4.7 Reconcile against the existing Drive journal (read-only)

```bash
musicvault reconcile-pilot \
  --drive-journal drive_move_0e566c8fabc4 \
  --export-json /sdcard/Download/reconcile_drive_v2071.json

musicvault reconcile-pilot \
  --sheets-manifest <sheets_tracks_manifest_from_step_4.6> \
  --drive-journal drive_move_0e566c8fabc4 \
  --export-json /sdcard/Download/reconcile_pilot_v2071.json
```

The first command shows the three moved files; the second marks Virtual Reality organised only when
the Sheets write is verified **and** the Drive state is `moved`/`already_correct`. The other two moved
files remain `await_sheets_write` because no metadata change is proposed for them.

### 4.8 Inventory and coverage checks (read-only)

```bash
musicvault status
musicvault reconcile-id-sets --export-json /sdcard/Download/id_sets_v2071.json
musicvault move-repair-membership --manifest drive_move_0e566c8fabc4
```

Expected inventory remains 905 source / 1,390 destination / 2,295 unique / 0 overlaps. If local
membership is already correct, the repair report says `would_update=0`; if a prior crash left
membership pending, review the report and only then run the same command with `--apply` (local only,
never a second move).

## 5. Remaining limitations and next work

* This environment cannot run the real pilot; no production result is claimed.
* The acoustic gate remains **NO-GO**; this patch adds no acoustic-derived writes and no DSP changes.
* The 39 needs-hydration records were not rehydrated or investigated against production IDs; do that
  read-only per ID before deciding whether evidence was lost.
* The 27-record local-vs-Sheets difference is not assumed to mean 27 new rows; use
  `reconcile-id-sets` to inspect both directions, duplicates, no-ID rows and exclusions.
* Historical move-plan scope (740 vs 908) is not reconstructed here; current diagnostics report the
  live listing vs inventory gap and per-reason holds.
* `hdrr_corroborated` remains a same-family corroboration marker, not an independent provider count;
  `terms_held_hdrr_fields` exposes HDRR fields still held by terms. No restriction was relaxed.
* Suspect half-time BPM (for example Falling Angels 75 BPM) and disputed genre cases (for example
  Sefa One Tribe → Rawstyle) remain review items, not automatic writes.
* Do not run a fresh full scan, invalidate caches, globally rehydrate, download audio unnecessarily,
  or restore an old database. The next step after a verified one-file pilot is a proposed incremental
  rollout, not a library rescan.
