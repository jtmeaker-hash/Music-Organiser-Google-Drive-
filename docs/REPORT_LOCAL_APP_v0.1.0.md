# MusicVault Local v0.1.0 Alpha — Implementation & Verification Report

**Date:** 2026-12-11
**Candidate Branch:** `app/local-v0.1.0`
**Independent App Version:** `0.1.0-alpha.1`
**Verified Engine Base:** `origin/release/v2.2.8.1` (`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`)
**Engine / Schema / Queue Versions:** Unchanged (`__version__ = "2.2.8.1"`, `SCHEMA_VERSION = 4`, `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"`, `serialization_contract = "v2.2.8_typed_bpm"`)

---

## 1. Base Selection & Isolation Proof

### Sibling Branch Inventory & Base Selection
Before creating `/root/mv_local_v010`, all remote branches were inventoried:
- `origin/release/v2.2.8.1` (`5b3f10f631d4d7c42e17c70fc23b158fc2705f27`) — verified stable production release (selected as base).
- `origin/reconciliation/v229-legacy` (`55961ed10a7851c8d895fa9ae9c1be5732b53395`) — unapproved candidate branch (NOT merged; capability flag `canonical_v229_legacy_reconciliation_available: false` fails closed).
- `origin/freebuff/v229-ai-key-recovery` (`1150676d887de1439c42fa911fa6409c26bd6214`) — unapproved candidate branch (NOT merged).
- `origin/main` (`1c9499000e89a5f502452a2d9f4dcf382be50b4e`) — untouched.

### Production Non-Mutation Proof
All work executed in isolated clone `/root/mv_local_v010` and isolated virtualenv `/root/mv_local_v010/.venv`. Zero edits were made to `/root/Music-Organiser-Google-Drive-`, its `.venv`, `/root/.config/musicvault/*`, or `/root/.openrouter_key`:

| Asset | Pre-Work Fingerprint | Post-Work Fingerprint | Status |
|---|---|---|---|
| `/root/Music-Organiser-Google-Drive-` HEAD | `5b3f10f631d4d7c42e17c70fc23b158fc2705f27` | `5b3f10f631d4d7c42e17c70fc23b158fc2705f27` | Unchanged |
| `/root/.config/musicvault/musicvault.db` | `d76c38f5d4009f9a25a5665b783e8884fb18b1d72de05bf17b9296368c4a7acb` | `d76c38f5d4009f9a25a5665b783e8884fb18b1d72de05bf17b9296368c4a7acb` (no `-wal`/`-shm`) | Unchanged |
| `/root/.config/musicvault/.env` | `75c17304552ce9ef193dd2cbef6e4258b5cf824de59ee891305f9bbbdb7ec235` | `75c17304552ce9ef193dd2cbef6e4258b5cf824de59ee891305f9bbbdb7ec235` | Unchanged |
| `/root/.config/musicvault/token.json` | `8080d1f14ca5d8f940fc9d0ebfa4ce73569384811501dbebe2b84362e5596685` | `8080d1f14ca5d8f940fc9d0ebfa4ce73569384811501dbebe2b84362e5596685` | Unchanged |
| `/root/.openrouter_key` (stat-only, never opened) | `mode=0o600, is_file=True, is_symlink=False, size=73` | `mode=0o600, is_file=True, is_symlink=False, size=73` | Unchanged |

---

## 2. Changed & Added Files

