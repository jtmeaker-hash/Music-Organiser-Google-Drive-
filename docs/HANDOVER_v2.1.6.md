# MusicVault v2.1.6 — practical execution handover

Version **2.1.6** on branch `freebuff/v216-practical-execution`, built directly on the v2.1.5.1
hotfix commit `06fcea7cff0f7c7a645f2e6e20c98e012f318880`, which is itself based on the published
v2.1.5 baseline `957812d97a72dc34c518fcaf95d8b8e8b4be8b8c`. Schema stays **3**; the acoustic analyzer
stays **2.0.7**; no provider, audio, live scan, Drive/Sheet write or production database access was
performed while developing this release.

## 1. Why v2.1.6 exists

The v2.1.5 engine could resolve metadata and describe a parent destination, but it could not execute a
single live move-plan item. The live plan reported `executable 0`, `held 734`, with 233 tracks held as
`provisional_requires_track_review` and 78 as `missing_genre_evidence` even though validation called
those same 78 MEDIUM and `accepted_parent_trusted=True` ("single recording-supported catalogue genre:
sonovault").

Two defects, both confirmed in code rather than guessed:

1. **Sheet setup was header-only.** `sheet-setup --apply` installed AB:AI headers but no dropdowns, so
   the Sheet review loop could not enforce the taxonomy at entry. v2.1.5.1 had already made the write
   grid-aware and atomic; validation installation was the remaining half.
2. **Two routing contracts.** `validate`/`diagnose` resolved a parent from *all* stored candidates.
   `move-plan` pre-filtered candidates with `_disabled_families(config)` and
   `content_version in ("", track.version)` **before** asking the resolver, then reported the result as
   a generic `missing_genre_evidence`. The filter is legitimate; dropping the evidence *silently* was
   the defect. A policy-disabled SonoVault candidate therefore disappeared from the planner while the
   validation export still called it accepted evidence — exactly the 78-case shape.

A third inspection for this pre-publication gate (P0A/P0B) found two further, demonstrable defects in
the candidate itself:

3. **The planners ignored a durable user lock.** `build_move_plan` called the resolver with an empty
   manual map, and `build_parent_route_plan` read neither `field_decisions` nor the Sheet. A
   `USER_LOCKED` parent could therefore be silently overridden by machine evidence at execution time.
4. **Validation still published an unfiltered route claim.** `evaluate_track` resolved the
   descriptive parent from every stored candidate, so with excluded evidence present the export
   could still say `parent_route_eligible` (or fail with `recording_identity_not_verified`) while the
   contract said `parent_evidence_excluded`.

Both are fixed and pinned by tests; see 2.7.

The exact identity of each real 78 case still depends on the device's `DISABLED_RESEARCH_PROVIDERS`
and stored `content_version` values, which are not in this workspace. v2.1.6 makes that answer
mechanical instead of hypothetical: `routing-explain` and `route-compare` attribute every case to
`provider_disabled_by_policy`, `content_version_mismatch`, `stale_evidence`,
`wikidata_inferred_evidence`, or a planner hold. Real-export reproduction is **NOT RUN** here.

## 2. What changed

### 2.1 One shared routing contract (`musicvault/core/routing.py`)

`assess_route(track, candidates, ...)` returns seven separated layers and a digest:

| Layer | Meaning |
|---|---|
| `metadata` | resolved parent/subgenre value, confidence, state, provenance, families |
| `identity` | `isrc_supported` / `duration_supported` / text-only, independent of genre |
| `manual` | the Sheet `User Genre`/`User Subgenre` state and durable `USER_LOCKED` decisions, with an actionable hold reason and a snapshot hash |
| `parent_route` | validation's canonical parent-folder rule (`parent_route_eligibility`) |
| `destination` | exact existing `Vault/<Parent>/` folder, or a named hold |
| `approval` | whether a per-ID approval could authorise a parent-only move |
| `execution` | whether an executor may act on that approval now |

Every candidate removed by a filter appears in `evidence.excluded_candidates` with a reason, and
`evidence.excluded` aggregates counts by reason and family. A blank parent is therefore attributed,
never silently generic. If *all* candidates were removed, the reason is `parent_evidence_excluded`
rather than the misleading `recording_identity_not_verified`.

`decision_digest` binds contract version, content version, canonical parent, subgenre, confidence,
provenance families, identity status, the manual layer (status, reason, per-file snapshot, whether
the Sheet was read), destination id/status and the exclusion summary. A policy, evidence or manual
change invalidates an approval.

### 2.2 Opt-in parent-only plan and executor (`musicvault/core/drive_moves.py`)

`parent-route-plan` / `parent-route-execute` are a **distinct mode** (`drive_parent_route_plan`) with
their own digest; a normal `move-plan` can never widen into them.

* Scope is exact Drive IDs only (repeatable `--file-id` / `--ids-file`), capped at **two** for the
  initial pilot. No folder creation, rename, copy, delete or scope inference.
* Eligibility reuses the shared contract: trusted HIGH/MEDIUM parent, no disputed evidence, verified
  identity, live source membership, exactly one existing Vault folder, allowlist, not already correct.
* A single-source MEDIUM parent is executable **only** here, after explicit per-ID review. It is
  marked `explicit_review_required: true`; corroborated evidence is not required for this opt-in path,
  but nothing is promoted automatically.
* `move_authorized: false` and `executable: false` are always in the plan.
* Execution requires the exact `--confirm-sha256`, a `--journal`, and an `--approve-file-id` set equal
  to the planned item IDs. Immediately before each move it re-reads membership/destination, recomputes
  the decision and **fails closed** (`stale_plan`) if the digest changed.
* One attempt per file. An unknown transport outcome is reconciled from read-back, never retried.
* Verified moves update local membership through the existing journal/repair machinery; rollback
  remains a separately approved plan.

Subgenre routing is deliberately not part of this plan: relocating from `Vault/<Parent>/` into a
compatible child remains a separate follow-up plan with the same guards.

### 2.3 Read-only diagnostics

* `routing-explain --file-id ...` prints the seven layers, exclusion counts and the decision digest.
  Zero network, zero writes, no provider calls.
* `route-compare --validation FILE --plan FILE` joins the two device exports by exact ID and
  classifies every difference (`consistent`, `planner_missing_parent`,
  `planner_requires_corroboration`, `planner_missing_destination`, `not_in_live_plan_scope`, ...).
  A missing record is scoped out, never called a contradiction.

### 2.4 Dropdown installation in `sheet-setup`

`sheet-setup --apply` now installs the two flat `ONE_OF_LIST` rules (`User Genre`, `User Subgenre`,
rows 2..end) **in the same ordered atomic `batchUpdate`** as `appendDimension` and the missing header
cells. Details:

* rules are read through `spreadsheets.get` + `includeGridData` (values.get cannot return rules)
  in bounded chunks — see §2.8 for the v2.1.6.1 read-back hotfix;
* per-column preview state: `missing`, `already_installed`, `different_rule`, `incomplete_coverage`,
  `unknown`;
* a foreign rule is `validation_conflict` and is **never overwritten**; unreadable rules refuse;
* a repair run (headers present, validation missing) installs only the missing rules, idempotently,
  in one batch; a second run is a verified no-op;
* read-back verifies grid size, header text **and** both rule value sets;
* outcomes `completed` / `partial` / `refused` / `unknown`; only a fully verified write is `applied`;
* the fingerprint now includes each rule's range/values hash, so a v2.1.5.1 approval cannot authorise
  validation writes.

### 2.5 Machine-owned Sheet suggestions (`suggestion-sync`)

Preview (default) or gated apply for the six machine-owned columns: Suggested Genre, Genre Source,
Genre Sync State, Suggested Subgenre, Subgenre Source, Subgenre Sync State. Joined by exact Drive ID;
duplicate/missing/blank IDs are holds; a cell holding a formula is a hold; User Genre/User Subgenre and
legacy columns are never written. States distinguish `suggested`, `confirmed`, `conflict`,
`unavailable`, `pending`, `held`. Apply requires `SUGGESTION_SYNC_APPLY_ENABLED=true`, `DRY_RUN=false`,
the exact preview hash, a journal and a ≤25-row cap, journals intent before the write and reads back
every target cell.

### 2.6 Read-only source reconciliation (`inventory-reconcile`)

Paginated direct and recursive listings classify every stored source ID the direct listing did not
return: `matched_recursive_only`, `elsewhere_under_vault`, `trashed`, `inaccessible` (404/403),
`non_audio_or_filtered`, `unknown`. Errors are reported as evidence; nothing is inferred as deleted,
nothing is marked stale, no inventory is mutated. Counts reconcile by construction.

### 2.7 Manual Sheet authority (P0A) and validation/plan parity (P0B)

`musicvault/core/manual_state.py` is the single manual-authority snapshot:

* `mode="locks_only"` reads durable `USER_LOCKED` genre/subgenre decisions only. Used by
  `validate`, `routing-explain` and the normal `move-plan`; it reports `sheet_checked: false` and is
  explicitly not an approval digest.
* `mode="sheet+locks"` also reads `Tracks` through the supported read-only service and joins rows by
  **exact Drive ID**. Used by `parent-route-plan` / `parent-route-execute`.

Distinct, actionable reason codes replace the old silent fallback:

| Reason | Meaning |
|---|---|
| `manual_sheet_unavailable` | the Sheet could not be read (or no client was supplied) — never "unlocked" |
| `manual_sheet_schema_invalid` | Tracks schema/owned headers ambiguous or not classification-compatible |
| `manual_row_missing` | no Tracks row carries this exact ID |
| `manual_row_duplicate` | the ID appears on more than one row |
| `manual_parent_invalid` / `manual_subgenre_invalid` | the cell is not in the reviewed taxonomy |
| `manual_conflict` | the Sheet cell and the durable lock disagree |
| `manual_pair_conflict` | the selected/locked parent+subgenre is not a configured pair |
| `manual_intent_not_applied` | a valid explicit selection exists but is not a durable lock yet; run `manual-classify --apply` |

Behaviour:

* A valid explicit parent is authoritative. A lock is passed to the resolver as `USER_LOCKED`, so it
  becomes the effective parent in `move-plan`, `parent-route-plan` and `validate` alike; a machine
  suggestion can no longer outvote it.
* A compatible subgenre (locked or explicit) is preserved and never rewritten by parent-only routing;
  a conflicting or ambiguous pair is held with the code above. A blank subgenre is not a hold.
* `parent-route-plan` holds every requested ID when the Sheet is unreadable or a row is
  missing/duplicate: absence of a record is never interpreted as permission.
* The per-file manual snapshot is stored in each plan item and bound into `decision_digest`; the
  executor re-reads Sheet + locks immediately before each move and fails closed as `stale_plan` or
  `held_recheck` without moving. Cross-service operations remain non-transactional (documented).
* `plan_validation` now takes its `parent_route_eligible` / `parent_route_reason` from the same
  contract whenever a candidate was excluded, keeps the old value as
  `parent_route_descriptive_eligible` / `parent_route_descriptive_reason`, and records the exclusion
  counts in `parent_route_contract`. Identical candidates and IDs therefore agree across validation,
  `routing-explain` and the planner; the only allowed difference is execution eligibility (a
  single-source MEDIUM is approval-eligible only through the explicit parent-only path, while the
  normal `move-plan` still holds it as `provisional_requires_track_review`).

No new provider, schema, analyzer or metadata-policy work was introduced. Schema stays 3 and the
analyzer stays 2.0.7.

### 2.8 v2.1.6.1 hotfix — bounded dropdown read-back (local only)

**Observed live failure (v2.1.6).** The approved atomic batch was journalled `batch_intended`
(`atomic=true`); the apply then reported `readback_failed` with
`Amplification ratio 110.4 (14473125/131072) exceeds limit 100`, so the journal recorded
`outcome=unknown`, `validation_readback=unavailable`, `verified=false`. The Sheet UI showed working
dropdowns in both AB (11 items) and AF (57 items) and the new headers, so the batch is strongly
corroborated — but intention is not an acknowledgement, and 3,099 rows were not machine-verified.

**Root cause (confirmed, not a hypothesis).** `httplib2` 0.32.1 wraps gzip/zlib decoding in
`LimitDecoder` (`httplib2/decode.py`): above a 10 MiB output floor it rejects an output:input
amplification ratio over 100. The read-back issued one `spreadsheets.get` with
`includeGridData=true` and `ranges=['Tracks'!AF2:AF3100]`; the response repeated the same 57-value
rule on 3,099 rows, compressed to 131,072 bytes and decoded to 14,473,125 bytes (ratio 110.4).
The exception is raised inside `httplib2._decompressContent`, before the Sheets client sees a body.
Reproduced offline against the installed library with a synthetic 3,099-row / 57-value fixture sized
from the reported byte counts: the whole-column read raises `DecodeRatioError` through both
`SheetsService` and `ControlledSheetsService`, while a 500-row read decodes normally.

**Fix.** A new shared `read_validation_span()` (`musicvault/services/sheets.py`) reads one in-grid
range and returns per-row rules, mapping each `rowData` entry through the response
`startRow`/`startColumn` (0-based) so offsets and omitted rows are handled explicitly. A new
`_verify_user_columns()` / `_read_validation_column()` (`musicvault/core/sheet_setup.py`) is the one
implementation used by the preview, the apply preconditions and the post-apply read-back. It walks
rows 2..grid end in 500-row chunks (below the 10 MiB floor), verifies the exact rule on every row,
and classifies: `already_installed` (every row), `missing` (no row has a rule), `different_rule`
(some row carries a foreign rule), `incomplete_coverage` (the expected rule is not on every row) or
`unknown` (read failed). `different_rule` and `incomplete_coverage` both hold and are never
overwritten.

**Limits that were deliberately not changed.** The decode guard's ratio/floor/hard limits,
`read_only_request` and `controlled_sheets_request` are untouched. A chunk that still trips the
guard is halved to a 25-row floor; a permanent failure holds as `validation_read_limit_exceeded`
within a 40-request budget (no unbounded retry, no mutating retry, no single-row storm). A missing
or unreadable response is still `unknown`, never "installed". Read-back failure remains distinct
from mutation failure and the historical journal is never rewritten.

**Diagnostics.** Per column: `a1_range`, `rows_expected`, `rows_verified`, `rows_returned`,
`rows_with_expected_rule`, `rows_without_rule`, `rows_with_other_rule`, `distinct_rules`, `chunks`,
`requests`, `divergent_rows` (≤10) and `error_category` (`decode_limit_exceeded`, `read_error`,
`unexpected_span_offsets`, `request_budget_exhausted`). No response body, identifier or token is
logged.

**Recovery.** A sheet with 8/8 headers, 35 columns and both rules verified previews as
`hold_count=0`, `validation_setup_complete=true`, `operation_count=0`: a read-only no-op. No new
approval hash, no `--apply` and no re-write are needed for verification.

## 3. Test and acceptance gates

| Gate | Result |
|---|---|
| Baseline v2.1.5.1 suite | 547 passed |
| v2.1.6 candidate, before this gate | 612 passed, 0 failed, 0 skipped |
| v2.1.6 full suite after P0A/P0B (offline) | **638 passed, 0 failed, 0 skipped** (612 + 26 manual-authority/parity) |
| Manual authority matrix (agreement, conflict, lock, subgenre, blank, missing/duplicate row, unreadable, invalid, edit-after-preview, stale digest, exact-ID) | PASS against strict fakes |
| Validation ↔ routing parity (eligible corroborated, policy-disabled, content-stale, single-source MEDIUM, disputed parent) | PASS |
| Digest determinism, manual binding, destination binding | PASS |
| Byte-compile `musicvault` + tests | PASS |
| CLI help renders (offline) | PASS |
| `install.sh --dry-run --system-editable` | PASS |
| Sheet dropdown install / repair / conflict / read-back | PASS against strict fakes |
| Parent-route plan/execute, stale digest, no-retry, idempotence | PASS against fakes |
| Routing exclusion attribution (disabled, version, stale, wikidata) | PASS |
| v2.1.6.1 full suite (offline) | **654 passed, 0 failed, 0 skipped** (638 baseline + 16 read-back) |
| v2.1.6.1 real-guard reproduction (3,099 rows, 57 values, both service paths) | PASS (real httplib2 `DecodeRatioError`) |
| v2.1.6.1 full-range coverage, offsets, omitted rows, mixed/foreign/missing rule, partial failure, finite budget | PASS against a controlled gzip transport |
| Real live Sheet read-back (`includeGridData`) | **NOT RUN** in the workspace; device verification is Stage B2 of the runbook |
| Real 78-case export comparison | **NOT RUN** (exports not in this workspace) |
| Live Sheet setup apply / suggestions write | **NOT RUN** |
| Live parent-route move | **NOT RUN** |
| Source reconciliation against real Drive | **NOT RUN** |

No test was skipped, xfailed or weakened. Three v2.1.5.1 assertions that encoded header-only behaviour
were updated to assert the new, truthful output; one v2.1.5 idempotence fixture was made consistent
with the live re-read that apply now performs. Nine existing parent-route tests were updated to pass
the manual snapshot their new contract requires — they assert more, not less (a plan with no
readable manual authority must hold).

## 4. Device runbook (after separate publication approval)

The staged, paste-ready runbook is **[`docs/WORKFLOW_v2.1.6.md`](WORKFLOW_v2.1.6.md)**: session setup,
checkout/version/ancestry verification, `musicvault backup --label v216_pre_pilot`, fresh
`sheet-setup` preview → approved apply → verified read-back, `route-compare` of the existing exports,
source/row reconciliation, the two-ID pilot with a separately held negative control, and the minimal
evidence package.

Every flag in that document was checked against the built CLI (`musicvault <command> --help`).
Exports are written under `~/mv_v216_pilot/`. Two requirements changed with this gate and are stated
there explicitly:

* `parent-route-plan` / `parent-route-execute` require Google Sheets read access, because manual
  authority is never assumed from an unread Sheet; an unapplied `User Genre` is a
  `manual_intent_not_applied` hold until `manual-classify --apply` records the lock.
* an approval hash from any earlier preview (including v2.1.5.1) cannot authorise the new setup,
  because the fingerprint now covers the dropdown ranges and values.

No device-side step was executed while preparing this release.

## 5. Safety and rollback

* No automatic retry of an unknown Drive mutation; reconcile from the journal (`move-repair-membership`)
  before issuing any new plan.
* A consumed approval cannot be replayed: the parent-route journal is keyed by the plan digest.
* Rollback for a parent-route move is the existing separately approved rollback plan built from its
  journal; the new executor writes the same per-item `original_parents` record.
* Roll back the release itself with `git checkout freebuff/v2151-sheet-setup-grid` (or `957812d`) and
  reinstall; schema 3 and the database are unchanged.

## 6. Remaining blockers / explicitly not implemented

* **Missing-row append for the 27 Sheet IDs** (local source IDs absent from Tracks) is not implemented.
  The read-only gap is reported by `reconcile-id-sets`; an approved append with exact IDs, no
  duplicates/overwrites and preservation of the eight new columns remains a separate change.
* **Subgenre relocation** (`Vault/<Parent>/<Subgenre>/`) is previewed as a follow-up only; it needs
  its own plan/approval and exact child-folder existence check.
* **The normal `move-plan` reads locks, not Sheet cells.** It consumes durable `USER_LOCKED`
  decisions (`mode="locks_only"`) so a locked parent is authoritative; a valid `User Genre` that has
  not been applied yet is reported by `routing-explain` / `parent-route-plan` as
  `manual_intent_not_applied`, but is invisible to `move-plan`. Apply the intent with
  `manual-classify` before planning a normal move.
* **Dropdown read-back was fixed offline, not observed live.** v2.1.6.1 replaces the whole-column
  `includeGridData` read with bounded full-coverage chunks and reproduces the guard against the real
  installed httplib2; the device still has to confirm the 8/8 headers and both columns on all 3,099
  rows (Stage B2). No re-apply is needed and none is authorised.
* **A pathological rule can still be unreadable.** If even a 25-row chunk exceeds the transport guard,
  the command holds as `validation_read_limit_exceeded` and reports the coverage it did verify. It
  never raises the guard, never retries indefinitely and never treats the column as installed.
* **Cross-service operations are not transactional.** Execution re-reads the Sheet, the locks, the
  destination and the routing decision immediately before each move and binds the manual snapshot
  into the digest, but a collaborator edit between that final read and the Drive PATCH cannot be
  rolled back by the tool; it surfaces afterwards as a stale/conflict state to reconcile.
* **Parent-only plans now need Sheets read access.** Without it the plan holds every ID as
  `manual_sheet_unavailable` instead of proceeding; this is deliberate and is the only new
external dependency in the pilot.
* **The 78-case root cause is attributed, not yet observed** on the device; run `routing-explain` with
  the real IDs before changing any provider policy.
* No provider, scan, research, relocation or migration work was performed, and no live acceptance was
  run in this cycle.

## 7. Next milestone (design only, not implemented)

Deliberately kept out of this pre-publication fix; each needs its own plan, approval and tests:

1. **Controlled parent batches** — exact IDs only, a bounded batch size larger than two, per-ID
   revalidation, resumable journals, holds and reconciliation. No unlimited moves and no implicit
   approval.
2. **Append-only missing Sheet rows** — the 27 IDs reported by `reconcile-id-sets`: exact-ID identity,
   duplicate checks, explicit approval, read-back, and preservation of existing rows, formulas and the
   eight manual/suggestion columns.
3. **Subgenre relocation** — `Vault/<Parent>/<Subgenre>/` as a separate plan with the same guards.
   Parent sorting must not require a subgenre; user selections override suggestions, and HDRR stays a
   strong preferred subgenre *suggestion* source (an artist hint is never recording-level proof).
4. **Guided menu** — preview, review, approve, organise, verify in one flow, with the advanced
   diagnostics still available but no longer mandatory.
