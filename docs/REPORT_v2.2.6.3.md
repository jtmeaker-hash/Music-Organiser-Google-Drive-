# MusicVault v2.2.6.3 — production journal recovery hotfix

Follow-on to the v2.2.6.1 Sheet execution hotfix and the v2.2.6.2 parent routing hotfix. Based on
`release/v2.2.6.2` at `30735f2427462e60737581db5c9080743737ccee`. The code candidate of this
release is the first commit on `release/v2.2.6.3`; its exact SHA is recorded in the release message
and by `git ls-remote origin refs/heads/release/v2.2.6.3`.

## Why the version is 2.2.6.3, not 2.2.6.2

The requested branch `release/v2.2.6.2` already existed and was published with the parent routing /
execution parity hotfix (commit `30735f2`, parent `531426e` = v2.2.6.1). It was inspected before any
change. It was not overwritten and not force-pushed. This recovery hotfix is a separate release on
top of it, with its own version because two different builds must never share one version number.
`main` (`1c94990`), `release/v2.2.6` (`2ebf411`) and `release/v2.2.6.1` (`531426e`) are unchanged.

## Production state that had to be reproduced

- Original v2.2.6 attempt at `2026-12-09T16:30:34Z`: `started` then `uncertain` with
  `NameError: name 'execute_live_field_plan' is not defined`. Batch `pilot-b001`, batch digest
  `9d99be49…`, 2 rows, 3 cells. No queue scope on those two legacy lines.
- v2.2.6.1 menu 62 at `17:31:38Z`: a fresh read proved all 3 cells still held their before values.
  It wrote a `recovery_decision` (`not_written`, `retry_allowed=true`,
  `replay_allowed=false`) scoped to the **old** queue digest `ce0f6b7d…`.
- Fresh queue `e8980b20…` at `17:35:32Z` and fresh approval at `17:37:57Z`. The batch had the same
  batch ID, digest and payload, as expected for identical content.
- Menu 61 refused: `Batch pilot-b001 needs reconciliation…` with 2 uncertain rows, 0 verified and
  1 held record.

## Root cause (code locations)

1. `musicvault/core/sheet_batch_queue.py::classify_batches` reads only records that belong to the
   queue. A legacy record without a queue digest is adopted by exact batch ID and payload digest, so
   the fresh queue correctly saw the old attempt as `uncertain`.
2. `record_in_scope` returns false for the v2.2.6.1 decision, because it carries the old queue digest.
   So the decision was held as a foreign record and never reached the state machine.
3. Nothing bound a recovery decision to a later queue at all: there was no retry-authorization
   contract, only the boolean on the decision record. `next_runnable_batch` therefore blocked the
   batch forever, and menu 61 could only refuse.
4. A second, smaller defect: `classify_batches` picked the latest record by batch ID alone. A foreign
   queue that reuses the name `pilot-b001` with a different payload would have staled or blocked an
   unrelated batch.
5. Queue listing sorted file names lexicographically. `2.2.6.1_…` sorts before `2.2.6_…`, so an older
   queue could look newer.

## Before / after state

Before:

```
started (legacy, no queue)  ->  uncertain (legacy, no queue)
                                    |
recovery_decision (not_written, old queue) -- held, unreachable
                                    |
fresh queue batch  ==>  classify: uncertain  ==>  menu 61 refuses  ==>  dead end
```

After:

```
started -> uncertain
              |
        recovery_decision (not_written, old queue, 64-hex decision digest)
              |
        evaluate_link: payload + target + attempt + decision + live before values + link unused
              |
        recovered_not_written  --(fresh approval)-->  recovery_link (consumed once)
              |                                              |
              +--> precondition re-read --> started --> executor --> verify --> verified
                                                              |
                                                       second run: skipped, no write
```

Any failing check keeps the batch `uncertain` and names the failing check. Nothing is deleted or
rewritten; the old journal is a byte-for-byte prefix.

## The contract

`musicvault/core/sheet_batch_linkage.py` (new, pure, read-only) checks:

