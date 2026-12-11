# MusicVault v2.2.9 — Combined Integration RC1

**Date:** 2026-12-11
**Branch:** `integration/v229-combined-rc1` (new branch; `release/v2.2.9` not published)
**Status:** **RC1 integration candidate — release gate PASS for software regression; both metadata trust gates stay ADVISORY**
**Package version:** `2.2.8.1` (unchanged; version bump needs separate owner approval)
**Database schema:** `SCHEMA_VERSION = 4` (unchanged; zero migration)
**Queue contracts:** `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"`, `serialization_contract = "v2.2.8_typed_bpm"` (unchanged)
**Live provider calls in this task:** **ZERO**. **Production mutations:** **ZERO**.

---

## 1. Verified inputs and commit graph

Remote refs were snapshotted with `git ls-remote` before any edit and re-checked before delivery. Every pinned SHA matched the integration brief; no ref had advanced.

| Role | Ref | Commit |
|---|---|---|
| Stable base | `origin/release/v2.2.8.1` | `5b3f10f631d4d7c42e17c70fc23b158fc2705f27` |
| AI key recovery candidate | `origin/freebuff/v229-ai-key-recovery` | `1150676d887de1439c42fa911fa6409c26bd6214` |
| Legacy reconciliation candidate | `origin/reconciliation/v229-legacy` | `55961ed10a7851c8d895fa9ae9c1be5732b53395` |
| Merge 1 (base + AI) | `integration/v229-combined-rc1` | `230660e` |
| Merge 2 (merge 1 + legacy) | `integration/v229-combined-rc1` | `8e615fb` |
| Unchanged reference | `origin/main` | `1c9499000e89a5f502452a2d9f4dcf382be50b4e` |

Ancestry checks: `git merge-base --is-ancestor` returns true for `5b3f10f`, `1150676` and `55961ed` against the branch tip. No `integration/v229-combined-rc1` branch existed on the remote before this work, so there was no collision to report.

Diff totals from base to merge 2: 20 files, 12,817 insertions, 4 deletions. The 4 deletions are exactly the four `menu.py` lines updated to admit options `66–70` (advanced-tools label and the three prompts); no candidate file or module was dropped.

## 2. Conflict resolutions (all hand-written, no blanket ours/theirs)

Both candidates sit directly on the same base and each changed three shared files, so the legacy merge conflicted in exactly those files.

### `musicvault/__main__.py`
- Both import blocks retained (`ai_verify`, `legacy_review`).
- Both subparser groups retained: `legacy-audit`, `legacy-review`, `legacy-reconcile-preview` (unchanged flags) and `ai-status`, `ai-verify` (unchanged flags). No parser name or flag collides. Shared flags (`--file-id`, `--scope`, `--export-dir`, `--allow-key-file`) keep the same meaning on both sides; family-only flags stay separate.
- Pre-dispatch handlers kept as two independent statements: `ai-status` and `legacy-review`.
- The read-only fast path was merged into **one** guard: `if args.command in ("legacy-audit", "legacy-reconcile-preview", "ai-verify") and Path(config.db_path).exists():` then `Database(..., read_only=True)` and `dispatch`. All three commands keep the original `mode=ro`, no `database_lock`, no network-held write lock.
- Dispatch keeps three separate `elif` blocks; each retains its exact call signature and exit code.

### `musicvault/cli/menu.py`
- Both import blocks retained.
- Advanced catalog keeps `1–65` untouched, then `LEGACY RECONCILIATION` with options `66–68`, then `AI KEY VERIFICATION` with options `69–70`. Every option number appears once.
- Main menu label is now `a. Advanced / legacy tools (1-70: 66-68 Legacy, 69-70 AI Verify)`; prompts accept `0-70`. Both branches use identical `1–65` bodies.
- Handler chain keeps `66`, `67`, `68`, `69`, `70` in ascending order, followed by one `else` message (`Enter a valid option number (0-70).`). Each handler retains its original prompts and arguments.

### `CHANGELOG.md`
- Both candidate sections retained in full.
- One new top section describes the combined RC1 and states that the package version stays `2.2.8.1`.

### Overlap audit
- No duplicate function definitions or duplicate import statements in either shared file (AST check).
- No shared constant, export path or state file is defined twice: legacy writes `legacy_reconciliation_<run_id>/` and `../legacy_checkpoints/`, AI writes `ai_key_recovery_ledger/`. The paths cannot collide.
- The legacy and AI modules do not import each other (asserted by a new integration test), so neither workstream can silently consume the other's evidence.

## 3. Preserved contracts

