# MusicVault v2.1.7.1 — live full-library audit correction

Branch `freebuff/v217-full-library` · Version `2.1.7.1` · Schema **3** · Acoustic analyzer **2.0.7**
· Sheet-setup contract `v2.1.6.1` (unchanged) · Baseline `c1e3544` (v2.1.7 candidate, local only;
see §14 for the verified remote state).

This release fixes defects that the first **live** full-library audit exposed and that synthetic
fixtures had not covered. No scan, download, provider call, Sheet write, Drive move, credential
change or production database change was performed while developing it, and no live repair runs
automatically.

## 1. Live baseline (device evidence, recorded as given)

| Axis | Value |
| --- | --- |
| Unique exact IDs | 2,295 (all accounted for) |
| Source / Vault / overlap | 901 / 1,394 / 0 |
| Hydration complete | 2,256 |
| Research complete | 801 source / 47 Vault |
| Correct parent placement | 261 |
| Unknown Vault placement | 1,133 |
| Fully verified | 0 |
| Current acoustic stage | 4 |
| Metadata hold entries | 123,623 across 2,270 tracks |
| Tracks whose only readiness reason was `subgenre:missing` | 54 |
| Source tracks classified ready | 108 |
| …of which with a resolved existing destination | 76 |
| …with an unresolved parent / missing destination | 16 / 16 |
| Held source tracks with an accepted parent **and** resolved destination | 208 |
| Missing / stale / failed / current acoustic evidence | 2,030 / 256 / 5 / 4 |

These are **inputs**, not results of this release. The corrected numbers must come from a fresh
device audit; nothing here is hardcoded in the engine or asserted as a historical total.

## 2. P0 — audit reason parsing

**Defect.** `core_fields_readiness` returns a comma-joined *string* (`"genre:missing,bpm:missing"`).
`library_audit._outstanding_checks` iterated `record["readiness_reasons"]` as a sequence, so every
character became a hold (`` {"code": "m"} ``, `` {"code": "i"} ``, …). At library scale that is the
123,623 single-character `metadata:` entries over 2,270 tracks — roughly 54 characters per track's
reason string, which is exactly the expected length.

**Fix.** `_reason_tokens()` splits a string on commas, accepts a list/tuple (so a future structured
value cannot regress), strips and de-duplicates tokens. `_outstanding_checks` now emits **one
structured hold per failing field**:

```json
{"field": "genre", "action": "research_due", "reason": "research_stage_pending", "code": "genre:missing"}
```

The complete `field:detail` readiness value is preserved as the hold code, the field action says what
would move it, and `_dedupe_holds()` keeps one entry per `(axis, code, field)`. The verification hold
uses the first complete token, never the raw comma-joined string (which previously became an
unreadable hold key). `verification.readiness_reasons` in the JSON/CSV record is now the token list.

## 3. P0 — optional subgenre consistency

**Defect.** `subgenre` was treated exactly like a required core field. `subgenre:missing` alone made
`core_fields_ready` false, prevented `verdict=verified`, and (through `field_action_plan`) produced a
`held / no_additional_evidence_route` action that the audit then reported as outstanding metadata —
while the audit report already *declared* `optional_subgenre_blank_is_not_a_failure: true`.

**Fix.** `validation.OPTIONAL_CORE_FIELDS = ("subgenre",)`. A **blank** optional field:

* is not a `core_fields_readiness` problem (reported by `optional_field_gaps()` as
  `subgenre:missing_optional`);
* gets the field action `optional_blank` (new `ACTION_OPTIONAL`), not a hold, in every research
  state (deferred, pending, exhausted, blocked, complete);
* is reported by the audit under `optional_gaps` and in the per-record `outstanding.optional_gaps`,
  never as a metadata hold and never as an acoustic/placement hold.

**What still blocks (unchanged).** A subgenre `conflict`, `provisional_low_confidence` or
`retained_unverified` remains a readiness reason; manual locks keep their authority; incompatible
`(genre, subgenre)` pairs still hold in routing; HDRR preference and the optional-subgenre policy are
untouched. Only *absence* of the optional field stopped being a failure.

