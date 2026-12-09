# MusicVault v2.2.3 — production findings from the Master Sheet preview

This note explains the numbers from the first whole-library Master Sheet preview.
It names the code path behind each number.
It records what the shared field contract now blocks and reports.
It does not replace the release report.

## 1. What the preview reported

| Finding | Count | What it measures |
|---|---|---|
| Unique indexed Sheet rows | 2,295 | `summary.total_indexed_unique_rows` in `build_tracks_write_preview` |
| Proposed BPM writes | 712 | `field_changes` with `field == "bpm"` in `proposed_row_updates` |
| BPM write state and source | 712 | All `MEDIUM_PROVISIONAL`; all provenance `local_acoustic` |
| Supporting review cells | 4,898 | `cell_writes` in columns Q:AA on updated rows |
| Proposed key writes | 0 | No `field_changes` with `field == "key"` |
| Proposed parent genre writes | 0 | No `field_changes` with `field == "genre"` |
| Proposed subgenre writes | 0 | No `field_changes` with `field == "subgenre"` |
| BPM proposals repeating a resolved database value | 706 | `field_decisions(bpm).value` agrees with the proposal |
| BPM proposals contradicting a decision state | 6 | `field_decisions(bpm).value` differs from the proposal |
| Stale acoustic key fields skipped | 768 | `summary.stale_acoustic_key_fields_skipped` |
| Terms-held candidates | 310 | `terms_held_candidates` |
| Terms-held candidates, AudioMeta | 286 | Same list, provenance contains `audiometa` |
| Terms-held candidates, HDRR | 24 | Same list, provenance contains `hdrr` |

Two sums are exact and useful. 706 + 6 = 712, so every BPM proposal either repeats a resolved
value or contradicts one. 286 + 24 = 310, so every terms-held candidate belongs to AudioMeta or
HDRR.

The 4,898 review cells are audit cells: state, reason, provenance, decision text and timestamps.
They are supporting writes. They are never counted as recovered metadata.

## 2. Why 706 BPM proposals looked like new work

The write planner read the Sheet row only. `planned_row` in `musicvault/core/rules.py` checks the
lock and state columns, the current cell value, placeholder text such as `Unclassified` or
`Needs Review`, and the confidence of the new evidence.

It never read `field_decisions`, `manual_field_locks` or `metadata_conflicts`.
`build_tracks_write_preview` in `musicvault/core/sheets_sync.py` did not read them either.

The database could already hold a resolved BPM of 150 for a file.
The Sheet BPM cell was empty.
The planner proposed 150 again and called it a BPM write.
No contradiction was visible, because the planner had no visible prior value.
The write was not wrong. It was a **transfer** of an existing value, not a recovery.
The 706 count is the size of that invisible transfer.

Before the contract, all 712 writes fell into one total.
An operator could not tell a transfer from a new resolution or a correction.

## 3. Why the six conflicting BPM records became eligible

The same blindness caused the six conflicts. The path that makes a conflict eligible is:

* `field_decisions(bpm)` holds a value, such as 150, with a confidence level and a state;
* the Sheet BPM cell is empty or holds a placeholder;
* a fresh `local_acoustic` candidate proposes a different integer, such as 138;
* `planned_row` takes the "blank or placeholder" branch;
* the new evidence is `MEDIUM`, and `save_medium` is on;
* therefore `planned_row` writes the new value without a comparison to the stored decision.

After the contract, the six rows carry the `durable_conflict` hold code.

`planned_row` then computed a fresh `MEDIUM_PROVISIONAL` state for that cell.
It never compared the proposal with the stored decision.
The completion dashboard reads the stored decision.
So the dashboard and the planner reported different states for the same file.

The dashboard was right. The stored decision is the durable record.
The planner was wrong, because it treated an empty cell as an unresolved field.

## 4. Why 768 acoustic key fields were skipped

`_acoustic_candidates_for_write` applies a field-level analyzer rule.
The rule lives in `musicvault/core/acoustic_evidence.py`:

* BPM needs analyzer 2.0.7 or newer;
* key needs analyzer 2.2.0 or newer.

v2.2.0 changed the harmonic key path only. The BPM path did not change.
So a 2.0.7 candidate keeps its BPM and loses its key.
The function removes the key and records `key_dropped_reason`:

```
analyzer_version_stale_for_key:2.0.7->2.2.0
```

`stale_acoustic_key_fields_skipped` counts these removals.
Each removal is skipped **evidence**.
It is not a blocked field and it is not a zero proposal.
Only a key reanalysis at 2.2.0 or newer can produce a key for that file.

