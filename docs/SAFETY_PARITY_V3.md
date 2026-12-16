# MusicVault v3.0.0 — Safety Parity Matrix

Branch: `candidate/v300-operational-validation` (base `candidate/v300-clean-foundation` at `cbbaf381779b0b5d29741631dc2767543f17aa02`).

## Current V3 test suite

- Files: 4 (`tests/test_v3_migration_schema.py`, `test_v3_resolver_taxonomy.py`, `test_v3_sheet_org_local.py`, `test_v3_operational_safety.py`).
- Result: **24 passed, 0 failed, 0 skipped, 0 xfailed, 1 warning** (Starlette `httpx` deprecation warning only) in 50.49s.
- Evidence: `/root/Music-Organiser-Google-Drive-/.v3-artifacts/pytest_operational_r02_full.log`.
- 15 tests were retained from the base candidate; 6 focused operational/resync/taxonomy/executor tests and 3 bounded-canary tests were added on this branch.

### Current tests

- `test_fresh_schema_has_no_acoustic_table_or_columns`
- `test_target_rejects_legacy_db_and_legacy_sheet`
- `test_dry_run_writes_nothing_and_reports_exclusions`
- `test_migration_accounts_all_rows_excludes_acoustics_preserves_locks_and_determinism`
- `test_cutover_requires_exact_confirmation_and_rolls_back_config`
- `test_service_rejects_unknown_or_acoustic_runtime_no_such_command`
- `test_owner_taxonomy_contract_and_ambiguous_review`
- `test_resolver_bpm_half_double_quantization_and_keys`
- `test_manual_lock_dominates_conflict_and_clear_restores_resolver`
- `test_direct_search_exact_version_offline_permissions_cache_no_fabrication`
- `test_sheet_v2_local_workbook_and_validation`
- `test_sheet_v2_fake_transport_ensure_resume_sync_locks_conflicts_and_formula_safety`
- `test_organisation_plan_digest_execute_folder_scope_readback_and_rollback`
- `test_local_app_auth_origin_csrf_mutations_disabled_and_guarded_actions`
- `test_local_server_help_and_cli_help`
- `test_staging_resync_preserves_user_edits_updates_plan_state_and_is_idempotent`
- `test_resync_holds_on_duplicate_exact_id_row_without_writes`
- `test_resync_refuses_legacy_sheet_id`
- `test_planner_executor_parity_stale_plan_and_stale_parent_preconditions`
- `test_organisation_folder_duplicate_collision_holds_without_moves`
- `test_sheet_outbox_transient_write_failure_recovers_with_single_journal_entry`
- `test_canary_execution_exact_ids_cap_fail_closed_and_rollback`
- `test_canary_fail_fast_keeps_rollback_manifest_and_refuses_folder_creation`
- `test_sheet_canary_exact_ids_scope_hold_and_reversible_user_field`

## Retired legacy modules

- 126 archived legacy V2 test modules in `.v3-artifacts/legacy_v2_archive/tests/` were reviewed; docs list matches archive exactly: `True`.
- Per-module mapping with specific replacement tests and rationale: `safety_parity_matrix_r01.csv` / `.json` in the operational validation artifact directory; `docs/RETIRED_TESTS.md` links here.
- Retirement categories:
  - `acoustic_retired_explicit_rationale`: 9 modules
  - `cli_operator_gate_parity_or_retired_legacy_wiring`: 13 modules
  - `legacy_v2_runtime_retired_execution_specifics`: 16 modules
  - `local_ui_api_parity`: 5 modules
  - `migration_schema_accounting_safety`: 15 modules
  - `organisation_planner_executor_safety`: 14 modules
  - `resolver_provenance_taxonomy_safety`: 42 modules
  - `sheet_v2_authority_and_write_safety`: 12 modules

Retirement is intentional where legacy modules targeted the removed V2 runtime/acoustic subsystem. No legacy test is left skipped/xfailed; assertions were not weakened.

## Safety contract coverage

