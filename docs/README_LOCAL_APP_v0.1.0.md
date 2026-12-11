# MusicVault Local v0.1.0 Alpha — Visual Foundation

> **Independent Local App Release:** `0.1.0-alpha.1` (Engine baseline preserved at `2.2.8.1`, `SCHEMA_VERSION = 4`, `QUEUE_VERSION = "v2.2.7_sheet_batch_queue"`).
> **Mode:** Strictly **read-only**, localhost-only (`127.0.0.1`), zero cloud writes, zero live Google Sheets/Drive calls, zero DB mutations.

MusicVault Local provides a mobile-first dark web UI around the existing MusicVault Python engine so you can inspect library coverage, tracks, reconciliation status, routing observations, and engine activity from your Android browser in Termux without running dozens of CLI commands or manually inspecting JSON/CSV exports.

The existing `musicvault` CLI remains untouched and fully functional as your primary operational and fallback interface.

---

## 1. Quickstart on Android Termux (Isolated Checkout & Virtualenv)

Do **not** install into your production `/root/Music-Organiser-Google-Drive-` checkout or `.venv`, and do **not** copy `.env` or `token.json` into the app workspace.

### One-Time Setup

```bash
# 1. Clone into a separate directory on branch app/local-v0.1.0
git clone https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git ~/musicvault-local-app
cd ~/musicvault-local-app
git checkout app/local-v0.1.0

# 2. Create an isolated Python virtualenv (does not touch your CLI .venv)
python3 -m venv .venv
source .venv/bin/activate

# 3. Install MusicVault + pinned optional local-app web dependencies
pip install --upgrade pip
pip install -e .
pip install -r musicvault/local_app/requirements-local-app.txt
```

> **Termux / aarch64 Note:** The pinned dependency set in `musicvault/local_app/requirements-local-app.txt` (`fastapi==0.167.0`, `uvicorn==0.56.0`, `starlette==1.10.0`, `pydantic==2.14.4` with `pydantic_core==2.50.5`, `anyio==4.16.0`, `h11==0.16.0`, `click==8.5.1`, `httpx==0.29.0`) was verified on this Termux Debian Python 3.13.5 aarch64 host using prebuilt wheels without requiring a Rust compiler or Node build toolchain on device.

### Short Start Command (After Setup)

Always pass your existing SQLite database explicitly via `--db`. The app opens it strictly with `file:<path>?mode=ro` and `PRAGMA query_only = ON` and will **refuse** to start if the file does not exist (never creates or initializes a DB):

```bash
~/musicvault-local-app/.venv/bin/musicvault-local \
  --db ~/.config/musicvault/musicvault.db \
  --config-dir ~/.config/musicvault
```

Optional shell alias (add to `~/.bashrc` for a single short command):

```bash
alias mv-ui='~/musicvault-local-app/.venv/bin/musicvault-local --db ~/.config/musicvault/musicvault.db --config-dir ~/.config/musicvault'
```

Default URL: **<http://127.0.0.1:8765>**

### Supported CLI Flags (`musicvault-local`)

| Flag | Default | Description |
|---|---|---|
| `--db PATH` | *(required)* | Explicit path to an existing MusicVault SQLite DB (read-only; never created). |
| `--config-dir PATH` | *(optional)* | Read-only config directory for policy & `live_progress.json` telemetry. Never writes or refreshes tokens. |
| `--export-dir PATH` | *(optional)* | Read-only export directory for checking local export manifest history. |
| `--host HOST` | `127.0.0.1` | Bind address. Non-loopback hosts (e.g. `0.0.0.0`) are rejected with exit code `2`. |
| `--port PORT` | `8765` | Local TCP port (`1..65535`). |
| `--demo-mode` | `false` | Explicitly badges UI & `/api/v1/health` as synthetic demo data. |
| `--version` | — | Prints `MusicVault Local 0.1.0-alpha.1` and exits `0`. |

### Stop, Reconnect, Port Conflicts & Optional `tmux`

- **Stop cleanly:** Press `Ctrl+C` in the Termux session running `musicvault-local`.
- **Port conflict (`8765` already in use):** Start on another loopback port:
  ```bash
  ~/musicvault-local-app/.venv/bin/musicvault-local --db ~/.config/musicvault/musicvault.db --port 8766
  ```
- **Reconnect after browser sleep:** Reload `http://127.0.0.1:8765` (or tap **Retry / Refresh** in the UI). If Android killed Termux in the background, restart `musicvault-local` in Termux first.
- **Optional `tmux` session (convenience only — Android battery management may still suspend Termux):**
  ```bash
  tmux new-session -d -s mvui '~/musicvault-local-app/.venv/bin/musicvault-local --db ~/.config/musicvault/musicvault.db --config-dir ~/.config/musicvault'
  # Attach to view logs or stop:
  tmux attach -t mvui
  # Kill session:
  tmux kill-session -t mvui
  ```

---

