# MusicVault v2.1.7 — full-library organisation handover

Implementation date: 7 December 2026. Local candidate only: nothing in this release was published,
merged into `main`, or executed against a live Sheet or Drive folder.

## 1. Baseline and candidate

| Item | Value |
|---|---|
| Baseline commit | `ef6df00bd19c8fc04c1eabac1c1a775830a92428` (published v2.1.6.1) |
| Baseline branch | `freebuff/v2161-dropdown-readback` |
| Candidate branch | `freebuff/v217-full-library` |
| Version | `2.1.7` |
| Schema | **3** (unchanged — no migration, no backup/rollback needed) |
| Acoustic analyzer | **2.0.7** (unchanged) |
| Sheet-setup contract version | `v2.1.6.1` (unchanged on purpose: existing approvals stay valid) |
| Baseline tests | 654 passing |
| `origin/main` at start | `1c9499000e89a5f502452a2d9f4dcf382be50b4e` |

The short JSON wrapper shape (`musicvault/core/sheet_row_recovery.py`, `parent_route_batch.py`) and the
new CLI flags were verified by running the real `--help` of each command, not from memory.

## 2. What the library actually is

One library = the **deduplicated exact-ID union** of the configured source root and the Vault root,
including nested folders. Vault membership is not evidence of correct placement, complete metadata or
review. Every new surface reports source, Vault and overlap separately and never counts a duplicate as
an extra track.

## 3. P0A — scope contract and the source-only traces

`musicvault/core/library_scope.py` is the single normaliser: `source`, `vault`/`destination`,
`all`/`library`/`both`. An unknown spelling raises; it never falls back to "everything".

| Surface | Pre-v2.1.7 behaviour | v2.1.7 |
|---|---|---|
| `validation._scope_filter` | private vocabulary `library/source/vault` | delegates to `scope_locations`; `library` = `all` |
| `Database._work_scope` | `is_live_source = 1` when no run claimed | explicit `scope=`; default `source` byte-identical, `vault`/`all` use `root_membership` |
| `get_live_tracks_for_hydration` | source-only, no switch | `scope=` (default `source`) |
| `get_live_tracks_for_research` | source-only, no switch | `scope=` (default `source`) |
| `get_research_queue_diagnostics` | `is_live_source = 1` | unchanged (diagnostic surface; documented) |
| `scan` / `process` / `run` / `replay` | `source/destination/all` | unchanged; same aliases accepted |
| `validate` / `review-export` | `library/source/vault` | unchanged through the contract |
| Sheet publishing (`sheets_sync`, `suggestion_sync`) | explicit ID/queue driven | unchanged; rows still joined by exact ID |
| Route planning (`routing`, `drive_moves`, `parent_route_batch`) | source parent required for the pilot | pilot unchanged; batch proves ancestry for source **and** Vault |
| Menu | no audit/row-repair entry | `L`, `M`, `K` added, all read-only |

Deliberate non-change: the **new selectors** keep a `source` default, so no legacy caller widens
silently. Widening provider work to the Vault through a single-stage command still needs an explicit
scope choice and its own approval.

### 3.1 Scope coverage by executable workflow (traced, not assumed)

Selector support is not the same as executable support, so this table follows each command to the
code that actually selects work. `vault` here means records whose `root_membership.role` is
`destination`, including nested folders.

