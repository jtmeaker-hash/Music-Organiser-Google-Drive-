# MusicVault Local v0.2.0 — Library Intelligence & Usability (implementation report)

Date: 2026-12-12 | Scope: **app candidate only** | App `0.2.0-alpha.1`
Engine `2.2.8.1` | Schema `4` | Strictly read-only

This report records what was built, what was measured, and what is still unverified. It does not
claim any result that was not observed.

---

## 1. Decision summary

| Decision | Result |
|---|---|
| **App-only candidate (v0.2.0)** | **GO** for owner device smoke. All app gates that can run without an Android device pass. |
| **Canonical v2.2.9 engine integration** | **HOLD** — provisional, not merged. RC2 is not approved and its release remains on hold. |
| **Deployment / production release** | **HOLD** — no merge, tag, install or production process change was made. |

No owner database, Sheet, Drive file, token, `.env`, engine branch, tag or owner installation was
modified. The owner's app install (`/root/mv_local_v011`, port 8767) does not exist in this build
VM, so it could not be touched or measured.

---

## 2. Verified base and ancestry

| Item | Value | How verified |
|---|---|---|
| Repository | `https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git` | `git remote -v`, `git fetch` |
| App base | `origin/app/local-v0.1.1-candidate` @ `c1859785c3e499966e96b6701fc6b171c22bc639` | `git ls-remote`, `git rev-parse` |
| Same commit also on | `app/local-v0.1.1` (preserved, not used as base branch) | `git for-each-ref` |
| Base ancestry | `5701eed` → `02a4765` → `ed94120` → `c185978` | `git log --oneline` |
| Base working tree | clean | `git status --short` |
| Engine version (unchanged) | `2.2.8.1` | `python -c "import musicvault"` |
| Schema version (unchanged) | `4` | `musicvault.db.SCHEMA_VERSION` |
| Isolated worktree | independent worktree, own venv | not the owner checkout |

The reported v0.1.1 head (`c185978`, code `02a4765`) matches the remote exactly. The brief's stated
base is therefore confirmed, and the app work starts from it.

### 2.1 Engine release dependency (v2.2.9) — HOLD

| Fact | Value |
|---|---|
| RC2 code commit | `7a82e5704aba9fdf765fa3a399bd5867aa49b8c0` (matches the brief) |
| RC2 branch tip | `7afa690` (two later docs commits) |
| Package / schema on RC2 | `2.2.8.1` / `4` — not a version bump |
| RC2 report states | *"This is RC2, not a stable release… `release/v2.2.9`, tags, deployment, Sheet writes, Drive moves and metadata promotion are **HOLD**."* |
| Stage status | Stage A owner validation handover only. No Stage B/C live approval and no `release/v2.2.9` branch exists. |
| Action taken | **No engine merge.** No engine file, package version, queue version or schema was changed. All v2.2.9 integration remains `provisional_not_approved` in `/api/v1/health` capabilities. |

Because no approved canonical v2.2.9 interface exists, no live Sheet/legacy reconciliation parity is
claimed. The gap is explicit: `canonical_v229_legacy_reconciliation = false` and
`canonical_v229_status = provisional_not_approved` in every health response.

---

## 3. What changed

App files only: `musicvault/local_app/**`, app tests, two tools, two benchmark artifacts, docs.
Engine code, CLI behaviour, schema and queue contracts are untouched.

### 3.1 New metrics module (`musicvault/local_app/metrics.py`)

Pure, read-only presentation logic with an explicit definition for every quantity:

- **Identity caveats** — conservative placeholder detector (`-`, `--`, `???`, `unknown`, blank) that
  surfaces a caveat for owner review. It never changes an engine decision, never rewrites a value and
  never rejects a legitimate name such as `A-RIZE` or `D-Block & S-te-Fan`.
- **Organisation states** — one mutually exclusive physical placement state per track, derived from
  the canonical membership role and canonical parent-routing eligibility. The states sum to the
  denominator; `live_preflight_ready` is `null` (unavailable), never `0`.
- **Hold reasons** — identity, membership conflict/unknown, canonical parent hold, unresolved
  destination and field conflicts, each with a human-readable explanation. Holds are non-exclusive
  and labelled as such.
