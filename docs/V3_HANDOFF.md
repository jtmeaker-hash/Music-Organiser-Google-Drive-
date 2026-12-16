# MusicVault v3.0.0 — Final Candidate Handoff

Status: **CANDIDATE READY; PRODUCTION CUTOVER = HOLD (owner gate not exercised)**
Date: 2026-12-16

No production DB, legacy Sheet, Drive file, or legacy config was modified. No physical file was moved.
The live Sheet V2 is a separate, new staging spreadsheet only. `cutover-preflight` is PASS, but the
cutover switch itself was **not executed**.

## Baseline and branch

- Legacy baseline: `origin/candidate/v2210-serper-pilot-readiness` = `87e744f31887e02e229b0a180712ab19c259beec`
- Candidate worktree: `.v3-candidate` (isolated worktree; active legacy checkout untouched)
- Candidate branch: `candidate/v300-clean-foundation`
- Code/tests commit: `fcc228ab60bafe3a154fca4055a0cbefa96782d5` (this handoff file is the next commit on the same branch; no push was made)
- Retired legacy runtime/tests archive: `.v3-artifacts/legacy_v2_archive/` (private, outside the candidate tree)
- Package version: `3.0.0` (`musicvault --version` = `musicvault 3.0.0`)

## Live identifiers (authorised staging only)

- Legacy Sheet (never written by V3): `1Dl1UR35uyEC0g7lHKYL1gEbxu7LV2I1t6mHw2QSWUPE`
- Legacy Source folder: `1m5jXhGCESHVcwXbAgAcbuuAPVI0Dt7j_`
- Vault folder: `1qqzURCAV4CYCs1xmYHQv0nZXhmfLCxmi`
- New staging Sheet V2 title: `Music Vault - Master Library V2`
- New staging Sheet V2 ID: `1JmcicILgWOTl0JdU6EM5kDWiLwEW3YA-QyPg2mRnFGM`
- New staging Sheet V2 URL: https://docs.google.com/spreadsheets/d/1JmcicILgWOTl0JdU6EM5kDWiLwEW3YA-QyPg2mRnFGM/edit
- Created in My Drive root (no parent folder was supplied); distinct from legacy Sheet ID.

## Final artifacts (private, outside Git)

Artifact root: `/root/Music-Organiser-Google-Drive-/.v3-artifacts/v3_candidate/`

- Final V3 DB: `musicvault_v3.db`
  - SHA-256: `5d91a6fba370cbc4f33c8bf29e14eb9577e3453c6028b9145b0f6d37b462f063`
  - Size: 46,264,320 bytes; schema `musicvault_v3_clean_foundation` (300); integrity `ok`; FK issues 0
- Independent second migration run: `musicvault_v3_run_final2.db`
  - Deterministic compare: `equal=true`, `diffs=0`, digest `1607c1894f3d3150a241cb34cd739aa65a3fe0d802c89d8394703643060d2ba6`
- Candidate backup: `backups/musicvault_v3.final_candidate_20261216T134727_978656Z.sqlite`
  - Backup SHA-256: `ed34d4a706ef3a2b6ab056d24fb4c5d649589d5000079a37f0051d483b67b689` (matches backup manifest; integrity `ok`)
- Migration snapshot input: `legacy_snapshot_migration_input.sqlite`
  - SHA-256: `63afd899ec923e6649a46f1c6631892046387c49fe650ff8b5e090dad1e4c5bf` (unchanged from baseline snapshot)
- Final reports: `/root/storage/downloads/MusicVault/3.0.0/final_v300_20261216/`
  - `field_coverage.json/.csv`, `dashboard.json`, `migration_summary.json`, `reference_benchmarks.json`, `taxonomy_review.json`, `schema_map.json`, `conflicts.csv`, `migration_ledger.csv`
