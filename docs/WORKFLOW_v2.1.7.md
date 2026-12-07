# MusicVault v2.1.7.2 — device workflow

Branch: `freebuff/v217-full-library` · Version `2.1.7.2` · Schema 3 · Analyzer 2.0.7.
(v2.1.7.2 is the row-recovery writer hotfix; the audit, plan, payload and digest contracts described
here are unchanged from v2.1.7.1.)
Every command below was checked against the real `--help` of the candidate. Nothing here is run
automatically, and no step in this document is a live write unless it explicitly says `--apply`.

## A. Install (after separate publication approval)

```bash
cd /root/Music-Organiser-Google-Drive-
git status --porcelain
git fetch origin
git checkout freebuff/v217-full-library
git rev-parse HEAD          # expect the approved v2.1.7.2 candidate commit
./install.sh --system-editable --dry-run
./install.sh --system-editable
musicvault --version        # musicvault 2.1.7.2
```

If `git status` lists modified tracked files, stop and report them. Exports, journals and the
database live outside tracked files and are not touched by checkout.

## B. Whole-library audit (read-only, no scan, no downloads)

```bash
mkdir -p ~/mv_v217
musicvault library-audit --scope all \
  --export-json    ~/mv_v217/library_audit.json \
  --export-csv     ~/mv_v217/library_audit.csv \
  --export-summary ~/mv_v217/library_audit_summary.json
```

Expect: `scope=all (source + vault)`, `union = source + vault - overlap`, placement buckets
(`parent_correct`, `parent_correct_nested`, `parent_correction_needed`, `source_ready`,
`source_held`, `unknown_placement`, `overlap_source_and_vault`), a `Fully verified n/N` line and a
list of outstanding metadata/BPM/key/filename checks. `unmeasured` is printed separately from passes.

v2.1.7.1 adds four lines that must be read before any repair plan:

- `Route readiness: classification_ready=… route_ready=… without_destination=… held_with_destination=…`
  — only `route_ready` tracks have both an accepted parent route and one existing Vault folder.
  `held_with_destination` tracks are deliberately **not** routable until their own hold clears.
- `Route blockers` — why the rest are not route-ready (`destination_missing_folder`,
  `parent_route_held`, …). A missing folder is never created by any command.
- `Acoustic work` — `no_work_fields_resolved` (BPM/key already resolved, no download needed),
  `analysis_due_missing_evidence`, `reanalysis_due_stale_*` and `blocked_*`. Only the `*_due_*`
  categories are executable work; `blocked_*` is held until a new analyzer version or an explicit
  operator decision.
- `Progress:` — per-axis `numerator/denominator (percent)`, split by population in the exports
  (`progress.by_scope.source` / `.vault` / `.overlap`). A terminal research outcome is reported
  separately from resolved metadata and is not completion.

A blank optional subgenre is reported as an **optional gap**, never as a hold or a metadata
outstanding item. A present-but-unverified (retained) or conflicting subgenre is still a hold.

Useful variants:

```bash
musicvault library-audit --scope source      # source only
musicvault library-audit --scope vault       # existing Vault only
musicvault library-audit --no-vault-map      # offline; Vault placement is then "unknown"
musicvault library-audit --file-id <ID>      # exact-ID allowlist (repeatable)
```

Anything reported as `unknown_placement` is not a pass. A `parent_correct_nested` file already sits in
its correct subgenre folder and must not be flattened. `route_ready` describes an existing destination
folder; it authorises no move and is not a substitute for the plan/approval flow in section D.

By default the audit also lists the Vault's folders (bounded by `--folder-limit`, metadata only: no
audio download, no provider call, no write) so nested placement can be classified. Pass
`--no-vault-map` for a fully offline audit, and expect Vault placement to read `unknown` instead.

## C. Missing Tracks rows (preview first)

```bash
musicvault sheet-row-repair --scope all \
  --export-json ~/mv_v217/missing_rows_preview.json
```

Review the proposed per-ID rows, target range, expected row count, holds and `plan_sha256`. Apply is a
separate decision and a separate command:

```bash
musicvault sheet-row-repair --scope all \
  --apply \
  --approval-hash <plan_sha256 from the reviewed preview> \
  --approve-file-id <ID1> --approve-file-id <ID2> \
  --journal ~/mv_v217/missing_rows.journal.jsonl \
  --export-json ~/mv_v217/missing_rows_apply.json
```

Requirements: `DRY_RUN=false`, no concurrent editing of the Tracks sheet, and an approval hash from
the exact preview being applied. A newly present ID is held, never duplicated. An unknown write
outcome is reconciled before anything is retried.

