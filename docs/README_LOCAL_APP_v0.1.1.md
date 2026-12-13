# MusicVault Local v0.1.1 Alpha — Performance & Reliability Hotfix

> **Candidate release:** `0.1.1-alpha.1` (engine baseline preserved at `2.2.8.1`, `SCHEMA_VERSION = 4`).
> **Mode:** strictly **read-only**, localhost-only (`127.0.0.1`), zero cloud writes, zero live Google Sheets/Drive calls, zero DB mutations.
> **Status:** new isolated candidate branch. v0.1.0 remains the owner's running install. Nothing is merged, tagged or installed by this hotfix.
> **Published branch:** `app/local-v0.1.1-candidate` (head docs commit `docs(local-app): correct branch name…`). The local work branch in the build environment is `app/local-v0.1.1`. An empty branch named `app/local-v0.1.1` also exists on the remote because of a push-tool mistake; it contains only main's README commit and no app work. Delete it in GitHub if you prefer one clear name.

v0.1.0 showed a blank dashboard on the owner's Android/Termux device because every dashboard load recomputed the whole canonical library **twice** (overview and coverage each rebuilt state, authority and views) and then repeated that work for every other screen. v0.1.1 builds the canonical library **once per database generation**, shares it with every read-only endpoint, and shows an explicit loading/stale/error state in the browser instead of an empty panel.

---

## 1. Quickstart (isolated checkout and virtualenv)

Do **not** install into the owner's running `/root/mv_local_v010` or `/root/Music-Organiser-Google-Drive-` checkouts and never copy `.env` or `token.json` into the app workspace.

```bash
# 1. Fresh isolated checkout of the candidate branch
git clone https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git ~/mv_local_v011
cd ~/mv_local_v011
git checkout app/local-v0.1.1-candidate

# 2. Isolated virtualenv (does not touch the CLI or v0.1.0 venv)
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e .
pip install -r musicvault/local_app/requirements-local-app.txt
```

### Start on port 8767 (v0.1.0 can keep 8765/8766)

```bash
~/mv_local_v011/.venv/bin/musicvault-local \
  --db ~/.config/musicvault/musicvault.db \
  --config-dir ~/.config/musicvault \
  --port 8767
```

Open **<http://127.0.0.1:8767/>** in Chrome on the device. First load shows "Loading library snapshot…" and then the KPIs; later loads are served from the in-process snapshot.

> **Rollback:** stop the v0.1.1 process (`Ctrl+C`) and restart v0.1.0 exactly as before:
> `~/mv_local_v010/.venv/bin/musicvault-local --db ~/.config/musicvault/musicvault.db --config-dir ~/.config/musicvault --port 8765`
> No database, `.env`, token, Sheet or Drive state is changed by either version, so rollback is a process restart.

### CLI flags (unchanged except version string)

| Flag | Default | Description |
|---|---|---|
| `--db PATH` | *(required)* | Existing SQLite DB, opened `mode=ro` + `query_only=ON`. Never created. |
| `--config-dir PATH` | *(optional)* | Read-only config/policy directory and `live_progress` telemetry. |
| `--export-dir PATH` | *(optional)* | Read-only export manifest history. |
| `--host HOST` | `127.0.0.1` | Any other host is refused with exit code `2`. |
| `--port PORT` | `8765` | Local TCP port. |
| `--demo-mode` | `false` | Badges the UI and `/api/v1/health` as synthetic data. |
| `--version` | — | Prints `MusicVault Local 0.1.1-alpha.1`. |

---

## 2. What changed in v0.1.1

**One canonical build, shared:**

- `ReadOnlyEngineAdapter` keeps a bounded in-process snapshot: canonical state → track views → per-scope overview and coverage payloads, built **once** per database generation.
- `overview`, `coverage`, `tracks`, `reconciliation`, `routing` and track detail read the same snapshot. Coverage is derived from the overview it shares, so the old duplicate full build is gone.
- The canonical completion report is built once and reused by the authority loader (additive optional argument in `load_authority_records`; default behaviour unchanged).
- Pure matching helpers (`norm`, `parse_artists`, `versions_compatible`, `match_track`) are memoized. Same inputs, same outputs; no rule or threshold changed.

**Single-flight and honest freshness:**

- Concurrent requests for the same generation join one build; no cache stampede and no unbounded memory (one snapshot only).
- A failed build is never published. It is retried once; if it still fails and a previous snapshot exists, that snapshot is returned **labelled** `data_stale: true` with `snapshot_as_of_utc`. With no previous snapshot the app fails closed (`5xx`).
- Invalidation uses a generation token over the main database file **and** its `-wal`/`-journal` siblings (device, inode, size, mtime in ns) plus relevant config/policy file stats. WAL-only commits, checkpoints, file replacement and deletion all invalidate. A bounded 300 s revalidation still refreshes a long-lived idle snapshot.
- A commit that lands during a build is detected: the snapshot is flagged `generation_changed_during_build`, published under the current generation, and revalidated within 5 s.
- `/api/v1/overview?refresh=1` performs one controlled rebuild; simultaneous refreshes and coverage requests reuse it.

