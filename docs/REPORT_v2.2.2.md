# MusicVault v2.2.2 — Execution & Organisation

Baseline: `release/v2.2.1`, commit `90ef9cb5f54321dc62c419343d8966bdca5b88d6`, schema 4.
This release does **not** migrate the schema, rewrite evidence, rescan the library or perform any
production Google write during development.

## Release gates

| Gate | Result |
|---|---|
| Full regression suite | **937 passed, 0 failed** (160 s) |
| v2.1.1 baseline preservation | Existing manual locks, acoustic evidence, decisions and migration history untouched |
| Schema | 4 (no migration) |
| Acoustic analyzer | 2.2.0 (unchanged; no bulk rescan) |
| Production writes during development | None |
| Version | 2.2.2 |

Production acceptance figures supplied for this release (not re-run here): 1,131 BPMs, 337 keys,
664 genres, 123 core-metadata-ready, 136 classification-ready, 29 route-ready, 751 initially eligible
acoustic-inclusive Sheet rows, 44 catalogue-only rows, 42 rows written in two live batches (44
metadata changes, 304 cell writes), two classifications deliberately retained.

## P0 — Independent acoustic field validation

BPM and key are now separate acceptance decisions:

- `AcousticAnalysisResult.field_validation()` reports, per field, the value, confidence, analyzer
  version support, promotion eligibility, provisional/review state, hold state and reason.
- A held or failed key cannot discard a HIGH/MEDIUM BPM; a held BPM cannot discard a HIGH/MEDIUM key.
- `to_candidate()` promotes each field independently and records the separate report in candidate
  provenance (`acoustic_field_validation`, `bpm_write_eligible`, `key_write_eligible`).
- 2.0.7 BPM evidence remains reusable (`bpm` minimum 2.0.7); key still requires 2.2.0
  (`key` minimum 2.2.0). The live Sheet writer keeps a 2.0.7 BPM and drops only the stale key.
- Existing thresholds, integer-only BPM, half/double-time correction, genre-aware tempo bands and
  `Slowtempo` exceptions are unchanged.
- The controlled Sheet preview now reports field-scoped acoustic policy (`GO`, with the explanation)
  instead of a blanket acoustic NO-GO.

Reference-tempo tests exercise the real onset/envelope/tempo path over synthetic PCM at Hardstyle
150, Hardcore 180, Uptempo 200, Frenchcore 200, Slowtempo 95 and Techno 128 BPM, including cases
where the key stays below its gate while BPM is eligible. They are algorithm acceptance tests, not
commercial recordings; see Known issues.

## P0 — Automatic Vault folder creation

- Database planning now uses `library_scope.membership_sql_literal`, whose Vault role is
  `destination` (not the old `vault` literal).
- Destinations come from the shared classification resolver, so `field_decisions` can be empty while
  usable stored classifications still produce a plan.
- Routing exports using `parent_genre` (and nested `destination_segments`/`segments`) are accepted.
- `plan_from_route_plan` consumes identity-verified holds whose only blocker is a missing destination.
- Missing canonical parent and subgenre folders become `create_on_apply` work; existing equivalent
  folders are reused; duplicates/ambiguities are conflicts.
- Exact digest, per-key approval, journal, one attempt per folder, read-back verification and
  parent-first nested creation remain required. No file is moved by folder creation.

## P0 — Permanent manual classification protection

- `manual-subgenre-confirm` is the general workflow, exposed in the CLI and menu. It accepts exact IDs
  and a subgenre, writes only `USER_LOCKED subgenre`, leaves genre and every unrelated field alone,
  is idempotent, and is refused without the exact preview hash, journal and apply switch.
- `Frenchtempo / Hybrid` is a configured Hardcore subgenre. `Frenchtempo / Hybrid (review)` is
  retained as review state until the operator confirms the canonical value; it is not rewritten or
  silently normalised.
- Automated/HDRR/provider suggestions cannot overwrite a user-confirmed subgenre.
- The two production cases (Hyperverb — Lost In Time, Hyperverb & Bumloco — Is This A Dream
  (Bumloco Remix)) are regression tests using their exact IDs. The resolver contains no ID-specific
  logic.

## P0 — Shared metadata resolution

