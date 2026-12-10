# MusicVault v2.2.7.1 — Surgical Database Self-Lock Hotfix Report

**Date:** 2026-12-10
**Base branch/commit:** `origin/release/v2.2.7` (`b5ef263534d6494b256f68d0853995abcf9851f3`), verified 1 docs commit (`docs/GATES_v2.2.7_OPERATOR_CHECKLIST.md`) ahead of tag `v2.2.7` (`b3ab07a7a97e16f9d83dfac356e5905432d74eb7`).
**Release branch:** `release/v2.2.7.1` (no tag created; `main` and tag `v2.2.7` unchanged).
**Schema version:** SQLite `SCHEMA_VERSION = 4` (unchanged; zero migration).
**Queue policy contract:** `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` (unchanged; no policy, licensing, eligibility, provenance, or manual-lock change).

> **Gate status:** Offline/isolated tests passed in Termux Debian PRoot (`1,529 passed, 0 failed, 0 skipped`). **No live Google Sheets or Drive writes were executed by the agent.** **Gate 2 remains UNPASSED** until the owner executes the one-batch live run and observes 3/3 verified read-back and 0 writes on repeat run. **Gate 3 and Gate 4 remain separate and unauthorized.**

---

## 1. Root Cause & Production Refusal Proof

### Exact self-lock call stack on v2.2.7

When the owner ran the approved Gate 2 command on 10 Dec 2026:

```bash
DRY_RUN=False .venv/bin/musicvault sheet-batches --action run \
  --queue-path /sdcard/Download/MusicVault/Exports/sheet_batch_queue_2.2.7_20261210T062603268952Z.json \
  --batch-id gate2_pilot-b001 --tab Tracks
```

1. `musicvault/__main__.py:1462` (`main()`) acquired `with database_lock(config.db_path):` -> opened `fd1` on `musicvault.lock` and acquired `fcntl.flock(fd1, LOCK_EX | LOCK_NB)`.
2. `musicvault/__main__.py:2351` (`dispatch()`) called `run_sheet_batches(config, db, action="run", ...)`.
3. `musicvault/cli/v225.py:1525` (`run_sheet_batches()`) called `with database_lock(config.db_path):` a second time.
4. `musicvault/db_lock.py:11-16` opened a **second** independent open file description `fd2` on the same canonical `.lock` file and called `fcntl.flock(fd2, LOCK_EX | LOCK_NB)`. Because Linux/Termux PRoot `flock(2)` locks belong to an open file description rather than a PID, `fd2` immediately raised `BlockingIOError: [Errno 11] Resource temporarily unavailable`, re-raised as `RuntimeError("Another MusicVault process holds the database lock.")`, printed to stderr as `[✗] Another MusicVault process holds the database lock.` with exit code `2`.

### Proof that the refusal occurred strictly before any write or journal intent

- In `musicvault/cli/v225.py`, line `1525` (`with database_lock(...)`) executes **before** the `for _ in range(rounds):` loop, **before** `read_sheet_snapshot(...)`, **before** `save_sqlite_sheet_record(..., state="started")` (line `1631`), and **before** `execute_live_field_plan(...)` (line `1648`).
- Read-only production diagnostics confirmed on 10 Dec 2026:
  - `/root/.config/musicvault/musicvault.db` mtime remained `Dec 9 05:39`, size `35,786,752` bytes, SHA-256 `c9fbecb34ecb3ab4473613bc94466916a4e5d43e47c5fc1c6a30c8a878096a52`.
  - Existing verified `pre_v227` backups remained intact (`musicvault.db.pre_v227_20261210T054131_715351Z.sqlite` and `musicvault.db.pre_v227_20261210T054314_211343Z.sqlite`, both SHA-256 `9ffa02989e776e00504914cf017e8cccda68b727fd31b340db670780fd844acb`).
  - Gate 2 queue (`sheet_batch_queue_2.2.7_20261210T062603268952Z.json`, file SHA-256 `a988108a4a7627864cc977b7613ecb1d7a382bd0b98f4be2d239509f8e7e9cce`, `queue_sha256` `18a146f0100d25b92fa528ad11b083b2c9ef710b7410b731a5127408d52bec0c`) and approval (`sheet_batch_queue_2.2.7_20261210T062603268952Z.approval.json`, file SHA-256 `f3bf66a04a8ee2da526bc4e5ed27e93c3223124bddbd891aeaae1192cb1dfcba`) remained untouched.
