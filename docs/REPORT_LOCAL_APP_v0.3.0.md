# MusicVault Local v0.3.0 — Move Review & Approval Report

**Status:** Candidate only — **Release Gate: HOLD until owner validation**  
**Date:** 2026-12-13  
**Candidate Branch:** `app/local-v0.3.0-move-review-candidate`  
**App Version:** `0.3.0-alpha.1`  
**Engine Package Version:** `2.2.8.1` (unchanged) · **`SCHEMA_VERSION = 4`** (unchanged)  
**Live Owner Mutations Performed:** `0` (zero Drive moves, zero Sheet writes, zero paid AI/provider calls, zero production DB/venv edits)

---

## 1. Base Verification & Ancestry Reconciliation

Remote tips were inspected via `git ls-remote origin` prior to editing:

| Ref | Verified Remote SHA | Role |
|---|---|---|
| `origin/release/v2.2.9-rc3` | `65688ce3fb0323082fbabb156af7752150c098e5` | Verified RC3 engine reference (exact match to brief) |
| `origin/app/local-v0.2.0-candidate` | `c9b20b52387c71fd56de77fab8a1b639fbadbb72` | Verified Local App v0.2.0 base (diverged from `5b3f10f`, `v2.2.8.1`) |
| Merge-base (`release/v2.2.8.1`) | `5b3f10f631d4d7c42e17c70fc23b158fc2705f27` | Common ancestor |
| `origin/main` | `1c9499000e89a5f502452a2d9f4dcf382be50b4e` | Untouched |

**Integration strategy:** Because `app/local-v0.2.0-candidate` branched off `v2.2.8.1` (`5b3f10f`), replacing the engine with the older app branch would have discarded `release/v2.2.9-rc3`. Instead, we created a fresh isolated worktree (`/root/mv_local_v030`) on `app/local-v0.3.0-move-review-candidate` from `origin/release/v2.2.9-rc3` (`65688ce`) and merged `origin/app/local-v0.2.0-candidate` (`c9b20b5`) cleanly (commit `8a44bc2`). Only two files overlapped (`musicvault/core/matcher.py` auto-merged with zero conflicts, preserving both RC3 placeholder identity checks and v0.2.0 pure `lru_cache` memoization; `CHANGELOG.md` merged cleanly preserving both histories).

---

## 2. Architecture & Engine Compatibility

**No second routing or move engine was created.** Every move assessment, plan digest, revalidation, folder provisioning check, Drive PATCH, read-back, local membership update, reconciliation, and rollback flows through the existing canonical modules (`routing.py`, `parent_route_batch.py`, `master_parent.py`, `master_plan.py`, `manual_state.py`, `manual_classify.py`, `vault_folders.py`).

### Key Components Added / Updated
- **`musicvault/core/move_review.py` (new):**
  - Canonical, library-scoped, file-locked atomic review ledger (`move_review_state.json` via `temp + fsync + os.replace` under `fcntl.flock`), stored outside SQLite so `SCHEMA_VERSION = 4` remains untouched.
  - Timestamp-independent `compute_evidence_digest(...)` and `compute_proposal_digest(...)` so persistent rejections survive reloads, restarts, refreshes, replans, and new run timestamps while materially changed evidence/destination/version/manual snapshots return to explicit re-review (`stale`, never silently approved).
  - Canonical `is_proposal_rejected(...)` contract shared by both Local App and CLI.
  - Canonical manual correction helpers (`preview_manual_correction`, `apply_manual_correction`) delegating directly to `manual_classify.apply_manual_classification` with validated taxonomy (`genre.py`), existing `USER_LOCKED` protection, fsynced JSONL journaling, zero Sheet overwrites, and zero auto-approval of the resulting fresh proposal.
  - Positive/negative review label export (`export_review_labels`) for future deterministic provider/genre quality analysis (never auto-retrains or alters confidence thresholds).
- **Minimal guarded engine integration:**
  - `musicvault/core/parent_route_batch.py`: auto-loads canonical review state read-only during `build_parent_route_batch_plan` (holding rejected proposals as `review_rejected_parent_proposal`) and re-checks immediately before `drive.move_file` in `execute_parent_route_batch_plan` (holding as `held_recheck` / `blocked_by_operator_review_rejection`). Also passes `seed_defaults=False, ephemeral_defaults=True` to `load_artist_rules` so read-only SQLite handles never attempt writes during planning.
  - `musicvault/core/master_parent.py`: forwards `enforce_licensing`, `review_state`/`review_state_path`, and optional safe-boundary `cancel_check` between internal batches (`<= 25` files).
  - `musicvault/core/master_plan.py`: fixes `MasterProgress.throughput_per_minute()` so burst microsecond recordings never report impossible million-per-minute throughput; uses wall-clock elapsed fallback (`>= 0.25s`) or `None`.