| Executable workflow | source | vault | all | What actually decides the selection |
|---|---|---|---|---|
| `process` / `run` (hydrate → acoustic → research → coverage) | yes | yes | yes (default) | `--scope` filters the roots; `_populate_work` inserts from `root_membership` per role; hydration/research then select by `process_work` and pass `selected_tracks`, so the `is_live_source` early-skip never applies to a Vault record |
| `hydrate` (standalone) | yes | **no** | **no** | no `--scope` flag; the selector defaults to `source` and the command exits early when `live_source_tracks = 0` |
| `research` (standalone) | yes | **no** | **no** | no `--scope` flag; selector defaults to `source` |
| `analyze-acoustic` | yes | yes (`destination`) | yes | `select_tracks_for_orchestration` filters on `root_membership`, not `is_live_source` |
| `validate`, `diagnose`, `review-export`, `manual-classify`, `subgenre-sync`, `suggestion-sync` preview | yes | yes | yes | `plan_validation(scope="library")` over every stored record |
| `library-audit` | yes | yes | yes (default) | `plan_validation` over every stored record, then `classify_placement` |
| `sheet-row-repair` (preview/apply) | yes | yes | yes (default) | `_collect_inventory` reads every stored exact ID and tags source/Vault membership |
| `parent-route-batch-plan/execute/rollback` | yes | yes | yes (default) | bounded inventory pool, then a bounded live ancestry walk per file |
| `sheets-sync` / `suggestion-sync --apply` | n/a | n/a | n/a | row-driven: writes only the rows already present in the Tracks sheet, joined by exact ID |

So a Vault-only track can be hydrated, measured, researched and routed today through `process`, and
can be audited, recovered into the Sheet and routed in bulk. What it cannot do is be hydrated or
researched through the single-stage `hydrate`/`research` commands, which stay source-only in this
release; that gap is stated here rather than papered over.

## 4. P0A — the audit

`musicvault/core/library_audit.py`, command `library-audit`.

- Placement vocabulary: `parent_correct`, `parent_correct_nested`, `parent_correction_needed`,
  `source_ready`, `source_held`, `overlap_source_and_vault`, `outside_authorized_roots`,
  `unknown_placement`.
- A correctly nested subgenre folder is `parent_correct_nested` and is **never** flattened.
- Without a live Vault folder map, Vault placement is `unknown_placement` — never "correct".
- Overlaps are reported once, in their own bucket, and excluded from "done".
- "Fully verified" has a stated criterion: parent correct **and** core fields resolved **and**
  validation verdict `verified` **and** no hold on any axis. The denominator is printed.
- Optional subgenre blank is explicitly not a failure.
- Filename clutter is detected (`[Free DL]`, `(Official Audio)`, bitrate tags, URLs, workflow tags)
  while meaningful mix tokens (`remix`, `VIP`, `bootleg`, `edit`, …) are listed as "preserve";
  no rename is proposed.
- Manual authority is `locks_only` unless a Sheet snapshot is supplied, and the report says so.
- JSON + CSV exports; `unmeasured` counts (Vault map, Sheet) are shown separately from passes.
- The audit loads artist rules with `seed_defaults=False`, so it performs **no database write**, even
  on a fresh database (pinned by a dump-hash test).

## 5. P0B — missing Sheet row recovery

`musicvault/core/sheet_row_recovery.py`, command `sheet-row-repair`.

Preview is the default and writes nothing. The plan binds a digest over the exact IDs, payloads,
header digest, state digest, grid and manual digest; a change to any of them invalidates approval.
`--apply` requires the exact `--approval-hash`, `--journal`, explicit `--approve-file-id` values and
`DRY_RUN=false`.

Guarantees: existing rows, order, formulas, formatting, dropdown rules and unrelated columns are
untouched; append-only; duplicates and header drift hold; a Sheet ID that appears between preview and
apply is held and never duplicated; one bounded write; read-back verification; an unknown write
outcome is reconciled, never blindly re-appended. Sheets has no cross-writer transaction, so the
residual race is disclosed and concurrent editing is forbidden during apply.

Identity-only values are written (Title, Artist, Drive ID at the canonical aliased positions);
genre/BPM/key are left to suggestion sync rather than asserted without evidence.

## 6. P0C — bounded bulk parent routing

`musicvault/core/parent_route_batch.py`, commands `parent-route-batch-plan`,
`parent-route-batch-execute`, `parent-route-batch-rollback`.

Supported transitions: direct or nested source → existing Vault parent; verified wrong internal Vault
parent → correct existing Vault parent. Correctly placed (including nested) files are no-ops. The
v2.1.6.1 2-ID pilot and `MAX_PARENT_ROUTE_ITEMS` are untouched.