- Local Sheet V2 staging workbook: `MusicVault_Master_Library_V2_staging_final.xlsx` (built and validated: `ok=true`)
- Evidence JSON: `migrate_final_validate.json`, `migrate_final_compare.json`, `resolve_final.json`, `resolve_final_second.json`, `plan_org_final.json`, `sheet_stage_final.json`, `backup_final.json`, `cutover_preflight_final.json`, `legacy_audit.json`, `legacy_sheet_readonly.json`, `drive_inventory_readonly.json`, `live_sheet_verification.json`, `local_launch_smoke.json`, `menu_smoke.txt`, `final_manifest.json`
- Test log: `.v3-artifacts/pytest_final.log` = `15 passed, 1 warning` (Starlette httpx deprecation warning only; no skips/xfails)

## Phase status

| Phase | Status | Evidence |
|---|---|---|
| 0. Safety/base isolation | PASS | Isolated worktree/branch; baseline `87e744f...`; legacy runtime/tests archived; no legacy writes; production config untouched |
| 1. Independent legacy audit | PASS | Read-only captures: DB 2365 files, legacy Sheet 2295 rows, Drive inventory 2369 files / 83 folders; DB-only 0; Sheet-only 0; inventory-only 4; signal-only 872 candidate rows + 1154 acoustic analysis rows quarantined in ledger/archive |
| 2. Fresh V3 DB + migration | PASS | Final DB built from snapshot; validation `ok=true`, all source rows accounted, excluded signal-analysis rows 2176, ledger 11636; resumable/idempotent; compare equal 0 diffs; no acoustic table/column |
| 3. Non-acoustic resolver + taxonomy | PASS | Owner labels validated; hybrids (`Rawphoric`, `Euphoric Party`, `Euphoric Rawstyle`) held for explicit review/policy; manual lock precedence/conflict tests; half/double and embedded quantization tests; resolver reruns show 0 changes |
| 4. Sheet V2 staging + sync | PASS (candidate) | New Sheet created/read back: title exact, 2365 rows, 9 tabs, frozen header, 7 protected ranges, basic filter, hidden ID/helper columns, native validations, typed integer BPM, no formula injection; local XLSX validated; fake-transport CAS/lock/conflict/flush tests pass. Live Sheet was staged before the final resolver hotfix; metadata decisions are identical, but final DB has a clean `sync_state` and newer plan `projected_route`/revision values; re-sync the staging Sheet before cutover |
| 5. Organisation planner/executor | PASS (simulated); HOLD (live moves) | Plan digest `9277b42377bcfa43f60c5e63a627698ca322c2d93476f2cfd2cf498969c5ecf0`; counts total 2365, planned 644, verified 63, held 1658, folders 37; executor digest binding, folder creation under Vault only, readback, rollback verified in simulated transport; zero physical moves |
| 6. Local app + CLI/menu | PASS (server/API/CLI smoke); UI NOT VISUALLY REVIEWED | `musicvault v3 local --port 8766` served `/` (200, CSP) and `/api/v3/health` (version 3.0.0, schema clean, mutations_enabled=false, refuses_acoustic=true); CLI/menu smoke pass; auth/CSRF/Origin/Host/mutations-off tests pass. No browser is installed in this environment, so visual layout/mobile rendering was not inspected |
| 7. Tests + retired legacy tests | PASS | `15 passed` in 34.20s; no skips/xfails; `docs/RETIRED_TESTS.md` lists all 126 archived legacy test modules and replacement coverage |
| 8. Cutover package | HOLD (owner gate) | `cutover-preflight_final.json` = PASS on all checks; exact cutover command below was NOT executed |

## Final migration/coverage summary

- Source rows accounted: tracks 2365, candidates 5062, field decisions 75, manual locks 0, acoustic analyses 1154; excluded signal-analysis rows 2176.
- Final V3 ledger: 11636 rows.
- V3 evidence: 13638; field decisions: 9460; manual locks: 0; manual rejections: 0; metadata conflicts preserved/open: 711; duplicate links: 74; recordings: 2209.
- Final state counts:
  - BPM: accepted 1164, held 227, missing 974 (49.22%)
  - Key: accepted 1117, verified 26, conflict 12, held 285, missing 925 (48.33%)
  - Genre: accepted 689, verified 79, candidate 700, conflict 214, held 409, missing 274 (32.47%)
  - Subgenre: accepted 345, verified 15, candidate 269, conflict 69, held 43, missing 1624 (15.22%)