New read-only `metadata-report` (menu option 23) reports per field:

- accepted/resolved, retained user lock, provisional, conflicting, retained-unverified, missing;
- write-ready and routing-ready counts;
- top field-specific reasons and provenance;
- a cross-tab of audit-resolved keys against dedicated recovery states, with an explanation for each
  bucket (for example audit-resolved + recovery-provisional because identity/persistence is not
  verified).

It never promotes weak evidence and never forces counters to agree. The 337 audit keys versus 86
recovery-verified keys is expected to be explained, not erased: recovery additionally requires
identity/exact-file evidence and licensed persistence.

## P1 — Full-library routing

- The 400-ID candidate window is removed. The plan evaluates every in-scope track across source and
  Vault membership before selecting the execution batch.
- `max_items` still bounds a batch (default 10, hard cap 25); remaining eligible work is reported as
  deferred and is reached by the next plan.
- Source, nested source, wrong Vault parent and already-correct descendant cases are covered.
- Missing BPM/key/subgenre does not block a valid parent move.
- Existing digest, per-ID approval, preflight, journal, one-attempt and rollback behaviour is
  unchanged. A verified batch is a no-op on re-execution.

## P1 — Practical Sheet execution

- `--batch-size` is an alias for the reviewed `--max-row-updates` (default 25, hard cap 50). The
  remainder is explicitly deferred, never silently dropped.
- `--fields bpm`, `key`, `genre`, `subgenre` (or a comma list) and `--catalogue-only` select the
  scope. Preview and apply use the same acceptance rules.
- Manual locks, accepted existing values, conflicts, terms-gated evidence and drift checks remain
  protected. Rollback manifests and read-back verification are unchanged.
- Preview distinguishes eligible metadata field changes from review/provenance cell writes and
  reports deferred rows.

## P1 — HDRR provenance and subgenre workflow

HDRR decisions now carry non-empty structured provenance with `evidence_kind` distinguishing
`artist_derived` from `recording`. Artist match, rule ID/name, raw label, normalised taxonomy and
reason are retained. Legacy policy data is converted to the same shape. Subgenre sync refuses
non-manual sources, so confirmed classifications are not overwritten.

## P1 — Operator CLI and menu

Menu additions:

- **23** Metadata reconciliation (why counts differ)
- **24** Parent organisation preview (full library)
- **25** Execute an approved parent plan
- **26** Confirm a manual subgenre

Folder creation and parent execution read the digest and approved IDs from the reviewed plan and ask
for one explicit confirmation, so routine operations do not require hand-copied ID lists.

## Migration

None. Schema remains 4. No table rebuild, no destructive migration. A verified backup is still
recommended before any approved Sheet or Drive write.

## Termux upgrade

```bash
cd /root/Music-Organiser-Google-Drive-.
git fetch origin
git checkout release/v2.2.2
git pull --ff-only origin release/v2.2.2

source .venv/bin/activate
python -m musicvault --version          # must print 2.2.2
python -m musicvault status             # schema 4
python -m musicvault migrate --preview  # read-only; no migration expected
```

Reuse the existing `.venv` and ffmpeg. No dependency change is required.

## Device acceptance runbook

All commands below are read-only until an explicit `--apply*`/execute step is approved.

### 1. Backup and baseline

```bash
python -m musicvault backup --label v222_pre
python -m musicvault metadata-report --scope all --export-json metadata_report_222.json
python -m musicvault key-recovery --scope all --export-json key_recovery_222.json
```

Expected: `scope=all` covers 2,295 tracks (900 source + 1,395 Vault). The metadata report explains
each field count and the key cross-tab; it does not change a decision.

### 2. Folder preview (no writes)

```bash
python -m musicvault vault-folder-plan --scope all \
  --export-json vault_folder_plan_222.json
```

Or choose menu **13**. Confirm the plan reports `exists` / `create_on_apply` / duplicate conflicts and
that missing canonical parent/subgenre folders are actionable.

### 3. Sheet preview (no writes)

```bash
python -m musicvault sheets-sync \
  --export-json sheet_preview_222.json \
  --export-csv sheet_preview_222.csv \
  --batch-size 25
```

