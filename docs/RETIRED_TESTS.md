# Retired Legacy V2 Tests (MusicVault v3.0.0)

The legacy V2 runtime and its test suite were retired for the clean V3 foundation.
The legacy runtime included acoustic analysis modules, so the complete V2 runtime and its
tests were moved to the private external archive instead of keeping acoustic-coupled code in
the V3 package. No legacy test is skipped or xfailed: the modules were removed from the active
test tree and archived with this manifest.

- Active V3 test suite: `tests/` (V3-only; no skips/xfails) — 24 tests across 4 files on branch
  `candidate/v300-operational-validation` (latest: 24 passed, 1 warning; see `docs/SAFETY_PARITY_V3.md`).
- Detailed per-module safety parity matrix (126 retired modules mapped to specific retained/new tests or
  explicit retirement rationale): `docs/SAFETY_PARITY_V3.md` and artifact
  `safety_parity_matrix_r01.csv` / `.json`.
- Archived legacy test modules: `126` under `.v3-artifacts/legacy_v2_archive/tests/`
- Additional archived support files: none.
- Reason for all entries: legacy V2 runtime modules (`musicvault/core`, `musicvault/cli`,
  `musicvault/local_app`, `musicvault/providers`, `musicvault/services`) were removed from the
  active package because they contain the retired acoustic subsystem and coupled V2 assumptions.
- Replacement coverage in the active V3 suite: migration/DB safety and accounting, non-acoustic
  resolver and manual-lock precedence, owner taxonomy, Sheet V2 staging/native setup/CAS sync,
  organisation plan/executor digest and rollback, Local API auth/CSRF/Origin/Host and mutation
  gates, backup/restore/jobs/exports, CLI help/menu and no-acoustic-command checks.

## Archived test modules

