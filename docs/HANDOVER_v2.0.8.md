# MusicVault v2.0.8 — Research Visibility, Scope Reconciliation & Provider Reliability

Branch: `freebuff/v2080-progress` (created from `freebuff/v2071-integration` @ `438ccad`; the v2.0.8
commit is this branch's tip, `git log -1`; no reset, no force push). Development environment: isolated cloud workspace with a temporary config/DB and fake
provider clients. **No production database, Google Sheet cell or Drive file was touched, and no live
provider request was made in this cycle.**

## 1. Status

| Area | Implementation | Offline tests | Live verification |
| --- | --- | --- | --- |
| `Genre - Subgenre - Key - BPM` line under every attempted track | Done | Fixture output + 6 tests | **NOT RUN** (no real audio/providers) |
| Deferred/skipped queue positions with reason, retry, range digest | Done | Fixture + 3 tests | **NOT RUN** |
| Counters: attempted / consumed / attempted-with-deferral / unattempted | Done | Fixture + 2 tests | **NOT RUN** |
| Additive JSON/CSV export (resolved fields, confidence, provenance, state) | Done | 2 tests | **NOT RUN** |
| `musicvault research-status` read-only scope + provider diagnostics | Done | 1 test + CLI smoke | **NOT RUN** (empty temp DB smoke only) |
| Scope reconciliation 2,295 vs 902 (mutually exclusive buckets) | Done | 1 test | Arithmetic from supplied exports |
| HTTP 4xx request error no longer becomes a provider cooldown | Done | 2 tests | **NOT RUN** |
| MusicBrainz adaptive post-rate-limit pacing (bounded) | Done | 1 test | **NOT RUN** (no live load test) |
| HDRR local-lookup counters (separate from HTTP) | Done | 1 test | **NOT RUN** |
| Deferral persistence without an active policy | Done | 1 test | **NOT RUN** |
| Full regression suite | — | **339 passed, 0 failed** | — |

Nothing in this release is production-validated. Provider behaviour was exercised only with fake
sessions/outcomes; the production 503/400 frequencies were not reproduced deliberately.

## 2. Inventory scope: why research covers 902 of 2,295 records

Research selects `is_live_source = 1` only (`Database._work_scope` → `is_live_source = 1`). The
2,295 figure is `get_inventory_summary()["unique_library_tracks"]`, i.e. **source ∪ destination Drive
membership**, not a research queue. Using the numbers in the 2.0.7.1 handover and both run exports:

| Quantity | Value | Source of the number |
| --- | --- | --- |
| Unique library file IDs | 2,295 | preflight/inventory (`root_membership`, both roles) |
| Source membership | 905 | `source_membership_tracks` |
| Destination membership | 1,390 | `destination_tracks` |
| Overlap | 0 | `overlapping_root_tracks` |
| Live source records (`live_total`) | 902 | run 02 and run 03 summaries |
| Difference | 3 | source records excluded from live scope (quarantined) |

So 902 is an intentional scope: **live source files only**. 1,390 records already live in the Vault
destination and are inventoried/reconciled, not re-researched. 902 is not "the library"; it is the
researchable source cohort.

Cohort arithmetic (both run exports, same 902 IDs):

* Run 02: `669 already complete + 233 eligible = 902`.
* Run 03: `760 complete + 141 eligible + 1 exhausted_retry_limit = 902`.
* The prior "142 incomplete" is `902 − 760 = 142`; eligible is `142 − 1 exhausted = 141`, which matches
  run 03's `exhausted_retry_limit = 1`. No scope drift and no completed→incomplete regression.

`musicvault research-status` reproduces this reconciliation on any database with **mutually exclusive
buckets that sum to `total_records`** (`research_scope_report()["reconciles"]`), and `--samples` lists
read-only sample IDs for legitimate exclusions (quarantined, missing identity, title-only, exhausted,
blocked). Nothing is re-queued or reset.

## 3. Counting semantics (run 03: 45 attempts reported vs +42 persisted)

Both differences are the same three tracks, and they are not corruption:

* JSON `attempted = 45`; CSV `research_attempts` delta `= 42`; difference `3`.
* JSON `deferred_without_attempt = 96`; CSV `research_deferrals` delta `= 99`; difference `3`.

A position can be *attempted* (providers answered, possibly from cache) while the lookup stays
incomplete because a provider was in cooldown. Such a position records a **deferral** and does not
consume a track attempt — by design, so provider pacing never burns a retry. That is exactly
`attempted_with_deferral`. v2.0.8 names it, counts it, and reports the identity:

```
attempted = attempts_consumed + attempted_with_deferral
eligible  = attempted + deferred_without_attempt + unattempted
research_deferrals delta = attempted_with_deferral + deferred_without_attempt
```

The third observed gap — untimed cooldown deferrals not being persisted at all when no provider policy
object was active (plain `musicvault research`) — was a real defect and is fixed: the deferral row is
now written without touching status, attempts, candidates or scheduling order.

Run-03 acceptance counts map to the CSV as follows (research outcome ≠ metadata readiness):

| CSV status | Rows | Incomplete | Interpretation |
| --- | --- | --- | --- |
| success | 583 | 48 | recording verified; 48 still carry an incomplete provider to retry |
| partial | 168 | 24 | review-only evidence retained |
| no_match | 117 | 0 | terminal honest no-match; **not** reset |
| retryable_failure | 34 | 34 | retry scheduled |

No row was reset, merged or re-queued by this patch.

## 4. Live progress output

Existing line preserved: `  [current/total] filename -> status (N candidates, Xs)` where `total` is the
eligible queue size. New second line, from the existing resolver over stored candidates only:

```
  [1/3] Virtual Reality.flac -> success (2 candidates, 0.0s)
    - Hardstyle - Euphoric - 8A - 160
  [2/3] Lose Control.flac -> partial (1 candidates, 0.0s)
    - Unknown - Unknown - Unknown - Unknown
  [3/3] Falling Angels.flac -> deferred (provider cooldown) | reason=provider_cooldown (0.0s)
    - Unknown - Unknown - Unknown - Unknown
```

(Real output from `run_research` against an isolated fixture DB with fake providers; timings are the
fixture's, not a live run. Deferred positions show retained values when stored candidates exist.)

Rules enforced by `musicvault/core/progress.py`:

* Canonical taxonomy only — `Euphoric`, `Rawstyle`, not free text such as "Euphoric Hardstyle".
* BPM displayed as an integer (`format_display_bpm`, 40–350); stored raw measurements are not rewritten.
* Key in Camelot when reliably convertible; an unparseable key stays `Unknown` rather than guessed.
* `Unknown` for no resolved value, `Conflict` for contradictory resolved values, `~` for a safely
  retained embedded value, `*` for low-confidence provisional output.
* Colour: green HIGH, yellow MEDIUM/LOW, grey retained, red missing/conflict; automatically disabled
  for `NO_COLOR`, `MUSICVAULT_NO_COLOR`, `TERM=dumb` and non-TTY/piped output. Text markers carry the
  meaning without colour.
* Periodic `running:` totals, with `eta_this_pass=` only after ≥2 measured attempts. The ETA covers the
  current pass, never library completion.
* No provider calls, no writes, no candidate mutation to render a line. Deferred-track candidates are
  loaded in **one** bulk query per run, not one per track.

## 5. Provider findings

**MusicBrainz 503 (16.7% of calls in run 02, 22.9% in run 03).** HTTP 503 + `Retry-After`/
`X-RateLimit-*`/rate-limit body is already classified as a rate limit, never shortened or jittered, and
the published 1.1 s floor cannot be lowered. What remained was recovery: after a genuine rate-limit the
client kept its previous interval. v2.0.8 raises MusicBrainz's own interval to a **bounded, run-scoped
2.0 s floor** once it has actually rate-limited this client (`RATE_LIMIT_RECOVERY_DELAY_SECONDS`, never
below 1.1 s, reset next process) and exposes `adaptive_rate_limit_backoff` in telemetry; the configured
delay is `MUSICBRAINZ_REQUEST_DELAY_SECONDS`. **Cause of the production 503 rate is not proven** — a
shared IP, other clients on the same account, or the multi-request-per-track pattern (search + up to 3
detail calls) are all consistent with the data; we did not run a live load test to distinguish them.
Track-level deferrals (48.1% → 68.1%) are not assumed to be MusicBrainz-only: per-provider
`provider_outcome_counts` now separates them.

**SonoVault HTTP 400.** Verified defect in `providers/base.py`: an unexpected 4xx reached the generic
"unexpected status" branch, and `parse_provider_reset_wait()` happily read `RateLimit-Reset`/
`X-RateLimit-Remaining` headers that gateways attach to *every* response, converting a client/query
error into a timed provider cooldown. 400/422 etc. now return the new non-retryable
`ProviderStatus.REQUEST_ERROR`, never set a cooldown, keep the provider available, and count as
`request_errors`. 429/402/5xx/auth/404 behaviour is unchanged. **Why SonoVault returned 400 is not
known** (no response bodies were available); this fixes the classification, not the request.

**SonoVault "3 calls, 2 OK".** The third outcome was never an HTTP failure bucket: HTTP calls count
transport results, while a clean-but-empty answer is a provider-level `EMPTY` outcome. Per-track
`provider_outcome_counts` now reports `ok`/`empty`/`cooldown_deferred`/… per provider per run, so this
reconciles without changing quotas or retrying.

**HDRR / AudioMeta / Discogs zero calls.** These are different situations and are now visible instead of
inferred:

* AudioMeta/Discogs are constructed only when their credential exists; otherwise the audit records
  `not_configured` (not a failure).
* HDRR is enabled by default but answers from its local SQLite catalogue first. It now counts
  `local_lookups`, `local_hits` and `negative_cache_hits` separately from `calls`, so "0 HTTP calls"
  cannot be read as "provider never ran".
* Under a provider policy, fallback/disabled/priority skips are recorded per provider.
* `musicvault research-status` prints configured / DISABLED_BY_POLICY / FALLBACK_ONLY / OFFLINE_ONLY /
  cooldown / last status for every provider.

No provider order, threshold, confidence gate, licensing rule or quota was changed. No account was
switched to evade limits.

## 6. Exports

JSON (additive; every existing summary key preserved at top level):

```
schema, counting_semantics, scope_reconciliation,
tracks[]: file_id, name, artist, title, research_status, research_incomplete,
          research_attempts, research_deferrals, research_next_retry_utc, research_error,
          candidates_count, resolution_status, queue_state, run_attempt_state,
          run_defer_reason_code, core_fields_ready, readiness_reasons,
          fields{genre,subgenre,key,bpm}{value,confidence,state,provenance,hint}
```

Unknown structured values are `null` (never the display string "Unknown"). `state` is one of
`resolved | retained | provisional | missing | conflict`.

CSV keeps its original ten columns in their original order, then appends `genre, subgenre, key, bpm`,
`*_confidence`, `*_state`, `*_reason`, `core_fields_ready`, `readiness_reasons`, `resolution_status`,
`run_attempt_state`, `run_defer_reason_code`, `queue_state`, `research_error`. Formula-injection
protection and secret redaction are unchanged. `core_fields_ready` is a read-only readiness view, not a
write or move authorization.

## 7. Tests

```
python -m pytest -q            # 339 passed
python -m pytest -q tests/test_v208_research_progress.py   # 20 passed
```

New coverage: output layout for success/partial/deferred/retained/conflict/unknown, integer BPM, Camelot
conversion, `NO_COLOR`/non-TTY, long filenames, no-DB/no-network/no-write guarantee for formatting,
deferral reason + retry + range digest, periodic totals and measured ETA, counter reconciliation with
non-contiguous queue indices, attempt-limit exit, HTTP 400 vs 429 classification, MusicBrainz adaptive
floor, HDRR local counters, scope buckets, CLI read-only behaviour, additive export columns and CSV
safety.

Environment note: the host had no system `ffmpeg`; a static build was placed on `PATH` to run the two
pre-existing acoustic tests. That is a test-host dependency, not a product change. Real-audio acoustic
validation is **not** claimed.

## 8. Update and run (Termux)

This branch is not pushed from this environment (publishing was not authorized). Once it is available on
the remote, from the real repository path:

```bash
cd /root/Music-Organiser-Google-Drive-
source .venv/bin/activate
pgrep -af "musicvault" || true          # do not update while a scan/research is running
git fetch origin
git status --short
git switch freebuff/v2080-progress      # or: git switch -c freebuff/v2080-progress <commit>
git pull --ff-only origin freebuff/v2080-progress
python -m pip install -e .
musicvault --version                    # must print 2.0.8
```

Read-only preflight, then a small scoped run, then resumable research:

```bash
musicvault preflight --remote --export-json /sdcard/Download/preflight_v208.json
musicvault research-status --export-json /sdcard/Download/research_status_v208.json
musicvault research --limit 5 --verbose \
  --export-json /sdcard/Download/research_run04_smoke.json \
  --export-csv  /sdcard/Download/research_run04_smoke.csv
```

If `/sdcard` is not mounted inside proot, export into `/root/.config/musicvault/reports/` and copy out.
Then continue resumably with **fresh** export filenames (no rehydration, no full rescan, no force
refresh):

```bash
musicvault research --limit 250 \
  --export-json /sdcard/Download/research_run04.json \
  --export-csv  /sdcard/Download/research_run04.csv
musicvault research-status --export-json /sdcard/Download/research_status_v208_after_run04.json
```

`--limit` is the maximum number of *attempted* tracks; deferred positions do not consume it. Re-run the
same command to continue; repeating it is idempotent and the queue order is unchanged. Use `--quiet` in
scripts and `--include-title-only` only for the explicit title-only review queue. Do not run any Sheets
apply or Drive move as part of this update.

## 9. Backup, migration and rollback

* **No schema migration** (`SCHEMA_VERSION` unchanged). No new table or column is required.
* Recommended before any long run: `musicvault backup --label pre-v208-research` (existing verified
  online backup). Do not restore an older database over the current one.
* Rollback: `git switch` back to the previous branch and `python -m pip install -e .`. Database rollback
  is unnecessary; new JSON/CSV fields are additive and older readers ignore them. Extra
  `research_deferrals` rows written by v2.0.8 are ordinary scheduling state, not evidence changes.

## 10. Remaining unknowns / next work

* Why production MusicBrainz returns 503 at ~17–23% is still unproven (no live load test authorized).
  The next measurement is `provider_outcome_counts` + `adaptive_rate_limit_backoff` over two runs.
* Why SonoVault returned HTTP 400 is unknown; only its classification is fixed.
* HDRR/AudioMeta/Discogs were not contacted; their zero-call cause must be read from `research-status`
  on the production host (credentials vs policy vs local-only).
* 28 (run 02) / 8 (run 03) recording-verified tracks without genre were **not** re-classified in this
  patch; the display/export now makes them countable per track.
* 34 `retryable_failure` and 168 `partial` rows remain review items; nothing was reset or promoted.
* Destination (1,390) records are out of research scope by design; they are not "missing research".
* The 902-track cohort is not evidence that the engine is production-ready.
