# MusicVault v2.1.6 — short workflow

Read-only unless a command says `--apply`, and every write needs its exact hash plus a journal.
Nothing in the menu applies automatically.

## 1. Prepare the Sheet (once)

```bash
musicvault sheet-setup --export-json setup_preview.json
```

Review: real numeric `sheetId`, 0 holds, 8 headers, 2 dropdown rules, fingerprint.

```bash
SHEET_SETUP_APPLY_ENABLED=true DRY_RUN=false \
  musicvault sheet-setup --apply --approval-hash <fingerprint> \
  --journal setup.jsonl --export-json setup_applied.json
musicvault sheet-setup --export-json setup_verified.json   # 8/8, no holds, rules verified
```

A second run is a no-op. A foreign dropdown rule on either user column is a hold; it is never
overwritten. If headers exist but a rule is missing, the repair run installs only the rule.

## 2. Review the machine suggestions

```bash
musicvault suggestion-sync --export-json suggestions.json
```

Only Suggested Genre/Source/State and Suggested Subgenre/Source/State are proposed; your `User Genre`,
`User Subgenre` and every legacy column are untouched. A formula in a target cell is a hold. To write
an approved preview:

```bash
SUGGESTION_SYNC_APPLY_ENABLED=true DRY_RUN=false \
  musicvault suggestion-sync --apply --approval-hash <preview_hash> \
  --journal suggestions.jsonl --export-json suggestions_applied.json
```

Every written cell is read back. A mismatch is reported, never silently retried.

## 3. Classify

* Fill `User Genre` and/or `User Subgenre` from the dropdowns.
* `musicvault manual-classify` previews the intent atomically; an incompatible pair, duplicate/missing
  ID or orphaned subgenre is a hold. `--apply` stores `USER_LOCKED` decisions only; it writes no cell
  and moves no file.

## 4. Explain a routing decision before trusting it

```bash
musicvault routing-explain --file-id <ID>            # six layers + excluded evidence + digest
musicvault route-compare --validation validate.json --plan move_plan.json
```

`provider_disabled_by_policy` means configuration excludes that evidence — do not route it.
`content_version_mismatch` means the stored candidate is for an older file version — re-research first.
`not_in_live_plan_scope` means the track was not in the live listing; reconcile scope, do not infer.

## 5. Parent-only pilot (exact IDs, max two)

```bash
musicvault parent-route-plan --file-id <A> --file-id <B> --export-json pr_plan.json
# review items, destinations, explicit_review_required, plan_sha256
musicvault parent-route-execute --plan pr_plan.json --confirm-sha256 <plan_sha256> \
  --approve-file-id <A> --approve-file-id <B> --journal pr_exec.jsonl
```

A single-source MEDIUM parent is allowed here only because you approve each exact ID. Execution
re-reads the file, destination and decision; if anything changed it stops as `stale_plan` without a
move. One attempt per file. An unknown outcome is reconciled from the journal, never retried.

Then reconcile local membership without repeating the move:

```bash
musicvault move-repair-membership --manifest <journal manifest>
```

Subgenre relocation into `Vault/<Parent>/<Subgenre>/` is a separate follow-up plan.

## 6. Source reconciliation (read-only)

```bash
musicvault inventory-reconcile --sample-limit 50 --export-json source_reconcile.json
```

A listing gap is evidence, not deletion. Nothing is marked stale and no inventory is changed.
