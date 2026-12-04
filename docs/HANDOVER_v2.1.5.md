# MusicVault v2.1.5 — practical organisation and manual classification

**Base:** `freebuff/v214-routing-ux` @ `45c107b40710633c6786acfe7a3dd515ffef436b` (v2.1.4).
**Branch:** `freebuff/v215-practical-organisation`.
**Schema:** unchanged at **3**. **Acoustic analyzer:** unchanged at **2.0.7** — no DSP change.
**Version:** 2.1.5 (`musicvault/__init__.py`, `setup.py`, `install.sh`).
**Migration / reinstall:** none. No table or column changed; the editable install keeps working.

Every fixture in this document and in the tests is a **synthetic reconstruction** of the supplied
diagnostics. It is not production output, it is not an accuracy measurement, and no provider was
contacted, no audio downloaded, no Sheet/Drive cell or object written, and no production DB read.

---

## 1. Priority status

| Priority | Scope | Status |
|---|---|---|
| P0 | Genre resolution, identity/edition hints, honest explanations | **PASS (offline policy + fixtures)**; real-device evidence **NOT RUN** |
| P1 | Safe Sheet reconciliation and additive column setup | **PASS (preview/apply logic, offline)**; live setup **NOT RUN** (not authorized) |
| P2 | Unified manual parent + subgenre locks and safe relocation preview | **PASS (offline)**; live lock apply and folder relocation **NOT RUN** |
| P3 | Menu/usability/readiness | **PASS (read-only menu + CLI)**; rendering not interactively exercised |
| P5 | Tests and handover | **PASS** for what can run; limits in §8 |

P0/P1/P2 are functional safety work: they fail closed, never write from a preview, and never
authorize a move. P1/P2 apply paths are implemented but **were not executed against the owner's
spreadsheet**. No publication, push, merge, tag or live apply was performed.

---

## 2. P0 — parent genre, identity and explanations

### 2.1 A provisional value is no longer an accepted parent

`build_track_proposal` previously fell back to `classify_track_genres()` when no recording-specific
parent resolved. That function can return an embedded/artist hint (for example an embedded
`Hardcore` tag), so a **LOW provisional value** could reach `evaluate_hdrr_subgenre_policy` and be
treated as an accepted parent. This is the reported Dr. Rude inconsistency: `genre_resolution` said
`no_recording_specific_genre`, the accepted parent was blank, yet HDRR policy called Hardcore
accepted.

Fix:

* `parent_trusted` is true only when recording-specific evidence resolved a parent, or an explicit
  artist/track rule or user lock supplied one.
* `accepted_parent` is blank unless trusted; `accepted_parent_trusted` is exported.
* HDRR policy receives `parent_trusted`; when false it cannot select a subgenre and explains that
  the provisional value is not recording evidence.
* The provisional value is still visible as the proposal/hint and in `field_evidence`, with LOW
  confidence and the existing routing gates.

### 2.2 Labelled parent hints (`musicvault/core/genre_hints.py`)

New read-only `build_parent_hints()`, exported in every decision record as `parent_hints`:

* counts **independent source families**, not labels or rows; two Discogs rows are one family;
* treats a broad release label next to a specific one from the **same** family as a compatible
  umbrella (`Hardcore` beside `Happy Hardcore`) instead of an artificial conflict — the configured
  taxonomy and the owner's separate Hardcore/Happy Hardcore folders are unchanged;
* keeps a genuinely independent second family naming the broad parent as a real conflict;
* exposes `edition_hints` for a same-work catalogue entry whose duration differs only within the
  documented tolerance (`max(2 s, 2%)`), always labelled `borrows_bpm_or_key: false`;
* lists unselected HDRR suggestions (`hdrr_suggestions`) with raw label, canonical subgenre/parent,
  provenance, identity provenance and source URL;
* always sets `move_authorized: false`. A suggestion never raises a field confidence.

`validation.evaluate_track` now also exports `accepted_parent`, `accepted_parent_trusted` and
`parent_hints`, so preview, diagnose, coverage and exports describe the same object.

### 2.3 Reconstructed regression cases

| Case | Expected and asserted |
|---|---|
| Dr. Rude — Drop That Low | no recording parent; embedded Hardcore is not accepted; HDRR shows Rawstyle → Hardstyle unselected; policy reason names the provisional value |
| Dr. Rude edition conflict | 216.83 s vs 271 s is **not** within tolerance → no edition hint |
| small rounding (90 s vs 92 s) | edition hint only; BPM/key are not borrowed |
| Alaguan — Come Set Me Free | Discogs Happy Hardcore + Hardcore is one family; Happy Hardcore is suggested with Hardcore explained as compatible, no lexical choice |
| Captain Curtis & Technikore — Ignite the Sky | an independent SonoVault Hardcore family is a genuine conflict; no acceptance |
| Third Party — Higher | Electro House + Progressive House are one House family; bare Electro stays a separate parent; unresolved conflict, no lexical tie-break |
| Da Tweekaz — Escape | positive control preserved: Hardstyle resolved, HDRR Euphoric MEDIUM |
| Darren Styles, Dougal & Jacob Wellfair — Home | parent-only Happy Hardcore preserved with no subgenre |
| resolved parent structural check | a `resolved` parent always has accepted evidence with `contributed_parent: true` |

