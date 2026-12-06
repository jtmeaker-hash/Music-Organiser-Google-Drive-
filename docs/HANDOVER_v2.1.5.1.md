# MusicVault v2.1.5.1 — live sheet-setup apply hotfix

**Baseline:** `freebuff/v215-practical-organisation` @ `957812d97a72dc34c518fcaf95d8b8e8b4be8b8c` (v2.1.5, clean tree, ancestry verified).
**Hotfix branch:** `hotfix/v2151-sheet-setup-grid` (branched from the baseline commit; `main` and the published baseline are untouched).
**Version:** **2.1.5.1** (`musicvault/__init__.py`, `setup.py`, `install.sh`, `musicvault/__main__.py`, `SHEET_SETUP_VERSION`).
**Schema:** unchanged at **3**. **Acoustic analyzer:** unchanged at **2.0.7**. **Resolver:** unchanged.
**Migration:** none. **Reinstall:** needed to pick up the new version string (see §6).

No production Sheet/Drive/DB/OAuth access, live apply, provider request, research, scan, relocation,
cache invalidation or migration was performed while implementing this hotfix. All tests use
fake Sheets services and temporary files. No spreadsheet, folder or file identifier appears here or
in the tests.

---

## 1. Root cause (confirmed, not guessed)

`apply_sheet_setup` in `musicvault/core/sheet_setup.py` performed this order on the real 27-column
Tracks grid:

1. read the header row;
2. for **every** pending write, call `service.read_values(spreadsheet_id, "'Tracks'!AB1")` …;
3. only afterwards call `ensure_tab_min_columns(...)` to expand the grid.

`AB` is column index 27 on a grid that had exactly 27 columns (`A:AA`), so the read in step 2 is
outside the grid. The Sheets API rejects it with `HTTP 400: Range (Tracks!AB1) exceeds grid limits.
Max rows: 3100, max columns: 27.` The broad `except Exception` in that loop reported
`target_read_failed`, so the apply stopped before any grid expansion or header write.

This is reproduced in `tests/test_v2151_sheet_setup_hotfix.py::test_regression_27_column_grid_apply_never_reads_the_not_yet_existing_target_cell`
with `GridFakeSheets`, which rejects any read/write outside the current grid and models
`appendDimension` growth plus in-order validation in a `batchUpdate`. Against the unmodified v2.1.5
code that test fails with `refused == "target_read_failed"`; it passes after the fix.

The defect was not the approval fingerprint, the taxonomy, the sheetId, the header plan or the
write gate. Those were correct: 0 holds, 8 missing headers, 27 → 35 columns, AB1:AI1.

## 2. What changed

| File | Change |
|---|---|
| `musicvault/core/sheet_setup.py` | grid-aware preconditions; reads bounded to the live grid; values/formulas checked only for in-grid target columns; one ordered atomic `batchUpdate` (`appendDimension` + `updateCells`); completed/partial/refused/unknown outcomes; dimension/header read-back at exact columns; intended+observed journal; dropdown preview and blocker |
| `musicvault/services/sheets.py` | `read_values(..., value_render_option=...)` so a formula hidden by its rendered blank is visible; `batch_update()` with **no** transport retry (a retried `appendDimension` could double-expand) |
| `musicvault/cli/commands.py` | preview shows new-column vs blank in-grid targets, the one-operation apply plan, the no-lock note and the exact not-installed dropdown ranges; apply output distinguishes refused from partial/unknown and prints read-back |
| `musicvault/__main__.py` | `sheet-setup` help states grid-aware, atomic, header-only behaviour |
| `musicvault/__init__.py`, `setup.py`, `install.sh` | version `2.1.5.1`; installer banners no longer report 2.1.3/2.1.5 |
| `.env.example` | apply is header-only; dropdown validation is not installed |
| `tests/test_v215_sheet_setup.py` | existing fake made grid-consistent and extended with `batch_update`; assertions strengthened for the single-operation path |
| `tests/test_v2151_sheet_setup_hotfix.py` | **new** grid-aware fake and 25 regressions |
| `tests/test_stage1_installer.py` | version assertion `2.1.5.1` |
| `CHANGELOG.md`, `docs/WORKFLOW_v2.1.5.md` | hotfix notes |
| `docs/HANDOVER_v2.1.5.1.md` | this record |