- Immediately following the refusal, `main()`'s `finally:` closed `fd1`, releasing the OS lock so `musicvault status` succeeded immediately.

### Sibling lock-ownership defects found in the same scope

Auditing every `database_lock` call site in `musicvault/` identified four identical CLI/menu self-lock bugs (never caught because prior unit tests invoked handlers directly without `musicvault.__main__.main()`):

1. `musicvault/cli/v225.py` `run_sheet_batches(..., action="rollback")` (line `1304`) — self-locked on CLI rollback.
2. `musicvault/cli/v223.py` `run_master_parent_execute` — called `execute_master_parent_plan` with default `use_database_lock=True`, self-locking in `master_execution_lock` via CLI and menu option `25`.
3. `musicvault/cli/v223.py` `run_master_sheet_execute` — called `execute_master_sheet_plan` with default `use_database_lock=True`, self-locking via CLI and menu option `28`.
4. `musicvault/cli/v223.py` `run_subgenre_execute` & `run_subgenre_rollback` — called `execute_subgenre_move_plan` / `execute_subgenre_rollback_plan` with default `use_database_lock=True`, self-locking in `_execution_guard` via CLI and menu options `41`/`42`.

Direct-call lock coverage gaps were also closed on `run_sheet_batches(..., action="recover")`, `run_sheet_field_plan(..., live=True, apply=True)`, `run_parent_route_batch_execute`, and `run_parent_route_batch_rollback` (apply mode), and the lock scope in `run_sheet_batches` (`run`/`resume`, `rollback`) was extended continuously over preconditions, execution, SQLite journal persistence, and post-write reconciliation.

---

## 2. Minimal Safe Fix & Lock Ownership Contract

We implemented a **single lock-ownership contract with process/thread-scoped ownership tracking** in `musicvault/db_lock.py`:

- **`database_lock(path, *, register_owner=False)`**:
  - Always opens a fresh fd with `O_CREAT | O_RDWR | O_CLOEXEC` (`0600`) on `canonical_lock_path(path)` (`Path(path).resolve().with_suffix(".lock").resolve()`) and executes real non-blocking `fcntl.flock(fd, LOCK_EX | LOCK_NB)`.
  - Remains **strictly non-reentrant** when called directly (`register_owner=False` default), preserving all existing unit tests that simulate contention via `with database_lock(path):` in the same process.
  - When `register_owner=True` (used by `musicvault.__main__.main()` and outermost `ensure_database_lock`), records `(os.getpid(), threading.get_ident(), str(lock_path)) -> fd` under a `threading.Lock`, clearing ownership **before** `os.close(fd)` in `finally:`.
  - Registers `os.register_at_fork(after_in_child=_reset_after_fork)` to reset the guard mutex, clear inherited ownership records, and close duplicated child fds (without `LOCK_UN`) so forked children always contend against the parent's active lock and cannot leak the parent's lock on parent exit.
  - Never unlinks lock files, preserving `flock` inode identity across processes.
- **`ensure_database_lock(path)`**:
  - If `is_database_lock_owned(path)` is `True` (same PID, same thread, same canonical lock path owned by an enclosing outer lock), yields without opening a competing fd and leaves release to the outer owner.
  - Otherwise acquires a real OS lock via `database_lock(path, register_owner=True)`.
- **Why all public entry paths remain protected**:
  - **Real CLI (`musicvault ...` / `python -m musicvault ...`)**: `main()` acquires ONE real OS `flock` (`register_owner=True`) over the entire command lifecycle; inner CLI handlers call `ensure_database_lock(...)` (no self-lock, zero lock gap).
  - **Interactive menu (`musicvault` -> `main_menu`)**: `main()` holds ONE real OS `flock` for the menu session; menu options `61`, `62`, `25`, `28`, `41`, `42` execute cleanly without self-locking.
  - **Direct Python callers** (`run_sheet_batches`, `run_sheet_field_plan(..., apply=True)`, `run_parent_route_batch_execute/rollback`, `run_master_*_execute`, `run_subgenre_execute/rollback`, and core `execute_*` functions): acquire a real OS `flock` whenever no outer CLI lock is owned.
  - **Competing process / independent thread / forked child / distinct database**: never matches `(pid, tid, canonical_lock_path)` and is refused immediately by real OS `fcntl.flock(LOCK_EX | LOCK_NB)` before any write or journal intent.