Radio/extended editions: a genre hint is only shown when the artist/base-title identity is the same,
the edition tokens are compatible, and the durations are within tolerance. Duration is never used
alone to transfer BPM/key or to authorize identity.

---

## 3. P1 — Sheet reconciliation and additive setup

### 3.1 Exact ID-set reconciliation (existing command, documented)

`musicvault reconcile-id-sets` already compares the **unique exact Drive file-ID sets** and reports
both directions, duplicate physical rows, rows without an ID, excluded/quarantined/stale records,
scope splits and the net difference. A count gap such as 27 is reported as a net difference, never
as an expected number of rows to add. The command is read-only; it never inserts, deletes or fixes a
row. IDs are local-only in the detailed report.

### 3.2 `musicvault sheet-setup` (`musicvault/core/sheet_setup.py`)

Preview by default; **no write happens while planning**.

* Reads the **real numeric** Tracks `sheetId` from spreadsheet metadata. Missing Tracks, a
  non-integer or a placeholder is a hold; the CLI never emits a `sheetId=0` template.
* Locates all eight owned headers by exact normalized text: `User Genre`, `Suggested Genre`,
  `Genre Source`, `Genre Sync State`, `User Subgenre`, `Suggested Subgenre`, `Subgenre Source`,
  `Subgenre Sync State`.
* Appends only missing headers after the **last occupied header column** — never into an arbitrary
  gap, never over an existing column, formula, validation or formatting.
* Holds on duplicate/ambiguous owned headers, overlapping owned columns, data below a proposed
  header, a missing spreadsheet id or a missing numeric sheet id.
* Reports exact A1 ranges, prior state, new state, required grid expansion (`appendDimension`),
  counts, expected fingerprint and rollback values.
* Apply requires the exact fingerprint, `SHEET_SETUP_APPLY_ENABLED=true`, `DRY_RUN=false` and a
  journal. It re-reads the header row and every target cell, rejects a stale preview or a
  non-empty target, expands the grid only when required, writes only the missing header cells,
  verifies the read-back and journals every action.
* A second apply is an idempotent no-op.

The legacy machine `Genre`/`Subgenre` and existing suggested columns are never treated as user
intent. User columns remain user-owned; a future suggestion sync must be separately previewed and
may write only the engine-owned suggestion/status/source columns.

**Live setup NOT RUN.** No Sheet was mutated in this pass.

---

## 4. P2 — unified manual parent + subgenre classification

`musicvault manual-classify` (`musicvault/core/manual_classify.py`) extends the v2.1.4 subgenre
sync; it does not create a competing pipeline. `subgenre-sync` remains backward compatible.

Preview semantics:

* blank `User Genre` and `User Subgenre` → no intent change; a blank cell is **not** an unlock;
* the legacy machine cells are ignored as intent;
* a parent and/or subgenre is resolved against the reviewed taxonomy; unknown values are holds;
* an explicit parent + subgenre in one row is validated atomically;
* a parent change that would contradict the accepted or an existing locked subgenre is a hold; the
  same row may supply a compatible subgenre as an explicit coordinated correction;
* a subgenre without an accepted/explicit parent is `parent_missing`; a parent mismatch is held;
* duplicate Drive IDs, missing IDs and out-of-scope/quarantined/stale records are holds;
* each change shows a read-only destination preview: `Vault/<Parent>/` for parent-only and
  `Vault/<Parent>/<Subgenre>/` for a compatible pair. `authorizes_move` is always false.

Apply: exact preview hash, `SUBGENRE_SYNC_APPLY_ENABLED=true` (or the dedicated
`MANUAL_CLASSIFY_APPLY_ENABLED=true`), `DRY_RUN=false`, and a journal. It persists only
`USER_LOCKED` `field_decisions` rows for `genre`/`subgenre` in **one transaction**, with
`user_confirmed_sheet_genre` / `user_confirmed_sheet_subgenre` reasons, before/after state and
identity/version binding in the journal. It refuses the whole apply if a parent change would orphan a
locked subgenre. It never writes a Sheet cell, creates a folder or moves a file.

### Workflow phases (separate approvals)