## 3. Apply preconditions (all re-read immediately before the write)

1. Exact preview fingerprint; preview holds; enable switch + `DRY_RUN=false`; journal path; real
   numeric Tracks `sheetId`.
2. Live spreadsheet metadata: Tracks still exists, same numeric `sheetId`, usable `rowCount` /
   `columnCount`.
3. Header row read **only** as `'Tracks'!A1:<last grid column>1`; trimmed trailing blanks compared
   exactly with the preview snapshot. Any header change (including a new duplicate) is
   `stale_preview`.
4. Re-derived missing-header plan must match the approved writes; required expansion must match the
   approved `columns_to_append` (an externally expanded grid is therefore stale).
5. Every target that is **already in the grid** has its whole column (rows 2..`rowCount`) read with
   `valueRenderOption=FORMULA`; any value or formula refuses with `target_not_empty`.
   Targets **beyond the grid** are not read at all — they do not exist yet and are created by the
   expansion in the same transaction. A genuine read failure is reported, never treated as blank.
6. No data validation is read or written. Header-only writes cannot replace another validation
   rule; the apply never sends `setDataValidation`.

## 4. Write, outcomes and read-back

One `spreadsheets.batchUpdate`, ordered:

1. `appendDimension` (`COLUMNS`, only the missing count) when needed;
2. one `updateCells` for `AB1:AI1` (actual columns from header lookup), `fields=userEnteredValue`,
   literal `stringValue` headers.

Google documents that batch subrequests run in order, later ones may depend on earlier ones, and the
batch is atomic — an invalid request means none is applied. The service uses **no automatic
transport retry**. A concurrent edit between the precondition reads and the batch is not locked out;
read-back reports a resulting mismatch as `partial`, and an external change requires a fresh
preview/approval (documented in `plan["safety"]["residual_race"]`).

| Outcome | `applied` | CLI exit | Meaning |
|---|---|---|---|
| `already_set_up` | true | 0 | previewed plan is a no-op; nothing written |
| `completed` | true | 0 | batch accepted and read-back matches grid size + exact header positions |
| `partial` | **false** | **1** | batch accepted, read-back differs (concurrent edit) — do not report success |
| `refused` | false | 1 | rejected before/at the batch; write gate, stale state, holds, HTTP 400/403/5xx |
| `unknown` | false | 1 | transport/read-back failure with ambiguous state — inspect before retrying |

The journal (JSONL, UTF-8, fsync per line) records `batch_intended` (approved fingerprint, sheet id,
headers, target states, grid before, expansion), then `batch_failed` or `readback` (verified,
observed grid, missing headers, prior-headers-unchanged). It never records the spreadsheet or Drive
identifiers. `--export-json` carries the same intended/observed record.

A second preview after a completed apply reports 8/8 headers, no missing headers, no holds, no
writes, and a repeat apply is a no-op with zero `batchUpdate` calls.

## 5. Dropdown installation — verified, and a separate blocker

v2.1.5 did **not** install dropdowns. Its help said header-only, and `apply_sheet_setup` never sent
a validation request; `build_data_validation_request()` existed only as an unused template. This
hotfix does **not** start that feature. Instead:

* `plan["validation_preview"]` now derives the exact targets from header lookup (not hardcoded):
  `User Genre` `AB2:AB`, `User Subgenre` `AF2:AF` on the real 27-column layout, with the canonical
  `SUBGENRE_PARENT` parent/subgenre sets, `ONE_OF_LIST`, `strict=true`, `showCustomUi=true`;
* `installed_by_apply: false` and `DROPDOWN_BLOCKER` say plainly that `--apply` does not install
  them, so approval cannot silently cover them;
* the CLI prints `Dropdowns (NOT installed): User Genre AB2:AB, User Subgenre AF2:AF`;
* tests assert apply sends no `setDataValidation` and that the preview ranges are derived from the
  resolved columns.

Installing them needs its own previewed/approved change (including a decision about replacing an
existing validation on those two columns), and is **not** part of 2.1.5.1.

## 6. Version, commit and install implications

* Version **2.1.5.1** is a patch hotfix on top of v2.1.5; no schema, analyzer, resolver or
  dependency change. `musicvault --version` and `status` will show 2.1.5.1.