- Default batch 10, hard cap 25. The cap is a safety ceiling, not a target.
- Plan is non-authorising (`move_authorized=false`, `executable=false`) and digest-bound; the
  approval set must equal the plan's item set exactly.
- Per item: journal written before the single PATCH; identity, name, ancestry, Sheet authority,
  manual digest and routing decision re-read immediately before it; exactly one remote attempt; exact
  read-back (destination present, origin absent, same ID/name, not trashed); then local membership.
- Local commit failure leaves `needs_local_repair` in the journal; unknown transport outcomes are
  reconciled, never retried.
- Rollback restores exactly the journal-bound moves and verifies each original parent. Internal Vault
  moves stay destination tracks (`restore_kind=vault_parent`); they are never relabelled as source.
- No folder creation, rename, trash, delete, copy or audio rewrite anywhere in this path.

## 7. Reporting corrections

- `move-repair-membership` now reports `already_consistent` when the stored role/parent/membership
  rows already match the verified remote parent, `would_update` only for a genuine local repair, and
  `conflict`/`unknown_state` when ambiguous. Apply is still local-only and idempotent, and the live
  pilot symptom (a `would_update=1` after a successful commit) is covered by a regression.
- Inventory reconciliation now reports direct vs recursive listing rows, duplicates, recursive-only
  matches, unique IDs accounted for, and a `raw_vs_unique` explanation. Nothing is deleted or
  silently corrected; whatever conflicts the current run reports remain review items, and their
  number is never carried forward as a remembered figure.
- `route-compare` separates `validation_not_eligible` (scope boundary) from real divergence, so a
  summary can no longer read as a routing conflict when it is only a scope difference.

## 8. P1 / P2 status

Implemented in this release: library-wide metadata/BPM/key/filename **audit** (read-only), manual
authority surfacing, and read-only menu entries for audit, missing rows and the bulk plan.

Deferred with explicit blockers (not silently omitted):

| Item | Why deferred | Needs before implementation |
|---|---|---|
| Filename cleanup apply | Renaming is a separate destructive action with identity/collision risk | own exact-ID digest, collision detection, no-overwrite guarantee, reviewed device sample |
| Manual subgenre relocation plan | Depends on a verified subfolder map plus the batch executor; must not flatten | digest/journal binding to the selected subgenre, compatible-folder resolution, separate approval |
| Suggestion writing for Vault-heavy libraries | Provider budget and policy scope need an explicit decision | explicit scope approval, provider budget, review of LOW/conflict handling |
| Full seven-item unified menu | Menu entries exist for the new read-only paths, but the complete restructure (review holds, recovery, resume) is a UX project | user review of a proposed menu map |

## 9. Safety invariants preserved

- No live scan, download, provider call, Sheet write, Drive move or production DB change in
  development.
- Decompression guard (ratio 100, 10 MiB floor, hard limit) untouched; the v2.1.6.1 bounded read-back
  and its finite budget remain in force.
- Manual dropdown authority, durable locks, approval-hash discipline and foreign-rule refusal
  untouched.
- No folder creation, rename, trash, delete or copy in any parent-route path.
- Schema 3 and analyzer 2.0.7 unchanged; no migration.
- Idempotent default artist-rule seeding is skipped by audit surfaces.

## 10. Known limitations

- Placement for a Vault file deeper than the mapped two levels is reported `unknown`, not correct.
- Bulk routing has no cross-service lock: a Sheet edit after the final re-read cannot roll back a
  Drive mutation. Concurrent editing during execute is forbidden.
- Sheets has no atomic conditional insert; row recovery discloses the race and fails closed on a
  detected change rather than claiming exactly-once.
- The audit is local-evidence based; it does not call Drive for file metadata beyond the optional
  bounded Vault folder map.
- Counts from the device (2,295 / 902 / 1,393 / 27) are historical evidence, not hardcoded truth.

## 11. Device acceptance (to run after separate publication approval)

See `docs/WORKFLOW_v2.1.7.md`. Nothing in stage B–E may be run against a live account during
development, and no move may be repeated for the Sickmode pilot.
