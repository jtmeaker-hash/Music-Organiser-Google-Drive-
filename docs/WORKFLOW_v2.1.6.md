# MusicVault v2.1.6.1 — device pilot runbook (prepare only)

This runbook is written for the owner's Termux/tmux device session. It was prepared **offline**: no
step below has been executed against the real Drive, Sheet or device. Every flag was checked against
the built CLI (`musicvault <command> --help`), not remembered.

Nothing here is applied automatically. Every write needs its exact hash plus a journal, and the
parent-only move needs separate, explicit per-ID approval.

Placeholders: `<...>` means "substitute the value the previous step printed". Typical paths on the
device are `~/Music-Organiser-Google-Drive-` and `~/mv_v216_pilot/`; create the latter for exports.

---

## 0. Session setup (Termux)

```bash
termux-wake-lock
tmux new -s musicvault          # or: tmux attach -t musicvault
cd ~/Music-Organiser-Google-Drive-
```

Run every command below inside that tmux session so a dropped connection cannot kill a write
half-way. Keep the journal files; they are the audit trail.

---

## A. Verify the checkout, protect the data, capture the baseline

```bash
git status --short --branch
git log -1 --format='%H %s'
git merge-base --is-ancestor 957812d HEAD && echo "baseline-ancestor: yes"
git merge-base --is-ancestor 06fcea7 HEAD && echo "hotfix-ancestor: yes"
git merge-base --is-ancestor 37bf24e HEAD && echo "v216-ancestor: yes"
musicvault --version                 # must print 2.1.6.1
musicvault status                    # local DB, safety and environment; no network
```

Expected: branch `freebuff/v2161-dropdown-readback`, a clean tree, all three ancestry checks `yes`,
version `2.1.6.1`, and `git rev-parse HEAD` equal to the published hotfix hash. The published
v2.1.6 commit `37bf24e` is an ancestor, not the checkout.

Protect the existing database and credentials **before** anything else:

```bash
musicvault backup --label v216_pre_pilot
```

The command prints the verified backup path; copy that exact path into your notes. It creates a
timestamped online SQLite backup and does not modify the live database. Your `.env`,
`token.json`, `client_secrets.json` and provider caches stay in place and are not touched by any
step in this runbook.

Capture a read-only baseline (no new full scan):

```bash
mkdir -p ~/mv_v216_pilot
musicvault validate --scope library --dry-run --export-json ~/mv_v216_pilot/validate_baseline.json
musicvault routing-explain --file-id <ONE_KNOWN_ID> --export-json ~/mv_v216_pilot/routing_smoke.json
```

`routing-explain` is offline (0 network, 0 writes). It reads durable `USER_LOCKED` decisions only
and says so; its digest is explanatory, never an approval digest.

**Do not run a fresh full scan/research pass in this pilot.**

---

## B. Sheet setup: preview, approve, apply, verify

B1. Fresh preview (this is a new fingerprint; every pre-2.1.6 hash is invalid):

```bash
musicvault sheet-setup --export-json ~/mv_v216_pilot/setup_preview.json
```

Review the printed/exported values before approving:

* the real numeric Tracks `sheetId`, not a tab name;
* required grid expansion (if any) and that no read ever leaves the current grid;
* `0` holds, `8` required headers, `2` dropdown rules;
* per-column rule state: `missing`, `already_installed`, `different_rule`, `incomplete_coverage`,
  `unknown`, with rows verified/expected and a chunk/request count;
* `fingerprint`.

`different_rule` is a `validation_conflict` hold. It is never overwritten: resolve it in the Sheet
UI first (or confirm the existing rule is the one you want) and re-preview.

B2. Apply exactly that preview:

```bash
SHEET_SETUP_APPLY_ENABLED=true DRY_RUN=false \
  musicvault sheet-setup --apply \
  --approval-hash <fingerprint from setup_preview.json> \
  --journal ~/mv_v216_pilot/setup_apply.jsonl \
  --export-json ~/mv_v216_pilot/setup_applied.json
```

B3. Verify read-only (no approval hash, no `--apply`, no journal needed). This is the v2.1.6.1
hotfix path: it reads both columns in bounded chunks across rows 2..grid end and writes nothing.
Use a **fresh** output path so the v2.1.6 evidence files stay intact:

```bash
musicvault sheet-setup --export-json ~/mv_v216_pilot/setup_verified_v2161.json
```

Expected on the already-written sheet:

* `0` holds, `missing_headers: []`, 8/8 headers present;
* grid `35` columns, `columns_to_append: 0`, `apply_preview.operation_count: 0` and no planned writes;
* both `User Genre` (AB) and `User Subgenre` (AF) `already_installed` with
  `rows_verified == rows_expected` (3,099/3,099) and `rows_without_rule: 0`;