**Mobile UX:**

- KPIs and the field table render from the overview alone; charts render separately and fall back to readable numbers if Chart.js fails.
- Every view has an explicit loading status, an error status with a Retry button, and an amber stale/refresh note.
- Superseded view fetches are aborted; search input is debounced (250 ms); activity polling stays at 8 s and skips hidden tabs; request timeouts are bounded (90 s first build, 20 s normal).
- Service worker: versioned cache name `musicvault-local-shell-v0.1.1-alpha.1`, network-first shell (so a restarted server never serves an old build), obsolete app-owned caches deleted on activate, `/api/*` never cached.
- A client disconnect answers `499 client_disconnected` and increments `app.state.client_disconnects`; the server stops within 5 s (`timeout_graceful_shutdown`).

**Unchanged guarantees:** `127.0.0.1` only, Host/Origin checks, cookie session, CSP without CDN or inline script, GET/HEAD only, static allowlist, `no-store` on APIs, no `innerHTML`, typed integer BPM, Camelot keys, manual locks, exact Source+Vault union, local-vs-live readiness kept separate.

---

## 3. Versioned read-only API (`/api/v1`) — deltas

| Endpoint | Change |
|---|---|
| `GET /api/v1/overview` | Adds `refresh` (bool). Response adds `data_stale`, `snapshot_as_of_utc`, `snapshot_generation`, and `data_stale_reason` when stale. |
| `GET /api/v1/coverage` | Adds `refresh` (bool) and the same snapshot fields. |
| `GET /api/v1/tracks`, `/reconciliation`, `/routing`, `/tracks/{id}` | Same fields as v0.1.0 plus the snapshot fields. Served from the shared snapshot. |
| `GET /api/v1/snapshot` | **New.** Cache diagnostics only: `builds`, `hits`, `failures`, `last_build_ms`, `current` (generation, as-of, track count, build ms, attempts, `generation_changed_during_build`). Never triggers a build. |
| `GET /api/v1/health` | Adds `snapshot_cache` block. Still cheap and independent of the build. |

All existing response fields, counts, denominators, holds, lock semantics and `null`-vs-`0` availability rules are unchanged; parity is covered by `tests/test_local_app_v011.py`.

---

## 4. Measure it yourself (one copyable command)

Copy exactly this, with the port you started:

```bash
curl -s -c /tmp/mv_cookie.txt -o /dev/null http://127.0.0.1:8767/ && \
curl -s -b /tmp/mv_cookie.txt -o /dev/null -w 'overview %{http_code} %{time_total}s\n' http://127.0.0.1:8767/api/v1/overview?scope=all && \
curl -s -b /tmp/mv_cookie.txt -o /dev/null -w 'coverage %{http_code} %{time_total}s\n' http://127.0.0.1:8767/api/v1/coverage?scope=all && \
curl -s -b /tmp/mv_cookie.txt http://127.0.0.1:8767/api/v1/snapshot
```

`snapshot` shows `builds` (should stay at 1 while you browse) and `current.build_ms`.

---

## 5. Owner smoke checklist (Android/Termux, read-only)

1. `sha256sum ~/.config/musicvault/musicvault.db` (record it).
2. Start v0.1.1 on port **8767** with the command in section 1.
3. Open `http://127.0.0.1:8767/` in Chrome. Expect: "Loading library snapshot…" → KPI cards, per-field table, both charts.
4. Time the first load. Reload once — the second load must be fast (snapshot reuse).
5. Switch Dashboard scope to Source and Vault; open Library, search, page; open one track; open Reconcile, Routing, Engine, Activity.
6. Tap the refresh button (↻): the button disables, then values refresh; the meta strip shows a new "As of".
7. Confirm no blank panels: every view shows either data, a loading line, or an error with Retry.
8. Stop the server with `Ctrl+C`; confirm it exits within 5 s.
9. `sha256sum` the DB again: unchanged (assuming no other write job ran). If `-wal`/`-shm` appear, they are created by the engine's own connections, not by the app.
10. Report: first-load seconds, reload seconds, any error text or panel that stayed empty.

---

## 6. Known limits of this candidate

- Automated verification covers the server, cache, parity, security and static browser contract. **No Android browser or ARM hardware was available here**, so a real-device visual/timing pass by the owner is still a release gate.
- Benchmark numbers in `docs/REPORT_LOCAL_APP_v0.1.1.md` come from an isolated synthetic 2295-track snapshot on x86_64, not from the owner's phone.
- Live Sheet/Drive preflight, mutations and v2.2.9 reconciliation remain unavailable by design.