| check | meaning |
| --- | --- |
| `batch_payload_identity` | the batch has its exact ID, digest and file IDs |
| `original_attempt_present` | a `started`/`uncertain`/`failed` record for this exact payload and target |
| `recovery_decision_present` | a `recovery_decision` for this exact payload and target |
| `decision_not_written` | the decision state is `not_written` |
| `retry_allowed` | the decision says retry is allowed |
| `decision_digest_present` | a 64-hex `decision_sha256` is recorded |
| `no_newer_unresolved_attempt` | no attempt after the decision is still unresolved |
| `link_not_reused` | this link has not been consumed |
| `live_cells_still_before` | every target cell, from one fresh read, still holds its before value |
| `decision_is_not_an_approval` | the decision carries no approval digest |

The `link_id` is a SHA-256 over the new queue digest, the exact batch payload, the original attempt
identity and the decision digest. Starting the linked attempt appends one `recovery_link` line. A
second attempt with the same link is refused. The decision is never promoted to an approval: the
executor still needs a fresh approval file whose own SHA-256 is verified.

## Security and compatibility decisions

- A decision from queue A can release a batch in queue B only through the exact payload, target,
  attempt and live-cell checks above. It is not a generic waiver.
- Old approvals are never reused: the approval file must belong to the new queue digest and pass its
  own SHA-256 check.
- No journal line is edited or removed. New kinds: `recovery_link`. Old readers see an unknown kind
  and ignore it; the queue/journal schema is unchanged and remains readable.
- Ambiguous history stays held. A truncated `approval_id` is evidence, never proof.
- Verify-then-write is unchanged: the batch is re-read immediately before the single attempt, and a
  read-back must verify every cell. An unknown transport outcome is never retried automatically.
- A mixed `expected_before`/`expected_after`/`other`/`unknown` read holds the batch. All-after holds;
  it is not replayed.
- Every attempt, including a refusal, writes `sheet_attempt_report_<version>_<stamp>.json` in the
  configured export directory. A failed export prints and never hides the attempt.

## Changed files

- `musicvault/core/sheet_batch_linkage.py` (new): ownership and retry authorization contract.
- `musicvault/core/sheet_batch_queue.py`: `recovered_not_written` state, `recovery_links` input,
  payload-digest record matching plus `ignored_foreign_records`, chronological queue keys,
  `missing_provenance_reason`.
- `musicvault/cli/v225.py`: attempt reports, pre-write refusals, link evaluation and consumption in
  `run`, new read-only `authorize` action.
- `musicvault/cli/menu.py`: chronological queue list with version, scope, digests and explicit
  selection; menu 62 authorization check and guided fresh prepare.
- `musicvault/__main__.py`: `sheet-batches --action authorize`.
- Version 2.2.6.3 in `musicvault/__init__.py`, `setup.py`, `musicvault/cli/v225.py`, `install.sh`,
  `tests/test_stage1_installer.py`; CHANGELOG; this report.
- `tests/test_v2263_journal_recovery.py` (new, 19 tests).
- `tests/test_v2261_execution_hotfix.py`: the menu script follows the new explicit queue prompt.

## Tests

Commands, on the exact candidate:

```
.venv/bin/python -m pytest -q tests/test_v2263_journal_recovery.py
.venv/bin/python -m pytest -q tests/test_v2262_parent_execution_parity.py \
    tests/test_v2261_execution_hotfix.py tests/test_v226_execution.py \
    tests/test_v225_rc2_integration.py tests/test_v225_workstreams.py tests/test_stage1_installer.py
FFMPEG_BINARY=<imageio-ffmpeg binary> .venv/bin/python -m pytest -q
```

FFmpeg was provided without root by installing the `imageio-ffmpeg` wheel and pointing
`FFMPEG_BINARY` at its bundled binary (`ffmpeg version n9.0.2`). The two FLAC fixture tests that
failed in earlier releases pass with it; they are unrelated to this change.

The new tests replay the exact production shape with synthetic IDs and digests computed by the
production helpers: legacy `started` + `uncertain` + a scoped `not_written` decision, a fresh queue
with the same batch ID and digest, and a fresh approval. They assert that:

- the real `run_sheet_batches` path reaches the real executor once, writes exactly 3 cells in 2 rows,
  reads back verified, and appends `recovery_link`, `started`, `verified` after the untouched prefix;
- a repeated invocation writes nothing and does not consume the link twice;
- a missing decision, seven tampered-decision variants, a changed live cell, all-after values and an
  already-used link all hold with no write;
