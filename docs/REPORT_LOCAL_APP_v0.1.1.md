# MusicVault Local v0.1.1 — Performance & Reliability Hotfix Report

**Date:** 2026-12-11 · **Agent:** Freebuff · **Published candidate branch:** `app/local-v0.1.1-candidate`
**App:** `0.1.1-alpha.1` · **Engine:** `2.2.8.1` (unchanged) · **Schema:** `4` (unchanged) · **Mode:** strictly read-only, `127.0.0.1` only.
**Base:** `app/local-v0.1.0` @ `5701eeddeb4ac38135ff8d7f30911d4d4c72ab6d` (verified remote SHA, `merge-base --is-ancestor` OK).
**Candidate code commit:** `02a4765de5d71e3fe4bb3dca8b2cde4d75452f1e`. This report is the docs commit on top of it.

> **Branch-name note:** the work branch in the build environment is `app/local-v0.1.1`. A push-tool limitation published that name with the wrong commit (main's README, `1c94990`); the real candidate was therefore published as **`app/local-v0.1.1-candidate`** with no force push. The `app/local-v0.1.1` remote branch holds no app work and can be deleted in GitHub.

---

## 1. Verdict

| Area | Verdict | Evidence |
|---|---|---|
| Implementation | **PASS** | Shared snapshot + single-flight cache + honest staleness implemented in `musicvault/local_app/adapter.py`, `server.py`, static shell. App version bumped only. |
| Correctness / parity | **PASS** | `tests/test_local_app_v011.py::test_exact_parity_against_uncached_canonical_build` compares cached API payloads against the uncached canonical computation for every scope, every field count, every track ID, detail view, lock and reconciliation bucket. Exact equality. |
| Security / read-only | **PASS** | GET/HEAD only (405 verified on a live server), hostile `Host` 403, cross-origin 403, traversal 404, cookie session, CSP without CDN, `no-store` APIs, no secrets or config paths in payloads, DB SHA unchanged by API reads (v0.1.0 test retained). |
| Performance (server, isolated x86_64) | **PASS, with a limit** | Cold dashboard median **2.52 s** (target < 5 s), warm endpoints 1–3 ms (target < 1 s), health during cold build 10 ms. Measured on **x86_64 only** — see §7. |
| Performance on Android/ARM | **PENDING** | No Android device, ARM hardware or Chrome binary in this environment. Owner smoke run is still a release gate. |
| Real-browser verification | **PENDING** | No browser binary was available. Browser layer verified by static contract tests (`test_frontend_loading_states_abort_controls_and_service_worker_version`) plus real loopback HTTP tests. **No visual pass is claimed.** |
| Production isolation | **PASS** | No production database, `.env`, `token.json`, Sheet, Drive, provider or audio file was read or written. The owner's machine was never touched (this run used an isolated worktree and venv in a separate Linux environment). |
| Gate decision | **CANDIDATE** | Safe and useful to publish as an isolated candidate. Not merged, not tagged, not installed. Android visual/timing verification remains. |

---

## 2. Root cause: confirmed

**Confirmed (measured, not inferred):**

1. **Duplicate full canonical build per dashboard load.** `app.js` awaited `Promise.all([overview, coverage])` before rendering anything. `adapter.get_coverage()` called `get_overview()`, and each call ran `_load_canonical_state()` (authority + completion) and `_build_track_views()`. Measured with counters: **2 canonical builds and 2 completion reports for one dashboard load** on the 2295-track snapshot.
2. **No reuse for any other request.** `/api/v1/tracks`, `/reconciliation`, `/routing` and `/track/{id}` each rebuilt state and views. Baseline warm `overview` = **9.67 s** (median) on the same data — it was a rebuild, not a cache hit.
3. **Two completion passes inside one build.** `_load_canonical_state` called `build_completion_report()` and `load_authority_records()`, which called `build_completion_report()` again. Profiled: 2 × 14.0 s of a 41 s profile (profiler-inflated; 16.8 s real).
4. **Silent blank panel.** The dashboard had no loading, stale or per-component error state, so a slow or failed request left the KPI/graph area empty — exactly what the owner saw.
5. **Service worker served the shell cache-first forever.** `sw.js` used `caches.match() || fetch()` for `/` and `app.js` with no version change, so a fixed front-end could keep running the old script until the cache name changed. This is a real stale-shell risk, now fixed with a versioned, network-first shell.

**Confirmed secondary cost:** pure matching helpers (`norm`, `parse_artists`, `versions_compatible`, `match_track`) were recomputed for the same strings tens of thousands of times per build (221 202 `match_track` calls; 2.5 M `norm` calls).

**Hypotheses not supported by evidence:**

- *Chart.js or CSP blocking the charts.* Chart.js is bundled locally (`vendor/chart.umd.min.js`) and the CSP allows `script-src 'self'`. Nothing blocked it in the evidence available. Chart rendering is now separately guarded anyway, with a readable numeric fallback.
- *Dependency incompatibility / `anyio.WouldBlock` as the root cause.* The ASGI exceptions are consistent with interrupted requests (including `Ctrl+C`), not with a broken dependency set. v0.1.1 answers client disconnects with `499 client_disconnected`, counts them and bounds shutdown, instead of downgrading dependencies without proof.

**Browser-specific behaviour that could not be measured here:** actual Chrome paint timing, mobile memory pressure and service-worker lifecycle on the device. These stay PENDING for the owner.

---

## 3. What changed

| File | Change |
|---|---|
| `musicvault/local_app/adapter.py` | `SnapshotCache` (bounded, thread-safe, single-flight), `_Snapshot`, generation token over DB + `-wal`/`-journal` + config stats, snapshot builder, snapshot-backed endpoints, `data_stale`/`snapshot_as_of_utc`, cache stats in health, one completion report per build, `_coverage_from_overview`. |
| `musicvault/local_app/server.py` | `refresh` query parameter, `/api/v1/snapshot` diagnostics, client-disconnect `499` handling, `timeout_graceful_shutdown=5`, shell assets `no-cache`, version strings. |
| `musicvault/core/library_authority.py` | Additive optional `completion_report=` argument. Default behaviour and all rules unchanged. |
| `musicvault/core/matcher.py` | `lru_cache` on the pure functions `norm`, `parse_artists` (internal tuple helper), `versions_compatible`, `match_track`. Same inputs → same outputs; no threshold changed. |
| `musicvault/local_app/static/app.js` | Loading/stale/error states, per-chart fallback, `AbortController` with bounded timeouts, view request de-duplication, 250 ms search debounce, refresh de-duplication with disabled button, no markup injection, no external origin. |
| `musicvault/local_app/static/index.html` | Status/fallback containers for every view, version badge. |
| `musicvault/local_app/static/styles.css` | Styles for loading/stale/error/chart-fallback blocks. |
| `musicvault/local_app/static/sw.js` | Cache version `musicvault-local-shell-v0.1.1-alpha.1`, network-first shell, deletes only obsolete app-owned caches, `/api/*` never cached. |
| `musicvault/local_app/__init__.py` | `APP_VERSION = "0.1.1-alpha.1"`. |
| `tests/test_local_app_v011.py` | New: parity, single-flight, WAL-only commit, DB replacement/missing/unsupported, config change, generation race, failed build and retry, refresh de-duplication, concurrent cold HTTP, health during cold build, bounded shutdown, static browser contract, cache unit semantics, credential exposure. |
| `tests/test_local_app_v010.py` | One assertion updated: pinned app version is now `0.1.1-alpha.1`. Engine version and schema assertions unchanged. |
| `tools/make_bench_db.py`, `tools/bench_http.py` | Reproducible isolated snapshot builder and real-HTTP benchmark harness. |
| `docs/README_LOCAL_APP_v0.1.1.md`, `docs/CHANGELOG_LOCAL_APP.md`, `docs/benchmark_local_app_v0.1.1.json/.csv`, `README.md` | Owner docs, changelog, machine-readable results, landing-page pointer. |

**Canonical semantics preserved:** authority resolution, licensing/policy filtering, identity rules, manual locks, conflicts, provenance, integer BPM, Camelot keys, optional subgenre/acoustic policy, exact Source+Vault union, local-eligible vs live-executable distinction, `null` for unavailable live data. Detail paths remain targeted (one track, plus its candidates/acoustic/audit rows).

---

## 4. Performance: baseline vs candidate

Same isolated snapshot for both: **2295 stored tracks (837 Source + 1458 Vault), 2153 in scope**, 3949 candidates, 3855 field decisions, 911 acoustic rows, 280 manual locks, 96 unresolved conflicts, 2.9 MB SQLite. Real HTTP on `127.0.0.1`, cookie-authenticated. Environment: **cloud x86_64 Linux VM, Python 3.12.3** — not the owner's phone.

| Metric | v0.1.0 baseline | v0.1.1 candidate | Change |
|---|---|---|---|
| Cold dashboard (first `overview` + `coverage`, fresh process) | 22.39 s / 25.02 s → **median 23.71 s** | 2.30 s / 2.69 s / 2.52 s → **median 2.52 s** | **9.4× faster** |
| Cold dashboard, worst observed | 25.02 s | 2.69 s | 9.3× |
| Cold single `overview` | 11.89 s / 11.58 s | 2.29 s / 2.69 s / 2.52 s | 4.6× |
| Warm `overview` (median of 3) | **9.669 s** (rebuild every time) | **0.002 s** (range 0.002–0.004) | reuse instead of rebuild |
| Warm `coverage` | — (same cost as overview) | 0.001 s (max 0.002) | derived from the shared overview |
| Warm `tracks` (page 25) | — (full rebuild) | 0.002 s (max 0.003) | shared snapshot |
| Warm library search | — (full rebuild) | 0.003 s (max 0.004) | debounce + shared snapshot |
| Warm `reconciliation` | — (full rebuild) | 0.014 s (max 0.113) | shared snapshot |
| Warm `routing` | — (full rebuild) | 0.002 s | shared snapshot |
| Warm Source→Vault scope switch | — | 0.002 s | pre-computed per scope |
| Concurrent dashboard, 2 clients (baseline) / 3 clients (candidate) | 35.90 s | **0.045 s** (slowest client 0.043 s) | single-flight |
| Canonical builds per dashboard load | **2** | **1** | duplicate removed |
| Completion reports per dashboard load | **2** | **1** | duplicate removed |
| SQLite `SELECT` statements per dashboard load | **844** | **238** | 3.5× fewer |
| Health during cold build (median of 3) | 0.010 s | 0.010 s (max 0.035 s) | stays independent |
| CLI smoke, first `overview` after launch | — | 2.311 s, then 0.002 s / 0.0018 s | builds 1, hits 3 |
| Server RSS before → after snapshot | — | 15.4 MB → 99.2 MB (2153 views) | one snapshot only |
| Payload sizes | overview 3461 B | overview 3577 B, coverage 1779 B, tracks (25) 11 278 B | +116 B snapshot fields |

**Acceptance goals (measured on x86_64 with the same methodology):** cold dashboard < 5 s **MET (2.52 s)**; warm dashboard < 1 s **MET (0.002 s)**; warm tab switch/search < 1 s **MET (≤ 0.014 s)**; health during cold compute < 1 s **MET (0.010 s)**. Cold end-to-end here is server-side HTTP time; **first-paint browser timing was not measured** (§7).

**Where the remaining cold cost is:** 2.52 s of canonical computation (`plan_validation` → per-track `evaluate_track` → resolver → `build_track_views`), at 238 SELECTs. It is now paid once per database generation instead of twice per dashboard load plus once per request. The profiler shows no single dominant hotspot left; the rest is canonical per-track policy work, which this hotfix does not alter.

**Memory:** the snapshot holds 2153 track views plus 1673 candidate lists. One snapshot per process, replaced on invalidation; `SnapshotCache` keeps no history.

Artifacts: `docs/benchmark_local_app_v0.1.1.json` and `docs/benchmark_local_app_v0.1.1.csv`. Raw runs: `tools/make_bench_db.py --out <path> --tracks 2295`, then `tools/bench_http.py --db <path> --label <name> --out <json> --repeats 3`.

---

## 5. Freshness, races and failure behaviour (implemented and tested)

- **Generation token:** device, inode, size, mtime(ns) of the DB file **and** `-wal`/`-journal`, plus stat metadata of relevant config/policy files. Never relies on the main file's mtime alone, never reads file contents, never uses `immutable=1`, never writes a PRAGMA or forces a checkpoint.
- **WAL-only commit:** verified by a test where the main DB file is byte-identical before and after the commit and the new track is still visible (`test_wal_only_commit_and_plain_commit_are_both_visible`).
- **DB replacement / deletion:** replacement is picked up (inode change); deletion serves the last good snapshot **only** with `data_stale: true` and `snapshot_as_of_utc`; a fresh process with no snapshot fails closed (`503`).
- **Config change:** invalidates (test asserts a second build after a policy change).
- **Generation race during build:** a commit that lands mid-build is detected before/after; the build is retried once, then published under the current generation with `generation_changed_during_build: true` and revalidated within 5 s. It is never reported as fresh.
- **Failed build:** never published. One retry; if it still fails and a snapshot exists, that snapshot is labelled stale; otherwise the request fails (`5xx`), never zeros.
- **Single-flight:** concurrent cold dashboard clients over real HTTP share one build (test asserts exactly one build for three clients).
- **Bounded freshness:** a 300 s maximum snapshot age forces revalidation even without a detected change.
- **Steady-state telemetry:** `/api/v1/activity` and `/api/v1/health` remain independent of the snapshot and are never frozen by a library build.

---

## 6. Tests, commands, failures

**Focused suites**

```
.venv/bin/python -m pytest tests/test_local_app_v011.py tests/test_local_app_v010.py -q
→ 20 passed
```

**Full suite**

```
.venv/bin/python -m pytest tests -q -p no:cacheprovider
→ 2 failed, 1579 passed, 1 warning in 230.47s
```

- The 2 failures are **environment-only and identical on the base commit** (`5701eed`): `test_v206_flac_midfile_seeking_seektable_framesync_corrupt_and_short_tracks` and `test_v206_combined_hydration_key_policy_disagreements_and_versioned_reanalysis` both raise `RuntimeError: This test needs a working ffmpeg to build FLAC fixtures`. `ffmpeg` is not installed in this environment. Re-run on the base worktree: same 2 failures, 6 deselected.
- **0 skipped.** No assertions were weakened. The only edited v0.1.0 assertion is the app-version pin (`0.1.1-alpha.1`).

**Other checks**

- `musicvault-local --version` → `MusicVault Local 0.1.1-alpha.1`; `--help` OK; `musicvault --version` → `musicvault 2.2.8.1` (engine untouched).
- Live CLI smoke on `127.0.0.1:8871` with cookie auth: `/` 200, `overview` 200 (2.311 s cold → 0.0018 s warm), `tracks` 200 (0.0036 s), `/api/v1/snapshot` returns `builds: 1`, hostile `Host` → 403, `POST` → 405.
- DB read-only proof retained from v0.1.0 tests: `mode=ro` + `query_only=ON`, byte-for-byte DB SHA unchanged across all API requests, missing DB never created.

**Artifacts:** `/tmp/mv_bench/full_suite.log`, `/tmp/mv_bench/baseline.json`, `/tmp/mv_bench/candidate.json`, `/tmp/mv_bench/base_run.log` (outside Git; numbers are committed in `docs/benchmark_local_app_v0.1.1.*`).

---

## 7. What was not verified (gates that remain)

1. **Android/ARM timing and visuals.** No device, no ARM CPU, no Chrome. The 2.52 s cold build is x86_64. The owner's v0.1.0 device showed ~28 s per endpoint on the real 2295-track DB; if the device is ~2–4× slower than this VM, the expected cold dashboard is roughly **5–10 s** — better than 19.5 s but possibly above the 5 s goal. **Treat the device measurement as the deciding number.**
2. **Service worker and session behaviour across a real restart** — covered by static contract and server tests only.
3. **Browser paint timing** — the server numbers are not first-paint numbers.

---

## 8. Owner next steps (isolated, reversible)

1. **Install (new directory, no effect on v0.1.0):**
   ```bash
   git clone https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git ~/mv_local_v011
   cd ~/mv_local_v011 && git checkout app/local-v0.1.1-candidate
   python3 -m venv .venv && source .venv/bin/activate
   pip install --upgrade pip && pip install -e . && pip install -r musicvault/local_app/requirements-local-app.txt
   ```
2. **Start on a separate port** (v0.1.0 keeps 8765/8766):
   ```bash
   ~/mv_local_v011/.venv/bin/musicvault-local \
     --db ~/.config/musicvault/musicvault.db \
     --config-dir ~/.config/musicvault \
     --port 8767
   ```
3. **Open** `http://127.0.0.1:8767/` in Chrome. Expect a loading line, then KPIs, field table and both charts.
4. **Measure (copyable):**
   ```bash
   curl -s -c /tmp/mv_cookie.txt -o /dev/null http://127.0.0.1:8767/ && \
   curl -s -b /tmp/mv_cookie.txt -o /dev/null -w 'overview %{http_code} %{time_total}s\n' http://127.0.0.1:8767/api/v1/overview?scope=all && \
   curl -s -b /tmp/mv_cookie.txt -o /dev/null -w 'coverage %{http_code} %{time_total}s\n' http://127.0.0.1:8767/api/v1/coverage?scope=all && \
   curl -s -b /tmp/mv_cookie.txt http://127.0.0.1:8767/api/v1/snapshot
   ```
   The first line of output is the cold build; the second must be milliseconds; `snapshot` must stay at `builds: 1` while browsing.
5. **Smoke checklist:** `docs/README_LOCAL_APP_v0.1.1.md` §5 (dashboard, scopes, library search/paging, track detail, reconciliation, routing, engine, activity, refresh button, no blank panels, `Ctrl+C` exit, DB SHA unchanged).
6. **Rollback:** stop v0.1.1 (`Ctrl+C`) and restart v0.1.0 exactly as before (`~/mv_local_v010/.venv/bin/musicvault-local --db … --config-dir … --port 8765`). No database, `.env`, token, Sheet or Drive state changes, so rollback is a process restart.
7. **Report back:** device cold and warm seconds, plus any panel that stayed blank or any error text. If cold exceeds 5 s on the device, the next step is a narrower cold path (cache keyed on a validated file signature snapshot, or pre-warming after startup) — not a UI-only change.

No further manual debugging is needed unless the device shows a blank panel, an error banner, or a cold time above the goal.