| File | Purpose |
|---|---|
| `musicvault/local_app/__init__.py` | Independent app metadata (`APP_NAME`, `APP_VERSION = "0.1.0-alpha.1"`, `API_VERSION = "v1"`). |
| `musicvault/local_app/adapter.py` | Strict read-only SQLite + canonical engine adapter (`?mode=ro`, `PRAGMA query_only = ON`, no create-on-missing, no `immutable=1`, WAL-safe). Delegates authority to `load_authority_records`, `track_authority`, `compute_completion_metrics`, `values_agree`, `canonical_camelot`. |
| `musicvault/local_app/server.py` | Localhost-only (`127.0.0.1`) FastAPI + Uvicorn app, Host/Origin validation, `405` on mutating methods, CSP/security headers, `SameSite=Strict` `HttpOnly` session cookie, allowlisted static serving, `musicvault-local` CLI entrypoint. |
| `musicvault/local_app/requirements-local-app.txt` | Pinned isolated optional web dependencies verified on Termux Debian Python 3.13.5 aarch64. |
| `musicvault/local_app/static/index.html` | Mobile-first dark PWA shell with bottom navigation (`Dashboard`, `Library`, `Engine`, `Reconciliation`, `Activity`) + secondary `Sheet` / `Routing` / `Settings` views. |
| `musicvault/local_app/static/styles.css` | Accessible dark theme (`360px+` portrait/landscape, no horizontal scroll, semantic green/amber/red badges with text labels). |
| `musicvault/local_app/static/app.js` | Zero-build vanilla JS frontend (`textContent`/DOM APIs only, zero `innerHTML`, zero CDNs, exact-ID drilldowns, Chart.js rendering). |
| `musicvault/local_app/static/manifest.webmanifest` | PWA manifest for Android Chrome home-screen shortcut. |
| `musicvault/local_app/static/sw.js` | Versioned static-shell-only service worker (explicitly bypasses `/api/*`, never caches private API data). |
| `musicvault/local_app/static/icon.svg` | Bundled vector app icon. |
| `musicvault/local_app/static/vendor/chart.umd.min.js` | Locally bundled Chart.js `4.4.7` (SHA-256 `206b6e8bb00fc7bba2c7ee80ca41db3e9e05ba7be0aa35abeba9cfd5357f5d0e`). |
| `musicvault/local_app/static/vendor/CHARTJS_LICENSE.md` | MIT license for bundled Chart.js. |
| `setup.py` | Added `include_package_data=True`, `package_data` for static assets, `extras_require={"local-app": ...}`, and `musicvault-local` console script. Left `version="2.2.8.1"` and `install_requires` untouched. |
| `tests/test_local_app_v010.py` | 7 comprehensive offline unit, parity, WAL, security, Uvicorn live-port, and packaging tests. |
| `docs/README_LOCAL_APP_v0.1.0.md` | Termux setup/start/stop/reconnect/tmux/PWA guide, API contract, glossary, compatibility matrix, owner smoke checklist. |
| `docs/REPORT_LOCAL_APP_v0.1.0.md` | This implementation & verification report. |
| `CHANGELOG.md` | Added `Local App 0.1.0-alpha.1` candidate section at top. |

---

## 3. Feature Matrix (Working / Partial / Unavailable)

| Area / Feature | Status | Details |
|---|---|---|
| Read-only SQLite Schema v4 inspection (`?mode=ro`, `query_only=ON`, WAL-safe) | **Working** | Refuses missing DB (zero create-on-missing), refuses unsupported schema (`400`), raises `OperationalError` on accidental write. |
| Dashboard (`GET /api/v1/overview`, `/coverage`) | **Working** | Exact Source + Vault union counts, per-field coverage (populated embedded vs accepted usable vs confidence vs locks vs conflicts), canonical completion, exact-ID drilldown links. |
| Track Browser & Track Detail (`GET /api/v1/tracks`, `/tracks/{stable_id}`) | **Working** | Search, membership/genre/subgenre/confidence/routing/discrepancy/reconciliation/hold filters, bounded pagination (`max 100`), allowlisted sort keys, integer BPM & canonical Camelot, manual locks, candidates, acoustic row, audit log. |
| Local DB Reconciliation (`GET /api/v1/reconciliation`, `/reconciliation/{stable_id}`) | **Partial (Local DB Only)** | Evaluates all Source + Vault tracks across `protected_manual`, `conflicts_review`, `eligible_upgrades_preview_only`, `same_value_provenance_improvements`, `fill_gaps`, `unknown_legacy_provenance`, `weaker_retained`, `unavailable_or_missing`. Explicitly reports `live_sheet_observed: false` and `canonical_v229_legacy_reconciliation_available: false`. |
| Routing & Placement Read View (`GET /api/v1/routing`) | **Partial (Local DB Only)** | Separates `vault_correct_parent`, `vault_correct_nested`, `vault_wrong_parent`, `vault_unclassified_parent`, `source_pending`, `membership_conflict`, and initial Source vs corrective Vault local-eligible IDs. Manual locks override candidate genre for intended parent folder. Live Drive preflight explicitly `false` / `null`. |
| Engine / Activity & History (`GET /api/v1/activity`, `/history`) | **Working** | Reads persisted `scan_runs` + optional `live_progress.json` normalized into `finished`/`active`/`stale`/`interrupted`/`unknown`. Returns `has_history: false` when absent (no fabricated charts). |
| Sheet Status (`GET /api/v1/sheet-status`) | **Partial (Local Manifests Only)** | Shows recorded local Sheet rollback manifests and local export manifest counts; `live_sheet_read_available: false`. |
| Live Google Sheets / Drive Preflight & Canonical v2.2.9 Legacy Reconciliation | **Unavailable (Fail-Closed)** | Not on `v2.2.8.1` base and live network calls are disallowed in alpha v0.1.0. |
| Mutations, Approvals, Manual Lock Edits, Job Launches, Folder/Sheet Writes | **Unavailable (Disabled, HTTP 405)** | Intentionally deferred to v0.3.0 / v0.4.0 via canonical engine services & journals. |