- **Local App v0.3.0 Backend (`musicvault/local_app/move_review_service.py`, `server.py`, `__init__.py`):**
  - Complete exact-ID candidate inventory across Source-to-Vault and Vault-correction scopes with zero truncation/duplication and mutually exclusive partition reconciliation (`ready`, `deferred`, `missing_folder`, `already_correct`, `held`, `unknown`), supporting `live_preflight`, `cached_plan_export` (`--plan`), and offline `local_db_snapshot`.
  - Guarded batch execution workflow: generates a fresh canonical `master-parent-plan` for exact approved IDs, verifies every item against its review snapshot (invalidating drifted approvals back to review), enforces `batch_size <= 25`, separates missing-folder creation (`approve_folder_keys`), creates and verifies an online SQLite backup (`quick_check` + `integrity_check` + SHA-256) before live execution, acquires OS `database_lock` to prevent CLI/browser races, deduplicates double-taps via `idempotency_key`, exports versioned plan/journal/report/rollback artifacts, and falls back honestly to `preview_export_only` mode with CLI handoff whenever live transports are unavailable.
  - Security: strictly read-only (`405` on all mutations) by default; explicit `--enable-review-writes` / `--enable-live-moves` opt-in protects `/api/v1/move-review/*` POST routes with local `Host`/`Origin`/`Sec-Fetch-Site` guards, HttpOnly `SameSite=Strict` session auth, per-session `X-MusicVault-CSRF` header, strict Pydantic (`extra="forbid"`) schemas, and allowlisted export downloads.
- **Phone & Desktop UI (`index.html`, `styles.css`, `app.js`, `sw.js`):**
  - Top-level **Move Review** tab (Candidates, Approved Queue, Execution & Exports) preserving all v0.2.0 tabs/metrics, zero `innerHTML`, zero hardcoded `http://`/`https://` literals, touch-friendly controls, sticky batch tray, persistent selection across filters/pages with explicit off-page callout, destination grouping, Mark Incorrect + Manual Lock Correction modal, and live journal progress/recovery UI.

---

## 3. UI Layout Evidence (Phone Portrait & Desktop)

- Android Portrait (390px target): [ui_local_v030_phone.svg](file:///root/mv_local_v030/docs/ui_local_v030_phone.svg)
- Desktop (1200px target): [ui_local_v030_desktop.svg](file:///root/mv_local_v030/docs/ui_local_v030_desktop.svg)
- Interactive DOM verification (`tools/smoke_dom_v030.js`): **18/18 checks passed, 0 console/window errors** against live captured FastAPI payloads.

---

## 4. Changed Files Summary

- **New:**
  - `musicvault/core/move_review.py`
  - `musicvault/local_app/move_review_service.py`
  - `tests/test_local_app_v030_move_review.py`
  - `tools/smoke_dom_v030.js`
  - `docs/README_LOCAL_APP_v0.3.0.md`
  - `docs/REPORT_LOCAL_APP_v0.3.0.md`
  - `docs/TEST_SUMMARY_v0.3.0.txt`
  - `docs/ui_local_v030_phone.svg`
  - `docs/ui_local_v030_desktop.svg`
- **Modified:**
  - `musicvault/core/parent_route_batch.py`
  - `musicvault/core/master_parent.py`
  - `musicvault/core/master_plan.py`
  - `musicvault/local_app/__init__.py`
  - `musicvault/local_app/server.py`
  - `musicvault/local_app/static/index.html`
  - `musicvault/local_app/static/styles.css`
  - `musicvault/local_app/static/app.js`
  - `musicvault/local_app/static/sw.js`
  - `docs/CHANGELOG_LOCAL_APP.md`
  - `tests/test_local_app_v010.py`, `tests/test_local_app_v011.py`, `tests/test_local_app_v020.py` (app version/SW cache pin updated `0.2.0-alpha.1` → `0.3.0-alpha.1` only; engine `2.2.8.1` and `SCHEMA_VERSION = 4` unchanged)

---

## 5. Test Totals & Explicit Blockers

- **Full pytest suite:** **1,691 passed, 0 failed, 0 skipped** (`18m 42s`).
- **v0.3.0 Move Review acceptance tests (1–6):** **8/8 passed** (`18.56s`).
- **Prior Local App regressions (v0.1.0–v0.2.0):** **32/32 passed**.
- **Parent-route & master-parent engine regressions (`v217`/`v222`/`v223`):** **516/516 passed**.
- **Interactive DOM smoke (`smoke_dom_v030.js`):** **18/18 passed, 0 errors**.
- **Explicit blockers / non-live caveats:**
  1. Live Google Drive / Google Sheets API integration was tested strictly with offline deterministic mocks; live credentials and owner Drive/Sheet state were never touched (`0` live mutations).
  2. No headless Chromium browser binary is installed in this container; DOM logic/events were verified in `jsdom` and visual layout requires final phone Chrome confirmation during owner Stage 1 validation.
  3. Audio preview was intentionally deferred so Move Review & persistent rejection reliability ship without delay (existing Drive open links are surfaced when authorized).

---

## 6. Owner Validation Procedure & Release Gate

**Release Gate: HOLD** until owner completes both stages in `docs/README_LOCAL_APP_v0.3.0.md`:
1. **Stage 1 (Preview & Persistence against Snapshot — 0 live mutations):** Launch with `--db ~/mv_v030_preview_snapshot.db --enable-review-writes --port 8873`, verify full candidate pool, search/filters, persistent selection, persistent rejection survival across restart, manual correction preview/lock, and exports.
2. **Stage 2 (Controlled 1–4 Item Live Pilot — explicit opt-in only):** Launch with `--db ~/.config/musicvault/musicvault.db --enable-live-moves --port 8873`, refresh live preflight, approve 1–4 verified tracks, inspect fresh manifest + backup verification, execute, and verify Drive read-back & updated Source/Vault counts.

**Rollback:** Stop the candidate process (`Ctrl+C`) and resume `~/mv_local_v020` on port `8872` (or `~/mv_local_v011` on `8767`). For any live Drive move pilot, use the exported `mv_rollback_*.json` manifest or `musicvault master-parent-rollback --manifest-id <ID>` (DB backups do not undo Drive moves).