* `validation_setup_complete: true`, `already_set_up: true`, `no_op: true`.

A re-apply is unnecessary; if you do preview it again after applying, it is a verified no-op
(`already_applied: true`, `writes: 0`).

If any column is `different_rule`, `incomplete_coverage` or `unknown`, or `rows_verified` is short:
**stop, keep the export and the old journal, and do not reapply**. Send the per-column block
(`a1_range`, `rows_verified`/`rows_expected`, `divergent_rows`, `error_category`, `requests`).

In the UI, confirm the two dropdowns on `User Genre` (column AB) and `User Subgenre` (column AF)
offer the taxonomy and that existing cells, formulas and other columns are untouched.

**Old-hash rule:** an approval hash from an earlier preview (including v2.1.5.1) cannot authorise
this setup. The fingerprint now covers the rule ranges and values.

---

## C. Classify 78-case attribution and reconcile source scope (read-only)

C1. Join the existing exports by exact ID:

```bash
musicvault route-compare \
  --validation ~/mv_v215_checks/validate_full.json \
  --plan ~/mv_v215_checks/move_plan.json \
  --export-json ~/mv_v216_pilot/route_compare.json
```

If those exports are not on the device, produce the two minimal read-only exports instead (no full
scan; existing evidence is reused):

```bash
musicvault validate --scope library --dry-run --export-json ~/mv_v216_pilot/validate_now.json
musicvault move-plan --max-items 10 --export-json ~/mv_v216_pilot/move_plan_now.json
musicvault route-compare \
  --validation ~/mv_v216_pilot/validate_now.json \
  --plan ~/mv_v216_pilot/move_plan_now.json \
  --export-json ~/mv_v216_pilot/route_compare.json
```

Then explain the exact IDs each category lists:

```bash
musicvault routing-explain --ids-file ~/mv_v216_pilot/ids_78.txt \
  --export-json ~/mv_v216_pilot/routing_explain.json
```

Read the reasons, not the totals:

* `provider_disabled_by_policy` — configuration (`DISABLED_RESEARCH_PROVIDERS`) excludes that
  evidence. Do not route it and do not re-enable a provider just to improve a number.
* `content_version_mismatch` — the stored candidate belongs to an older file version; re-research
  before it can count.
* `stale_evidence`, `wikidata_inferred_evidence` — excluded by policy, with the reason recorded.
* `parent_evidence_excluded` — every stored candidate was removed; the parent is blank because of
  that, not because the identity is unverified.

`not_in_live_plan_scope` means the record was absent from the live listing, never that it diverges.

C2. Source membership, and keep the two different "missing" sets apart:

```bash
musicvault inventory-reconcile --sample-limit 50 --export-json ~/mv_v216_pilot/source_reconcile.json
musicvault reconcile-id-sets --sample-limit 50 --export-json ~/mv_v216_pilot/id_sets.json
```

* `inventory-reconcile`: DRIVE listing gaps, classified (`matched_recursive_only`,
  `elsewhere_under_vault`, `trashed`, `inaccessible`, `non_audio_or_filtered`, `unknown`). A listing
  gap is evidence, never proof of deletion.
* `reconcile-id-sets`: the 27 local source IDs that have no Tracks **Sheet row**. This is a Sheet
  row gap, not a Drive gap, and v2.1.6 deliberately does not write rows. Keep the two reports
  separate.

---

## D. Two-ID parent-only pilot (positive case + negative control)

D1. Prepare manual authority. `parent-route-plan` now reads the Tracks Sheet; a valid explicit
`User Genre` that has not been applied is a `manual_intent_not_applied` hold, on purpose. Apply it
through the existing gate first:

```bash
musicvault manual-classify --export-json ~/mv_v216_pilot/manual_preview.json
# review holds/changes, then:
SUBGENRE_SYNC_APPLY_ENABLED=true DRY_RUN=false \
  musicvault manual-classify --apply \
  --approval-hash <preview_hash from manual_preview.json> \
  --journal ~/mv_v216_pilot/manual_apply.jsonl \
  --export-json ~/mv_v216_pilot/manual_applied.json
```

This stores `USER_LOCKED` decisions only: it writes no Sheet cell and moves no file.

D2. Choose the exact IDs **after** inspecting evidence, identity, manual state and destination.
Use the positive candidate for the move and, if you want one, a negative control that must stay
held:

```bash
musicvault routing-explain --file-id <POSITIVE_ID> --file-id <NEGATIVE_CONTROL_ID> --verbose
```

D3. Build the plan for the positive ID only (maximum two, but one is the smallest pilot):