---

## 3. Changed Files

| File | Change |
| --- | --- |
| `musicvault/db_lock.py` | Added `canonical_lock_path`, `is_database_lock_owned`, `ensure_database_lock`, `register_owner` ownership tracking keyed by `(pid, tid, canonical_path)`, `O_CLOEXEC`, and `os.register_at_fork` child cleanup; kept `database_lock()` strictly non-reentrant with real OS `flock`. |
| `musicvault/__main__.py` | Passed `register_owner=True` on outer CLI `database_lock(config.db_path, register_owner=True)` acquisitions (`preflight` and main dispatch). |
| `musicvault/cli/v225.py` | Bumped `VERSION = "2.2.7.1"`; switched `run_sheet_batches` (`run`/`resume`, `rollback`) to `ensure_database_lock` with continuous lock coverage through read-back/reconcile; guarded `recover` SQLite write and `_run_live_sheet_plan(..., apply=True)` with `ensure_database_lock`. |
| `musicvault/cli/v223.py` | Wrapped `run_master_parent_execute`, `run_master_sheet_execute`, `run_subgenre_execute`, and `run_subgenre_rollback` in `ensure_database_lock` passing `use_database_lock=False` to the inner core executor (zero lock gap, zero CLI/menu self-lock; direct core executor calls unchanged). |
| `musicvault/cli/commands.py` | Wrapped `run_parent_route_batch_execute` and `run_parent_route_batch_rollback` (apply mode) in `ensure_database_lock`. |
| `musicvault/__init__.py`, `setup.py`, `install.sh`, `tests/test_stage1_installer.py` | Version metadata bump `2.2.7` -> `2.2.7.1`. |
| `tests/test_v2271_database_self_lock_hotfix.py` | Added 20 real-entry-point, menu, cross-process/thread/fork/alias lock, sibling-executor, and v2.2.7-compatibility regression tests. |
| `CHANGELOG.md`, `docs/REPORT_v2.2.7.1.md` | Release notes and operator handoff report. |

---

## 4. Red/Green Reproduction & Test Verification

**Environment:** Termux Debian PRoot (`Linux localhost 6.17.0-PRoot-Distro #1 SMP PREEMPT_DYNAMIC aarch64 GNU/Linux`), Python `3.13.5`, isolated clone, isolated virtualenv (`pytest 9.2.0`), isolated `HOME` / `MUSICVAULT_CONFIG_DIR` / `MUSICVAULT_DEFAULT_EXPORT_DIR` / DB, fake Google Sheets/Drive transports (0 real network calls or Google writes).

### Red -> Green real CLI reproduction (2-row / 3-cell Gate 2 shape)

- **RED (unmodified `origin/release/v2.2.7` @ `b5ef2635`)**:
  - Real console script `.venv/bin/musicvault sheet-batches --action prepare|preview|approve` succeeded (`rows=2, cells=3`, `local_acoustic`).
  - Real console script `.venv/bin/musicvault sheet-batches --action run ...` and `python -m musicvault sheet-batches --action run ...` both failed immediately with `rc=2`, `STDERR: [✗] Another MusicVault process holds the database lock.`, `0` fake Sheet writes, `0` SQLite `rollback_manifests` rows, `0` audit rows, and immediate `musicvault status` `rc=0`.
- **GREEN (patched `2.2.7.1`)**:
  - Real console script `.venv/bin/musicvault sheet-batches --action run ...` succeeded with `rc=0`: `Status: applied_verified rows=2 cells=3`, `Read-back: verified verified=3 mismatched=0`, exact 3 cell writes (`E3=170`, `F3=1B`, `F2=3A`), 0 unrelated writes, durable SQLite `started` -> `verified` + rollback manifest + apply marker.
  - Repeat run via `python -m musicvault sheet-batches --action run ...`: `rc=0`, `gate2_pilot-b001 is already verified; it is never replayed.`, `0` additional writes.
  - Cross-process test: independent `subprocess.Popen` holding real `database_lock(db_path)` blocked `python -m musicvault sheet-batches --action run ...` (`rc=2`, `Another MusicVault process holds the database lock.`, 0 writes, 0 SQLite manifests); releasing the holder (without deleting the lock file) immediately unblocked the same command (`rc=0`, 3/3 verified).