## 5. Why no key, parent genre or subgenre writes were proposed

Two different reasons produced the same zero. They must be reported apart.

**Reason A — the Sheet cell already holds a concrete value.**
`planned_row` protects a non-empty, non-placeholder cell.
It records `EXISTING_UNVERIFIED` or keeps the prior verified state.
The field is **populated**, not blocked. This is normal and safe.

**Reason B — the field is genuinely held.** The decision codes are:

* `TERMS_HOLD` — provider retention terms are not cleared for the field;
* `REVIEW` — LOW confidence, artist-derived HDRR evidence, fuzzy match or version mismatch;
* `REVIEW_HOLD` — a human review hold is recorded in the Sheet row;
* `PAIR_INCOMPATIBLE_HOLD` — the effective genre/subgenre pair is invalid;
* `EXISTING_CONFLICT_REVIEW` — new evidence disagrees with an unlocked existing value;
* the contract codes `durable_conflict`, `unresolved_metadata_conflict` and `manual_lock`.

The preview counted `existing_values_protected` and `held_by_field`.
It did not split Reason A from Reason B in the exported JSON.
The original split cannot be reconstructed from that run.
The new `field_outcomes` block reports it per field: `sheet_populated`,
`proposed` and `blocked` by code.

Do not read the zero as "the key detector found nothing".
Read it as "no field was both empty and safely writable".

## 6. Why the terms-held split must come from candidates

AudioMeta and HDRR are different families with different terms.
`terms_held_candidates` is a list of field candidates, not files.
Each entry carries a `provenance` list, so the split is a count over that list:
286 entries include `audiometa`, and 24 include `hdrr`.

The old `terms_held_hdrr_fields` counter counts fields whose provenance includes HDRR. It is not a
candidate count, and it does not separate AudioMeta. The new `terms_held_by_family` block counts
candidates per family, and its total must equal `terms_held_field_candidates_count`.

## 7. The shared field eligibility contract

`musicvault/core/field_contract.py` is a new read-only module.
All writers and reports use it as one gate.

`load_field_authority` reads, in bulk and without a write: `field_decisions` (value, level, state,
reason), `manual_field_locks`, `metadata_conflicts` with `resolved = 0`, and `acoustic_analyses`.
`evaluate_change` returns one outcome: `write` or `hold`.

### Hold codes

| Code | Meaning |
|---|---|
| `manual_lock` | A manual lock or a `USER_LOCKED`/`VERIFIED` decision holds the field. |
| `durable_conflict` | A durable decision holds a different value. This is the six-conflict case. |
| `unresolved_metadata_conflict` | `metadata_conflicts` has an unresolved row for the field. |
| `unresolved_recording_identity` | MEDIUM acoustic BPM or key with no verified recording identity. |
| `tempo_conflict` | MEDIUM acoustic BPM where the tempo action is not `keep`, or its integer differs. |
| `stale_acoustic_evidence` | The analyzer cannot support the field. Applied before `evaluate_change`. |

A hold never writes. A hold never deletes an existing value.

### Write categories

| Category | Meaning |
|---|---|
| `existing_transferred` | The database already resolved this value. The Sheet cell was empty. |
| `newly_resolved` | No prior durable value. This run resolved the field. |
| `confidence_upgrade` | Same value, stronger confidence than the durable decision. |
| `correction` | The Sheet cell held a placeholder. The write replaces placeholder text. |

Supporting review cells stay outside these categories.
They are counted separately and are never recovered metadata.

### The medium-confidence rule

A MEDIUM `local_acoustic` candidate is not enough on its own for BPM or key.
The contract also requires:

* a resolved recording identity: the file carries an embedded artist and title, and no unresolved
  user override conflict is recorded;
* for BPM, a tempo audit action of `keep` with the same integer.

This closes the path where a MEDIUM acoustic candidate bypassed a recording or tempo conflict.

## 8. Worked examples

All examples use the contract as written. BPM values are integers.

