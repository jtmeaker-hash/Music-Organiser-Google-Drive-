# MusicVault Local — App Changelog

This file records the independent local-app releases. The engine changelog stays in the repository root `CHANGELOG.md`.

## 0.3.0-alpha.1 — 2026-12-13 (Move Review & Approval, candidate)

**Engine:** unchanged (`2.2.8.1`, integrated cleanly with `release/v2.2.9-rc3` `65688ce3`). **Schema:** unchanged (`4`). **Mode:** strictly read-only by default; explicit opt-in via `--enable-review-writes` / `--enable-live-moves`. **Release gate:** HOLD until owner validation.

### Added

- **Canonical Move Review Ledger & Engine Integration (`musicvault/core/move_review.py`, `parent_route_batch.py`, `master_parent.py`)**:
  - Atomic, file-locked, library-scoped `move_review_state.json` outside SQLite (`SCHEMA_VERSION = 4` unchanged).
  - Persistent rejections survive reload, restart, refresh, replan, and new run timestamps via timestamp-free `proposal_digest` / `decision_digest` / `evidence_digest` comparison; materially changed proposals return to explicit re-review (`stale`, never silently approved).
  - Active rejections block execution across **both** Local App and CLI (`build_parent_route_batch_plan`, `execute_parent_route_batch_plan`, `build_master_parent_plan`, `execute_master_parent_plan`).
  - Audited undo/reopen preserves complete append-only history; rejection never edits Sheets, never auto-moves, never invents replacement metadata, and never blacklists providers/artists.
  - Canonical manual correction preview + separate explicit confirmation via `manual_classify` (`USER_LOCKED` + fsynced JSONL journal), respecting existing manual locks, keeping subgenre optional, never overwriting Sheets silently, and never auto-approving the fresh proposal.
- **Move Review & Guarded Batch Execution Backend (`musicvault/local_app/move_review_service.py`, `server.py`)**:
  - Complete exact-ID candidate pool across Source-to-Vault and Vault-correction scopes with zero truncation/duplication and mutually exclusive partition reconciliation (`ready`, `deferred`, `missing_folder`, `already_correct`, `held`, `unknown`).
  - Fresh canonical `master-parent-plan` generation at execution time for exact approved IDs, automatic drift invalidation back to review, internal batch cap (`<= 25`), separate explicit `approve_folder_keys`, pre-execution verified SQLite online backup (`quick_check` + `integrity_check` + SHA-256), OS `database_lock` concurrency protection, idempotency deduplication, safe-boundary cancel, read-back reconciliation, rollback preview, and versioned timestamped JSON/CSV artifact exports.
  - Honest `preview_export_only` mode with CLI handoff when live Drive/Sheets transports are disabled or unavailable.
  - Hardened opt-in security: session cookie + `X-MusicVault-CSRF` + local `Host` / `Origin` / `Sec-Fetch-Site` + strict Pydantic models + export filename allowlist; default read-only mode continues returning `405` on all non-GET/HEAD requests.
- **Phone-First & Desktop Move Review UI (`index.html`, `styles.css`, `app.js`, `sw.js`)**:
  - Top-level **Move Review** tab with Candidates, Approved Queue, and Execution & Exports sub-views; search, multi-facet filters, destination grouping, persistent checkbox selection across filters/pages, explicit `Select page (visible)` vs `Select all matching`, sticky batch action tray, Mark Incorrect / Manual Correction modal, final execution manifest confirmation, live journal progress, and versioned export downloads.
- **Tests & Tooling**:
  - `tests/test_local_app_v030_move_review.py` (8 comprehensive offline acceptance/security/concurrency/startup tests) and `tools/smoke_dom_v030.js` (18/18 interactive jsdom checks).

### Fixed

- **Impossible burst throughput in `MasterProgress.throughput_per_minute()` (`musicvault/core/master_plan.py`)**: avoids computing inflated items/min from microsecond burst loops; reports accurate elapsed throughput or `None` for sub-250ms instantaneous runs.
- **Read-only artist rule seeding in `build_parent_route_batch_plan`**: passes `seed_defaults=False, ephemeral_defaults=True` so read-only SQLite handles never attempt DB writes during live preflight planning.

## 0.2.0-alpha.1 — 2026-12-12 (library intelligence & usability, candidate)

**Engine:** unchanged (`2.2.8.1`). **Schema:** unchanged (`4`). **Mode:** strictly read-only.
**v2.2.9:** provisional only — RC2 (`7a82e57`, tip `7afa690`) is not approved and is not merged.

### Added

- **Explicit metadata states.** `populated` (embedded tags), `proposed` (accepted but not durable),
  `accepted`, `durable` and `written/verified in Sheet` (unavailable → `null`, never `0`). Subgenre is
  marked optional; a blank subgenre is not a failure.
- **Identity caveats.** Conservative placeholder detection (`-`, `??`, `unknown`, blank) surfaced for
  review. It never changes engine identity policy, acceptance or a stored value; legitimate names
  such as `A-RIZE` are not flagged.
- **Organisation view and metrics.** One mutually exclusive state per track (Source waiting, Vault
  correct parent/nested, correction eligible/held, unclassified, unknown, conflict) with hold reasons,
  classification eligibility vs live readiness (`null`), destination resolved, held and already
  correctly placed as distinct quantities.
- **Progress History view.** Reads only allowlisted dated benchmark reports. Series are comparable
  only when measure, definition, denominator and scope match; single points are labelled baselines
  and changed denominators are explicit discontinuities. History is never written to the engine DB.
- **Library intelligence.** Filters for scope, BPM range, Camelot key, missing fields, conflicts,
  identity caveats and placement; detail adds stored field alternatives with provenance.
- **API:** `GET /api/v1/organisation`, `GET /api/v1/progress-history`; richer `overview`, `tracks`,
  reconciliation and `activity` payloads. New `--report-dir` flag.
- `tools/smoke_dom_v020.js` (jsdom data-binding smoke) and v0.2.0 benchmark artifacts.

### Fixed

- **Live activity never rendered.** v0.1.1 passed the config directory string to
  `read_live_operations`, which returns one document, so `list(...)` yielded dictionary keys. The
  adapter now reads the live-progress directory correctly, reconciles each record (gone process →
  `interrupted`, stale → `stalled`), keeps rate/ETA `null` when unmeasured, and never leaks paths.
- **Reconciliation counts.** Field rows and distinct tracks are now separate, labelled quantities.

### Changed

- App version `0.1.1-alpha.1` → `0.2.0-alpha.1`. Engine version, schema, queue contracts and CLI
  behaviour are untouched.
- Navigation: bottom tabs Dashboard · Library · Reconcile · Organise · History; Sheet, Engine,
  Activity and Info stay in the header. Service-worker cache `musicvault-local-shell-v0.2.0-alpha.1`
  plus an app/API version guard that refuses to run against a mismatched server build.
- Cold dashboard on the 2295-track synthetic snapshot: 3.183 s (was 2.523 s) because each view now
  derives caveats, organisation state and holds. Warm navigation stays ~3 ms; one canonical build.

### Tests

- `tests/test_local_app_v020.py` — 12 new tests (organisation math, canonical parity, metadata
  states, optional subgenre, placeholder identity, BPM/key/missing filters, pagination, detail
  alternatives, history comparability, activity truthfulness, version guard, security boundary).
- Full app suite: 32 passed. Two assertions updated for the version bump and cache name only.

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