---

## 4. Data Authority, Parity & Snapshot Verification

### Synthetic Fixture Parity (`tests/test_local_app_v010.py`)
- Exact-ID set equality verified between `/api/v1/tracks` and canonical `load_authority_records(Database(path, initialize=False, read_only=True), cfg, scope="all")`.
- Exact-ID set equality verified between `/api/v1/tracks?routing_ready=true` and `{t["file_id"] for t in canon["tracks"] if track_authority(t)["parent_routing_eligible"]}`.
- Verified manual-lock precedence (`ids["locked"]` in Vault folder `["Hardcore"]` with `manual_field_locks(genre="Hardcore")` vs candidate `"Hardstyle"` is classified as `vault_correct_parent` + `protected_manual`, NOT `vault_wrong_parent`).
- Verified optional subgenre + missing BPM/Key/acoustic do NOT create a false parent-routing hold (`parent_routing_eligible_local == True`).
- Verified unknown legacy provenance (`embedded` tags with zero cleared candidates) is classified as `unknown_legacy_provenance` (never falsely marked wrong/low confidence) and open `metadata_conflicts` rows route to `conflicts_review`.
- Verified byte-for-byte SHA-256 invariance of the fixture DB across all API requests, plus concurrent WAL writer commit visibility without blocking.

### Read-Only Verification on Isolated 2,295-Track Snapshot (Distinct From Production DB)
Tested against the isolated read-only snapshot `/root/mv229_reconcile_audit/musicvault_snapshot.db` (NOT the live `/root/.config/musicvault/musicvault.db` file):
- `snapshot_sha256_unchanged`: **`true`**
- `union_membership`: **`2,295`** unique tracks (`837` `source_only`, `1,458` `vault_only`, `0` `overlap_conflict`, `0` `unknown_or_missing`)
- `parent_routing`: `eligible_local_count = 25`, `live_executable_ready_count = null` (`unavailable_read_only_alpha`)
- `observed_placements`: `vault_unclassified_parent: 1442`, `source_pending: 837`, `vault_wrong_parent: 10`, `vault_correct_nested: 6` (sum = `2,295`)
- `recon_bucket_counts`: `unavailable_or_missing: 5752`, `unknown_legacy_provenance: 2528`, `fill_gaps: 746`, `same_value_provenance_improvements: 144`, `conflicts_review: 10` (sum = `9,180` = `2,295 × 4` fields)
- `history_snapshots`: `16` (`scan_runs`), `activity_runs`: `28`

---

## 5. Exact Test Execution Results

All tests executed inside isolated `/root/mv_local_v010/.venv` with isolated `TMPDIR`, `MUSICVAULT_CONFIG_DIR`, `MUSICVAULT_DEFAULT_EXPORT_DIR`, and `OPENROUTER_API_KEY` unset. Zero existing tests or assertions were modified or skipped.

| Suite / Check | Result | Timing |
|---|---|---|
| Focused new suite: `tests/test_local_app_v010.py` | **7 passed, 0 failed** | `17.91s` |
| Full regression Shard 1/4 (30 files, includes `test_local_app_v010.py`) | **235 passed, 0 failed** | `374.76s` |
| Full regression Shard 2/4 (29 files) | **409 passed, 0 failed** | `187.07s` |
| Full regression Shard 3/4 (27 files) | **440 passed, 0 failed** | `265.19s` |
| Full regression Shard 4/4 (27 files) | **484 passed, 0 failed** | `441.66s` |
| **Combined Full Regression Total (all 113 files)** | **1,568 passed, 0 failed, 0 skipped, 0 errors** | — |
| Frontend JS syntax check (`node --check app.js sw.js`) | **Exit 0 (`JS_SYNTAX_OK`)** | `<1s` |
| CLI smoke from `/tmp` (`musicvault --version`, `musicvault-local --version`, `musicvault-local --help`) | **Exit 0** (`musicvault 2.2.8.1`, `MusicVault Local 0.1.0-alpha.1`) | `<1s` |
| Live Uvicorn `127.0.0.1` ephemeral-port startup, cookie auth, `/api/v1/health`, `/api/v1/overview`, Chart.js static fetch, clean shutdown | **Passed** (inside `test_real_uvicorn_localhost_startup_health_and_clean_shutdown`) | `<3s` |