| Case | File ID | Sheet before | Evidence and authority | Outcome | Sheet after |
|---|---|---|---|---|---|
| 8.1 Existing BPM transferred | `fid_prod_0001` | BPM empty | decision 150 MEDIUM `MEDIUM_PROVISIONAL`; new 150 MEDIUM acoustic; identity HIGH; tempo `keep` 150 | `write` / `existing_transferred` | `150` |
| 8.2 Durable conflict | `fid_prod_0002` | BPM empty | decision 150 MEDIUM; new 138 MEDIUM acoustic; identity HIGH | `hold` / `durable_conflict` | empty |
| 8.3 Tempo conflict | `fid_prod_0003` | BPM empty | no decision; stored acoustic 138, raw 137.4, MEDIUM, prominence 0.31; tempo `review` 137 | `hold` / `tempo_conflict` | empty |
| 8.4 Recording identity | `fid_prod_0004` | BPM empty | no decision; new 155 MEDIUM acoustic; identity LOW, no source | `hold` / `unresolved_recording_identity` | empty |
| 8.5 Stale key skipped | `fid_prod_0005` | Key empty, BPM empty | candidate analyzer 2.0.7, BPM 150, key 8A | key removed as stale evidence; BPM evaluated normally | key empty |
| 8.6 Key already populated | `fid_prod_0006` | Key `9A` | no decision or `EXISTING_UNVERIFIED`; new `9A` MEDIUM | no proposal; counted as `sheet_populated` | `9A` |
| 8.7 AudioMeta terms hold | `fid_prod_0007` | Genre `Unclassified` | new `Hardstyle` MEDIUM `audiometa`; terms not cleared | no write; listed in `terms_held_candidates` | `Unclassified` |

8.1 is one of the 706: a known value copied into an empty cell. 8.2 is one of the six: the stored
decision wins until a human reviews it. 8.3 needs the rounding resolved before a write, not after
it. 8.4 shows that a first-party measurement of an uncertain recording is not a decision. 8.5 is one
of the 768: the key is refused on version, not on quality. 8.6 is Reason A, not a hold. 8.7 is one of
the 286 AudioMeta candidates and becomes writable only after terms are cleared.

## 9. What the preview now reports

The preview summary gains these keys:

* `existing_metadata_transferred`, `newly_resolved_metadata`, `confidence_upgrades`, `corrections`;
* `supporting_review_cells` — supporting writes, never recovered metadata;
* `field_outcomes` — per field: `sheet_populated`, `proposed`, `blocked` by code;
* `authority_held` — a bounded sample with file IDs, before and after values and the hold code;
* `terms_held_by_family` — candidate counts per provider family.

The master Sheet plan carries the same block. The approval digest still binds rows and cells only, so
a held change is absent from the plan and cannot be approved by accident.

## 10. What is not changed

* Manual overrides and manual locks still win. The contract only adds a second check.
* An existing concrete Sheet value is never overwritten.
* Licensing and provider retention restrictions remain enforced per field.
* BPM stays an integer in comparison, approval and output.
* The one-approval, digest-bound execution model is unchanged.
* Rollback manifests, journals and checkpoints are unchanged.
* Read-only previews still perform no cloud write and no database write.

## 11. Limits of this note

* The preview did not store the Reason A / Reason B split per field.
  That split cannot be reconstructed from the stored JSON. The new block reports it from now on.
* The preview did not store AudioMeta and HDRR counts separately; the 286 / 24 split comes from candidate provenance, not a stored counter.
* The 768 skipped key fields are counted per dropped candidate field; the number of distinct files behind them is not in the stored summary.

## 12. Related v2.2.3 findings

These findings share one theme: a report and a writer used different sources of truth.

* **Metadata recovery crash.** The key-and-metadata recovery path failed on a missing or malformed
  candidate field. The fix made the classifier tolerant and added regression coverage.
* **Key recovery reporting discrepancy.** The key-hold audit reported 1 recoverable key while the
  key-only plan proposed 75. The audit now ranks `field_decisions` and `manual_field_locks` by
  durable authority, so the audit and the plan agree.
* **Universal live progress.** Long previews and audits gave no feedback. Every long action now
  reports start, stage, counts, rate, ETA and retries, and writes a status file that a second
  terminal reads without a database write.

The Master Sheet findings follow the same pattern: the planner used the Sheet row, the dashboard used
the durable decision, and the contract now gives both one source of truth.

## 13. How to reproduce

1. Build a read-only master Sheet preview with `master-sheet-plan`.
2. Read `summary.existing_metadata_transferred`, `summary.newly_resolved_metadata`,
   `summary.confidence_upgrades`, `summary.corrections` and `summary.supporting_review_cells`.
3. Read `summary.field_outcomes` to separate populated fields from blocked fields.
4. Read `summary.terms_held_by_family` for the AudioMeta and HDRR split.
5. Read `authority_held` for each held change, its file ID and its hold code.
6. Compare the result with `completion-report` before any approval.