**Consequence to expect on the device.** The 54 tracks whose sole reason was `subgenre:missing` can
now reach `core_fields_ready = true` (and `verdict=verified` when nothing else holds). That is a
correction, not a relaxation: the field is optional by policy, and a present-but-unverified subgenre
is still not promoted.

## 4. P0 — parent decision consistency

**Defect.** Five different things were being read as "ready":

| Layer | Source of truth before | Failure mode |
| --- | --- | --- |
| suggestion | resolver proposal (`accepted_parent`) | a trusted parent can exist while routing is held |
| validation eligibility | descriptive resolver, contract only consulted when exclusions exist | eligibility could disagree with the planner's parent |
| placement | `parent_route_eligible` alone (`source_ready`) | "ready" implied nothing about a destination |
| destination | **second** normaliser (`_norm_key`) over the display genre value | taxonomy spelling aliases missed; the eligible parent was not the parent used |
| execution | routing contract + existing folder | only 76 of 108 could actually be planned |

That is exactly the observed split: 108 classified ready, 76 with a destination, 16 with no resolved
parent, 16 with no existing folder, plus 208 held tracks that already have both an accepted parent and
a destination.

**Fix (reporting, no policy change).**

* The destination parent is the parent the decision actually used: the routing contract's parent when
  the contract ran, else `accepted_parent`, else the display resolver value
  (`route_parent_source` records which).
