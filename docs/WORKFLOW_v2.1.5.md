# MusicVault v2.1.5 — practical manual classification workflow

This is the short, copy-paste guide. Every preview is read-only. No command below moves a file.

> **Hotfix 2.1.5.1 (2026-12-06):** `sheet-setup --apply` now reads only ranges inside the current
grid and applies the needed column expansion plus the header cells in **one ordered, atomic**
`spreadsheets.batchUpdate`. The v2.1.5 apply could fail with `target_read_failed` on a 27-column
Tracks grid because it read `Tracks!AB1` before expanding. See `docs/HANDOVER_v2.1.5.1.md`.

## 0. Before anything

```bash
cd ~/Music-Organiser-Google-Drive- && source .venv/bin/activate
musicvault --version          # 2.1.5.1
musicvault status             # inventory, engine jobs, write gates
musicvault validate --scope library --dry-run --export-json validate_before.json
```

A missing optional field (subgenre, key) is not the same as a mandatory routing blocker. Read the
per-track `verdict`/`parent_route_reason`; do not infer a number of files to move from a count gap.

## 1. Reconcile the Sheet by exact ID

```bash
musicvault reconcile-id-sets --sample-limit 50 --export-json idsets.json
```

`missing_from_sheets`, `sheets_only`, duplicate rows and rows without an ID are independent sets.
Nothing is created, deleted or filled. A net difference such as 27 is not an expected row count.

## 2. Install the additive columns (preview first)

```bash
musicvault sheet-setup --export-json setup_preview.json
```

Review the numeric Tracks `sheetId`, the exact A1 ranges, holds and the fingerprint. Applying is a
separate approval:

```bash
# requires SHEET_SETUP_APPLY_ENABLED=true, DRY_RUN=false, exact fingerprint and journal
musicvault sheet-setup --apply --approval-hash <fingerprint> --journal setup.jsonl
```

Apply expands only the columns that are missing and writes only the missing header cells, in one
ordered, atomic `batchUpdate` (`appendDimension` then `updateCells`). It never reads a range outside
the current grid, never writes data rows, formulas, formatting or validations, and verifies the
grid size and exact header positions by read-back. A second run is a no-op. Duplicate headers,
values or formulas below an in-grid target column, a stale fingerprint, or a grid/header change
refuse the apply. **Dropdown installation is not part of apply in 2.1.5.1** (header-only): the
preview shows the exact `ONE_OF_LIST` ranges, but installing them needs a separate approval.

## 3. The owner classifies rows

Type in `User Genre` and/or `User Subgenre`. Blank means “no change”, not “unlock”. The legacy
machine `Genre`/`Subgenre` cells are never read as intent.

## 4. Preview the classification

```bash
musicvault manual-classify --export-json manual_preview.json
```

Check:

* a compatible parent + subgenre is one atomic change;
* a parent-only change is allowed when no subgenre contradicts it (`Vault/<Parent>/`);
* a parent change that would orphan an accepted/locked subgenre is a hold;
* unknown values and incompatible pairs are holds, never guessed;
* the destination preview is a preview; it authorizes no move.

## 5. Apply the local locks (separate approval)

```bash
# requires SUBGENRE_SYNC_APPLY_ENABLED=true or MANUAL_CLASSIFY_APPLY_ENABLED=true,
# DRY_RUN=false, the exact preview hash and a journal
musicvault manual-classify --apply --approval-hash <preview_hash> --journal locks.jsonl
```

Only `USER_LOCKED` `field_decisions` rows are written. No Sheet cell is written and no file moves.
A parent change that would orphan an existing locked subgenre refuses the whole apply.

## 6. Fresh validation, then a separately approved move plan

```bash
musicvault validate --scope library --dry-run --export-json validate_after.json
musicvault move-plan --max-items 10 --allow-folder-id <VAULT_FOLDER_ID> \
  --export-json move_plan.json
```

Review source-only eligible, destination already-correct (no-op), destination wrong-folder
candidates, conflicts and holds separately. `move-plan` is read-only and never creates a folder.
Executing a plan is a separate, digest-bound approval with the existing item cap.

## 7. Reconcile

```bash
musicvault reconcile-pilot --sheets-manifest <id> --drive-journal <id> \
  --export-json reconcile.json
musicvault reconcile-id-sets --export-json idsets_after.json
```

## Write gates at a glance

| Action | Gate |
|---|---|
| Any preview/read | none; always read-only |
| `sheet-setup --apply` | exact fingerprint + `SHEET_SETUP_APPLY_ENABLED=true` + `DRY_RUN=false` + journal |
| `manual-classify --apply` | exact hash + `SUBGENRE_SYNC_APPLY_ENABLED` or `MANUAL_CLASSIFY_APPLY_ENABLED` + `DRY_RUN=false` + journal |
| `subgenre-sync --apply` | exact hash + `SUBGENRE_SYNC_APPLY_ENABLED=true` + `DRY_RUN=false` + journal |
| `move-execute` | fresh plan + exact plan digest + the existing cap/allowlist |

A lock, a Sheet edit or a menu selection never moves a file.
