# MusicVault v2.1.7.3 — Research Telemetry, Eligibility and Progress Correction

Status: **local candidate** (committed locally, not published). Schema **3**, analyzer **2.0.7**,
`SHEET_SETUP_VERSION` **v2.1.6.1** and `SHEET_ROW_RECOVERY_VERSION` **v1** are unchanged.

This release corrects what the engine **reports and selects**; it does not change how a provider is
queried, how a candidate is verified, how a route is decided or how a Sheet row is written.

## Observed defect (Run #5, baseline v2.1.7.2 / `b705d73`)

Run #5 ran for 3,750 s, inspected 1,489 records, made 347 provider attempts, deferred 1,815
enrichment items and ended with:

* `immediate eligible research: 0` while 1,240 tracks held overdue retry stamps;
* `next_retry_utc = 2026-12-02T14:17:51Z` — five days **in the past**;
* an audit reporting 93 terminal records that no engine attempt ever produced, and 114
  "all_core_fields_resolved" metadata holds on records that were in fact resolved;
* `run --scope all` researching Vault-only records while diagnostics bucketed them
  `destination_only_not_research_scope`.

## P1 — research scheduler and telemetry

* **Epoch-inspected is not eligibility.** `run_process` now reports both counters separately:
  `epoch_eligible_research` (what this invocation's checkpoint still allows) and
  `eligible_research` / `research_telemetry.globally_due_now` (what is due in scope right now).
  A finished epoch can no longer look like "nothing to do".
* **Actual attempts, terminal outcomes and inspected outcomes are separate.**
  `research_telemetry` reports `epoch_inspected`, `actual_attempts`, `inspected_outcomes`,
  `terminal_outcomes`, `deferred_due_now`, `future_deferrals`, `legacy_zero_attempt` and
  `terminal_complete`.
* **Next retry uses future timestamps only.** The backlog query now returns due-now and future
  counts plus a future-only `MIN(due_utc)`; `get_last_research_run_summary()` filters its own
  deadlines the same way and reports `stale_past_retry_count`. A past stamp is reported separately
  as `ignored_past_retry_utc`, never merged into the next retry.
* **Pause reasons distinguish three states.** `classify_pause_state()` gained
  `deferred_enrichment_due_now`: work that is already due but was deferred without a request is no
  longer described as "none are due now". Future deferrals keep their existing sentence.
* **Resume behaviour is explicit and tested.** A resume bumps the epoch, which reopens overdue
  deferred records; terminal research stays excluded by the status contract, so `--provider`
  enrichment work is the only path that revisits a terminal record, and only when an enrichment row
  is due. Two consecutive resume epochs are covered by a regression test.
* **Legacy zero-attempt records are eligible.** A terminal status with `research_attempts = 0`
  (the v2.1 migration backfill) is not engine evidence. `get_live_tracks_for_research()` gained a
  third, mutually exclusive queue class `unattempted`; the scheduler considers it last so it can
  never starve first-pass/retry fairness. After one real attempt the record leaves the class. No
  forced refresh is involved and no other record is re-queried.

## P2 — full-library scope

* The pipeline passes one canonical scope (`normalize_scope`) to hydration, research, the next-track
  selector, the diagnostics and the audit. `run --scope all` therefore treats source and Vault
  records identically, and `--scope source` no longer researches Vault records silently.
* `get_research_queue_diagnostics()` takes `scope` and resolves it through the same `_work_scope`
  predicate as the scheduler, instead of a hard-coded `is_live_source = 1`.
* New `get_research_work_breakdown(scope=...)` reconciles every record into exactly one bucket
  (`terminal_complete`, `legacy_zero_attempt`, `pending_due`, `deferred_future`, `exhausted`,
  `blocked`, `missing_identity`, three exclusion buckets) and reports source and Vault separately
  with completion percentages. Membership is never evidence: a record is terminal only when the
  engine attempted it, the status is terminal, nothing is incomplete and the version matches.
* `research-status` prints the reconciled work line and both roots, and its scope note now states
  the root-agnostic contract instead of "live source records only".

## P3 — audit correctness

`_outstanding_checks()` parsed the readiness **success** token `all_core_fields_resolved` as a
`field:detail` hold, inventing a phantom metadata check on every resolved record (the 114 holds).
The token is now dropped when — and only when — `core_fields_readiness()` says the record is ready.
Identity, confidence, conflict, manual-lock and routing safeguards are untouched, and an unresolved
record still produces its genuine field holds.

## P4 — `musicvault progress`

A native, strictly read-only monitor:

* opens the database with `Database(..., read_only=True)`, which uses a SQLite `mode=ro` URI, so a
  write is impossible even if a caller reaches a mutating method;
* **never takes the writer lock**, which is exactly what lets it run while an engine process holds
  it;
* reports run id, phase, epoch and stage state; engine job PIDs (from argv inspection, where tmux is
  not a job); inspected vs actual attempts; terminal completion and remaining workload; acoustic
  coverage, failures, BPM/key confidence yields; measured bytes, average analysis time and request
  count; research and acoustic ETA with their measurement basis; provider cooldowns and the next
  eligible retry; and source/Vault completion percentages.

Refresh is automatic on an interactive terminal (`--watch`, `--interval`, default 2 s) and one-shot
otherwise (`--once`). Values that cannot be measured are printed as `unknown`, never `0`: a transfer
budget is unknown because no budget is persisted, and an ETA is unknown until throughput has been
measured. `progress` is a quick subcommand, so the monitor is never counted as an engine job.

## P5 — provider policy

`effective_provider_policy()` is now derived from the predicates the engine actually uses:
`allows_fresh_calls` mirrors `ProviderPolicy.permits()` plus provider construction (terms do **not**
gate transient queries in this engine), and `allows_persistent_cache` /
`cache_evidence_usable` mirror `BaseProvider.can_persist_cache()` (class default or explicit
clearance). `fresh_call_scope` no longer reports `disabled` merely because terms are unclear.
`_OPEN_CACHE_FAMILIES` is asserted equal to each provider class's own
`ALLOWS_OPEN_PERSISTENT_CACHE`, so the map cannot drift. No provider terms, restriction, quota,
cooldown, breaker or hard block is bypassed.

## Regression coverage

`tests/test_v2173_research_telemetry_and_progress.py` (17 tests, all offline):

* the Run #5 shape — overdue stamps, cooldown deferrals, zero attempts, zero `research_selected`,
  non-zero global due work and a past retry that is not reported as next;
* paste-state classification for due-now vs future deferrals vs complete;
* two consecutive resume epochs (deferred reopened, terminal not repeated);
* legacy zero-attempt eligibility, one real attempt, then terminal and no repeat;
* past and future retry stamps separated in both the queue and the last-run summary;
* source/Vault equivalence under `--scope all`, source-only under `--scope source`, diagnostics
  agreeing with the scheduler, and Vault placement not counted as completeness;
* the phantom hold removed (unit and full-audit) while a resolved record is credited;
* the monitor reading under a held writer lock, refusing to write, reporting `unknown` instead of
  `0`, and computing ETA from measured throughput;
* provider policy agreement and the open-cache map equality.

The existing 797 tests are unchanged and still pass.

## Safe operator path (no forced refresh)

```
musicvault research-status --scope library     # reconciled source/Vault work, future-only retry
musicvault progress                            # live, read-only, works beside a running engine
musicvault run                                 # resumes; overdue deferrals reopen
```

No production scan, download, Sheet write, Drive move, database reset or forced provider refresh is
performed or required by this release.
