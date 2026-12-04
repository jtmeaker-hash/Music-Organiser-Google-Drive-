# MusicVault v2.1.2 — Targeted Acoustic Executor and Skip Telemetry Repair

**Base:** `7d357bfbf1f69fec2f8a5bf4673035676e3fd930` (v2.1.1) on `freebuff/v2080-progress`, verified present before editing.
**Version:** 2.1.2. **Schema:** 3 (unchanged, no migration). **Rollback:** code-only.
**Verification:** full suite **396 passed, 0 failed, 0 skipped** (122 s) with ffmpeg present; baseline on the
same checkout was **380 passed** with ffmpeg present (377 + 3 environment failures without it).
**Nothing in this cycle touched the production database, Google Drive, Google Sheets, a provider or the
network.** Every test uses a temporary SQLite database, a synthetic WAV and an in-memory ranged Drive
double. Nothing was pushed or merged.

---

## 1. Root cause (reproduced, not inferred)

The planner and the executor implemented *two different definitions of "already analysed"*.

Canonical rule (`musicvault/core/acoustic_evidence.py::assess_acoustic_evidence`, used by the planner,
the audit and the Sheets write gate): a stored analysis is current only when
`status == 'completed'` **and** content version matches **and** `analyzer_version` equals
`ACOUSTIC_ANALYZER_VERSION` (2.0.7). A 2.0.6.2 completed row at an unchanged file version is
`stale_analyzer`, `retryable=True`, and therefore planned as `pending_stage=acoustic`.

Executor (v2.1.1 `musicvault/core/scan_orchestrator.py::select_tracks_for_orchestration`): with
`only_missing_acoustic=True` (the default for `execute_acoustic_batch`) the SQL filter was

```sql
NOT EXISTS (SELECT 1 FROM acoustic_analyses aa
            WHERE aa.file_id = t.file_id AND aa.status = 'completed'
              AND (aa.content_version = '' OR t.version = '' OR aa.content_version = t.version))
```

— *any* completed row at the current content version, with no `analyzer_version` condition. For the
reported track (row completed at `f351eee7…`, track version equal, analyzer 2.0.6.2) the row matched,
the track was excluded from the queue, and the stage ran on an empty queue.

Reported symptoms explained exactly:

| Symptom | Explanation |
| --- | --- |
| Run 2: 4 acoustic selected, 0 attempted, 0 bytes | planner selected 4 stale-analyzer tracks; executor queue was empty |
| Run 3: 1 selected, 0 attempted, 0 bytes, no provider/deferral/transfer | same exclusion; no range request was ever opened |
| Acoustic skip reason empty | `_default_stage_runners._acoustic` returned only `{attempted, promoted, bytes}` and `run_validation` stored `{"selected": N, …}` with no per-ID reason |
| Before/after plans identical except `generated_utc` | no stage wrote anything, so the plan could not change |
| 64 MiB run not conclusive | zero requests were made: the budget path was never reached, so that run neither proves nor disproves a budget restriction |

Secondary inconsistencies fixed with the same rule:

* `min_analyzer_version` compared `COALESCE(aa.analyzer_version,'1.0') = ?` (legacy default, no trim)
  instead of the canonical strip/exact comparison;
* the old filter also treated a *non-completed* row as due, so a current-version `decode_error` was
  silently re-run on every pass — contradicting the documented "current-version failure is held"
  policy. It is now held.
* `limit` was applied by slicing rows in the old path; eligibility is now evaluated **before** the
  limit, so a bounded run cannot report an empty queue while eligible IDs sit further down the list.

Reproduction is a test (`test_planner_and_executor_agree_that_stale_analyzer_evidence_is_due`) that
fails on 7d357bf with `assert [] == ['1M_d5a7WsCt…']` and passes after the fix.

---

## 2. What changed