1. `sheet-setup` preview → explicitly approved setup.
2. Owner edits `User Genre` / `User Subgenre`.
3. `manual-classify` preview (read-only).
4. `manual-classify --apply` with the exact hash (local locks only).
5. Fresh `validate` / `move-plan` (a lock never moves a file).
6. Separately approved `move-execute`.
7. Optional machine-owned suggestion/status sync, independently gated.

---

## 5. P3 — menu and usability

The interactive menu keeps all existing options and adds read-only entries:

* `G` — preview manual Genre + Subgenre classification;
* `I` — reconcile local vs Tracks Drive IDs;
* `T` — preview safe Tracks column setup.

The header reports whether the instance is preview-only or write-gated and states that no apply
happens on menu launch. Existing headless commands and flags are unchanged.

---

## 6. CLI reference (verified `--help` locally)

```bash
musicvault --version                                  # 2.1.5
musicvault sheet-setup                                # read-only preview
musicvault sheet-setup --apply --approval-hash <fingerprint> --journal setup.jsonl
musicvault manual-classify                            # read-only preview
musicvault manual-classify --apply --approval-hash <preview_hash> --journal locks.jsonl
musicvault subgenre-sync                              # unchanged v2.1.4 route
musicvault reconcile-id-sets --sample-limit 50
musicvault validate --scope library --dry-run --export-json validate.json
musicvault move-plan --max-items 10 --export-json move_plan.json
```

All previews are read-only. Applying a setup or lock still requires the deployment gates above; a
move still requires a freshly built plan and its own approval.

---

## 7. Changed files

| File | Change |
|---|---|
| `musicvault/core/genre_hints.py` | **new** independent-family parent hints, umbrella labels, edition tolerance, unselected HDRR suggestions |
| `musicvault/core/rules.py` | trusted-parent gate, HDRR `parent_trusted`, `parent_hints`/`accepted_parent` in the proposal, duration in query metadata |
| `musicvault/core/validation.py` | exports `accepted_parent`, `accepted_parent_trusted`, `parent_hints` |
| `musicvault/core/sheet_setup.py` | **new** real sheetId resolution, safe additive header plan, gated idempotent apply |
| `musicvault/core/manual_classify.py` | **new** atomic parent+subgenre preview/apply, locks, routing preview |
| `musicvault/cli/commands.py` | `run_manual_classify`, `run_sheet_setup`, metadata helper, real sheetId in dropdown template |
| `musicvault/__main__.py` | `manual-classify`, `sheet-setup` parsers/dispatch; version |
| `musicvault/cli/menu.py` | read-only `G`, `I`, `T` entries and honest write-gate header |
| `musicvault/__init__.py`, `setup.py`, `install.sh` | version 2.1.5 |
| `.env.example` | `MANUAL_CLASSIFY_APPLY_ENABLED`, `SHEET_SETUP_APPLY_ENABLED` |
| `tests/test_v215_parent_hints.py` | P0 regressions and positive controls |
| `tests/test_v215_sheet_setup.py` | P1 sheet identity, headers, holds, gates, idempotence |
| `tests/test_v215_manual_classify.py` | P2 atomic pair, holds, locks, journal, idempotence |
| `tests/test_stage1_installer.py` | version assertion 2.1.5 (legitimate version change) |
| `docs/HANDOVER_v2.1.5.md`, `docs/WORKFLOW_v2.1.5.md`, `CHANGELOG.md` | handover, workflow, changelog |

---

## 8. Verification — PASS / FAIL / BLOCKED / NOT RUN

### PASS (offline, fixture/mock only)

* Branch created from the exact v2.1.4 commit; clean tree.
* Full suite: **518 passed, 0 failed, 0 skipped** with a capability-validated ffmpeg
  (`FFMPEG_BINARY` from the `imageio-ffmpeg` wheel). Baseline v2.1.4 was 476 passed; +42 new tests.
* P0: provisional parent is not accepted; HDRR cannot select without a trusted parent; edition
  tolerance and non-transfer of BPM/key; umbrella label collapse; independent-family conflict;
  positive controls; resolved-parent evidence check.
* P1: real numeric sheetId; append after last occupied header; partial/reordered headers; duplicate
  header hold; data-below hold; idempotent no-op; wrong hash/switch/dry-run/journal/stale preview
  refusals; only header cells written; read-back verified; rollback record.
* P2: blank = no change; atomic pair; parent-only route; accepted/locked subgenre conflict holds;
  unknown/incompatible/duplicate/missing/out-of-scope holds; both fields persisted in one
  transaction with journal; re-apply keeps one row per field; orphaned lock refused.
* CLI `--help` exits 0 for `sheet-setup`, `manual-classify`, `subgenre-sync`,
  `reconcile-id-sets`; `--version` prints 2.1.5.

### FAIL

None.