- **Research terminality** — recorded `success`/`no_match`/`partial` are terminal; `pending`,
  `retryable_failure` and unrecorded rows are counted separately and are never called terminal.
- **Report history** — parses only allowlisted dated benchmark JSON files (`benchmark_local_app_*`,
  `progress_history_*`, ≤2 MB, no symlinks) into observations. Series are comparable only when the
  measure, definition, denominator and scope match. A single point is labelled a baseline; a changed
  denominator creates a separate series and an explicit discontinuity.

### 3.2 Adapter (`adapter.py`)

- Track views now carry `identity_caveats`, `organisation_state`, `organisation_holds`.
- `/api/v1/overview` adds `basis` (explicit `CURRENT LOCAL DB SNAPSHOT` badge data), `identity_caveats`,
  `metadata_state` (populated / accepted / durable / accepted-not-durable / durable-not-accepted /
  written-in-Sheet `null`), `placement`, `routing` (classification eligibility vs live readiness),
  `research`.
- `GET /api/v1/organisation` — distinct physical/canonical quantities, state and hold definitions,
  and a paginated, state-filtered track list.
- `GET /api/v1/progress-history` — dated report observations only; `writes_history_to_database: false`.
- Library: new filters `scope`, `bpm_min`, `bpm_max`, `key`, `missing`, `conflicts`,
  `identity_caveats`, `placement`; items gain caveats, placement state and organisation holds.
- Track detail: `field_alternatives` (stored candidate/acoustic evidence with provider and time),
  organisation holds, and an explicit `sheet_observation` block that reports *not read* instead of
  inventing Sheet values.
- Reconciliation: `field`/`confidence` filters, field counts, distinct-track counts and review
  priority; field rows and tracks are kept as separate quantities.
- **Defect fixed:** v0.1.1 passed the config *directory* string to `read_live_operations`, which
  returned a document, and `list(...)` then produced a list of dictionary keys. Live activity was
  therefore never rendered. v0.2.0 reads the live-progress directory correctly, reconciles each
  record (gone process ⇒ `interrupted`, stale ⇒ `stalled`), keeps rate/ETA `null` when unmeasured,
  and whitelists fields so no filesystem path leaves the app.

### 3.3 Server (`server.py`)

Two new GET routes (`/organisation`, `/progress-history`), the extra validated query parameters, a
`--report-dir` flag and a health response that carries `shell_api_contract` and `app_build`. All
existing guards remain: loopback-only binding, Host/Origin checks, GET/HEAD only, CSP without inline
script or CDN, cookie session, `no-store` on `/api/*`, static allowlist.

### 3.4 Browser layer (`index.html`, `app.js`, `styles.css`, `sw.js`)

- Bottom navigation: **Dashboard · Library · Reconcile · Organise · History**. Header chips keep
  **Sheet · Engine · Activity · Info** reachable. Every v0.1.1 route still exists.
- Dashboard: metadata-state table (five distinct quantities, subgenre marked optional), placement
  bars with exact numerators/denominators, held-by-reason chips, classification-vs-live readiness,
  research terminality, identity caveats, and a basis strip with as-of time, scope and generation.
  No overall accuracy percentage is shown anywhere.
- Library: server-side search, pagination, sorting and the new filters; caveat and placement markers
  on rows; filter state preserved across tab switches and while a track detail is open.
- Track detail: exact identity, memberships, current path, per-field accepted/durable/lock/hold,
  stored alternatives with provenance, and “Sheet value: not read”.
- Organisation: eleven summary tiles (each with numerator/denominator), quantity bars, state chips,
  hold reasons and a paginated track list. Nothing is moved.
- Progress History: report files with capture time, denominator, scope and environment; charts only
  comparable series, baseline points labelled, discontinuities and notes shown, truthful empty state.
- Activity: active vs completed, stage, processed/total, heartbeat age, rate/ETA only when numeric,
  latest completion and latest error, and an explicit “no live telemetry directory” state.
- Service worker cache `musicvault-local-shell-v0.2.0-alpha.1`, network-first shell, `/api/*` never
  cached. The shell compares `app_version`/`api_version` from `/api/v1/health` with its own constants
  and refuses to render if they differ, unregistering the service worker.