* `classify_placement` now returns `classification_ready` (validation's parent-route rule) **and**
  `route_ready` (that rule **and** exactly one existing Vault folder) with a single
  `route_blocker`/`route_blocker_detail` (`parent_route_held`, `parent_route_eligible_without_parent`,
  `destination_parent_unresolved`, `destination_missing_folder`, `destination_ambiguous_folders`,
  `destination_not_resolved`).
* The report gains `routing` totals, including a `source` block that reconciles
  `classification_ready = route_ready + classification_ready_without_resolved_destination` and an
  explicit `held_with_resolved_destination` count for the 208.
* Nothing is bypassed: a held track stays held no matter how good its destination looks, a single
  ambiguous/missing folder is never invented, and confidence/identity/conflict safeguards are
  unchanged. `route_ready` is a read-only description; it authorises no move.

## 5. P1 — acoustic workload accuracy

**Finding.** The audit treated any non-current `acoustic_analyses` row as outstanding BPM/key work,
including tracks whose BPM and key were already resolved by trustworthy evidence. 2,030 "missing"
rows therefore overstated the real workload.

**Fix.** `_acoustic_workload()` classifies every record into exactly one category:

| Category | Meaning |
| --- | --- |
| `no_work_fields_resolved` | BPM **and** key resolved — no analysis required, row or no row |
| `analysis_due_missing_evidence` | an unresolved field with no stored row (justified analysis) |
| `reanalysis_due_stale_analyzer` | stored row from an older analyzer (justified re-analysis) |
| `reanalysis_due_stale_content` | stored row for different file content (justified re-analysis) |
| `blocked_current_failure` | current-version decode/permanent failure — not retried automatically |
| `blocked_current_insufficient` | current measurement still insufficient — held until a new analyzer |

`bpm_key_outstanding` now lists only genuine actions. The report adds `acoustic.currency`,
`acoustic.workload`, `acoustic.required_total` and per-field counts, plus `retained_values` for
embedded tags that are present but unverified (they stay `retained`, never `resolved`).

**Download avoidance.** In the automated path this already holds: the validation planner only feeds
the acoustic stage tracks whose `pending_stage == "acoustic"`, i.e. a track whose BPM/key are resolved
is never selected for analysis. `execute_acoustic_batch`'s own selection is currency-based, so a
standalone `musicvault analyze-acoustic` on an explicit scope still analyses what the operator asked
for. No analyzer threshold, DSP rule, byte budget or retry rule changed.

## 6. P1 — destination resolution

**Defect.** `library_audit._destination_status` re-implemented folder matching with an alphanumeric
normaliser that ignored the router's parent-folder spelling aliases. `DnB`, `Drum and Bass` and
`Drum & Bass` are one folder to `routing.destination_layer()` and three different strings here, so an
existing folder was reported as missing (the 221 unresolved destinations).

**Fix.** The audit now delegates to `routing.destination_layer()` — one contract, one normaliser, one
alias map. It reports the audit vocabulary in `destination.status` (unchanged meaning) and the
contract status in `destination.routing_status`, so `already_in_destination`/`held_unexpected_parent`
do not turn an existing folder into a missing one. The bounded Vault map also exposes second-level
folder **names**, so a genre folder that lives one level deeper resolves instead of reading as
missing; subgenre folder names never match a parent-genre key. Still no folder creation, rename,
allowlist bypass or taxonomy change.

## 7. P1 — filename false positives

**Defect.** The workflow-tag pattern `\b_?final_?(mix|master)?\b` matched the English word "final", so
legitimate titles such as **Final Call**, **Final Impact** and **Final Verdict** were flagged.

**Fix.** Only genuine markers are detected: an underscored/hyphenated `_final`/`-final` marker, a
bracketed `(final)` / `[Final Master]`, or the explicit phrase `final mix`/`final master`. Track
titles, mix names, remix/edit information and the `_MEANINGFUL_MIX` preserve list are untouched, and
no rename is proposed — cleanup remains a separate reviewed exact-ID plan.

## 8. P1 — completion reporting

* `progress.axes` gives `numerator`, `denominator` and `percent` for: placement correct, metadata
  core ready, route ready, research terminal, acoustic fields resolved, filename clean, manual Sheet
  measured, destination resolved and fully verified.
* `progress.by_scope` reports the same axes for **source**, **vault** and **overlap** populations
  separately; no percentage mixes them.
* `research` reports `state_counts`, `terminal_status_counts`, `terminal_total` and
  `core_metadata_resolved` as different numbers — a terminal `no_match`/retry-limit/blocked outcome
  is never successful metadata resolution.
* `manual` states `sheet_checked`, `measured` and `unmeasured`; an unread Sheet is unmeasured, never
  a pass.
* `--export-summary PATH` writes a compact JSON (`audit_summary_payload`) with every count and
  percentage and **no per-record rows**, alongside the detailed `--export-json`/`--export-csv`.
* The terminal summary prints route readiness, blockers, acoustic workload, optional gaps, research
  vs metadata totals and the key progress axes.

## 9. P0 — live Sheet row recovery compatibility (verified live schema)

**Live evidence (read-only, independently verified).** The Tracks header row is 35 columns and has
**no Title or Artist column**. A is `Original Filename`, B is `Source Folder`, C–F are
Genre/Subgenre/BPM (full)/Camelot Key, N is `Drive File URL`, O is `Drive File ID`, P–AA are the
review columns, and AB–AI are the eight user dropdown/suggestion columns. Grid 3,100 × 35. The
recovery preview refused with `sheet_identity_columns_missing` while ID reconciliation, sync and the
audit accepted the same sheet.

**Cause.** Recovery was the only path requiring Title/Artist at canonical indices 0/1. The shared
contract (`resolve_tracks_headers`) maps the optional identity slots only on a known alias, leaves
them unmapped otherwise, and still reports `schema_valid = true`; `normalize_tracks_row` then blanks
the unmapped slot, which is why ID reconciliation and every reader worked while recovery refused.

**Why a positional fallback is unsafe (withdrawn).** A nonblank A/B does **not** mean Title/Artist on
the live sheet: writing identity there would put a title into `Original Filename` and an artist into
`Source Folder`. That fallback is removed. No cell is written because a column happens to be nonblank.

**Fix — explicit payload contract.** New `services.sheets.resolve_row_payload_columns()` reuses
`resolve_tracks_headers` (schema + Drive ID slot) and maps every payload role **only** from its own
explicit header aliases:

| Role | Accepted headers | Written as |
| --- | --- | --- |
| `original_filename` | Original Filename, Original Name, Original File, Filename | Drive file name, **extension preserved** |
| `source_folder` | Source Folder, Source Path, Original Folder, Source Folder Path | verified source membership path, ` / `-joined |
| `drive_url` | Drive File URL, Drive URL, File URL, Google File URL | blank (no established URL source in the inventory) |
| `drive_id` | ID/File ID/Drive ID/Drive File ID … or the documented legacy O slot | exact Drive file ID |
| `title` | Title, Track Title, Song Title | written **only when this header exists** |
| `artist` | Artist, Artists, Primary Artist, Artist Name, Performer(s) | written **only when this header exists** |

The layout is `original_filename` when an Original Filename column exists, otherwise `title_artist`
when both Title and Artist exist. The former needs only the filename to identify a row; the latter
needs both. Unavailable values stay blank — nothing is inferred.

**What a recovered live row contains.** A = the original filename from the Drive inventory
(`track.name`, extension kept), B = the verified source folder from the source membership path (or
blank for a root-level/Vault-only row), N = blank (no URL builder exists), O = the exact Drive ID.
Title and Artist are **not** written anywhere, because the sheet has no such columns.

**Refusals stay refusals.** A missing identity layout, a duplicated/overlapping role header, or an
unrecognised schema still refuses (`sheet_identity_columns_missing` / `sheet_schema_invalid`). Every
plan, preview or refusal, carries `identity_columns` with `layout`, `positions`, `labels`, `writes`,
`missing`, `conflicts` and a `detail` that names the **actual** headers (e.g.
`Source Folder=column 2 (B) 'Source Folder'`). The CLI prints the resolved payload columns and, on
refusal, the reason and detail.

**Normalisation / sync audit (no second mismatch).** `verified_identities` is populated only when
`0` and `1` are *mapped* (`services/sheets.py`), so it is empty for this layout and no sheet row is
ever read as a Title/Artist pair. `normalize_tracks_row` leaves canonical slots 0/1 holding the raw
A/B text, and no writer targets them: Sheet sync writes only planned field cells (2–5, 11–15, review
columns), and `inspect_sheet_row_semantics` reads only 2–5, 11, 12 and 15. Row recovery is now the
only writer that touches 0/1, and only with filename/folder values.

**Preserved.** Existing cells, formulas, formatting, dropdown rules, manual overrides and
`Metadata Lock JSON` are untouched (one additive append, no `batchUpdate`); the 25-row default cap,
50 hard cap, all holds, journal-before-attempt, bounded read-back, exact-digest and exact-ID approval
are unchanged. `SHEET_ROW_RECOVERY_VERSION` stays `v1`; `SHEET_SETUP_VERSION` stays `v2.1.6.1`.

**Two-batch recovery of the 27 rows** (runbook §C): preview → 25 items + 2 `batch_limit` holds →
apply the reviewed digest → **fresh** preview (new digest, 2 rows) → apply → third preview `noop`.

## 10. Preserved safeguards

Unchanged: HDRR subgenre preference and its gates; optional-subgenre policy; manual locks and
`USER_LOCKED` authority; exact-ID allowlists and per-ID approvals; plan digests and `decision_digest`
binding; bounded read-back; journal-before-attempt; one attempt per file; unknown-outcome
reconciliation without retry; separate rollback digests; no automatic repair; no folder creation;
read-only behaviour of the audit (no scan, download, provider call, Sheet write, Drive move or
database write — verified by an unchanged SQLite `iterdump()` digest).

## 11. Files changed

| File | Change |
| --- | --- |
| `musicvault/core/validation.py` | `OPTIONAL_CORE_FIELDS`, `ACTION_OPTIONAL`, `optional_field_gaps()`, optional-aware readiness and field actions; contract parent exposed in `parent_route_contract` |
| `musicvault/core/library_audit.py` | structured reason tokens, per-field holds + dedupe, optional gaps, destination delegation, route readiness, acoustic workload, per-axis progress, compact summary export |
| `musicvault/services/sheets.py` | `resolve_row_payload_columns()` — explicit-header payload contract (Original Filename / Source Folder / Drive URL / Drive ID / Title / Artist), no positional fallback |
| `musicvault/core/sheet_row_recovery.py` | filename/folder/ID payload for the live layout, title/artist only when those headers exist, layout-aware identity holds, `identity_columns` diagnostics in every plan and refusal |
| `musicvault/cli/commands.py` | payload-column, missing-header and refusal detail in the `sheet-row-repair` output; `--export-summary`, merged top-level/nested Vault folder names |
| `tests/test_v217_sheet_row_recovery.py` | new v2.1.7.1 fixtures: the exact 35 live headers, no-leak assertions for A/B, verified-or-blank source folder, explicit Title/Artist layout, missing/duplicate refusals, 27-row two-batch flow, formula/lock/dropdown preservation |
| `musicvault/__main__.py` | `library-audit --export-summary` wiring, version |
| `musicvault/__init__.py`, `setup.py`, `install.sh` | version `2.1.7.1` |
| `tests/test_v2171_live_audit_corrections.py` | 16 offline regressions from the live evidence shapes |
| `tests/test_stage1_installer.py` | exact version assertion |
| `CHANGELOG.md`, `docs/WORKFLOW_v2.1.7.md` | release notes and device runbook |

Schema **3**, analyzer **2.0.7**, `SHEET_SETUP_VERSION = "v2.1.6.1"` and every existing approval
fingerprint are unchanged.

## 12. Verification (offline gate)

| Check | Result |
| --- | --- |
| `python -m compileall -q musicvault` | exit 0 |
| Full `pytest -q` | **792 passed, 0 failed, 0 skipped** (443.81 s) |
| Version | `musicvault 2.1.7.1`; `setup.py` and all installer banners agree |
| Constants | `SCHEMA_VERSION = 3`, `ACOUSTIC_ANALYZER_VERSION = 2.0.7`, `SHEET_SETUP_VERSION = v2.1.6.1`, `SHEET_ROW_RECOVERY_VERSION = v1`; row-recovery default cap 25, hard cap 50 |
| CLI | 48/48 subcommands `--help` exit 0; `library-audit --help` shows `--export-summary` |
| Installer | `./install.sh --dry-run --system-editable` exit 0 |

Baseline was 765 passing tests; the new offline suite adds 16 regressions covering optional-subgenre
readiness (3), reason parsing/holds (3), classification-vs-route readiness (2), destination aliases
(1), filename titles (1), acoustic workload (4) and progress/summary export (2), plus 9 v2.1.7.1
row-recovery regressions: the legacy filename/folder/ID payload, explicit no-leak assertions that a
title or artist can never reach A/B, the verified-or-blank source folder, the explicit Title/Artist
layout, missing and duplicated payload-header refusals with actual-header diagnostics, the 27-row
two-batch flow with fresh digests, formula/metadata-lock/dropdown preservation, and the
contract-version/fingerprint guard. Two further regressions pin the route-readiness split: a
nested-only destination stays read-only (`route_ready=false`,
`blocker=destination_nested_not_executor_supported`), while a direct `Vault/<Parent>` folder is
executable readiness. The constants line above was verified separately after the gate
script's own inline snippet used a stale import path (`musicvault.core.schema`); `musicvault.db`
exports `SCHEMA_VERSION` and reports `schema=3`.

## 13. Publication review points

**(a) Optional subgenre across executable workflows — consistent.** A blank optional subgenre never
blocks the routing contract: `parent_route` eligibility is proven from parent/identity/evidence, the
`(genre, subgenre)` pair is validated only when a subgenre value exists
(`routing.assess_route`: `if parent and sub`), and `execution.eligible` requires approval eligibility
plus exactly one resolved destination — none of which consults subgenre completeness.
`subgenre_review_outstanding` is a **reporting** flag: it is echoed by
`drive_moves`/`parent_route_batch` items and counted by the CLI, and setting
`parent_route_subgenre_review` in `validation.py` only annotates the record. Sheet sync writes a cell
only for a decided field value, so a blank subgenre produces no write, never an empty overwrite. A
*conflicting*, *provisional* or *retained* subgenre remains a blocking state, manual locks keep
authority, and incompatible `(genre, subgenre)` pairs still hold.

**(b) Acoustic workload selection versus reporting — the automated path is narrower, by design.**
The audit's `acoustic.workload` reports only *required* work (`no_work_fields_resolved` for records
whose BPM and key are already resolved). The executor's own gate is currency-based
(`scan_orchestrator.execute_acoustic_batch` → `assess_acoustic_evidence` + `acoustic_work_gate`), so a
standalone, explicitly scoped `analyze-acoustic` still analyses what the operator named. In the
automated pipeline the stage only receives records whose `pending_stage == "acoustic"`, which
validation sets only when a BPM/key field is genuinely unresolved, so a resolved track is never
downloaded for analysis. No DSP, threshold, budget or retry rule changed.