| File | Change |
| --- | --- |
| `musicvault/core/acoustic_evidence.py` | Added `acoustic_work_gate(evidence, force=False)` and reason constants `existing_current_evidence`, `current_version_failure`, `forced_reanalysis`. One pure gate shared by planner, executor and reporting. |
| `musicvault/core/scan_orchestrator.py` | Selection filter replaced by the canonical gate (Python, after scope/ID filtering, before `limit`); executor rewritten to plan every ID with an outcome/reason, skip a missing audio source **without writing a fake failure row**, defer on budget/limit instead of breaking silently, and return per-file telemetry plus configured/effective byte allowances. A completed non-promotable (LOW) result now marks prior `local_acoustic` candidates `is_stale=1` (audit-retained) instead of deleting them; acquisition/decode failures leave them untouched. |
| `musicvault/core/validation.py` | `evaluate_track` reports `file_size_bytes`, `size_known`, `acoustic_execution_eligible/reason`; the acoustic stage runner passes the executor telemetry through; each stage records `unattempted` entries and `unattempted_count`; new `build_execution_summary` aggregates requested/planned/eligible/attempted/completed/failed/skipped/deferred, `no_op_stages`, telemetry coverage and reconciliation; `aggregate_stage_counters` extends its totals; plan/CSV export rows gain size, eligibility and per-file acoustic outcome fields; the run carries a `budget` block. |
| `musicvault/cli/commands.py` | `validate` prints an Execution line, per-stage `reasons`/`bytes`, an Unattempted list with a reason for each ID, an explicit No-op line and the configured/effective byte budget; the JSON export gains `execution` and `budget`. `analyze-acoustic` prints planned/eligible/completed/failed/skipped/deferred, reasons and a no-op line. |
| `musicvault/core/process.py` | The stored `acoustic_summary` omits the (large) per-file list, keeping the unchanged summary keys. |
| `musicvault/__main__.py` | `--max-file-mib` help now states it is shared by hydration and acoustic windows; version docstring bumped. |
| `musicvault/__init__.py`, `setup.py`, `install.sh`, `tests/test_stage1_installer.py` | Version 2.1.2. |
| `tests/test_v212_acoustic_executor.py` | **New**, 16 tests (section 5). |
| `tests/test_v206_acoustic_licensing_and_orchestration.py` | Two assertions that encoded the legacy contract were corrected: a normal run now reanalyses a stale-analyzer row once (and is idle afterwards), and a current-version `decode_error` is held with `--force` as the explicit override. No other assertion changed. |
| `CHANGELOG.md`, this file | 2.1.2 entry and handover. |

Behaviour changes to be aware of:

1. A stale-analyzer completed row is reanalysed by a **normal** `validate` (no `--reanalyze-outdated`
   needed). That is the fix: the planner already promised it.
2. A current-version `decode_error` / `insufficient_audio` / range-cap failure is **held** at that
   analyzer version (`current_version_failure:<status>`); `--force`/`acoustic --force` is the explicit
   override. This matches the v2.1.0 scheduling policy but differs from v2.1.1's accidental retry.
3. A completed LOW re-analysis supersedes older acoustic candidates as stale instead of dropping them.

---

## 3. Telemetry contract (additive)

`execute_acoustic_batch` summary, also passed through the validation stage and exports:

```
requested_count, planned_count, eligible_count, selected_count,
attempted, completed, failed, skipped, deferred,
outcome_counts{attempted,skipped,deferred}, skip_reason_counts{reason: n},
budget{max_mib, max_file_mib, total_cap_bytes, per_file_cap_bytes, header_cap_bytes,
       bytes_used, remaining_bytes, exhausted, over_cap_bytes},
per_file[{file_id, name, content_version, size_bytes, size_known, size_over_per_file_cap,
          analyzer_before, evidence_status_before, evidence_currency_before,
          evidence_retryable_before, bpm_confidence_before, key_confidence_before,
          outcome, reason, status, bytes, analyzer_after, evidence_currency_after,
          bpm_candidate, key_candidate, bpm_confidence_after, key_confidence_after,
          decode_method, budget_remaining_before}],
reconciles
```

Reconciliation invariants (`reconciles=true`): `planned == attempted + skipped + deferred`;
`eligible == attempted + deferred + skipped-for-missing-source`; `selected == attempted + deferred +
skipped` within the queue. Validation aggregates the same counters plus `unattempted[]`,
`no_op_stages[]`, `stages_with_per_id_telemetry[]`, `stages_without_per_id_telemetry[]`.

`over_cap_bytes` exists because a single already-started bounded Range request can finish past the cap
(pre-existing behaviour of `ByteBudgetTracker`); the overrun is now visible instead of hidden.

Reason vocabulary: `existing_current_evidence`, `current_version_failure:<status>`,
`missing_audio_source`, `total_byte_budget_exhausted`, `run_limit_reached`, `forced_reanalysis`, plus
the evidence reasons (`not_analyzed`, `analyzer_version_stale:<old>->2.0.7`, `content_version_changed`).

---

## 4. Exact CLI flags (verified from `--help` on this build)

`musicvault validate`:

```
--scope {library,source,vault}  --limit N  --dry-run  --max-mib MIB  --max-file-mib MIB
--resume  --verbose  --quiet  --file-id ID (repeatable)  --ids-file PATH
--export-json PATH  --export-csv PATH
```
`--max-mib` = shared run byte budget for hydration/acoustic (default 32);
`--max-file-mib` = per-track ranged cap shared by hydration and acoustic windows (default 2).

`musicvault analyze-acoustic`:

```
--scope {source,destination,all}  --folder-id ID  --file-id ID  --limit N
--max-mib MIB (default 64)  --max-file-mib MIB (default 10)  --force  --reanalyze-outdated
--no-hydrate-headers  --header-cap-kib N  --dry-run  --plan-only  --verbose
--export-json PATH  --export-csv PATH
```

Read-only context commands: `musicvault --version`, `musicvault acoustic-audit
[--sample-limit N] [--export-json PATH]`, `musicvault diagnose --file-id ID`.

---

## 5. Tests actually run

Command (sandbox): `PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest -q`
Result: **396 passed in 122.02 s**. Baseline on 7d357bf was 380 passed with ffmpeg present; the
sandbox has no system ffmpeg, so the suite was run with the static `imageio-ffmpeg` binary symlinked
into `.venv/bin` (verification-only, not a repo change). Without it, 3 pre-existing tests fail on
`/usr/local/bin/ffmpeg` regardless of this change.

`tests/test_v212_acoustic_executor.py` (16 tests, temporary DB + real executor + real `run_validate`
CLI function + synthetic WAV + in-memory ranged Drive; no network, no provider, no Sheets):

1. planner and executor agree that stale-analyzer evidence is due (the regression that failed before
   the fix);
2. the reported case: stale 2.0.6.2 row, matching content version, missing key, MEDIUM BPM, terminal
   research → exactly the allowed ID reaches download/analysis **once**, the row is replaced at 2.0.7,
   research attempts and other candidates preserved, no acoustic candidate is stamped 2.0.6.2, and a
   second allowlisted ID with current evidence is not transferred;
3. second run is idempotent (0 attempts, 0 bytes, research untouched);
4. current evidence → skipped `existing_current_evidence`, planner hold
   `acoustic_evidence_insufficient_no_retry`;
5. current-version decode failure → held, `current_version_failure:decode_error`, 0 transfers;
6. missing evidence and changed content are both eligible and analysed;
7. **4 selected / 0 attempted**: every ID deferred `total_byte_budget_exhausted`, reconciliation true,
   no row overwritten, CLI prints No-op + 4 reasons;
8. run-limit deferral reason and unknown-ID allowlist error (never expands);
9. known but out-of-scope ID → excluded, zero work, zero transfer;
10. missing audio source → skip with reason, nothing persisted;
11. per-file cap → attempted failure `range_cap_exceeded` with bytes, `size_over_per_file_cap`, 2.0.7
    row, no promotion;
12. unknown file size → reported `size_known=false`, still attempted;
13. Vault (destination) track goes through the same executor;
14. dry run is read-only and exports `file_size_bytes`, `size_known`, eligibility and both budget caps;
15. completed LOW re-analysis marks the old acoustic candidate stale (audit-retained) and the track is
    held, not re-queued;
16. an undecodable fixture leaves a current-version failure and a held track (no spin).

Not covered here and not claimed: any live Drive/provider behaviour, real FLAC key/BPM accuracy, the
Termux/Android runtime, and the production DB state. The end-to-end pilot below is still required.

---

## 6. Migration and rollback

* **Schema:** unchanged (3). No `ALTER`, no backfill, no data rewrite. Only additive output fields.
* **Forward:** install 2.1.2 over 2.1.1. Existing rows and candidates are read as before; stale rows
  become schedulable exactly once.
* **Rollback:** stop jobs, `git checkout 7d357bf…` / reinstall 2.1.1. Rows written by 2.1.2 are
  ordinary `acoustic_analyses` rows at 2.0.7 and older builds read them fine (they will simply treat
  them as current and skip). No downgrade script is needed.
* **Before any live pilot:** create and verify a database backup (`musicvault backup`) and keep it.

---

## 7. Recommended one-track sequence (read-only first, then separately authorized pilot)

Target: `1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3` — *Alaguan — Come Set Me Free (Radio Mix)*,
`source_only`, content `f351eee70a40d420c1762104501675f1`, duration 141.6 s.