### BLOCKED

* Real-device exports (`mv_v214_checks`, `diag_v214.json`) and the production DB are not in this
  workspace. The 2,295-track counts, 26 conflicts, 40-field parity and the Sheet gap cannot be
  reproduced here; do not treat any fixture count as production.
* Live HDRR/Discogs/SonoVault behaviour and quota: not exercised.
* Live spreadsheet metadata/header read: not exercised here.

### NOT RUN (not authorized in this task)

* Any live Sheet setup, dropdown installation or machine status write.
* Any live `manual-classify --apply`, folder creation, relocation or Drive move.
* Publication, push, merge, tag or reinstall.

---

## 9. Bounded on-device test plan (read-only until a separate approval)

Use existing IDs/caches; no full scan, bulk hydration, research or acoustic run.

```bash
cd ~/Music-Organiser-Google-Drive- && source .venv/bin/activate
musicvault --version                       # 2.1.5
musicvault backup --label v215_pre          # verified SQLite backup before the read-only checks

# 1. Integrity and counts before any test
musicvault status --export-json /sdcard/Download/mv_v215_status.json
musicvault preflight --export-json /sdcard/Download/mv_v215_preflight.json

# 2. Read-only Sheet identity/header preview (no write)
musicvault sheet-setup --export-json /sdcard/Download/mv_v215_setup_preview.json

# 3. Read-only ID-set reconciliation (exact IDs; 27 is a net gap, not a row count)
musicvault reconcile-id-sets --sample-limit 50 --export-json /sdcard/Download/mv_v215_idsets.json

# 4. Manual intent preview (blank if the owner has not typed anything)
musicvault manual-classify --export-json /sdcard/Download/mv_v215_manual_preview.json

# 5. Historical sample comparison; keep the existing resolver-parity gate
musicvault resolver-parity --ids-file ids_v213.txt \
  --export-json /sdcard/Download/parity_v215.json

# 6. Review specific tracks without live queries
musicvault diagnose --file-id <ID> --export-json /sdcard/Download/diag_<ID>.json
```

Reference controls (reference values are **not ground truth**): Coone — Dum (155/1A),
Act of Rage — Living Fast (158/11A vs prior 12B), Saving Light (Hixxy Remix; verify the exact
edition, 170/9A vs prior 10B), Da Tweekaz — Escape. Compare only the bounded IDs already stored.

Before a **tiny pilot** (separate explicit approval, never one all-writes command):

1. approve the exact `sheet-setup` fingerprint and apply only the missing headers;
2. have the owner type one or two rows in a test copy or explicitly approved pilot sheet;
3. preview `manual-classify`, review the exact hash and holds, then apply only the locks;
4. run fresh validation and `move-plan`; review eligible/source-only/already-correct/holds
   separately;
5. if and only if separately approved, execute at most the existing 10-item cap and reconcile.

Do not set environment gates on the production instance to bypass a hold.

---

## 10. Decisions made without owner guidance

* Kept the v2.0.7 pilot caps (25 Sheets rows / 10 Drive items) unchanged; no scale-up was attempted.
* Kept `parent_hints` suggestions at LOW/review semantics; no new confidence level and no automatic
  write. A suggested parent never authorizes a move.
* Defined the benign duration tolerance as `max(2 s, 2%)`, used only for edition *hints*, not for
  identity acceptance or BPM/key transfer.
* Modelled `Hardcore` as a broad release-tag umbrella beside `Happy Hardcore` **for explanation
  only**; the taxonomy and user folders are unchanged. `House`/`Electro` is not collapsed.
* Blank user cells mean “no intent change”, not unlock. No unlock command was added; a future
  explicit, previewed unlock can be added separately.
* `manual-classify` honours the existing `SUBGENRE_SYNC_APPLY_ENABLED` switch as well as its own
  `MANUAL_CLASSIFY_APPLY_ENABLED`, so an existing deployment does not need a new gate to work.
* The Sheet setup writes header cells only; data validation installation remains a separately
  previewed batch request (flat `ONE_OF_LIST`, parent compatibility enforced by the engine).

## 11. Known limitations

* Live setup, dropdown installation, lock apply and relocation remain unverified until the bounded
  device plan above is run with separate approvals.
* Google Sheets has no native dependent parent/subgenre dropdown; the flat list assists entry only.
* Parent hints do not resolve a genuine conflict; they explain it. A disputed parent still needs
  recording-specific evidence or an approved rule/user lock.
* `manual-classify` does not write Sheet cells, so a successful apply changes local locks, not the
  visible Sheet; the next preview/validation consumes the locks.
* A suggestion sync that populates engine-owned Sheet status columns is not included; it must be a
  separately gated writer.
* No accuracy claim is made from parity, coverage or these fixtures.