| Safety contract | Replacement tests / rationale | Status |
|---|---|---|
| exact-ID authority | `test_migration_accounts_all_rows_excludes_acoustics_preserves_locks_and_determinism`; `test_sheet_v2_fake_transport_ensure_resume_sync_locks_conflicts_and_formula_safety`; `test_staging_resync_preserves_user_edits_updates_plan_state_and_is_idempotent`; `test_organisation_plan_digest_execute_folder_scope_readback_and_rollback`; `test_canary_execution_exact_ids_cap_fail_closed_and_rollback` | covered |
| manual locks / user authority | `test_manual_lock_dominates_conflict_and_clear_restores_resolver`; `test_migration_accounts_all_rows_excludes_acoustics_preserves_locks_and_determinism`; `test_sheet_v2_fake_transport_ensure_resume_sync_locks_conflicts_and_formula_safety`; `test_local_app_auth_origin_csrf_mutations_disabled_and_guarded_actions` | covered |
| provenance / conflicts / no fabrication | `test_direct_search_exact_version_offline_permissions_cache_no_fabrication`; `test_resolver_bpm_half_double_quantization_and_keys`; `test_owner_taxonomy_contract_and_ambiguous_review` | covered |
| no acoustic gate/schema/CLI | `test_fresh_schema_has_no_acoustic_table_or_columns`; `test_migration_accounts_all_rows_excludes_acoustics_preserves_locks_and_determinism`; `test_service_rejects_unknown_or_acoustic_runtime_no_such_command` | covered |
| typed Sheet writes / formula safety / dropdowns | `test_sheet_v2_local_workbook_and_validation`; `test_sheet_v2_fake_transport_ensure_resume_sync_locks_conflicts_and_formula_safety`; `test_sheet_outbox_transient_write_failure_recovers_with_single_journal_entry` | covered |
| stale plan refusal / preconditions | `test_planner_executor_parity_stale_plan_and_stale_parent_preconditions`; `test_organisation_plan_digest_execute_folder_scope_readback_and_rollback`; `test_cutover_requires_exact_confirmation_and_rolls_back_config` | covered |
| source/Vault scope and Vault-only folder creation | `test_organisation_plan_digest_execute_folder_scope_readback_and_rollback`; `test_organisation_folder_duplicate_collision_holds_without_moves`; `test_canary_fail_fast_keeps_rollback_manifest_and_refuses_folder_creation` | covered |
| idempotency / no-op detection | `test_staging_resync_preserves_user_edits_updates_plan_state_and_is_idempotent`; `test_migration_accounts_all_rows_excludes_acoustics_preserves_locks_and_determinism`; `test_sheet_canary_exact_ids_scope_hold_and_reversible_user_field` | covered (live staging resync idempotent pass r02: 0 changes) |
| rollback / crash-retry / partial API failure | `test_organisation_plan_digest_execute_folder_scope_readback_and_rollback`; `test_canary_fail_fast_keeps_rollback_manifest_and_refuses_folder_creation`; `test_sheet_outbox_transient_write_failure_recovers_with_single_journal_entry`; `test_cutover_requires_exact_confirmation_and_rolls_back_config` | covered |
| duplicate row/folder safety | `test_resync_holds_on_duplicate_exact_id_row_without_writes`; `test_organisation_folder_duplicate_collision_holds_without_moves`; `test_resync_refuses_legacy_sheet_id` | covered |
| planner-executor parity | `test_planner_executor_parity_stale_plan_and_stale_parent_preconditions`; `test_organisation_plan_digest_execute_folder_scope_readback_and_rollback`; `test_canary_execution_exact_ids_cap_fail_closed_and_rollback` | covered |
| rate-limit handling / provider pacing | `test_direct_search_exact_version_offline_permissions_cache_no_fabrication` | partial_by_design: V3 only implements offline exact-version direct-search gate; live provider pacing/cooldown engine was legacy v2 and is retired (no full-library research in brief). |

## Focused fault-injection and edge checks

- Sheet CAS/duplicate/legacy/formula injection: `test_sheet_v2_fake_transport_ensure_resume_sync_locks_conflicts_and_formula_safety`, `test_resync_holds_on_duplicate_exact_id_row_without_writes`, `test_resync_refuses_legacy_sheet_id`.
- Transient Sheet write failure recovers without duplicate journal entry: `test_sheet_outbox_transient_write_failure_recovers_with_single_journal_entry`.
- Stale plan digest and stale live parent hold: `test_planner_executor_parity_stale_plan_and_stale_parent_preconditions`.
- Folder duplicate collision holds with zero moves: `test_organisation_folder_duplicate_collision_holds_without_moves`.
- Exact-ID move canary cap (max 3), fail-closed, fail-fast, pre-mutation journal and rollback manifest: `test_canary_execution_exact_ids_cap_fail_closed_and_rollback`, `test_canary_fail_fast_keeps_rollback_manifest_and_refuses_folder_creation`.
- Exact-ID Sheet canary cap (max 5), scope hold, reversible user-field edit: `test_sheet_canary_exact_ids_scope_hold_and_reversible_user_field`.
- Live staging resync idempotence: real live pass r02 made 0 changes with DB SHA unchanged (`staging_resync_live_idempotent_r02_clean.json`).

## Known gaps / explicit holds

- Live provider pacing/cooldown handling remains retired with V2; no full-library research was run (brief directs no broad research). Offline exact-version direct-search gate is tested.
- Browser visual/mobile UI tests remain NOT RUN because no browser is installed.
- Live canary execution is HOLD pending separate owner approval and OAuth token re-authorization (token currently returns `invalid_grant`).