**(c) Nested destination resolution and compatible ancestry — separated from executable readiness.**
`destination_layer()` resolves only an **existing** Vault folder, refuses creation or guessing, and
holds `held_missing_destination` / `held_ambiguous_destination` / `held_unexpected_parent` /
`held_destination_equals_source` (and `held_not_allowlisted` when an allowlist is supplied).
Second-level folder *names* are merged into the map so an existing genre folder one level deeper is
described instead of reported as missing — but that resolution is **read-only**. `classify_placement`
now marks a destination resolved only through a second-level folder as `destination.nested_only` with
`executor_supported = false`, and `route_ready` requires `executor_supported`. Such a record reports
`route_blocker = destination_nested_not_executor_supported`; the report adds
`routing.destination_resolved_read_only`, `routing.destination_executor_supported` and
`routing.nested_destination_only`. The executors (`drive_moves`, `parent_route_batch`) read only
top-level Vault folders via `get_children_folders(vault_root)`, so an audit-only resolution cannot
retarget a move — and if the map ever disagreed, the re-decided `decision_digest` fails and the item
is held as `stale_plan` rather than moved. `parent_route_batch` proves origin with a bounded ancestry
walk that refuses cycles, excessive depth, read failures, trashed parents and multiple parents, and
re-reads the Sheet manual snapshot before every apply.

