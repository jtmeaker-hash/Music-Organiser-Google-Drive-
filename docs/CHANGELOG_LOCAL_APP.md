# MusicVault Local — App Changelog

This file records the independent local-app releases. The engine changelog stays in the repository root `CHANGELOG.md`.

## 0.1.1-alpha.1 — 2026-12-11 (performance & reliability hotfix, candidate)

**Engine:** unchanged (`2.2.8.1`). **Schema:** unchanged (`4`). **Mode:** strictly read-only.

### Fixed

- **Blank dashboard.** The browser waited for `overview` **and** `coverage`, and each endpoint rebuilt the whole canonical library (`load_authority_records` → completion + authority, plus a second `build_completion_report`, plus `_build_track_views`). Nothing rendered until both finished, ~28 s each on the owner's device.
- **Duplicate work.** One shared snapshot now serves overview, coverage, tracks, reconciliation, routing and track detail. Coverage is derived from the same overview payload.
- **Double completion pass.** The canonical completion report is built once and reused by the authority loader (additive optional argument; default path unchanged).
- **Repeated pure work.** `norm`, `parse_artists`, `versions_compatible` and `match_track` are memoized. No threshold, rule or policy changed.
- **No loading state.** Every view now shows a loading line, an error line with Retry, or an amber stale note. Charts fail independently with readable number fallbacks, and KPIs/field tables render even if Chart.js fails.
- **Stale shell and lost session.** Service worker cache version bumped, network-first shell, obsolete app-owned caches deleted, `/api/*` still never cached.
- **Refresh storms.** Refresh is de-duplicated, aborts the previous dashboard request, and rebuilds once. Search is debounced by 250 ms; superseded view requests are aborted; request timeouts are bounded.
- **ASGI cancellation noise.** Client disconnects answer `499 client_disconnected` and are counted; shutdown is bounded to 5 s.

### Added

- `GET /api/v1/snapshot` — cache/as-of diagnostics (`builds`, `hits`, `failures`, generation, build ms, attempts). Never triggers a build.
- `refresh=1` query parameter on `/api/v1/overview` and `/api/v1/coverage` for one controlled rebuild.
- `data_stale`, `snapshot_as_of_utc`, `snapshot_generation` (and `data_stale_reason` when stale) on snapshot-backed responses.
- `snapshot_cache` block in `/api/v1/health`.
- `tools/make_bench_db.py` and `tools/bench_http.py` for reproducible isolated benchmarks.
- `tests/test_local_app_v011.py` — parity, single-flight, WAL-only commit, replacement/missing DB, config change, generation race, failed build, concurrent HTTP, health during cold build, bounded shutdown, static browser contract, cache unit semantics, credential exposure.

### Changed

- App version `0.1.0-alpha.1` → `0.1.1-alpha.1`. Engine version and schema are untouched.
- `styles.css`, `index.html`, `app.js`, `sw.js` (loading/stale/error UI, no markup injection, no external origins).
- `tests/test_local_app_v010.py`: the version assertion now pins `0.1.1-alpha.1` instead of `0.1.0-alpha.1`. All other v0.1.0 assertions are unchanged.

## 0.1.0-alpha.1 — 2026-12-11 (visual foundation)

First read-only mobile web UI: dashboard, library browser, track detail, reconciliation, routing, engine history, activity, glossary. Localhost-only FastAPI server with strict CSP, cookie session and static allowlist. See `docs/REPORT_LOCAL_APP_v0.1.0.md`.