* `SHEET_SETUP_VERSION` changed to `v2.1.5.1`, so **every v2.1.5 fingerprint is invalid**. The old
  `--approval-hash` is rejected with `approval_hash_mismatch`; a fresh preview and a new, separately
  approved fingerprint are required.
* The editable install must be refreshed to report the new version
  (`./install.sh --system-editable`, or `python3 -m pip install --no-deps --no-build-isolation
  --break-system-packages -e .`). The code itself is imported from the checkout.
* The local `setup_applied.json` and previous journals from the failed live attempt are untouched;
  they can be inspected locally with private identifiers redacted.

## 7. Test evidence

* Baseline before the change: **518 passed, 0 failed, 0 skipped** (`pytest -q`).
* After the change: **547 passed, 0 failed, 0 skipped** — 518 baseline + 29 new hotfix cases
  (function cases plus parametrised write-gate and exit-status cases).
* No test was skipped, weakened, deleted or marked xfail. The one fixture correction is documented:
  an old fake paired 30 headers with a 28-column grid (a state the real API cannot return); that
  case now uses a consistent 30-column grid so the new bounded live read matches the preview.

New coverage: bounded narrow-grid preview, 27-column expansion, already-expanded grid, partially installed/reordered headers,
in-grid blank header with data and with a formula below, duplicate headers, unavailable sheetId,
stale fingerprint, externally expanded grid, changed header, genuine metadata/header/batch HTTP
errors, ambiguous transport failure, read-back mismatch, read-back at a wrong column,
read-back failure, idempotence and repeat preview, write gates, journal requirement, single
ordered batch request, dropdown preview/blocker and CLI exit statuses.

## 8. Commands for later, separately authorised work

Publication (only with separate approval):

```bash
cd ~/Music-Organiser-Google-Drive-
git fetch origin
git log --oneline -1 hotfix/v2151-sheet-setup-grid     # expect the hotfix commit
git push -u origin hotfix/v2151-sheet-setup-grid        # only when approved
```

Safe update on the device (no automatic retry of any live write):

```bash
cd ~/Music-Organiser-Google-Drive-
git fetch origin && git checkout hotfix/v2151-sheet-setup-grid
./install.sh --system-editable
musicvault --version                     # 2.1.5.1
musicvault status
musicvault backup --label pre_v2151_sheet_hotfix
```

Fresh read-only setup preview (this changes the fingerprint; approve only this new one):

```bash
musicvault sheet-setup --export-json setup_preview_v2151.json
# review: numeric sheetId, 0 holds, AB1:AI1, 27 -> 35 columns,
#         "1 atomic batchUpdate (appendDimension -> updateCells)",
#         "Dropdowns (NOT installed)"
```

Separate approval and journalled bounded apply (writes only the 8 missing header cells; no data,
formula, format or validation writes; grid grown only by the needed 8 columns):

```bash
SHEET_SETUP_APPLY_ENABLED=true DRY_RUN=false \
  musicvault sheet-setup --apply \
  --approval-hash <new fingerprint from setup_preview_v2151.json> \
  --journal setup_$(date -u +%Y%m%dT%H%M%SZ).jsonl \
  --export-json setup_applied.json
echo "exit=$?"      # 0 only when applied AND verified; 1 for refused/partial/unknown
```

Read-back verification (read-only; no writes):

```bash
musicvault sheet-setup --export-json setup_verified.json
# expect: Headers already present 8 / 8, no missing headers, Holds 0,
#         no grid change, applying is a no-op
```

If the apply returns `partial` or `unknown`, do **not** re-run it blindly: keep the journal, inspect
`setup_applied.json` and re-run the read-only preview before deciding.

## 9. Known limitations / remaining blockers

* **Dropdown installation is not implemented** (see §5). The header cells exist and the exact
  `ONE_OF_LIST` preview is ready, but `User Genre` / `User Subgenre` cells will not show dropdowns
  until a separately approved validation step is built.
* **No concurrent-edit lock.** The precondition reads and the atomic write are not a lock; a
  collaborator edit in between can cause a `partial` read-back. Re-preview and re-approve.
* **The 27 DB-only source IDs are out of scope** and were not repaired here.
* **Real live acceptance remains NOT RUN** until separately authorized. Every claim above is
  offline: fake Sheets API and temporary journals only.