## 2. Android Chrome Home-Screen Shortcut & Honest PWA Limitations

1. Start `musicvault-local` in Termux.
2. Open **Chrome for Android** and navigate to `http://127.0.0.1:8765`.
3. Tap the Chrome menu (`⋮`) → **Add to Home screen** (or **Install app** if Chrome offers it for `127.0.0.1`).

**Honest Limitations:**
- **Not a standalone APK:** Opening the home-screen shortcut does **not** automatically start Termux or `musicvault-local`. You must start the local server in Termux first.
- **Installability varies by browser:** Android Chrome treats `127.0.0.1` as a potentially trustworthy origin for Service Workers and `manifest.webmanifest`, but depending on Chrome version it may create a home-screen shortcut rather than a full standalone WebAPK.
- **Offline cache behavior:** The bundled Service Worker (`sw.js`) caches **only** versioned static shell files (`index.html`, `styles.css`, `app.js`, `manifest.webmanifest`, `icon.svg`, local `vendor/chart.umd.min.js`). It **never** caches `/api/*` responses and never displays fake fresh library counts when the server is stopped.

---

## 3. Upgrade, Rollback & CLI Fallback (Zero Engine Risk)

Because `~/musicvault-local-app` lives in its own git clone and `.venv`:
- **Upgrade app only:** `cd ~/musicvault-local-app && git pull && .venv/bin/pip install -e .`
- **Roll back app:** `cd ~/musicvault-local-app && git checkout <previous-commit-or-tag>` — or simply stop and delete `~/musicvault-local-app`.
- **Zero impact on engine:** Your active CLI checkout (`/root/Music-Organiser-Google-Drive-`), CLI `.venv`, SQLite DB, `.env`, and `token.json` are never modified.
- **CLI Fallback:** All live operations (scanning, research, live Google Sheets preflight/apply, Drive moves, `bpm-type-audit`, `sheet-batches`) continue via the existing `musicvault` CLI.

---

## 4. Owner-Run Read-Only Smoke Checklist (Before Pointing at Production DB)

1. Record SHA-256 of your production DB before starting:
   ```bash
   sha256sum ~/.config/musicvault/musicvault.db
   ```
2. Verify `musicvault-local` refuses non-loopback binding and missing DBs:
   ```bash
   ~/musicvault-local-app/.venv/bin/musicvault-local --db /tmp/nonexistent.db  # expects exit 2, file not created
   ~/musicvault-local-app/.venv/bin/musicvault-local --db ~/.config/musicvault/musicvault.db --host 0.0.0.0  # expects exit 2
   ```
3. Launch against your production DB (read-only), open `http://127.0.0.1:8765`, inspect Dashboard, Library, Track Detail, Reconciliation, Routing, and Activity, then stop with `Ctrl+C`.
4. Confirm SHA-256 of `~/.config/musicvault/musicvault.db` is unchanged (assuming no concurrent CLI write job ran) and that zero `.wal`/`.shm` side effects were created by the app.

---

## 5. Architecture & Security Summary