- Benchmarks are honest comparisons, not forced values: e.g. Coone "Dum" uses embedded 154/10B vs reference 155/1A; Act of Rage "Living Fast" 158/11A Rawstyle; Saving Light Hixxy 171/12A vs reference 170/9A; Da Tweekaz "Escape" held/missing; "endless days" candidate/held; PEYGAN missing. See `reference_benchmarks.json`.
- Legacy Sheet baseline differences documented in `legacy_audit.json` (shared IDs 2295; Sheet BPM populated 117, key 17, both 16, parent genre 2270, review stars 212; DB vs embedded/Sheet agreements/differences recorded; Sheet-only 0, DB-only 0).

## Exact owner cutover, rollback and canary steps (NOT RUN)

1. Optional pre-cutover delta refresh (read-only on legacy):
   `musicvault v3 snapshot --config-dir <candidate-cfg> --db <candidate-db> --source-db <legacy-db>`
   If legacy changed, rerun migration to a fresh V3 DB, `migrate-validate`, `migrate-compare`, and resolve/plan/reports.
2. Re-sync the staging Sheet V2 from the final clean DB (authorised staging Sheet only):
   `musicvault v3 sheet-create-staging --config-dir <candidate-cfg> --db <candidate-db> --live --confirm-create-sheet`
   Confirm readback `ok=true` and that the ID is not the legacy Sheet ID.
3. Read-only preflight:
   `musicvault v3 cutover-preflight --config-dir <candidate-cfg> --db <candidate-db> --source-db <snapshot-db> --target-sheet-id 1JmcicILgWOTl0JdU6EM5kDWiLwEW3YA-QyPg2mRnFGM`
4. Only after explicit owner approval, switch the isolated V3 config (this does not edit legacy config/DB/Sheet/Drive):
   `musicvault v3 cutover --config-dir <candidate-cfg> --db <candidate-db> --source-db <snapshot-db> --target-sheet-id 1JmcicILgWOTl0JdU6EM5kDWiLwEW3YA-QyPg2mRnFGM --owner-confirm "CUTOVER MUSICVAULT V3"`
5. Rollback of the V3 config switch:
   `musicvault v3 cutover-rollback --config-dir <candidate-cfg> --env-backup <cutover-journal previous-env-backup>`
   (If no env backup exists, the command disables V3 config routing; legacy config/DB/Sheet were never changed by V3.)
6. Canary for any future live organisation (separate owner gate):
   - Plan first; review `plan_org_final.json` / `docs`; simulate with `musicvault v3 execute-organisation --config-dir <cfg> --db <db> --plan-digest <digest> --confirm-execute --owner-move-confirm "EXECUTE ORGANISATION MOVES" --simulate`.
   - For one canary exact ID only: verify current parent/ID on the live transport, create only under Vault, move by exact ID, read back exact ID and parent, keep the rollback manifest, and verify `musicvault v3 rollback-organisation --manifest-id <manifest> --confirm-rollback --simulate` (then live with owner confirmation if needed).
   - Never move by filename/duration; never clear a manual lock automatically; never write to legacy Sheet.

## Limitations and HOLD notes

- Production cutover is HOLD by design; no live Drive moves and no legacy writes were performed.
- Full-library external research was not run (credentials/terms and owner approval are missing for most providers; network providers remain gated). Direct-search workflow is tested offline with exact-version, permission, cache and no-fabrication checks.
- Live Sheet V2 is structurally verified; final DB has clean `sync_state` and final plan routes/revisions, so perform the staging re-sync in step 2 before cutover.
- Local UI was served and API-tested, but not visually reviewed because no browser is available in this environment.
- 711 legacy/open conflicts remain visible for review; no values were fabricated to reduce them.