v2.1.7.2 wires this apply to the controlled Sheets writer (v2.1.7.1 refused it: "writes require the
controlled Sheets service"). The preview still reads through the read-only service, and the apply
block now prints `Write transport: single_attempt (no client retries)`, which is what the journal
records as `write_transport`. A `service_default` transport means an older injected writer was
used and its client retries were not disabled. Dropdown rules are not reinstalled by this command;
if appended rows need dropdown coverage, that is the separate, already-verified `sheet-setup` path.

**Row payload columns.** The preview prints exactly which columns a recovered row writes, from the
headers that are actually on the sheet, for example:

```
Row payload columns:        original_filename=A (Original Filename), source_folder=B (Source Folder), drive_url=N (Drive File URL), drive_id=O (Drive File ID) [layout=original_filename]
```

`identity_columns` in the JSON carries the same information (`layout`, `positions`, `labels`,
`writes`, `missing`, `conflicts`, `detail`). **There is no positional fallback**: a column is written
only when its own header says what it holds, so the live sheet's A (`Original Filename`) and B
(`Source Folder`) can never receive a track title or artist.

* `layout=original_filename` (the live sheet): A = the original filename from Drive, extension
  preserved; B = the verified source folder from the source membership path (blank for a root-level
  or Vault-only row); N = `Drive File URL` (blank today — the inventory has no established URL
  source); O = the exact Drive ID. Title/Artist are **not** written, because there are no such
  columns; no metadata is invented.
* `layout=title_artist`: a sheet with explicit `Title` and `Artist` columns gets those values.
* Missing, duplicated or overlapping payload headers still refuse with
  `sheet_identity_columns_missing`, and the refusal names the actual headers it found
  (`Original Filename=none; Source Folder=column 2 (B) 'Source Folder'; layout=unresolved`).

Do not rename, move or add headers to force a pass: fix the header row deliberately, then re-preview.

**More than 25 missing rows.** The reviewed batch is capped at 25 (hard cap 50). Never raise the cap
to sweep a bigger gap; run batches and preview again in between:

```bash
# 1) preview (27 missing -> 25 items + 2 holds reason=batch_limit)
musicvault sheet-row-repair --scope all --export-json ~/mv_v217/batch_a_preview.json
# 2) apply exactly that plan
musicvault sheet-row-repair --scope all --apply \
  --approval-hash <plan_sha256 from batch_a_preview.json> \
  --approve-file-id <ID> ... --journal ~/mv_v217/batch_a.journal.jsonl \
  --export-json ~/mv_v217/batch_a_apply.json
# 3) FRESH preview: now 2 items at the next rows, new digest
musicvault sheet-row-repair --scope all --export-json ~/mv_v217/batch_b_preview.json
# 4) apply the fresh plan, then preview once more: status must be noop
```

A plan is never reused across batches: the second apply would fail on the digest anyway, and the
fresh preview is what proves the first batch landed and where the next rows start.

## D. Bulk parent routing (plan → review → exact approval)

```bash
musicvault parent-route-batch-plan --scope all --max-items 10 \
  --export-json ~/mv_v217/bulk_parent_plan.json
```

The plan lists each item's route kind (`source_to_vault` or `vault_correction`), original and target
parent, confidence, evidence and `decision_digest`. Holds and `already_correct` files are listed
separately and are never part of the approval. Approve at most the items you actually reviewed:

```bash
musicvault parent-route-batch-execute \
  --plan ~/mv_v217/bulk_parent_plan.json \
  --confirm-sha256 <plan_sha256> \
  --approve-file-id <ID1> ... \
  --journal ~/mv_v217/bulk_parent.journal.jsonl
```

Start with **one** item of each route type on the device, verify remote parents, local journal and the
source/Vault/union counts, and only then raise the batch size deliberately. The hard cap is 25.

Rollback (preview, then exact digest):

```bash
musicvault parent-route-batch-rollback --journal-manifest <manifest_id> \
  --export-json ~/mv_v217/bulk_rollback_preview.json
musicvault parent-route-batch-rollback --journal-manifest <manifest_id> \
  --confirm-sha256 <rollback plan_sha256> --journal ~/mv_v217/bulk_rollback.journal.jsonl
```

Internal Vault moves restore the original Vault parent and remain destination tracks.

## E. Journal verification for the v2.1.6.1 pilot (stage A of the roadmap)

Read-only negative control first; no repeated move:

```bash
musicvault move-repair-membership --manifest drive_parent_route_46c9461b115a
```

If the pilot's local commit is already correct, v2.1.7 reports `already_consistent` (previously it
reported `would_update=1` on every live target match). A genuine local repair needs a separately
approved `--apply`; nothing is moved by this command.

## F. Menu

`musicvault` opens the menu; the new read-only entries are:

- `L` — audit the whole library (source + Vault, 0 writes)
- `M` — preview missing Tracks rows
- `K` — build a bulk parent-route plan

None of them launches a scan, a provider call or a write.

## G. What not to do

- Do not run `sheet-setup --apply` again for the already-verified dropdowns.
- Do not repeat the Sickmode pilot move.
- Do not treat a successful single move as proof that bulk routing is complete.
- Do not run stage C–E before the stage B audit has been reviewed.
- Do not resolve inventory conflicts by force; they are review items, and their number is only ever
  what the current `diagnose` / `inventory-reconcile` run reports, never a remembered figure.