- **Backend:** Thin FastAPI + Uvicorn wrapper (`musicvault/local_app/server.py`, `adapter.py`) delegating authority evaluation to canonical read-only engine contracts (`Database(..., initialize=False, read_only=True)`, `load_authority_records`, `track_authority`, `compute_completion_metrics`, `values_agree`, `canonical_camelot`).
- **SQLite Safety:** Opens exclusively via `sqlite3.connect("file:<path>?mode=ro", uri=True, timeout=3.0)` + `PRAGMA query_only = ON` + `PRAGMA busy_timeout = 3000`. Never uses `immutable=1` (WAL-safe concurrent reads). Short per-request read connections closed immediately.
- **HTTP Hardening:**
  - Bound to `127.0.0.1` only.
  - Validates `Host` (`127.0.0.1[:port]`, `localhost[:port]`) and `Origin` (rejects cross-origin requests with `403`).
  - Rejects all mutating methods (`POST`, `PUT`, `PATCH`, `DELETE`) with `405`.
  - Sets `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, and `Cache-Control: no-store` on all `/api/*` responses.
  - Issues an `HttpOnly; SameSite=Strict` random per-process session cookie on `GET /` (never placed in URLs or logs) required by `/api/*`.
  - Explicit allowlist for static assets — never serves `.env`, `token.json`, `.db`, or arbitrary filesystem paths (`404`).
  - Zero external CDNs; Chart.js `4.4.7` (MIT, `vendor/CHARTJS_LICENSE.md`) is bundled locally.
  - Zero `innerHTML` usage in frontend JS (`textContent` / DOM creation only).

---

## 6. Versioned Read-Only API Contract (`/api/v1`)

All responses are JSON with `Cache-Control: no-store`. Unavailable live capabilities explicitly return `null` / `false` (never coerced to `0`).

| Endpoint | Purpose | Key Query Parameters | Freshness / Availability |
|---|---|---|---|
| `GET /api/v1/health` | App/engine versions, DB identity label, schema support, capability flags | — | Live local DB stat + `PRAGMA user_version` |
| `GET /api/v1/overview` | Source+Vault union counts, per-field coverage, canonical completion, parent routing summary | `scope=all\|source\|vault` | Local DB read-only snapshot; live Sheet/Drive counts explicitly `null` |
| `GET /api/v1/coverage` | Detailed per-field coverage & confidence breakdown + reconciliation bucket totals | `scope=all\|source\|vault` | Local DB read-only |
| `GET /api/v1/tracks` | Searchable, filtered, paginated track list using stable Drive `file_id` | `q`, `membership`, `genre`, `subgenre`, `confidence`, `routing_ready`, `discrepancy`, `recon_bucket`, `hold`, `sort`, `order`, `page`, `page_size` (max 100) | Local DB read-only; allowlisted sort keys only |
| `GET /api/v1/tracks/{stable_id}` | Full track authority record, embedded tags, durable decisions, manual locks, candidates, acoustic row, audit log | — | Local DB read-only (`404` if unknown) |
| `GET /api/v1/reconciliation` | Local DB field-level reconciliation across all Source + Vault tracks (durable vs candidate vs lock vs embedded) | `bucket`, `page`, `page_size` | `live_sheet_observed: false`, `canonical_v229_legacy_reconciliation_available: false` |
| `GET /api/v1/reconciliation/{stable_id}` | Per-field reconciliation breakdown for one track | — | Local DB read-only |
| `GET /api/v1/routing` | Observed placements (`vault_correct_parent`, `vault_wrong_parent`, `source_pending`, `membership_conflict`, etc.) & initial vs corrective local-eligible sets | — | `live_drive_preflight_available: false`, `executable_in_alpha: false` |
| `GET /api/v1/sheet-status` | Recorded local Sheet rollback manifest counts & local export manifest count | — | `live_sheet_read_available: false` |
| `GET /api/v1/history` | Timestamped `scan_runs` history (returns `has_history: false` when absent; never fabricated) | — | Local DB `scan_runs` only |
| `GET /api/v1/activity` | Persisted `scan_runs` + optional read-only `live_progress.json` normalized as `finished`/`active`/`stale`/`interrupted`/`unknown` | — | Local DB + optional `live_progress.json` |
| `GET /api/v1/glossary` | Plain-English definitions of metrics, hold codes, and provenance tiers | — | Static contract |

---

## 7. Metric Glossary & Compatibility / Freshness Matrix

### Key Metric Distinctions
- **Union Membership (`Source + Vault`):** Every unique `file_id` in `tracks` / `root_membership`, partitioned into `source_only`, `vault_only`, `overlap_conflict`, and `unknown`.
- **Populated (Embedded):** Raw embedded audio tags present in the file (`embedded_bpm`, `embedded_key`, `embedded_genre`). Never equated with accepted metadata.
- **Accepted / Usable:** Canonical `field_authority["resolved_value"]` produced by the engine under current licensing/corroboration policy.
- **Manual Lock (`protected_manual`):** Explicit owner lock in `manual_field_locks` (or `USER_LOCKED` durable decision). Overrides candidate genre for intended Vault parent placement and blocks automated overwrite.
- **Local Parent Routing Eligible vs Live Executable Ready:** Local eligibility (`parent_routing_eligible_local`) reflects canonical DB parent authority (independent of missing optional subgenre or acoustics). Live executable readiness requires live Google Drive folder verification, which is **unavailable** (`null`) in read-only alpha v0.1.0.
- **Unknown Legacy Provenance:** Existing embedded/legacy metadata lacking current cleared provider provenance. Displayed truthfully as `unknown_legacy_provenance` — **never** treated as wrong or low confidence.

### Engine Compatibility & Feature Availability Matrix

| Capability | Engine `v2.2.8.1` (Current Verified Base) | Future `v2.2.9` Integration (Deferred) |
|---|---|---|
| Read-only SQLite Schema v4 inspection | **Working** (`?mode=ro`, `query_only=ON`) | Supported via capability flags |
| Source + Vault union overview & exact-ID drilldowns | **Working** (canonical `load_authority_records`) | Supported |
| Track browser, detail, manual locks, candidates, acoustics | **Working** | Supported |
| Local DB reconciliation view (durable vs candidate vs lock vs embedded) | **Working** (`live_sheet_observed: false`) | Extended once `v2.2.9` legacy reconciliation merges |
| Live Google Sheets cell preflight / canonical v2.2.9 legacy reconciliation | **Unavailable (fail-closed)** | Deferred to v0.2.0+ after `reconciliation/v229-legacy` approval |
| Live Google Drive folder verification & corrective move execution | **Unavailable (fail-closed)** | Deferred to v0.4.0 via canonical engine journals |
| Manual lock edits, approvals, job launches, Sheet/Drive writes | **Disabled (`405`)** | Deferred to v0.3.0 / v0.4.0 |