| # | Archived legacy test module | Disposition | Replacement coverage |
|---|---|---|---|
| 1 | `test_benchmark_10.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 2 | `test_db_persistence.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 3 | `test_decision_engine.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 4 | `test_genre_classifier.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 5 | `test_hdrr_and_artist_rules.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 6 | `test_local_app_v010.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 7 | `test_local_app_v011.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 8 | `test_local_app_v020.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 9 | `test_local_app_v030_move_review.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 10 | `test_matcher.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 11 | `test_review_hardening.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 12 | `test_routing_engine.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 13 | `test_stage0_safety.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 14 | `test_stage1_installer.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 15 | `test_stage2_db_migration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 16 | `test_stage3_hydration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 17 | `test_stage4_research.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 18 | `test_stage5_preview_and_benchmarks.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 19 | `test_stage6_cli_ui_e2e.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 20 | `test_v202_research_hotfix.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 21 | `test_v203_coverage.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 22 | `test_v203_inventory.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 23 | `test_v203_migration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 24 | `test_v203_process.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 25 | `test_v203_provider_policy.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 26 | `test_v203_remediation.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 27 | `test_v204_spreadsheet_intelligence.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 28 | `test_v205_evidence_and_replay.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 29 | `test_v2064_acoustic_key_and_tempo.py` | Retired (acoustic or signal measurement dependent) | V3 non-acoustic resolver/manual tests |
| 30 | `test_v2064_genre_routing_reconciliation.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 31 | `test_v2064_provider_pacing.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 32 | `test_v2064_verification_routing_reporting.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 33 | `test_v206_acoustic_licensing_and_orchestration.py` | Retired (acoustic or signal measurement dependent) | V3 non-acoustic resolver/manual tests |
| 34 | `test_v2071_integration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 35 | `test_v207_acoustic_and_stale_evidence.py` | Retired (acoustic or signal measurement dependent) | V3 non-acoustic resolver/manual tests |
| 36 | `test_v207_apply_lifecycle.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 37 | `test_v207_cli_wiring.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 38 | `test_v207_drive_moves.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 39 | `test_v207_preflight_and_reconcile.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 40 | `test_v207_sheets_pilot.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 41 | `test_v208_research_progress.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 42 | `test_v209_full_library_validation.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 43 | `test_v210_targeted_recovery.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 44 | `test_v211_completion.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 45 | `test_v212_acoustic_executor.py` | Retired (acoustic or signal measurement dependent) | V3 non-acoustic resolver/manual tests |
| 46 | `test_v213_metadata_quality.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 47 | `test_v214_export_compare.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 48 | `test_v214_hdrr_policy.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 49 | `test_v214_resolver_parity.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 50 | `test_v214_review_workflow.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 51 | `test_v214_routing.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 52 | `test_v214_subgenre_sync.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 53 | `test_v214_ux.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 54 | `test_v2151_sheet_setup_hotfix.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 55 | `test_v215_manual_classify.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 56 | `test_v215_parent_hints.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 57 | `test_v215_sheet_setup.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 58 | `test_v2161_validation_readback.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 59 | `test_v216_inventory_reconcile.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 60 | `test_v216_manual_authority.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 61 | `test_v216_routing_and_parent_routes.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 62 | `test_v216_sheet_dropdowns.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 63 | `test_v216_suggestion_sync.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 64 | `test_v2171_live_audit_corrections.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 65 | `test_v2172_row_recovery_cli_apply.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 66 | `test_v2173_research_telemetry_and_progress.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 67 | `test_v217_cli_wiring.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 68 | `test_v217_library_scope_and_audit.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 69 | `test_v217_parent_route_batch.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 70 | `test_v217_sheet_row_recovery.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 71 | `test_v217_telemetry_and_scope_reporting.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 72 | `test_v220_acceptance.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 73 | `test_v220_roadtrip.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 74 | `test_v2210_rc3_serper_integration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 75 | `test_v2210_serper_metadata.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 76 | `test_v2210_serper_pilot_readiness.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 77 | `test_v221_live_recovery.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 78 | `test_v2221_menu_integration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 79 | `test_v222_acoustic_fields.py` | Retired (acoustic or signal measurement dependent) | V3 non-acoustic resolver/manual tests |
| 80 | `test_v222_full_library_routing.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 81 | `test_v222_hdrr_provenance.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 82 | `test_v222_manual_confirmation.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 83 | `test_v222_metadata_reconciliation.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 84 | `test_v222_sheet_batch_advancement.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 85 | `test_v222_vault_folders.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 86 | `test_v2231_bpm_measurement_contract.py` | Retired (acoustic or signal measurement dependent) | V3 non-acoustic resolver/manual tests |
| 87 | `test_v2231_completion_authority.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 88 | `test_v2231_field_contract.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 89 | `test_v2231_key_audit_reconciliation.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 90 | `test_v2231_live_progress.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 91 | `test_v2231_tempo_authority.py` | Retired (acoustic or signal measurement dependent) | V3 non-acoustic resolver/manual tests |
| 92 | `test_v223_cli_menu.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 93 | `test_v223_completion.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 94 | `test_v223_eligibility.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 95 | `test_v223_evidence_recovery.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 96 | `test_v223_hdrr_policy.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 97 | `test_v223_key_recovery.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 98 | `test_v223_master_parent.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 99 | `test_v223_master_sheets.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 100 | `test_v223_subgenre_workflow.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 101 | `test_v223_tempo_audit.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 102 | `test_v224_guided_advance.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 103 | `test_v224_integration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 104 | `test_v224_key_provenance.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 105 | `test_v224_parent_routing.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 106 | `test_v224_progress_accounting.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 107 | `test_v224_suggested_subgenre.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 108 | `test_v224_tempo_resolution.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 109 | `test_v225_rc2_integration.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 110 | `test_v225_workstreams.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 111 | `test_v2261_execution_hotfix.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 112 | `test_v226_execution.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 113 | `test_v226_genre_quality.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 114 | `test_v226_oauth_headless.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 115 | `test_v2271_database_self_lock_hotfix.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 116 | `test_v227_option_b_regressions.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 117 | `test_v2281_typed_bpm_repair_preflight_hotfix.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 118 | `test_v228_bpm_filter_numeric_writes_and_drive_counts.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 119 | `test_v228_metadata_intelligence_and_benchmark.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 120 | `test_v229_ai_key_recovery.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 121 | `test_v229_combined_rc1.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 122 | `test_v229_legacy_reconciliation.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 123 | `test_v229_rc2_corrections.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 124 | `test_v229_rc3_ai_and_discovery.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 125 | `test_v229_rc3_org_and_benchmark.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |
| 126 | `test_v229_sheet_authority_repair.py` | Retired (targeted removed legacy V2 runtime) | V3 equivalent safety/behaviour tests in tests/test_v3_*.py |

## Preserved safety assertions

Unrelated V3 safety properties are asserted directly in the new suite: no legacy DB reuse,
no legacy Sheet ID writes, no acoustic schema/table/column, no acoustic evidence accepted,
migration accounting of all source rows, deterministic migration compare, exact-ID moves
and rollback, CSRF/auth/loopback guards, and explicit owner cutover confirmation.
