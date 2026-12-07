# MusicVault v2.1.7.2 — row-recovery apply reaches the controlled writer

Branch `freebuff/v217-full-library` · Version `2.1.7.2` · Schema **3** · Acoustic analyzer **2.0.7**
· Sheet-setup contract `v2.1.6.1` · Row-recovery contract `v1`
Baseline: published `e2aca2a56941957c7619bee5265095ec182d2a5e` (v2.1.7.1, 792 passing tests).

This is a two-line-class hotfix. No schema change, no new feature, no change to any plan, payload,
digest, approval or journal contract. The row-recovery contract version stays `v1`, so every
fingerprint and every approval digest produced by v2.1.7.1 remains valid — the preview output is
byte-identical; only the *service* the approved append writes through changed.

## 1. What the live run showed

`sheet-row-repair` previewed correctly on the live sheet (2,295 inventory IDs, 2,268 existing Sheet
IDs, 25 valid payloads, 2 batch-limit holds, A/B/N/O mapped to Original Filename / Source Folder /
Drive File URL / Drive File ID). `--apply` then refused:

```
Refusing row recovery: writes require the controlled Sheets service (write_values_raw).
```

That refusal is the executor's guard working exactly as designed. The defect was one layer up.

## 2. Root cause

`run_sheet_row_repair()` resolved `_resolve_sheets_service()`, which returns a read-only
`SheetsService`, and passed that same object to both `build_row_recovery_plan()` (correct) and
`execute_row_recovery_plan()` (wrong). `SheetsService` has no `write_values_raw`, so the guard
correctly refused. `ControlledSheetsService` (which does provide `write_values_raw`) was never
constructed on this path. Previews were always right; only the approved write path was mis-wired.

## 3. The fix

| File | Change |
| --- | --- |
| `musicvault/cli/commands.py` | New `_resolve_controlled_sheets_service()` returning `ControlledSheetsService(creds)`. `run_sheet_row_repair()` gains `controlled_sheets_override` and resolves the writer **inside the `--apply` branch only**, after `--journal`, `--approval-hash` and `DRY_RUN=false` are established. Preview keeps the read-only service. The apply report prints the transport actually used. |
| `musicvault/services/sheets.py` | New `ControlledSheetsService.write_values_raw_once()`: the same RAW range write with exactly one transport attempt. `write_values_raw()` is unchanged for its other callers. |
| `musicvault/core/sheet_row_recovery.py` | The executor prefers `write_values_raw_once()` when present, journals `write_transport` and reports it in `verification`. The `hasattr(sheets, "write_values_raw")` refusal guard is untouched. |
| `musicvault/__init__.py`, `setup.py`, `install.sh`, `tests/test_stage1_installer.py` | version `2.1.7.2` |
| `tests/test_v2172_row_recovery_cli_apply.py` | 5 new CLI-level regressions (see §5) |

Resolution order for the writer, in order: an explicit `controlled_sheets_override`; an injected
`sheets_override` that itself provides `write_values_raw` (how tests and other callers inject a
writer); otherwise a freshly authenticated `ControlledSheetsService`. If none is available the
command raises rather than appending through a read-only client.

## 4. Audit: transport retries vs the one-attempt guarantee

`ControlledSheetsService.write_values_raw()` ends in `.execute(num_retries=3)`, so the Google client
retries a 429/5xx transparently. Meanwhile the executor journals `write_requests: 1` and
`retried: false`. Those two statements could not both be strictly true, which is why the hotfix adds
a genuinely single-attempt method rather than inheriting the retrying one.

* `values.update` on a fixed A1 range is an overwrite, so a transport retry would not have duplicated
  rows — the `num_retries=3` path was not a data-corruption risk, it was an inaccurate claim.
* `write_values_raw_once()` issues `.execute()` with no retry arguments: exactly one request. The
  executor prefers it, so `write_transport=single_attempt` in the journal and the apply report is a
  fact. When a caller supplies an older writer that only has `write_values_raw`, the report says
  `write_transport=service_default` instead of pretending.
* Ambiguous outcomes are still classified from the read-back, never retried: `unknown_needs_reconcile`
  remains terminal for that plan.

## 5. Verification (offline, synthetic)

`tests/test_v2172_row_recovery_cli_apply.py` drives `run_sheet_row_repair` itself with the *default*
service resolution — `GoogleAuthManager`, `SheetsService` and `ControlledSheetsService` are patched
at the command module and no override is injected — so it fails on the v2.1.7.1 wiring:

1. **Preview → apply, end to end.** Preview constructs only the read-only double (which has no
   `write_values_raw` attribute at all) and writes nothing. The approved apply constructs the
   controlled double, calls the single-attempt transport once, never the retrying one, appends
   exactly one row per exact ID (`'Tracks'!A2:O3`), and returns `status=applied`,
   `counts.appended=2`, `verification.verified`, `write_requests=1`, `retried=False`,
   `write_transport=single_attempt`, `header_unchanged=True`, plus a durable journal at
   `write_transport=single_attempt`.
2. **The guard is intact.** `execute_row_recovery_plan` given the read-only double still raises
   `Refusing row recovery: writes require the controlled Sheets service (write_values_raw)` and
   writes nothing.
3. **DRY_RUN cannot write.** `--apply` with `DRY_RUN=true` refuses before a writer is resolved: no
   controlled client is constructed, no write, no journal.
4. **Contract violations cannot write.** Missing `--journal`, missing `--approval-hash`, one ID
   short, an unknown extra ID and a wrong digest each raise and leave zero writes.
5. **Transport pinning.** A fake client records the execute kwargs: `write_values_raw` →
   `num_retries=3`, `write_values_raw_once` → no retry argument.

Full regression gate: the complete suite, `compileall`, every subcommand `--help`, the installer
dry-run and the contract constants are run before the commit; the counts are recorded in the commit
message and in `docs/WORKFLOW_v2.1.7.md`.

## 6. What is *not* changed

* No live scan, download, provider call, Sheet write, Drive move or production database change was
  performed while developing this hotfix; all tests are offline and synthetic.
* Previews, plans, payloads, digests, caps (25 default / 50 hard), exact-ID approvals, batch-limit
  holds, journaling, bounded read-back, reconciliation of unknown outcomes, manual locks and the
  HDRR/optional-subgenre behaviour are untouched.
* `write_values_raw()` keeps its retries for suggestion sync, tracks writes and rollback restores.
* `main` is untouched; the feature branch remains the only target.

## 7. Device runbook after installing 2.1.7.2

```bash
musicvault --version                  # musicvault 2.1.7.2
musicvault sheet-row-repair --scope all --export-json ~/srr_preview.json
# read the digest, the payload columns and the holds
musicvault sheet-row-repair --scope all \
  --apply --approval-hash <digest-from-that-preview> \
  --approve-file-id <ID> --approve-file-id <ID> ... \
  --journal ~/srr_journal.json --export-json ~/srr_apply.json
```

The apply block now prints `Write transport: single_attempt (no client retries)`. Expect a maximum
of 25 rows per plan; the remaining IDs appear in the next fresh preview with a new digest. If the
report is `unknown_needs_reconcile`, inspect the sheet before anything else — do not re-apply.

## 8. Review points

1. The writer is resolved *only* under `--apply`, after journal/hash/dry-run checks — verify no
   preview path can reach it.
2. The executor's refusal guard is unchanged; the hotfix supplies a writer instead of relaxing it.
3. `write_transport` is reported honestly for both service shapes.
4. The new tests use the real command handler and the real default resolution, not an injected
   write-capable fake.