## 14. Remote ancestry verification (read-only; no reset, rewrite, force-push or merge)

**Correction to the previous report.** The earlier claim that the feature branch did not exist on the
remote was wrong, and the cause is recorded here: `git config --get-all remote.origin.fetch` is
**empty** (no default refspec), and the managed `cloud_git fetch` fetched only `main` into
`FETCH_HEAD`. `git branch -r` therefore showed stale cached refs, not the remote's actual heads.

Fresh `git ls-remote --heads origin` (read-only, no fetch side effects):

| Ref | Commit |
| --- | --- |
| `refs/heads/main` | `1c9499000e89a5f502452a2d9f4dcf382be50b4e` |
| `refs/heads/freebuff/v217-full-library` | `c1e3544e3c706dbcac621a74a93d852ad040b108` |
| `refs/heads/freebuff/v2161-dropdown-readback` | `ef6df00bd19c8fc04c1eabac1c1a775830a92428` |
| `refs/heads/freebuff/v216-practical-execution` | `37bf24e471b3eeef052575bbe3a037b51bb71214` |

`origin` is `https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-.git` for both fetch and
push, which matches the repository independently verified from GitHub. So the feature branch **does**
exist remotely at the published v2.1.7 baseline `c1e3544`, and this candidate descends from it
linearly (`c1e3544` → `e20be18` → `74518e1` → `9bc4285` → the final candidate), which makes
publication a normal fast-forward on that branch. `main` (`1c94990`) is a separate README-only line
that diverged at `37e1cd7` and is neither merged nor rewritten here.

`74518e1` is **withdrawn**: it contains the canonical-slot fallback that would have written a title
into `Original Filename` and an artist into `Source Folder`. It is kept in history only because the
approved candidate descends from it, it is never tagged or released, and the published tree is the
final candidate. Installing or checking out `74518e1` is forbidden.

## 15. Not run (explicitly)

No live scan, hydration, research, acoustic analysis, Sheet read/write, row-recovery apply, Drive
listing or move, and no production database access. The corrected live counts (including the 54
optional-subgenre tracks and the 108/76/16/16 reconciliation) remain **predictions to be confirmed by
a fresh device audit**. The TUI menu and installer were exercised only through `--help`/`--dry-run`.

The live header row was verified only through the read-only inspection quoted in §9 (labels, grid and
sample rows); no live `sheet-row-repair` preview has been run against it, so the first device preview
after installing this candidate is the proof and must be reviewed before any apply.