---

## 4. Measured results (isolated synthetic 2295-track snapshot)

Environment: **cloud x86_64 Linux VM, Python 3.12.3**. Snapshot: 2295 stored tracks
(764 Source, 1373 Vault, 2153 in scope, 16 overlap conflicts), 2.9 MB SQLite. Real loopback HTTP with
the session cookie. Three cold trials, three warm samples per view.

| Measure | v0.2.0 (measured) | v0.1.1 (published) | Note |
|---|---|---|---|
| Cold dashboard (build included) | **3.183 s** median (3.145–3.413) | 2.523 s | **+0.66 s (26 %) regression** |
| Canonical builds per cold dashboard | **1** (all 3 trials) | 1 | shared snapshot preserved |
| Completion reports per cold dashboard | **1** | 1 | |
| SQLite SELECT statements per cold load | **238** | 238 | unchanged |
| Warm navigation (median of view medians) | **0.003 s** | ~0.002 s | under the 1 s goal |
| Warm overview / coverage / tracks | 3 ms / 2 ms / 4 ms | 2 / 1 / 2 ms | |
| Warm reconciliation / organisation / activity | 17 ms / 6 ms / 4 ms | 14 ms / — / — | |
| 3 concurrent dashboards | 0.056 s total, 0.054 s max | 0.045 s | |
| Health during cold build | 7 ms median, 7 ms max | 10 ms | independent of the build |
| Overview payload | 9 406 B | ~9 KB | |
| Tracks page (25) / reconciliation (40) / organisation (25) | 14 113 B / 26 824 B / 20 569 B | — | |
| Peak RSS after build | 127.9 / 149.4 / 177.7 MB | 99.2 MB | +~80 MB peak over v0.1.1 |

**Why cold is slower:** every canonical view now derives and stores identity caveats, organisation
state, hold reasons and three extra aggregate blocks (metadata states, placement, research). That is
~0.3 ms per in-scope track on this VM. It is a real cost, not hidden work: the cold path still builds
the library once. Warm navigation is unaffected. The +80 MB peak comes from the extra per-track
detail retained in the single snapshot.

Both goals that are measurable here pass: warm navigation ≪ 1 s, cold dashboard < 5 s. These are
**x86_64 VM numbers, not the owner's phone**.

Artifacts: `docs/benchmark_local_app_v0.2.0.json`, `docs/benchmark_local_app_v0.2.0.csv`.
Reproduce: `tools/make_bench_db.py --out <db> --tracks 2295` then
`tools/bench_http.py --db <db> --label candidate_v0_2_0 --out <json> --repeats 3 --report-dir docs`.

---

## 5. Verification actually performed

### 5.1 Automated tests (isolated fixtures, no production data)

```
python -m pytest tests/test_local_app_v010.py tests/test_local_app_v011.py tests/test_local_app_v020.py -q
# 32 passed
```

New `tests/test_local_app_v020.py` (12 tests) covers: organisation exclusivity and denominator math,
canonical authority parity for classification eligibility, five distinct metadata states, optional
subgenre, placeholder identity caveats (and legitimate names that are *not* caveats), BPM range and
Canonical Camelot filtering, missing-field filters, caveat/placement/scope filters, pagination and
sorting bounds, detail alternatives, Sheet values never synthesised, mutation methods rejected on
every new route, progress history (unavailable / single baseline / comparable series / denominator
discontinuity / unreadable files ignored / no absolute paths), activity telemetry (missing directory,
finished-but-recorded-running ⇒ interrupted, null rate/ETA, no path leak), shell version guard and the
security boundary (session, Host, Origin, 405).

The v0.1.1 and v0.1.0 suites still pass. Only two assertions changed, both for the intended version
bump and the new keys: the pinned app version, and the service-worker cache name. The parity test now
compares every v0.1.1 key against the uncached canonical build and still fails on any value change.

Full repository suite: see `docs/TEST_SUMMARY_v0.2.0.txt` for the actual command, counts and any
skips in this environment (FFmpeg is not installed here, so audio-dependent tests report their own
skip/error status exactly as recorded).