---

## 6. Security, Read-Only & Termux Installation Verification

- **Host / Origin:** Hostile `Host: evil.attacker.com` and cross-origin `Origin: https://evil.attacker.com` return `403`.
- **Method restriction:** `POST`, `PUT`, `PATCH`, `DELETE` on `/api/*` return `405`.
- **Session & Headers:** `/api/*` requires the per-process `HttpOnly; SameSite=Strict` cookie issued by `GET /` (`401` before session init), sets `Cache-Control: no-store`, strict CSP (`default-src 'self'`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`.
- **Traversal & Secret Protection:** `/static/../server.py`, `/static/.env`, `/static/token.json`, `/static/musicvault.db` all return `404`. Zero `http://` or `https://` CDN URLs and zero `innerHTML` calls in packaged static files.
- **Termux aarch64 Wheel Status:** Verified clean install on this Termux Debian PRoot Python 3.13.5 aarch64 host (`fastapi==0.167.0`, `uvicorn==0.56.0`, `starlette==1.10.0`, `pydantic==2.14.4`, `pydantic_core==2.50.5`, `httpx==0.29.0`) with zero native Rust compilation needed. Real Android Chrome interactive viewport testing on the physical phone screen remains **owner-verified on device** using the commands in `docs/README_LOCAL_APP_v0.1.0.md`.

---

## 7. Honest Limitations, Tradeoffs & Blockers

1. **No headless browser / Chromium binary on host:** `chromium`, `google-chrome`, `firefox`, and `playwright` are not installed on this Termux Debian host, so automated pixel screenshots and headless browser DOM tests at `360×800` could not be captured here. Frontend integrity was verified via `node --check`, zero-`innerHTML` / zero-CDN static checks, real Uvicorn HTTP serving of all HTML/CSS/JS/Chart.js/SW assets, and API contract assertions. Visual mobile Chrome verification is pending owner smoke check on Android.
2. **Cold recompute latency on 2,295 tracks (~15s per full-library endpoint):** On this ARM host, calling `load_authority_records` + `_build_track_views` across all `2,295` tracks took `53.38s` across 6 sequential endpoints (`/health`, `/overview`, `/routing`, `/reconciliation`, `/history`, `/activity`). For alpha v0.1.0, correctness and instant WAL visibility were prioritized over caching; a DB/WAL-stat-keyed read-only cache is the top v0.2.0 performance item.
3. **No live Google Sheets or Drive preflight in alpha:** Live cell values and live Drive folder existence are explicitly unavailable (`null`/`false`) until `reconciliation/v229-legacy` is reviewed/merged and an explicit read-only preflight integration is approved.
4. **Manual-lock placement bug caught and fixed during testing:** Initial implementation read `fa["resolved_value"]` for Vault placement even when a manual lock existed (`Hardcore` locked vs `Hardstyle` candidate), misclassifying locked Vault tracks as `vault_wrong_parent`. Fixed in `adapter.py` so `manual_lock_value` takes precedence for `intended_parent_folder` and `observed_placement`.

---

## 8. Suggested v0.2.0 Roadmap (Not Implemented Here)

1. **DB + WAL stat-keyed in-memory read cache** (`(db_mtime_ns, db_size, wal_mtime_ns, wal_size)`) to cut tab-switch latency on 2,295+ tracks from ~15s to <50ms while preserving immediate WAL commit invalidation.
2. **Adapter integration with approved `v2.2.9` legacy reconciliation** (`canonical_v229_legacy_reconciliation_available: true` via capability flag once merged).
3. **Bounded SSE / visibility-gated polling** for live `live_progress.json` engine telemetry without re-running full library planners.
4. **Deferred to v0.3.0 / v0.4.0:** Guarded manual-lock/review actions and explicit two-step approval → canonical engine execution (using existing OS locks, exact-ID preflight, and rollback journals).

---

## 9. Exact Owner Next Steps

1. Review branch `app/local-v0.1.0` and `docs/README_LOCAL_APP_v0.1.0.md`.
2. Follow the isolated setup and read-only smoke checklist in `docs/README_LOCAL_APP_v0.1.0.md` in a separate `~/musicvault-local-app` clone (do NOT touch `/root/Music-Organiser-Google-Drive-` or its `.venv`).
3. Open `http://127.0.0.1:8765` in Android Chrome (portrait `360px+` and landscape) to visually verify Dashboard, Library, Track Detail, Reconciliation, Routing, and Activity, then confirm production DB SHA-256 invariance.
