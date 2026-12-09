# MusicVault v2.2.6.1 — execution hotfix report

Base: `release/v2.2.6` at `2ebf411b40e55ae117eaf61858899c6fe67c0331` (verified against the remote
ref before any edit). This release is a surgical hotfix on that tree. No research, acoustic scan,
metadata change, schema change, database reset or migration is part of it.

## What was broken in production (v2.2.6)

Menu option 61 approved the exact pilot batch `pilot-b001` (2 rows, 3 cells) and `run_sheet_batches`
then raised:

```
Execution outcome is uncertain: NameError: name 'execute_live_field_plan' is not defined
```

`run_sheet_batches` imported `build_live_field_plan`, `read_sheet_snapshot` and
`snapshot_fingerprint`, but never imported the production executor. The function-local import in
`run_sheet_field_plan` did not make the name available.

Three further defects would have blocked the workflow after that fix:

1. **Whole-Sheet fingerprint as a stale gate.** Every run compared the live fingerprint of the whole
   `Tracks` tab with the original snapshot. The queue's own first write changed that fingerprint, so
   a restart made every remaining batch stale.
2. **Unscoped shared journal.** `sheet_batch_journal.jsonl` was read without queue ownership.
   Rollback selected verified records by state and manifest only, and `reconcile_queue` counted
   verified file IDs across all queues.
3. **Approval did not require the digest, and preview lost the review facts.** `approve` fell back to
   the queue's own digest when none was given, and menu 61 approved the newest queue file without
   naming a batch. The batch preview dropped field, confidence, category and provenance.

## What this release changes

### P0 — the real entry point

* `musicvault/cli/v225.py: run_sheet_batches` imports the genuine
  `musicvault.core.sheet_live.execute_live_field_plan` and the controlled transport resolves before
  any journal line is written. A missing executor or transport is now a **provable pre-write
  refusal**: nothing is journaled, nothing is marked uncertain.
* The production executor, its digest gate, optimistic concurrency check, pre-write backup,
  manifest and read-back are unchanged.

### P0 — per-batch preconditions instead of a whole-sheet fingerprint

* `batch_precondition()` classifies every exact target cell of one batch as
  `expected_before`, `expected_after`, `other` or `unknown` (unreadable or protected).
* A batch runs only when **its own** cells still hold the queued before values.
* The tab is re-read before every batch, and every target row and Drive ID is re-checked by the
  executor.
* An unrelated edit elsewhere in the tab cannot stale the queue. An edit to a pending batch's target
  holds only that batch, with the exact cell, expected value and found value printed.
* A cell already at the after value without a verified record is `uncertain`, never replayed.

### P0 — journal, approval and queue isolation

* Every journal line carries `spreadsheet_id`, `tab`, `queue_sha256`, `queue_label`, `batch_id`,
  `digest`, `payload_sha256` and the approval ID. Journal scoping is strict:
  a record with a queue digest belongs to that digest only; a legacy record without one is adopted
  only when its batch ID **and** payload digest match a batch of this queue. Ambiguous legacy
  records are held and reported, never assigned by guess.
* `classify_batches`, `next_runnable_batch`, `plan_resume`, `reconcile_queue` and rollback all work
  inside that scope. A verified file ID in another queue never makes a row look verified, and a
  wrong-queue rollback selects nothing.
* `approve` requires the exact `--confirm-sha256` (no fallback), requires one named batch or exact
  file IDs, and refuses a whole-queue approval. The approval file is re-verified with its own
  SHA-256 before execution.
* Rollback only touches verified records with a manifest inside the selected queue scope.
* A failed or uncertain read-back is never retried automatically.

### P0 — safe recovery of the existing pilot

* New read-only action `recover` (`musicvault/core/sheet_batch_recovery.py`, menu 62, CLI
  `sheet-batches --action recover`). It reads the exact spreadsheet, IDs, current cells, protections,
  expected before/after values, the scoped journal and the matching manifest/apply marker.
* Each exact cell is classified `before` / `after` / `other` / `unknown`, and the decision is one of:
  * `not_written` — every cell still holds its before value, no conflicting manifest or operation and
    protections permit; **retry allowed through a fresh prepare and a fresh approval**;
  * `written_verified` — every cell holds the after value **and** a verified execution record exists;
    no replay;
  * `after_observed_unproven` — every cell holds the after value but nothing proves who wrote it;
    held for one inspection, no replay;
  * `partial_or_conflicting`, `held_for_investigation`, `unreadable` — no write, no replay.