### Test commands & results

| Suite | Command | Result |
| --- | --- | --- |
| New v2.2.7.1 hotfix regressions | `pytest -v tests/test_v2271_database_self_lock_hotfix.py` | **20 passed, 0 failed, 0 skipped** (32.01s) |
| Full existing + new test suite | `pytest -q --tb=short` | **1,529 passed, 0 failed, 0 skipped** (870.12s / 14m 30s) |

---

## 5. Gate 2 Artifact Compatibility & Limitations

### Existing approved Gate 2 queue/approval reuse verdict

- **Compatible unchanged:** Because v2.2.7.1 changes only lock ownership and bumps app metadata (`2.2.7` -> `2.2.7.1`) while preserving `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"` and `SCHEMA_VERSION = 4`, synthetic authentic v2.2.7 queue and approval fixtures passed `is_queue_compatible()`, `discover_sheet_queues()`, `reconcile`, `run` (3/3 verified), and repeat `run` (0 writes) with **zero modification to original queue/approval bytes**.
- Pre-v2.2.7 queues (`v2.2.6_sheet_batch_queue`, `v2.2.6.1_sheet_batch_queue`) remain strictly refused (`incompatible_legacy_queue`).
- **Mandatory precondition before execution:** Run read-only `sheet-batches --action reconcile` first on the existing queue to verify `Uncertain rows: 0`, `Totals reconcile: True`, and all 3 cells still at expected before-values (`expected_before: 3`). If `reconcile` shows any uncertain or unexpected state, **stop and run read-only `recover` — do not replay**.

### Limitations & known unresolved out-of-scope items

- Offline/isolated tests with fake Google transports prove CLI lock ownership and executor wiring, **not** live Google Sheets/Drive production execution. Gate 2 remains unpassed until live 3/3 read-back and 0-write repeat run succeed on the owner's device.
- **Reported out-of-scope observation (`DRY_RUN` in `sheet-batches`):** Unlike `vault-folder-execute`, `sheet-row-repair --apply`, `sheet-setup --apply`, and `key-sync --apply` (which explicitly check `config.dry_run`), `sheet-batches --action run` and `execute_approved_tracks_writes` in v2.2.7 rely on explicit digest approval and do not gate on `config.dry_run`. Per hotfix scope, this existing behavior was not altered; the owner commands below still keep `.env` unchanged (`DRY_RUN=True`) and pass `DRY_RUN=False` inline only on the single approved write command.
- **Legacy writer & provider caveats remain unchanged from v2.2.7:** Do **not** use legacy `sheets-sync --apply-tracks` or `master-sheets-execute` for Gate 2; use only `sheet-batches`. Disabled/uncleared providers (`SonoVault`, `Audiometa`) remain held per v2.2.7 licensing policy. Gate 2 writes only `local_acoustic` BPM/key values as a write-path test, not independent musical accuracy verification.

---

## 6. Owner-Only Deployment & Gate 2 Recovery Commands

> **All commands below were verified against v2.2.7.1 `--help` and source.** Use **only** `.venv/bin/musicvault` (never `/usr/local/bin/musicvault`). Do not edit `.env`. Existing `pre_v227` backups and untracked files in `/root/Music-Organiser-Google-Drive-` remain untouched.

### Step A — Fresh verified backup on existing v2.2.7 & hash record

```bash
cd /root/Music-Organiser-Google-Drive-
.venv/bin/musicvault backup --label pre_v2271
sha256sum ~/.config/musicvault/musicvault.db \
  ~/.config/musicvault/musicvault.db.pre_v2271_*.sqlite \
  /sdcard/Download/MusicVault/Exports/sheet_batch_queue_2.2.7_20261210T062603268952Z.json \
  /sdcard/Download/MusicVault/Exports/sheet_batch_queue_2.2.7_20261210T062603268952Z.approval.json
```

### Step B — Checkout verified `release/v2.2.7.1`, editable reinstall, verify version & status