### 5.2 Real server and authenticated HTTP

A real `musicvault-local` server ran on `127.0.0.1:8872` against the synthetic snapshot:
`/`, all static assets, `/api/v1/health`, `overview`, `coverage`, `tracks`, track detail,
`reconciliation`, `organisation`, `progress-history`, `activity`, `history`, `routing`,
`sheet-status` and `glossary` all answered `200`. First overview build 3.0 s; every later view
2–23 ms.

### 5.3 DOM smoke test (real payloads, no renderer)

`tools/smoke_dom_v020.js` loads the real `index.html` + `app.js` in jsdom with the captured real API
payloads and drives every view: **26 checks passed, 0 console errors, 0 missing payloads**. It
confirms data binding for the dashboard KPIs, basis strip, metadata table, placement bars and held
chips, library rows and search, reconciliation counts, organisation tiles/bars/chips/list, progress
files and series, activity telemetry, engine capabilities, and the track detail modal, and that no
mutation button exists. **jsdom has no layout engine**, so this proves data binding, not visual
correctness or mobile fit.

### 5.4 Read-only evidence

- SHA-256 of the synthetic database was identical before and after the whole request set
  (`b2dfeb8c…b50559`), including a forced `refresh=1`.
- No `-wal`, `-shm` or `-journal` file was left behind by the app.
- `open_readonly_sqlite` refuses DDL/DML in tests; no endpoint exists that writes.
- Zero agent-originated writes to any production DB, Sheet, Drive or owner app.
- No `.env`, `token.json` or credential file was read; payloads are asserted free of secret markers
  and absolute config paths.

### 5.5 Not verified (stated plainly)

- **No Android/ARM run, no real device screenshot, no mobile layout inspection.** The cloud browser
  was blocked by administrator policy and no Chromium is installed in the VM. Mobile width, chip
  wrapping, chart sizing and touch feel are **unverified** and remain an owner smoke gate.
- No live Google Sheets or Drive read, so live Sheet values, live destination preflight and v2.2.9
  parity are **not tested** — by design.
- The cold/warm numbers are x86_64 VM numbers.
- Unknown-membership tracks cannot appear at all: the canonical completion scope excludes tracks with
  no membership row. The app reports that state as `0` rather than inventing a location.

---

## 6. Compatibility matrix

| Component | Version | State |
|---|---|---|
| App | `0.2.0-alpha.1` | candidate, read-only |
| Engine | `2.2.8.1` | verified base, unchanged |
| SQLite schema | `4` | unchanged, supported |
| Live Sheet / Drive preflight | unavailable | fail-closed |
| v2.2.9 RC2 | provisional | **not approved, not merged** |
| v0.1.0 / v0.1.1 app | published | preserved, unchanged |

---

## 7. Deliverables

| Item | Location |
|---|---|
| Implementation commit | `47d708cd4f461b05cc038ed637e6e7085cc41018` |
| Branch | `app/local-v0.2.0-candidate` |
| Code | `musicvault/local_app/{metrics.py, adapter.py, server.py, static/*}` |
| Tests | `tests/test_local_app_v020.py` (+ two version assertions updated) |
| Benchmark tool | `tools/bench_http.py`, `tools/smoke_dom_v020.js` |
| Measured artifacts | `docs/benchmark_local_app_v0.2.0.json`, `.csv` |
| Owner install / checklist | `docs/README_LOCAL_APP_v0.2.0.md` |
| Changelog | `docs/CHANGELOG_LOCAL_APP.md` |

Nothing was merged, tagged, deployed or installed on the owner's device.

---

## 8. Next owner action

1. Install the candidate on a separate port (8872) in a fresh Termux directory — exact commands in
   `docs/README_LOCAL_APP_v0.2.0.md`.
2. Run the eight-step mobile acceptance checklist on the phone and report times, blank panels or
   layout overflow.
3. Keep v0.1.1 running on 8767 until that smoke passes; rollback is a process restart.

**Remaining blockers:** owner Android visual/timing smoke (not possible here); v2.2.9 approval if
engine integration is ever wanted (canonical RC2 remains HOLD); live Sheet/Drive preflight remains
out of scope for a read-only app.