* The decision is written to `Exports/sheet_pilot_recovery_*.json` and one
  `recovery_decision` journal line is appended. Original journal lines, the queue, the approval, the
  database and every manifest are kept unchanged. `uncertain` is never edited to `pending`.

### P1 — accurate review, narrow quality holds

* The batch preview now has one entry per queued cell with the exact `before` → `after`, `field`,
  `confidence`, `category` (`fill` / `correction` / `placeholder_replacement`), provenance list,
  `evidence_source`, `missing_provenance` and `missing_confidence`.
  `preview_cell_count == cell_count` and `queue["preview_reconciled"]` is reported.
* New `preview` action (menu 61 step, CLI `sheet-batches --action preview --batch-id …`) prints the
  exact payload of one batch.
* No genre write was added to the pilot scope, and no confidence threshold was lowered.

## What this release does **not** do

* It does not perform any live write from the development workspace. Operator approval stays on the
  device.
* It does **not** claim any production write happened. The v2.2.6 pilot outcome must be read from the
  operator's own Sheet with `recover`.
* It does **not** fix the questionable proposals (`Nightcraft – Time` Techno/127,
  `Act of Rage – Let The Games Begin` 78, fields with missing provenance). Bulk stays blocked pending
  a separate review of those genre and BPM proposals.
* It does **not** evaluate parent routing or expand into HDRR/research redesign. Parent routing can be
  evaluated separately, read-only.
* No database schema change, no migration, no reset. Queue format version stays
  `v2.2.6_sheet_batch_queue`, so v2.2.6 artifacts remain readable.

## Gates: code vs live production

| Gate | State |
| --- | --- |
| Base commit and ancestry verified (`2ebf411b…`) | code gate, passed |
| Production executor import in the batch workflow | code gate, passed |
| Per-batch preconditions, queue-scoped journal, digest-bound approval | code gate, passed |
| Read-only recovery of an uncertain batch | code gate, passed |
| Real `run_sheet_batches` prepare/preview/approve/run regression with a stateful fake transport | code gate, passed (`tests/test_v2261_execution_hotfix.py`, 13 tests) |
| Full test suite | 1493 passed, 2 failed, 1 stale-collection re-check now passes |
| Failed tests | 2 ffmpeg-dependent tests in `test_v206_acoustic_licensing_and_orchestration.py`; this machine has no `ffmpeg`, and the failure is at fixture creation (`RuntimeError: This test needs a working ffmpeg…`). They do not touch this change. |
| Live Sheet read of the operator pilot | **not performed here** — operator must run `recover` |
| Actual 2-row / 3-cell write with zero mismatches | **not performed here** — operator action |
| Bulk approval / parent movement | **not authorised by this release** |

## Operator steps (menu first)

1. Install / update as usual (`install.sh`), version `2.2.6.1`.
2. **Recover the uncertain pilot** — menu **62**, choose the queue, accept the read-only reconcile,
   then accept the recovery evidence for `pilot-b001`. Read the decision and the three cells.
   Nothing is written by this step.
3. **Prepare the bounded pilot again** — menu **60**, scope `pilot`, enter these two exact IDs:
   `1KqNjpI4iSZOYIZu603LA_tKE8YYBHIZR`, `1CB2IPy4VR3s0jSRspOcQww0AOiqynNIO`.
4. **Review and approve** — menu **61**, select the queue, select batch `pilot-b001`, read the exact
   payload (before → after, field, confidence, category, evidence), then answer YES to
   "Approve exactly this batch digest and run it once". The default answer is NO.
5. **Verify** — the run prints `Status: applied_verified` and
   `Read-back: verified verified=3 mismatched=0`. Confirm the same on the Sheet.
6. Do not approve a bulk queue batch until the genre/BPM review of the held proposals is done.

CLI equivalents:

```bash
python -m musicvault sheet-batches --action recover --queue-path <queue.json> --batch-id pilot-b001
python -m musicvault sheet-batches --action prepare --label pilot --file-id <ID1> --file-id <ID2>
python -m musicvault sheet-batches --action preview --queue-path <queue.json> --batch-id pilot-b001
python -m musicvault sheet-batches --action approve --queue-path <queue.json> --batch-id pilot-b001 --confirm-sha256 <queue digest>
python -m musicvault sheet-batches --action run --queue-path <queue.json> --batch-id pilot-b001
```