- a foreign queue with a different payload neither links nor contaminates the other history;
- an approval refusal and a successful attempt each export their own attempt report;
- `authorize` is read-only; queue order follows the parsed timestamp across `2.2.6` and `2.2.6.1`
  names; preview names the missing-provenance reason; the link ID changes with the old attempt.

Actual results are in the release message. `python -m musicvault sheet-batches --help` lists
`authorize`.

## P2 bounded diagnostics (report only, nothing changed)

- `Living Fast`, subgenre `Euphoric` vs proposed `Rawstyle`, MEDIUM, noop reason
  `already_correct`: in `musicvault/core/sheet_live.py` the noop reason is set only when
  `values_agree(field, cell.value, resolved)` is true, after the manual-lock and conflict holds.
  The label therefore means "the cell already holds the resolved value". It does not mean "the
  resolver chose the parent genre". The reported pair (subgenre cell `Euphoric`, parent proposal
  `Rawstyle`) is two different fields; the noop refers to the cell that already agrees. Without the
  live row I cannot settle which field the operator compared, so this stays a reporting ambiguity,
  not a resolver defect. Nothing was relabelled and no value was changed.
- `Saving Light` key `9A` with HIGH confidence and empty provenance: `library_authority._provenance_for`
  labels a value `local_acoustic` only when an acoustic row agrees, and `catalogue` only when a
  durable decision exists. A resolver value with neither has no provenance record at all. That is a
  real evidence gap, not a missing provider name. No provider was invented; preview now states the
  reason (`missing_provenance_reason = no_acoustic_or_durable_record_for_this_value`) so the gap is
  explicit at approval time.
- Units: the full-ledger figures stay cell-level (1689 proposed writes = 1425 fills + 264 placeholders,
  0 corrections; 1146 rows; 46 batches). The pilot is 2 rows / 3 cells. Reports keep rows and cells
  separate.

## Known issues and held work

- No live Sheet or Drive write was made here. The production acceptance (2 verified rows, 3 verified
  cells, zero uncertain, then reconcile and a repeat-no-write run) still needs the operator.
- Folder creation, bulk approval, parent movement and any new bounded bulk plan remain separate and
  blocked. This release does not declare the engine complete.
- A decision whose `decision_sha256` was computed by v2.2.6.1 cannot be recomputed byte-for-byte from
  the journal line alone. It is accepted only as a 64-hex recorded digest, together with a fresh
  revalidation of the exact attempt, payload, target and live cells. New decisions by this version
  keep the same field.

## Termux installation (verified SHA filled by the release message)

```
cd ~/Music-Organiser-Google-Drive-
git fetch origin
git fetch origin
git checkout -B release/v2.2.6.3 origin/release/v2.2.6.3
git rev-parse HEAD   # must equal the SHA in the release message
pip install -r requirements.txt
python -m musicvault --version     # must print 2.2.6.3
```

Do not reset the database, do not delete the journal, do not rerun research or acoustics.

## Operator steps from the current production artifacts

1. Backup the database if needed. Keep `sheet_batch_journal.jsonl` exactly as it is.
2. Update to 2.2.6.3 and run menu 62. Choose the queue by the timestamp shown, not by file name. The
   list is chronological and shows version, scope and digest.
3. Accept the read-only reconcile, then the recovery evidence. Then answer YES to the read-only retry
   authorization check. It prints every check and the link ID.
4. If the check says a retry is authorised, accept the offered fresh prepare of the same two exact
   IDs. Then use menu 61, choose the newest queue, review the exact three cells, and approve that
   digest once. The run appends `recovery_link`, then `started`, then `verified`.
5. Collect `sheet_attempt_report_*.json` and `sheet_pilot_recovery_*.json` from the export directory
   (`/sdcard/Download/MusicVault/Exports` on Termux). Do not edit the journal.
6. Re-run menu 62 to confirm the verified rows, then run the same approval again to confirm zero
   additional writes. Only then consider a NEW bounded bulk plan.

The original v2.2.6.1 recovery decision **can be reused** when the fresh batch keeps the same payload
and the live cells still hold their before values; that is exactly what the authorization check
proves. If any check fails, run the read-only recovery again under 2.2.6.3; do not delete or rewrite
history.