```bash
cd /root/Music-Organiser-Google-Drive-
git fetch origin release/v2.2.7.1
git rev-parse origin/release/v2.2.7.1
git checkout --detach origin/release/v2.2.7.1
.venv/bin/pip install --no-build-isolation --no-deps -e .
(cd /tmp && /root/Music-Organiser-Google-Drive-/.venv/bin/musicvault --version)
.venv/bin/musicvault status --export-json /sdcard/Download/MusicVault/Exports/status_pre_gate2_v2271.json
```

Expected: `musicvault 2.2.7.1`, schema version `4`, DB integrity OK, `0` active jobs, `DRY_RUN=True`, untracked files still intact (`git status --short`).

### Step C — Mandatory read-only reconciliation & preview of existing Gate 2 queue

```bash
Q="/sdcard/Download/MusicVault/Exports/sheet_batch_queue_2.2.7_20261210T062603268952Z.json"
.venv/bin/musicvault sheet-batches --action reconcile --queue-path "$Q" --tab Tracks
.venv/bin/musicvault sheet-batches --action preview --queue-path "$Q" --batch-id gate2_pilot-b001 --tab Tracks
```

- **Continue to Step E ONLY if:** `Uncertain rows: 0`, `Totals reconcile: True`, `gate2_pilot-b001` shows `cells={'expected_before': 3}` (all 3 cells still blank), and `preview` shows exactly the 2 approved rows / 3 `local_acoustic` cells (`Tracks!E1390 '' -> '170'`, `Tracks!F1390 '' -> '1B'`, `Tracks!F19 '' -> '3A'`).
- **If ANY uncertain row or non-before cell appears, STOP and run read-only recovery (do NOT replay):**

```bash
.venv/bin/musicvault sheet-batches --action recover --queue-path "$Q" --batch-id gate2_pilot-b001 --tab Tracks
```

### Step D — Fallback ONLY if a fresh queue/approval is needed (skip if Step C is clean)

```bash
.venv/bin/musicvault sheet-batches --action prepare --scope source \
  --file-id 1b-U5Y0U4EN-_4xgn0C7keHq5k00kbZZ3 \
  --file-id 1uVTgu5XBIHRZXTjb31muyos8d5m994qA \
  --label gate2_pilot --tab Tracks --export
# Inspect printed Queue file and Queue digest, then verify exact 2 rows / 3 cells:
.venv/bin/musicvault sheet-batches --action preview \
  --queue-path <NEW_QUEUE_FILE> --batch-id gate2_pilot-b001 --tab Tracks
# Approve only after personally verifying 3/3 cells and non-empty local_acoustic provenance:
.venv/bin/musicvault sheet-batches --action approve \
  --queue-path <NEW_QUEUE_FILE> --confirm-sha256 <NEW_QUEUE_DIGEST> --batch-id gate2_pilot-b001
```

### Step E — Owner-authorized one-batch live Gate 2 run (the ONLY write command)

```bash
Q="/sdcard/Download/MusicVault/Exports/sheet_batch_queue_2.2.7_20261210T062603268952Z.json"
DRY_RUN=False .venv/bin/musicvault sheet-batches --action run \
  --queue-path "$Q" --batch-id gate2_pilot-b001 --tab Tracks
```

Pass criteria: `Status: applied_verified rows=2 cells=3`, `Read-back: verified verified=3 mismatched=0`, `0` unrelated cells written.

### Step F — Repeat-run idempotence & post-run read-only verification

```bash
Q="/sdcard/Download/MusicVault/Exports/sheet_batch_queue_2.2.7_20261210T062603268952Z.json"
DRY_RUN=False .venv/bin/musicvault sheet-batches --action run \
  --queue-path "$Q" --batch-id gate2_pilot-b001 --tab Tracks
.venv/bin/musicvault sheet-batches --action reconcile --queue-path "$Q" --tab Tracks
.venv/bin/musicvault status --export-json /sdcard/Download/MusicVault/Exports/status_post_gate2_v2271.json
```

Expected: repeat run prints `gate2_pilot-b001 is already verified; it is never replayed.` (0 writes); `reconcile` shows `Verified rows: 2`, `Uncertain rows: 0`, `Totals reconcile: True`.