Field-scoped examples: add `--fields bpm`, `--fields key`, `--fields genre,subgenre`, or
`--catalogue-only`. Review the writable metadata breakdown and the review/provenance cells.

### 4. Approved Sheet batch

Only after reviewing the preview:

```bash
python -m musicvault sheets-sync \
  --apply-tracks \
  --approved-preview sheet_preview_222.json \
  --confirm-sha256 "<preview_sha256>" \
  --batch-size 25
```

Run the preview again to verify the next batch advances. A rollback manifest is written by the
existing workflow; do not edit the Sheet concurrently.

### 5. Parent organisation preview

```bash
python -m musicvault parent-route-batch-plan --scope all --max-items 10 \
  --export-json parent_route_plan_222.json
```

Or choose menu **24**. Confirm the plan contains only items you expect, and that correct descendants
are no-ops. Folder planning from this plan:

```bash
python -m musicvault vault-folder-plan \
  --plan parent_route_plan_222.json \
  --export-json route_folder_plan_222.json
```

Create approved missing folders through menu **14** (it reads the digest and keys from the reviewed
plan) or:

```bash
DRY_RUN=false VAULT_FOLDER_APPLY_ENABLED=true \
python -m musicvault vault-folder-execute \
  --plan route_folder_plan_222.json \
  --confirm-sha256 "<preview_hash>" \
  --approve-folder-key "<key>" \
  --journal vault_folder_222.jsonl
```

Repeat `--approve-folder-key` for every planned create key. Then execute the parent plan through
menu **25**, or with the exact plan:

```bash
python -m musicvault parent-route-batch-execute \
  --plan parent_route_plan_222.json \
  --confirm-sha256 "<plan_sha256>" \
  --approve-file-id "<id>" \
  --journal parent_route_222.jsonl
```

Repeat `--approve-file-id` for every item. A missing BPM/key/subgenre does not block the move.

### 6. Manual subgenre confirmation

Preview the two retained hybrids (no write):

```bash
python -m musicvault manual-subgenre-confirm \
  --file-id 1h0r1eoq6ZwIwy2XrWShp_2XxyLLRMwL_ \
  --file-id 17Ft4IlpkB5bkjfLwLL-bD5rC511rthuc \
  --subgenre "Frenchtempo / Hybrid" \
  --export-json subgenre_confirm_222.json
```

Apply only after reviewing the hash:

```bash
DRY_RUN=false SUBGENRE_SYNC_APPLY_ENABLED=true \
python -m musicvault manual-subgenre-confirm \
  --file-id 1h0r1eoq6ZwIwy2XrWShp_2XxyLLRMwL_ \
  --file-id 17Ft4IlpkB5bkjfLwLL-bD5rC511rthuc \
  --subgenre "Frenchtempo / Hybrid" \
  --apply \
  --approval-hash "<preview_hash>" \
  --journal manual_subgenre_222.jsonl
```

This writes only the two `USER_LOCKED` subgenre rows; the parent genre stays unchanged.

### 7. Post-run verification

```bash
python -m musicvault progress --once
python -m musicvault reliability
python -m musicvault providers
python -m musicvault metadata-report --scope all --export-json metadata_report_222_after.json
```

## Known issues and boundaries

1. **Reference tempo tests use synthetic PCM.** They exercise the real detector at independently
   known BPMs across the named genres, but they are not commercial recordings. A device benchmark on
   the operator's own labelled tracks is still required for real-music accuracy claims.
2. **No production counts were re-measured here.** The supplied 337/86 and batch figures are
   acceptance context; the device runbook is how to confirm them.
3. **Audit and recovery counts remain intentionally different.** `metadata-report` attributes them;
   it does not promote provisional keys.
4. **Ambiguous folder aliases** still require the reviewed `--mapping` file; the planner will not
   guess between equally valid destinations.
5. **Key detector version stays 2.2.0.** The 25-track pilot showed no confidence-tier improvement over
   2.0.7, so this release reuses existing BPM evidence and does not trigger a broad rescan.
6. **Sheet batch hard cap is 50** (default 25). Larger work advances in successive approved batches.
7. **Remote `freebuff/v220-roadtrip` remains at `main`.** v2.2.2 is published on `release/v2.2.2`
   without force-pushing or rewriting an existing branch.