| Item | State |
|---|---|
| `SCHEMA_VERSION` | `4`, no migration, no DB writes |
| `QUEUE_VERSION` | `v2.2.7_sheet_batch_queue` |
| `serialization_contract` | `v2.2.8_typed_bpm` |
| Package version | `2.2.8.1` |
| Menu options `1–65` | unchanged (text and handlers) |
| Menu options `66–68` | legacy audit / review / reconcile preview |
| Menu options `69–70` | AI status / AI verify |
| AI default | offline, free-only allowlist, bounded requests incl. retries, cost/429/timeout controls, redaction, cache/checkpoint, explicit `--allow-network`, non-authoritative evidence |
| Mode A / Mode B | Mode A reviews existing evidence; Mode B stays `blocked_no_free_retrieval_route` without a permitted free retriever |
| Legacy safety | exact file-ID joins, non-destructive dispositions, manual locks, independent evidence checks, protected/formula cells, nested Vault no-op, verified root ancestry, typed integer BPM, stale-path detection, state-registration versus display separation, advisory proposals, digest-bound execution guards |
| CLI auto-export | still writes to the configured MusicVault exports directory with context-rich run names; no root storage of exports; separate run IDs |

## 4. Regression evidence (isolated, offline)

Environment: fresh clone in this chat folder, disposable venv (`pip install -e .`, the project's own install path), isolated `MUSICVAULT_CONFIG_DIR`, `MUSICVAULT_DEFAULT_EXPORT_DIR` and `TMPDIR`, `OPENROUTER_API_KEY` unset. `conftest.py` keeps its socket block in place. Four disjoint shards split by test file; no deselection, no xfail, no skip flags.

| Run | Scope | Result |
|---|---|---|
| Candidate AI suite | `tests/test_v229_ai_key_recovery.py` | **10 passed, 0 failed, 0 skipped** (1.16 s) |
| Candidate legacy suite | `tests/test_v229_legacy_reconciliation.py` | **15 passed, 0 failed, 0 skipped** (2.18 s) |
| Collection check | full tree before integration tests | **1,586 collected** = 1,561 baseline + 10 AI + 15 legacy |
| Full combined suite (authoritative) | all 116 test files | **1,594 passed, 0 failed, 0 skipped, 0 xfailed** |
| — shard 1/4 | 29 files | 468 passed (102.10 s) |
| — shard 2/4 | 29 files | 429 passed (104.82 s) |
| — shard 3/4 | 29 files | 372 passed (41.20 s) |
| — shard 4/4 | 29 files | 325 passed (34.36 s) |
| Added integration tests | `tests/test_v229_combined_rc1.py` | **8 passed** (3.31 s) |

Totals are exact pytest output, not arithmetic: 468 + 429 + 372 + 325 = 1,594 collected and run. 1,594 = 1,586 expected combined + 8 new integration tests.

First full run (before the integration test file, without an ffmpeg binary on PATH) gave 1,584 passed and 2 failed. Both failures were `RuntimeError: This test needs a working ffmpeg to build FLAC fixtures`. The same two tests fail identically on the pinned base `5b3f10f` in this environment, so they are environmental, not integration regressions. With a validated `FFMPEG_BINARY` from `imageio-ffmpeg`, the full file passes (8/8) and the authoritative run above is green.

### New integration tests (reported separately from the 15/10 candidate tests)
1. One parser exposes both command families with no duplicate command or option string; preserved commands still exist.
2. Advanced menu shows options `66–70` exactly once each and stays `<= 76` characters per line.
3. Both families run offline with `DriveService` and `SheetsService` construction patched to fail, and the SQLite file hash is byte-identical before and after.
4. `legacy-audit` and `ai-verify` run with `database_lock` patched to raise — the read-only path is proven.
5. Legacy and AI export namespaces are separate, contain their own artifacts, and share no files.
6. Legacy modules do not import AI modules and AI modules do not import legacy modules (import graph).
7. One interactive session dispatches `66`, `67`, `68`, `69`, `70` in order.
8. The legacy export tree contains only JSON/CSV/text artifacts: no `.db`, no `.sqlite` copy of the production database.

## 5. Installed CLI smoke (outside the checkout)

Editable install into a second, isolated venv; commands run from `/tmp` with isolated config/export dirs and no `OPENROUTER_API_KEY`.

| Command | Exit |
|---|---|
| `musicvault --version` → `musicvault 2.2.8.1` | 0 |
| `--help`, `ai-status --help`, `ai-verify --help` | 0 |
| `legacy-audit --help`, `legacy-review --help`, `legacy-reconcile-preview --help` | 0 |
| `bpm-type-audit --help`, `sheet-batches --help`, `parent-plan --help`, `export-status --help` | 0 |
| `ai-status`, `ai-verify --field key --limit 3` (offline preview) | 0 |
| `legacy-audit --run-id rc1_smoke_audit`, `legacy-review`, `legacy-reconcile-preview --max-rows 3` | 0 |
| `export-status` | 0 |
| Interactive menu: `a`, then `66`, `67`, `68`, `69`, `70`, then `0` | 0, no traceback |

Menu check: all option lines are `<= 76` characters; options `66–70` appeared once each; output contained no traceback.

Known packaging limitation (pre-existing, not caused by this integration): `setup.py` uses `find_packages()` and `musicvault/cli` has no `__init__.py`, so a **non-editable** `pip install .` leaves out `musicvault.cli` and the console script fails with `ModuleNotFoundError: No module named 'musicvault.cli'`. The project's own `install.sh` and documented setup use `pip install -e .`, which works. This was verified against the base; it is recorded here, not fixed, to avoid an unrelated packaging refactor inside an integration candidate.

## 6. Privacy and artifact audit

- No credentials, tokens or API keys in any committed artifact: scans for `sk-or-v1-`, `AIza`, `ya29.` and `client_secret` found nothing.
- Candidate manifests in `docs/` keep redaction: legacy pilot IDs are `REDACTED_ID_<hash>`; the legacy checkpoint path is `<REDACTED_LOCAL_CHECKPOINT_PATH>`; AI correlation IDs are opaque hashes.
- No raw Drive/Sheet IDs beyond the necessary generic documentation already published on the base.
- Existing published reports on the base and both candidate reports are preserved unmodified.
- No local production paths were added by this integration. Older base documents still mention `/root/Music-Organiser-Google-Drive-` as generic setup guidance; that content predates this task and is unchanged.

## 7. Isolation proof

- All work happened in a fresh clone under this chat folder, on the new branch `integration/v229-combined-rc1`, with a disposable venv and disposable config/export/temp dirs.
- `/root/Music-Organiser-Google-Drive-` is not accessible to this account (`Permission denied`) and was never read or written. No production SQLite DB, `.env`, `token.json` or OpenRouter credential was read, copied or changed.
- No Google Sheets write, Drive move or folder creation was attempted; live Sheet/Drive flags stayed unused.
- No real provider, research or inference call was made. Every test target and fixture output lives under this chat folder.
- `/sdcard/Download/MusicVault/Exports` does not exist in this environment, so no Android-side readable export was produced for this run (the branch copy is the record).
- Remote refs for `main`, `release/v2.2.8.1`, both candidate branches and `release/v2.2.9` were unchanged at delivery.

## 8. Remaining limitations and advisory gates

These are unchanged from the candidate reports. **Neither metadata trust gate is upgraded to PASS.**

1. **AI pilot gate = `ADVISORY`.** The frozen 25-track offline pilot had 23 eligible and 2 held; it used cached/existing evidence only. No real inference and no independent retrieval were exercised in this task, so AI accuracy and Mode B remain unproven. AI agreement is never independent corroboration, and AI writeback stays unauthorized.
2. **Legacy pilot gate = `ADVISORY`.** The 40-track stratified pilot has no blind human labels (`blind_labels_provided = false`, `sample_size_labelled_fields = 0`).
3. **Legacy numbers are a dated snapshot, not live counts.** The published baseline was captured 2026-12-10 by the legacy candidate; this integration did not re-run live Drive/Sheet reads. Treat the figures as reference, not as current library state.
4. **Proposal accounting stays separate.** `528` registration proposals include `526` missing-DB-state cases; the remaining `2` are distinct. `35` folder move candidates are **advisory only** and never executable; no move may be authorized from an audit count.
5. **Environment-only test note.** Two acoustic FLAC tests need an ffmpeg binary. They fail without one on both the base and this candidate, and pass with a validated `FFMPEG_BINARY`.
6. **Packaging note.** Non-editable installs omit `musicvault.cli` (pre-existing; see Section 5).
7. RC1 is not a release. Version stays `2.2.8.1`; `release/v2.2.9` is not published.

## 9. Feature checklist

- [x] Both candidates merged with ancestry preserved.
- [x] Shared files resolved semantically; both workstreams retained.
- [x] Menu `1–65`, legacy `66–68`, AI `69–70` all present and unique.
- [x] One read-only dispatch path for all three read-only commands.
- [x] Schema, queue and serialization contracts unchanged.
- [x] AI offline default and free-only routing unchanged.
- [x] Legacy safeguards unchanged.
- [x] Exit codes and flags preserved for existing commands.
- [x] Full offline suite green: 1,594 passed.
- [x] Installed CLI smoke from outside the checkout.
- [x] No secrets, raw IDs or local production paths added.
- [x] New focused integration tests for both command families.
- [ ] Live free-only AI smoke (owner approval, separate stage).
- [ ] Legacy 40-track blind review (owner approval, separate stage).

## 10. Next operator steps (PLAN ONLY — do not run during integration)

All commands below use an isolated checkout and a read-only snapshot. They avoid the active installation. Run them on the owner device only after explicit approval.

### 10.1 Prepare an isolated checkout (Termux/Debian PRoot)

```bash
cd ~
git clone --no-hardlinks ~/Music-Organiser-Google-Drive- ~/mv229-rc1
cd ~/mv229-rc1
git fetch origin integration/v229-combined-rc1
git checkout --detach FETCH_HEAD
git rev-parse HEAD          # must equal the tip reported for the branch
python3 -m venv .venv-isolated
.venv-isolated/bin/pip install -e . --no-deps
.venv-isolated/bin/pip install mutagen requests google-api-python-client google-auth google-auth-oauthlib google-auth-httplib2
```

### 10.2 Make a read-only snapshot of production state (no writes)

```bash
# Stop the active MusicVault run first, then copy the DB and its journal files.
cp -a ~/.config/musicvault/musicvault.db ~/mv229_backup_$(date -u +%Y%m%dT%H%M%SZ).sqlite
sqlite3 ~/.config/musicvault/musicvault.db ".backup '/root/mv229_audit_snapshot.db'"
sha256sum ~/.config/musicvault/musicvault.db
```

Point the isolated candidate at the snapshot, never at the live DB:

```bash
export MUSICVAULT_CONFIG_DIR=~/mv229_rc1_config
export MUSICVAULT_DEFAULT_EXPORT_DIR=~/mv229_rc1_exports
mkdir -p "$MUSICVAULT_CONFIG_DIR" "$MUSICVAULT_DEFAULT_EXPORT_DIR"
cp ~/.config/musicvault/.env "$MUSICVAULT_CONFIG_DIR/.env"     # if the candidate needs provider settings
cp /root/mv229_audit_snapshot.db "$MUSICVAULT_CONFIG_DIR/musicvault.db"
```

### 10.3 Verify the isolated candidate without touching the active install

```bash
cd /tmp
~/mv229-rc1/.venv-isolated/bin/musicvault --version
~/mv229-rc1/.venv-isolated/bin/musicvault ai-status
~/mv229-rc1/.venv-isolated/bin/musicvault ai-verify --field key --limit 3      # offline preview, 0 calls
~/mv229-rc1/.venv-isolated/bin/musicvault legacy-audit --run-id rc1_owner_01    # DB-only, 0 network
```

### 10.4 AI smoke (separate approval, free-only, quota-bounded)

```bash
chmod 600 ~/.openrouter_key
export OPENROUTER_API_KEY="$(cat ~/.openrouter_key)"
~/mv229-rc1/.venv-isolated/bin/musicvault ai-status --check-quota
~/mv229-rc1/.venv-isolated/bin/musicvault ai-verify --field key --limit 3 \
  --allow-network --max-requests 5 --resume smoke_rc1_01
```

Then the frozen pilot, within the free daily quota, with the same `--allow-network --max-requests 25` bounds. No paid fallback, no writeback.

### 10.5 Legacy read-only audit and 40-track blind review (separate approval)

```bash
~/mv229-rc1/.venv-isolated/bin/musicvault legacy-audit --run-id rc1_legacy_01 --live-sheet --live-drive
~/mv229-rc1/.venv-isolated/bin/musicvault legacy-reconcile-preview --surface folder-integrity --max-rows 5
```

Obtain the intended pilot rows from the exported `stratified_pilot_selection.json`, not from chat: it lists the 40 selected rows by redacted ID. To map them to real rows for human labelling, open your own exported `field_reconciliation.csv` locally and use the `row_num` column. Do not paste real file IDs into Git, chat or issue text.

### 10.6 Backup and rollback before any future deployment

- Back up the DB as in 10.2, plus `~/.config/musicvault/.env` and `token.json`.
- Record the active version and `git rev-parse HEAD` of the deployed checkout.
- Rollback is: restore the DB copy, restore `.env`/`token.json`, `git checkout <previous-release-sha>`, reinstall with `pip install -e .`, restart.
- A version bump to `2.2.9` and any deployment are separate, explicit approvals. Software regression PASS does not approve metadata trust or live execution.
