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

The exact identity of each real 78 case still depends on the device's `DISABLED_RESEARCH_PROVIDERS`
and stored `content_version` values, which are not in this workspace. v2.1.6 makes that answer
mechanical instead of hypothetical: `routing-explain` and `route-compare` attribute every case to
`provider_disabled_by_policy`, `content_version_mismatch`, `stale_evidence`,
`wikidata_inferred_evidence`, or a planner hold. Real-export reproduction is **NOT RUN** here.

## 2. What changed

### 2.1 One shared routing contract (`musicvault/core/routing.py`)

`assess_route(track, candidates, ...)` returns six separated layers and a digest:

| Layer | Meaning |
|---|---|
| `metadata` | resolved parent/subgenre value, confidence, state, provenance, families |
| `identity` | `isrc_supported` / `duration_supported` / text-only, independent of genre |
| `parent_route` | validation's canonical parent-folder rule (`parent_route_eligibility`) |
| `destination` | exact existing `Vault/<Parent>/` folder, or a named hold |
| `approval` | whether a per-ID approval could authorise a parent-only move |
| `execution` | whether an executor may act on that approval now |

Every candidate removed by a filter appears in `evidence.excluded_candidates` with a reason, and
`evidence.excluded` aggregates counts by reason and family. A blank parent is therefore attributed,
never silently generic. If *all* candidates were removed, the reason is `parent_evidence_excluded`
rather than the misleading `recording_identity_not_verified`.

`decision_digest` binds contract version, content version, canonical parent, subgenre, confidence,
provenance families, identity status, destination id/status and the exclusion summary. A policy or
evidence change invalidates an approval.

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

* `routing-explain --file-id ...` prints the six layers, exclusion counts and the decision digest.
  Zero network, zero writes, no provider calls.
* `route-compare --validation FILE --plan FILE` joins the two device exports by exact ID and
  classifies every difference (`consistent`, `planner_missing_parent`,
  `planner_requires_corroboration`, `planner_missing_destination`, `not_in_live_plan_scope`, ...).
  A missing record is scoped out, never called a contradiction.

### 2.4 Dropdown installation in `sheet-setup`

`sheet-setup --apply` now installs the two flat `ONE_OF_LIST` rules (`User Genre`, `User Subgenre`,
rows 2..end) **in the same ordered atomic `batchUpdate`** as `appendDimension` and the missing header
cells. Details:

* rules are read through `spreadsheets.get` + `includeGridData` (values.get cannot return rules);
* per-column preview state: `missing`, `already_installed`, `different_rule`, `unknown`;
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

## 3. Test and acceptance gates

| Gate | Result |
|---|---|
| Baseline v2.1.5.1 suite | 547 passed |
| v2.1.6 full suite (offline) | **612 passed, 0 failed, 0 skipped** (547 baseline + 65 new) |
| Byte-compile `musicvault` + tests | PASS |
| CLI help renders (offline) | PASS |
| `install.sh --dry-run --system-editable` | PASS |
| Sheet dropdown install / repair / conflict / read-back | PASS against strict fakes |
| Parent-route plan/execute, stale digest, no-retry, idempotence | PASS against fakes |
| Routing exclusion attribution (disabled, version, stale, wikidata) | PASS |
| Real live Sheet read-back (`includeGridData`) | **NOT RUN** |
| Real 78-case export comparison | **NOT RUN** (exports not in this workspace) |
| Live Sheet setup apply / suggestions write | **NOT RUN** |
| Live parent-route move | **NOT RUN** |
| Source reconciliation against real Drive | **NOT RUN** |

No test was skipped, xfailed or weakened. Three v2.1.5.1 assertions that encoded header-only behaviour
were updated to assert the new, truthful output; one v2.1.5 idempotence fixture was made consistent
with the live re-read that apply now performs.

## 4. Device runbook (after separate publication approval)

Paste-ready, against real `--help`:

```bash
cd ~/Music-Organiser-Google-Drive-
git fetch origin
git checkout freebuff/v216-practical-execution
git status --short --branch
./install.sh --system-editable        # or source .venv/bin/activate && pip install -e .
musicvault status
```

1. Fresh Sheet setup preview, then approved apply, then verification:

```bash
musicvault sheet-setup --export-json setup_preview_v216.json
# review: real numeric sheetId, 0 holds, 8 headers, 2 dropdown rules, fingerprint
SHEET_SETUP_APPLY_ENABLED=true DRY_RUN=false \
  musicvault sheet-setup --apply \
  --approval-hash <fingerprint from setup_preview_v216.json> \
  --journal setup_apply_v216.jsonl \
  --export-json setup_applied_v216.json
musicvault sheet-setup --export-json setup_verified_v216.json   # must be 8/8, no holds
```

2. Explain the 78 SonoVault cases with exact IDs from the device's own exports:

```bash
musicvault route-compare \
  --validation ~/mv_v215_checks/validate_full.json \
  --plan ~/mv_v215_checks/move_plan.json \
  --export-json route_compare_v216.json
musicvault routing-explain --ids-file <file of those 78 exact IDs> \
  --export-json routing_explain_v216.json
```

`provider_disabled_by_policy` means the evidence is excluded by configuration and must not be routed;
`content_version_mismatch` means the stored candidate must be re-researched before it can count.

3. Bounded parent-only pilot (two exact source IDs, one parent-only; subgenre later):

```bash
musicvault parent-route-plan \
  --file-id <ID_ONE> --file-id <ID_TWO> \
  --export-json parent_route_plan_v216.json
# review items, destinations, explicit_review_required, plan_sha256, holds
musicvault parent-route-execute \
  --plan parent_route_plan_v216.json \
  --confirm-sha256 <plan_sha256> \
  --approve-file-id <ID_ONE> --approve-file-id <ID_TWO> \
  --journal parent_route_exec_v216.jsonl
musicvault move-repair-membership --manifest <journal manifest id>
```

4. Suggestions preview and (separate approval) write:

```bash
musicvault suggestion-sync --export-json suggestions_preview_v216.json
SUGGESTION_SYNC_APPLY_ENABLED=true DRY_RUN=false \
  musicvault suggestion-sync --apply \
  --approval-hash <preview_hash> --journal suggestions_v216.jsonl \
  --export-json suggestions_applied_v216.json
```

5. Source reconciliation (read-only):

```bash
musicvault inventory-reconcile --sample-limit 50 --export-json source_reconcile_v216.json
```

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
* **Manual Sheet locks are not read by `parent-route-plan`**; it uses stored candidates and artist
  rules. A locked user selection still enters through `manual-classify`/`subgenre-sync`, then the plan
  reflects it in the digest.
* **Dropdown read-back on the real API is unverified**: `includeGridData` is modelled by the fakes and
  has not been exercised against the device Sheet.
* **No concurrent-edit lock**: execution re-reads and re-assesses, but a collaborator edit between the
  read and the PATCH is still possible and surfaces as a stale/conflict outcome.
* **The 78-case root cause is attributed, not yet observed** on the device; run `routing-explain` with
  the real IDs before changing any provider policy.
* No provider, scan, research, relocation or migration work was performed, and no live acceptance was
  run in this cycle.