```bash
musicvault parent-route-plan --file-id <POSITIVE_ID> \
  --export-json ~/mv_v216_pilot/parent_route_plan.json
```

Review in the export before approving:

* `manual_snapshot.sheet_checked: true` and the manual line per item (`row`, `sheet`, `locked`);
* `parent_genre`, `destination_parent_id` (an existing `Vault/<Parent>/` folder), `subgenre`;
* `explicit_review_required` for a single-source MEDIUM parent;
* `holds` and `move_authorized: false` / `executable: false`;
* `plan_sha256`.

A negative control is **never** added to `--approve-file-id`. It is reviewed in a separate plan or
with `routing-explain` and must remain held.

D4. Execute only after that review, from the device:

```bash
musicvault parent-route-execute \
  --plan ~/mv_v216_pilot/parent_route_plan.json \
  --confirm-sha256 <plan_sha256 from that same file> \
  --approve-file-id <POSITIVE_ID> \
  --journal ~/mv_v216_pilot/parent_route_exec.jsonl
```

Expected result fields: `status` (`applied` / `partial` / `failed` / `noop`), `counts` per item
state (`moved`, `already_correct`, `stale_plan`, `held_recheck`, `conflict`, `failed`,
`unknown_needs_reconcile`), `manifest_id`, and `Manual sheet read: ok (sheet+locks)`.

Stop conditions — do not re-run, do not "fix" by retrying:

* `stale_plan` — the Sheet, locks, evidence or destination changed after the preview. Re-preview
  and re-approve, or stop.
* `held_recheck` — the Sheet could not be re-read, or execution eligibility changed. Stop.
* `unknown_needs_reconcile` — a transport outcome is unknown. Reconcile first; the executor never
  retries automatically.
* `conflict` / `failed` — the file is no longer where the plan expected. Inspect before anything.

D5. Converge local membership without repeating the move:

```bash
musicvault move-repair-membership --manifest <manifest_id printed above>
# then, only if the read-only report is clean:
musicvault move-repair-membership --manifest <manifest_id> --apply \
  --journal ~/mv_v216_pilot/membership_repair.jsonl
```

---

## E. Recheck, pass/fail, and the evidence to send back

E1. Recheck with read-only commands:

```bash
musicvault routing-explain --file-id <POSITIVE_ID> --verbose
musicvault inventory-reconcile --sample-limit 50 --export-json ~/mv_v216_pilot/source_recheck.json
musicvault status --export-json ~/mv_v216_pilot/status_after.json
```

E2. Pass criteria for the pilot:

* the positive file is now in the intended `Vault/<Parent>/` and nowhere else;
* `parent-route-execute` reported `moved` (or `already_correct`) for it, with `manifest_id`;
* the negative control is still held with its original reason, and its Sheet cells/locks are
  unchanged;
* `move-repair-membership` reports no discrepancy (or was applied and then re-verified);
* `routing-explain` shows the same parent and an unchanged-or-explained migration of the digest;
* no other file moved, no folder was created, renamed or deleted;
* Sheet: only the expected `User Genre`/`User Subgenre` cells and the six Suggested* columns changed.

E3. Minimal evidence package (no full backup, no credentials, no OAuth token):

* `setup_preview.json`, `setup_applied.json`, `setup_verified.json`;
* `manual_preview.json`, `manual_applied.json`;
* `route_compare.json`, `routing_explain.json` (or the 78-ID report);
* `source_reconcile.json`, `id_sets.json`;
* `parent_route_plan.json` (redact IDs if you prefer), `parent_route_exec.jsonl`;
* `status_after.json` and the journal manifest id.

Send those files plus a one-line outcome per pilot ID. Do not send `token.json`,
`client_secrets.json`, `.env`, the database or the whole Drive backup.

---

## Notes and known limits

* `parent-route-plan` / `parent-route-execute` now require Google Sheets read access: manual
  authority cannot be assumed from an unread Sheet, so the plan holds instead of guessing.
* The Sheet read and the Drive mutation are separate services. v2.1.6 re-reads immediately before
  each move and binds the manual snapshot into the digest, but a collaborator edit between that
  read and the PATCH cannot be rolled back automatically; it surfaces as stale/conflict.
* Subgenre relocation (`Vault/<Parent>/<Subgenre>/`) is a separate follow-up plan, not part of this
  pilot. A compatible locked subgenre is preserved untouched by parent-only routing.
* The 27 missing Sheet rows are reported (`reconcile-id-sets`) and are **not** written in v2.1.6.
* Roll back the release with `git checkout freebuff/v2151-sheet-setup-grid` (or `957812d`) and
  `./install.sh --system-editable`; schema 3 and the database are unchanged. Restore the database
  only from the verified backup if you actually need to.