**Step A — read-only diagnostic (0 network, 0 writes):**

```bash
musicvault --version   # must print 2.1.2
musicvault acoustic-audit --sample-limit 5 \
  --export-json /sdcard/Download/mv_v212_audit.json

musicvault validate --dry-run --scope library \
  --file-id 1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3 --limit 1 \
  --max-mib 64 --max-file-mib 64 --verbose \
  --export-json /sdcard/Download/mv_v212_dry.json
```

Inspect in `mv_v212_dry.json`: `batch.selected == 1`; the record's `pending_stage == "acoustic"`,
`acoustic_evidence.currency == "stale_analyzer"`, `acoustic_execution_eligible == true`,
`acoustic_execution_reason == "analyzer_version_stale:2.0.6.2->2.0.7"`, and the real
`file_size_bytes` / `size_known` plus `budget{max_mib: 64, max_file_mib: 64, …}`. If instead the
plan says `current` or `held`, stop: the ship state differs from the reported evidence and the pilot
should not run.

**Step B — live pilot (only with explicit authorization, same ID, bounded bytes):**

```bash
musicvault validate --scope library \
  --file-id 1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3 --limit 1 \
  --max-mib 64 --max-file-mib 64 --verbose \
  --export-json /sdcard/Download/mv_v212_pilot.json
```

Expected, and what to check:

* Stage acoustic: `selected=1 planned_count=1 eligible_count=1 attempted=1` — the 2.1.1 defect was
  `attempted=0`; `completed=1` or `failed=1` with an explicit status; `bytes` > 0 and within the printed
  cap (a single-request overrun is labelled); `reconciles=true`; no `unattempted` entry for this ID.
* The record's `acoustic_execution`: `analyzer_before=2.0.6.2`, `analyzer_after=2.0.7`,
  `status`, `bpm_candidate`, `key_candidate`, both confidences, `evidence_currency_after`.
* Database: one `acoustic_analyses` row for the ID at `analyzer_version=2.0.7`.
  A key that stays `LOW`/unresolved is a legitimate current-analyzer outcome: the track then holds with
  `acoustic_evidence_insufficient_no_retry` and is not re-queued. **A newly resolved key is not promised.**
* Any old 2.0.6.2 `local_acoustic` candidate is retained as `is_stale=1` and is not written to Sheets.
* No other file ID appears in the run (allowlist never expands); no provider call is made for this
  acoustic stage; no Sheets/Drive mutation occurs.
* If the track is blocked, the report must name the reason (`current_version_failure:*`,
  `missing_audio_source`, `total_byte_budget_exhausted`, `run_limit_reached`, or a planner hold such as
  `acoustic_evidence_insufficient_no_retry`) and must not touch another track.

**Step C — confirm the no-op:** repeat Step A. The batch should now be empty
(`selected=0`) and the plan should show `acoustic_evidence.currency == "current"`. A second live run is
not needed.

---

## 8. Outstanding / watchlist (deliberately not changed)

* **Genre resolver hierarchy conflicts** — accepted Discogs Happy Hardcore/Hardcore/Electronic evidence
  for this track still ending provisional "Hardcore" is a separate resolver question. Not touched here;
  no evidence acceptance was loosened and no track was hardcoded.
* **HDRR live matching** — the v2.1.1 improvements remain unverified against live HDRR (previous runs
  made zero fresh/local lookups).
* **Key accuracy benchmark** — still unrun (`docs/BENCHMARK_KEY_BPM.md`). BPM stays integer and key
  stays Camelot; no confidence thresholds were changed.
* `analyze-acoustic --reanalyze-outdated` still requires explicit `--folder-id`/`--file-id` scope
  (unchanged safety guard); with the fix it is no longer needed for stale-analyzer rows in `validate`.
* Hydration/research stage summaries still do not report per-ID reasons; the validation layer lists
  those stages in `stages_without_per_id_telemetry` rather than inventing them.
* JSON exports continue to include full IDs inside `records`/`stages.per_file` even without
  `--verbose` (pre-existing for `records`); CSV rows use shortened IDs unless `--verbose`.
* Budget accounting can overshoot the cap by one bounded request (pre-existing `ByteBudgetTracker`
  semantics); it is now reported as `over_cap_bytes` rather than hidden.

## 9. Boundaries honoured

No push, merge, production database migration, Drive move/upload, Sheet write, provider request, audio
download, full scan or provider-policy change was performed. The commit is local on
`freebuff/v212-executor`; publication needs separate authorization.
