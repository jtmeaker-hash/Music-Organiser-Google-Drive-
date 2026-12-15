"""
Package CLI entrypoint for Music Vault Manager v2.1.7.3.
"""
import argparse
import sys
from tempfile import TemporaryDirectory
from pathlib import Path
from typing import List, Optional

from . import __version__
from .cli.commands import (
    run_acoustic_audit,
    run_analyze_acoustic,
    run_benchmark_key,
    run_artist_rules,
    run_backup,
    run_benchmark,
    run_diagnose,
    run_hydrate,
    run_inventory_reconcile,
    run_library_audit,
    run_key_override,
    run_key_recovery,
    run_key_sync,
    run_move_execute,
    run_move_plan,
    run_move_repair_membership,
    run_move_rollback,
    run_parent_route_batch_execute,
    run_parent_route_batch_plan,
    run_parent_route_batch_rollback,
    run_parent_route_execute,
    run_parent_route_plan,
    run_sheet_row_repair,
    run_manual_classify,
    run_manual_subgenre_confirmation,
    run_metadata_report,
    run_pilot_reconcile,
    run_reconcile_id_sets,
    run_preflight,
    run_preview,
    run_providers,
    run_reliability,
    run_recover_research,
    run_replay_research,
    run_resolve_preview,
    run_resolver_parity,
    run_review_export,
    run_review_score,
    run_research,
    run_research_status,
    run_route_compare,
    run_routing_explain,
    run_scan,
    run_sheet_setup,
    run_sheets_sync,
    run_sonovault_cleanup,
    run_vault_folder_execute,
    run_vault_folder_plan,
    run_status,
    run_subgenre_sync,
    run_suggestion_sync,
    run_validate,
)
from .cli.ai_verify import run_ai_status, run_ai_verify
from .cli.recovery import run_recover_metadata
from .core.metadata_recovery import DEFAULT_SELECTION_SHA256
from .cli.serper import (
    run_serper_budget,
    run_serper_pilot_select,
    run_serper_research,
    run_serper_status,
    serper_research_exit_code,
)
from .cli.legacy_review import (
    run_audit_reconcile,
    run_legacy_audit,
    run_legacy_reconcile_preview,
    run_legacy_review,
)
from .cli.menu import main_menu
from .cli.v225 import (
    run_acoustic_modes,
    run_authority_report,
    run_bpm_type_audit,
    run_catalogue_authority,
    run_export_status,
    run_genre_quality,
    run_guided_workflow,
    run_hdrr_authority,
    run_parent_plan,
    run_research_plan,
    run_sheet_batches,
    run_sheet_field_plan,
    run_trust_benchmark,
    run_work_report,
)
from .cli.wizard import run_setup_wizard
from .cli.v223 import (
    run_completion_dashboard,
    run_eligibility_comparison,
    run_evidence_recovery_apply,
    run_evidence_recovery_plan,
    run_hdrr_policy_audit,
    run_key_hold_audit,
    run_key_only_recovery,
    run_master_parent_execute,
    run_master_parent_plan,
    run_master_parent_reconcile,
    run_master_parent_rollback,
    run_master_progress,
    run_master_sheet_execute,
    run_master_sheet_plan,
    run_master_sheet_rollback,
    run_subgenre_dropdown,
    run_subgenre_execute,
    run_subgenre_plan,
    run_subgenre_rollback,
    run_tempo_audit,
)
from .auth import GoogleAuthManager
from .config import Config
from .core.process import run_process, snapshot_database
from .core.coverage import library_report
from .core.provider_policy import CAPABILITIES, ProviderPolicy
from .providers.base import canonical_provider_family
from .services.drive import DriveService
from .services.sheets import SheetsService
from .cli.formatting import export_safe_csv, export_safe_json
from .db import Database, DatabaseMigrationError, SCHEMA_VERSION
from .db_lock import database_lock


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="musicvault",
        description=f"Music Vault Manager v{__version__}: Read-Only Audio Library Metadata & Organisation Preview Tool",
    )
    parser.add_argument("--version", action="version", version=f"musicvault {__version__}")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # status (local read-only, zero network calls)
    st_p = subparsers.add_parser("status", help="Show local DB, safety, and environment status (no network calls)")
    st_p.add_argument("--verbose", action="store_true", help="Show full Drive folder IDs")
    st_p.add_argument("--export-json", type=str, default="", help="Export status report to UTF-8 JSON file")
    st_p.add_argument("--export-csv", type=str, default="", help="Export status summary to safe UTF-8 CSV file")

    # progress (live, strictly read-only; never takes the writer lock)
    prg_p = subparsers.add_parser(
        "progress",
        help="Live read-only progress monitor (works while another engine process holds the lock)",
        description=(
            "Report the active run, stage and elapsed time, inspected-versus-attempted tracks, "
            "terminal completion and remaining workload, acoustic coverage and BPM/key yields, "
            "measured transfer, provider cooldowns and the next eligible retry, plus source and "
            "Vault completion percentages. Opens the database read-only and never takes the writer "
            "lock, so it can run beside an engine process. Values that cannot be measured are "
            "reported as unknown, never as zero. No provider calls and no writes."
        ),
    )
    prg_p.add_argument("--once", action="store_true", help="Print one snapshot and exit")
    prg_p.add_argument(
        "--live",
        action="store_true",
        help=(
            "Include live operations (stage, current track/provider, processed/total, rate, ETA, "
            "retries/rate-limits/timeouts, stalled flag) from the running engine's progress records"
        ),
    )
    prg_p.add_argument(
        "--watch",
        action="store_true",
        help="Refresh until interrupted (default: refresh only on an interactive terminal)",
    )
    prg_p.add_argument("--interval", type=float, default=2.0, help="Refresh interval in seconds (default: 2)")
    prg_p.add_argument("--width", type=int, default=0, help="Maximum line width (0 = terminal width)")
    prg_p.add_argument("--export-json", type=str, default="", help="Also export this snapshot to UTF-8 JSON")

    # backup
    bk_p = subparsers.add_parser("backup", help="Create a verified timestamped SQLite online database backup")
    bk_p.add_argument("--label", type=str, default="manual", help="Short label included in backup filename")

    migration = subparsers.add_parser("migrate", help="Back up and migrate the local database")
    migration.add_argument("--confirm-stopped", action="store_true",
                           help="Confirm older MusicVault processes are stopped")
    migration.add_argument("--preview", action="store_true",
                           help="Read-only migration impact preview; takes no lock and writes nothing")

    reset = subparsers.add_parser("clear-quota", help="Clear an unknown quota block after verifying the reset")
    reset.add_argument("provider", choices=sorted(CAPABILITIES))
    reset.add_argument("--confirm-reset", required=True, action="store_true")

    # scan
    sc_p = subparsers.add_parser("scan", help="Scan Google Drive source folder metadata inventory (read-only)")
    sc_p.add_argument("--hydrate", action="store_true", help="Run bounded metadata hydration after scan")
    sc_p.add_argument("--limit", type=int, default=10, help="Track cap when --hydrate is enabled (default: 10)")
    sc_p.add_argument("--max-mib", type=float, default=32.0, help="Byte budget in MiB when --hydrate is enabled (default: 32)")
    sc_p.add_argument("--allow-full-download", action="store_true", help="Explicitly opt in to bounded temp file download on Range fallback")
    sc_p.add_argument("--verbose", action="store_true", help="Show full Drive IDs")

    process = subparsers.add_parser("process", help="Run the resumable read-only library pipeline")
    process.add_argument("--scope", choices=("source", "destination", "all"), default="all")
    process.add_argument("--limit", type=int, default=0)
    process.add_argument("--batch-size", type=int, default=10)
    process.add_argument("--cooldown", type=float, default=0)
    process.add_argument("--concurrency", type=int, choices=range(1, 5), default=1)
    process.add_argument("--resume", action="store_true")
    process.add_argument("--inventory-only", action="store_true")
    process.add_argument("--dry-run", action="store_true")
    process.add_argument("--file-id", action="append", default=[])
    process.add_argument("--folder-id", default="", help="Restrict pipeline work to a single Drive folder ID")
    process.add_argument("--acoustic", action="store_true", help="Include bounded first-party local acoustic BPM/key stage")
    process.add_argument("--max-acoustic-mib", type=float, default=64.0, help="Byte budget in MiB for --acoustic stage (default: 64)")
    process.add_argument("--provider", default="", help="Resume enrichment for one provider family")
    process.add_argument("--verbose", action="store_true", help="Include full file IDs in local exports")
    process.add_argument("--export-json", default="")
    process.add_argument("--export-csv", default="")

    # run (consolidated resumable pipeline; same orchestration as `process`, friendlier defaults)
    run_p = subparsers.add_parser(
        "run",
        help="Resumable pipeline: inventory -> hydrate -> acoustic -> research -> preview",
        description=(
            "One resumable entrypoint over the existing stage orchestration. Resumes by default, "
            "reuses current evidence instead of redoing it, keeps parent routing eligible while a "
            "missing subgenre never stalls the pipeline, and never applies anything: an approved "
            "apply stays a separate explicit command."
        ),
    )
    run_p.add_argument("--scope", choices=("source", "destination", "all"), default="all")
    run_p.add_argument("--limit", type=int, default=0, help="Maximum tracks this pass (0 for all)")
    run_p.add_argument("--batch-size", type=int, default=10)
    run_p.add_argument("--fresh", dest="fresh", action="store_true", help="Start a new run instead of resuming")
    run_p.add_argument("--no-acoustic", action="store_true", help="Skip the bounded local acoustic BPM/key stage")
    run_p.add_argument("--max-acoustic-mib", type=float, default=64.0)
    run_p.add_argument("--file-id", action="append", default=[], help="Restrict to exact file IDs (repeatable)")
    run_p.add_argument("--folder-id", default="", help="Restrict to a single Drive folder ID")
    run_p.add_argument("--inventory-only", action="store_true")
    run_p.add_argument("--dry-run", action="store_true", help="Analyze a disposable DB snapshot; no live writes")
    run_p.add_argument("--verbose", action="store_true")
    run_p.add_argument("--export-json", default="")
    run_p.add_argument("--export-csv", default="")

    # hydrate
    hy_p = subparsers.add_parser("hydrate", help="Hydrate audio tags & duration via bounded HTTP Range reads")
    hy_p.add_argument("--limit", type=int, default=10, help="Maximum pending live tracks to attempt (default: 10)")
    hy_p.add_argument("--max-mib", type=float, default=32.0, help="Maximum total MiB budget for this run (default: 32)")
    hy_p.add_argument("--max-file-mib", type=float, default=2.0, help="Maximum ranged MiB per track before fallback (default: 2)")
    hy_p.add_argument("--allow-full-download", action="store_true", help="Opt in to bounded temp full download if server ignores Range")
    hy_p.add_argument("--use-sheet", action="store_true", help="Also consult verified exact-ID Tracks sheet Artist/Title when tags absent")
    hy_p.add_argument("--force-rehydrate", action="store_true", help="Re-inspect already-inspected tagless/partial tracks")
    hy_p.add_argument("--verbose", action="store_true", help="Include full Drive file IDs in exports")
    hy_p.add_argument("--export-json", type=str, default="", help="Export hydration summary to JSON")
    hy_p.add_argument("--export-csv", type=str, default="", help="Export live track hydration table to safe CSV")

    # research
    rs_p = subparsers.add_parser("research", help="Run resumable online metadata research for tracks with identity")
    rs_p.add_argument("--limit", type=int, default=10, help="Maximum eligible live tracks to attempt (default: 10)")
    rs_p.add_argument("--force-refresh", action="store_true", help="Re-query already completed eligible tracks")
    rs_p.add_argument("--include-title-only", action="store_true", help="Include title-only review queue")
    rs_p.add_argument("--no-wikidata", action="store_true", help="Disable Wikidata inferred genre hints")
    rs_p.add_argument("--verbose", action="store_true", help="Include full Drive file IDs in exports")
    rs_p.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress per-track progress lines (summary and exports are unchanged)",
    )
    rs_p.add_argument("--export-json", type=str, default="", help="Export research summary to JSON")
    rs_p.add_argument("--export-csv", type=str, default="", help="Export research status table to safe CSV")

    # research-status (read-only scope + provider diagnostics, zero network calls)
    rst_p = subparsers.add_parser(
        "research-status",
        help="Explain research scope, provider configuration/cooldowns and why work remains (no network calls)",
    )
    rst_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")
    rst_p.add_argument(
        "--samples",
        type=int,
        default=5,
        help="Read-only sample file IDs per exclusion/ambiguity bucket (default: 5, 0 disables)",
    )
    rst_p.add_argument(
        "--scope",
        choices=("source", "library"),
        default="source",
        help="Diagnostics scope: source research only (default) or whole-library independent validation",
    )
    rst_p.add_argument("--export-json", type=str, default="", help="Export research diagnostics to UTF-8 JSON")

    # validate (shared full-library validation; --dry-run is strictly read-only)
    val_p = subparsers.add_parser(
        "validate",
        help="Validate every track in both authorized roots with the same engine stages",
        description=(
            "Plan and run only the missing engine stages (hydration -> research -> acoustic) for tracks in "
            "the source root and/or the Vault. Existing engine evidence is reused; legacy/manual values are "
            "never treated as verification. --dry-run makes no network calls and writes nothing. This command "
            "never moves, renames or deletes Drive files and never writes to Google Sheets."
        ),
    )
    val_p.add_argument("--scope", choices=("library", "source", "vault"), default="library")
    val_p.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum tracks to process in this pass (0 = every pending track; default: 10)",
    )
    val_p.add_argument("--dry-run", action="store_true", help="Plan only: 0 network calls and 0 writes")
    val_p.add_argument("--max-mib", type=float, default=32.0, help="Shared byte budget in MiB for hydration/acoustic (default: 32)")
    val_p.add_argument(
        "--max-file-mib",
        type=float,
        default=2.0,
        help="Per-track ranged MiB cap shared by hydration and acoustic windows (default: 2)",
    )
    val_p.add_argument("--resume", action="store_true", help="Continue the latest interrupted validation run for this scope")
    val_p.add_argument("--verbose", action="store_true", help="Include full Drive file IDs in exports")
    val_p.add_argument("--quiet", action="store_true", help="Suppress per-track output (summary and exports unchanged)")
    val_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID allowlist (repeatable; never expands)")
    val_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line (allowlist)")
    val_p.add_argument("--export-json", type=str, default="", help="Export validation plan/results to UTF-8 JSON")
    val_p.add_argument("--export-csv", type=str, default="", help="Export per-track validation rows to formula-safe CSV")

    # diagnose (read-only targeted evidence diagnostic; exact stable IDs only, 0 network / 0 writes)
    dg_p = subparsers.add_parser(
        "diagnose",
        help="Read-only targeted diagnostic for exact stable file IDs or exact filename discovery",
        description=(
            "Explain persisted validation evidence for only the requested stable Drive file IDs. "
            "Never schedules research/hydration/acoustic work, never downloads audio, never contacts a "
            "provider and never mutates the database. Ambiguous names fail safely. This is not a "
            "validation run and spends no provider quota."
        ),
    )
    dg_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    dg_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    dg_p.add_argument("--name", action="append", default=[], help="Exact stored filename or 'Artist - Title' (fails if ambiguous)")
    dg_p.add_argument("--export-json", type=str, default="", help="Export targeted diagnostic JSON")
    dg_p.add_argument("--export-csv", type=str, default="", help="Export targeted diagnostic rows to formula-safe CSV")
    dg_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")
    dg_p.add_argument("--quiet", action="store_true", help="Suppress per-track rendering (exports unchanged)")

    # benchmark-key (offline scoring of existing measurements against independent reference labels)
    bkk_p = subparsers.add_parser(
        "benchmark-key",
        help="Score existing raw key/BPM measurements against independent reference labels (offline)",
        description=(
            "Compare already-produced measurements (an analyze-acoustic or validate --export-json file) "
            "with user-supplied independent reference labels. Offline scoring only: no audio, no network, "
            "no database writes and no tuning. Predictions and provider tags are never used as ground "
            "truth, and accuracy is flagged provisional when a label_source is not declared."
        ),
    )
    bkk_p.add_argument(
        "--labels",
        type=str,
        required=True,
        help="Reference CSV: file_id,expected_key[,expected_bpm,label_source,edition,notes]",
    )
    bkk_p.add_argument(
        "--measurements",
        type=str,
        required=True,
        help="Existing analyze-acoustic or validate/diagnose --export-json file to score",
    )
    bkk_p.add_argument("--export-json", type=str, default="", help="Export the full benchmark report to UTF-8 JSON")
    bkk_p.add_argument("--export-csv", type=str, default="", help="Export per-reference rows to formula-safe CSV")
    bkk_p.add_argument("--quiet", action="store_true", help="Suppress terminal summary (exports unchanged)")

    # resolve-preview (offline before/after resolver decision preview; exact IDs only)
    rsv_p = subparsers.add_parser(
        "resolve-preview",
        help="Read-only before/after metadata resolution preview for exact IDs (0 network/writes/audio)",
        description=(
            "Re-evaluate stored candidates for the requested exact file IDs under the v2.1.2 and v2.1.3 "
            "genre policies and report both decisions with reasons. Reads the local database only: no "
            "provider request, no audio download, no re-research and no database write."
        ),
    )
    rsv_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    rsv_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    rsv_p.add_argument("--limit", type=int, default=0, help="Maximum IDs to preview (0 for all; default: 0)")
    rsv_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")
    rsv_p.add_argument("--export-json", type=str, default="", help="Export the before/after preview to UTF-8 JSON")
    rsv_p.add_argument("--export-csv", type=str, default="", help="Export per-field before/after rows to safe CSV")
    rsv_p.add_argument("--quiet", action="store_true", help="Suppress terminal rendering (exports unchanged)")

    # resolver-parity (offline proof that preview and diagnose agree on the same snapshot)
    par_p = subparsers.add_parser(
        "resolver-parity",
        help="Compare resolve-preview and diagnose field-by-field for exact IDs (0 network/writes/audio)",
        description=(
            "Run both read-only resolution surfaces over the same stored snapshot and compare every "
            "field (value, confidence, reason), the parent resolution and the accepted/rejected "
            "evidence fingerprints. Operational gates are reported separately. Never contacts a "
            "provider, downloads audio or writes to the database."
        ),
    )
    par_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    par_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    par_p.add_argument("--export-json", type=str, default="", help="Export the parity report to UTF-8 JSON")
    par_p.add_argument("--export-csv", type=str, default="", help="Export per-field parity rows to safe CSV")
    par_p.add_argument("--quiet", action="store_true", help="Suppress terminal summary (exports unchanged)")

    # subgenre-sync (preview-first manual Subgenre dropdown synchronisation)
    sgs_p = subparsers.add_parser(
        "subgenre-sync",
        help="Preview explicit User Subgenre selections from Tracks (read-only by default)",
        description=(
            "Join Tracks rows by exact Drive ID, compare an explicit user selection in the additive "
            "'User Subgenre' column with the accepted machine decision and configured taxonomy, and "
            "report compatible changes, unknown values and parent mismatches. Preview performs no "
            "write. --apply requires the exact preview hash, SUBGENRE_SYNC_APPLY_ENABLED=true, "
            "DRY_RUN=false and a journal path; it persists only USER_LOCKED decisions and never "
            "writes Tracks cells."
        ),
    )
    sgs_p.add_argument("--apply", action="store_true", help="Persist previewed selections as USER_LOCKED decisions")
    sgs_p.add_argument("--approval-hash", type=str, default="", help="Exact preview hash printed by the preview")
    sgs_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to apply)")
    sgs_p.add_argument("--export-json", type=str, default="", help="Export the preview/apply report to UTF-8 JSON")
    sgs_p.add_argument("--validation-json", type=str, default="", help="Write the dropdown batchUpdate template")

    # manual-classify (unified explicit User Genre + User Subgenre preview/apply)
    mc_p = subparsers.add_parser(
        "manual-classify",
        help="Preview explicit User Genre and User Subgenre selections from Tracks (read-only by default)",
        description=(
            "Validate an explicit parent genre and/or subgenre from the additive user columns in one "
            "row, atomically. A parent change that would contradict an existing locked subgenre is a "
            "hold unless the same row supplies a compatible subgenre. Blank cells are never read as "
            "an unlock. --apply requires the exact preview hash, SUBGENRE_SYNC_APPLY_ENABLED=true, "
            "DRY_RUN=false and a journal; it persists only USER_LOCKED decisions, writes no Sheet "
            "cell and moves no file."
        ),
    )
    mc_p.add_argument("--apply", action="store_true", help="Persist previewed classifications as USER_LOCKED decisions")
    mc_p.add_argument("--approval-hash", type=str, default="", help="Exact preview hash printed by the preview")
    mc_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to apply)")
    mc_p.add_argument("--export-json", type=str, default="", help="Export the preview/apply report to UTF-8 JSON")

    # manual-subgenre-confirm (general operator confirmation of one subgenre without touching genre)
    msc_p = subparsers.add_parser(
        "manual-subgenre-confirm",
        help="Preview or lock an explicit manual subgenre for exact file IDs (genre untouched)",
        description=(
            "The supported operator workflow for retaining or replacing a subgenre. It validates the "
            "configured taxonomy and the current parent, writes only a USER_LOCKED subgenre decision, "
            "overrides automated provider suggestions, and never writes a Sheet cell, changes the parent "
            "genre or moves a file. --apply requires the exact preview hash, a journal, DRY_RUN=false "
            "and SUBGENRE_SYNC_APPLY_ENABLED=true (or MANUAL_CLASSIFY_APPLY_ENABLED=true)."
        ),
    )
    msc_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    msc_p.add_argument("--subgenre", type=str, required=True, help="Configured subgenre value to confirm")
    msc_p.add_argument("--apply", action="store_true", help="Persist the previewed subgenre as USER_LOCKED")
    msc_p.add_argument("--approval-hash", type=str, default="", help="Exact preview hash being approved")
    msc_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to apply)")
    msc_p.add_argument("--export-json", type=str, default="", help="Export the preview/apply report")

    # metadata-report (read-only field-level reconciliation across acceptance surfaces)
    mr_p = subparsers.add_parser(
        "metadata-report",
        help="Read-only field-level reconciliation of audit, recovery, write and routing counts",
        description=(
            "Attribute every difference between stored-evidence resolution, dedicated key recovery, "
            "Sheet write readiness and routing readiness per field. It never promotes weak evidence, "
            "contacts a provider, downloads audio or writes to the database."
        ),
    )
    mr_p.add_argument("--scope", choices=("source", "vault", "all"), default="all", help="Library scope (default: all)")
    mr_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    mr_p.add_argument("--export-json", type=str, default="", help="Export the reconciliation report")

    # sheet-setup (idempotent additive column installation; grid-aware single batchUpdate; preview default)
    ss_p = subparsers.add_parser(
        "sheet-setup",
        help="Preview or apply the additive manual-classification Tracks columns (idempotent; real sheetId)",
        description=(
            "Read the actual numeric Tracks sheetId from spreadsheet metadata, locate owned headers "
            "by text, and append only missing headers after the last occupied column. Refuses "
            "duplicate/ambiguous headers, data or formulas below an in-grid target column, a stale "
            "header/grid snapshot or a missing sheetId; never reads a range outside the current grid. "
            "--apply requires the exact fingerprint, SHEET_SETUP_APPLY_ENABLED=true, DRY_RUN=false "
            "and a journal; it expands only the needed columns, writes only the missing header cells "
            "and installs the two flat ONE_OF_LIST dropdowns (User Genre, User Subgenre) in one "
            "ordered, atomic batchUpdate. A column that already carries a different rule is a hold, "
            "never an overwrite; read-back verifies the rules."
        ),
    )
    ss_p.add_argument(
        "--apply",
        action="store_true",
        help="Expand the grid, write missing headers and install the two user dropdowns (one atomic batch)",
    )
    ss_p.add_argument("--approval-hash", type=str, default="", help="Exact preview fingerprint")
    ss_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to apply)")
    ss_p.add_argument("--export-json", type=str, default="", help="Export the setup preview/apply report to UTF-8 JSON")
    ss_p.add_argument(
        "--key-columns",
        action="store_true",
        help="Also install the four v2.2.0 key columns and the 24-value Camelot User Key dropdown",
    )

    # review-export / review-score (blank-label human validation workflow; offline, no writes)
    rve_p = subparsers.add_parser(
        "review-export",
        help="Export blank-label subgenre review rows for owner validation (read-only)",
        description=(
            "Write one row per included track with the predicted parent/subgenre, confidence, "
            "provenance, identity provenance and source. The user_confirmed_* columns are left "
            "blank so labels come from the owner's own listening, never from provider tags or "
            "engine guesses. No Sheet/Drive write and no provider call."
        ),
    )
    rve_p.add_argument("--scope", choices=["library", "source", "destination"], default="library")
    rve_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    rve_p.add_argument("--limit", type=int, default=0, help="Maximum rows (0 for all; default: 0)")
    rve_p.add_argument("--export-csv", type=str, default="", help="Write the blank-label review CSV here")
    rve_p.add_argument("--export-json", type=str, default="", help="Also export the rows as JSON")
    rve_p.add_argument("--quiet", action="store_true", help="Suppress terminal summary")

    rvs_p = subparsers.add_parser(
        "review-score",
        help="Score a filled review CSV (exact + parent agreement, stratified, offline)",
        description=(
            "Read a filled review-export CSV and report coverage, abstentions, exact subgenre "
            "agreement and parent-level agreement separately, stratified by exact-track "
            "artist-derived, exact-track recording-specific and artist-only/other provenance. "
            "Blank labels are counted as unlabelled, never as correct."
        ),
    )
    rvs_p.add_argument("--labels", type=str, required=True, help="Filled review CSV (review-export output)")
    rvs_p.add_argument("--export-json", type=str, default="", help="Export the review score report to UTF-8 JSON")
    rvs_p.add_argument("--export-csv", type=str, default="", help="Export stratum summary rows to safe CSV")
    rvs_p.add_argument("--quiet", action="store_true", help="Suppress terminal summary")

    # recover-research (dry-run default; requires --apply + verified backup to mutate)
    rc_p = subparsers.add_parser(
        "recover-research",
        help="Preview (dry-run) or selectively re-queue tracks with incomplete/failed provider research audits",
    )
    rc_p.add_argument("--apply", action="store_true", help="Transactionally apply selective recovery (requires verified backup)")
    rc_p.add_argument("--create-backup", action="store_true", help="Create and verify a fresh SQLite backup before --apply")
    rc_p.add_argument("--backup-file", type=str, default="", help="Path to an existing verified SQLite backup file for --apply")
    rc_p.add_argument("--wide", action="store_true", help="Force wide horizontal table output")
    rc_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")
    rc_p.add_argument("--export-json", type=str, default="", help="Export recovery audit report to UTF-8 JSON")
    rc_p.add_argument("--export-csv", type=str, default="", help="Export recovery audit rows to formula-safe UTF-8 CSV")

    # replay-research (dry-run default, explicit offline mode, zero provider/Drive/Sheets HTTP calls)
    rp_p = subparsers.add_parser(
        "replay-research",
        help="Offline cached research recovery & deterministic proposal/coverage replay (dry-run default)",
    )
    rp_p.add_argument("--offline", action="store_true", default=True, help="Enforce strict offline mode (0 HTTP calls; default: True)")
    rp_p.add_argument("--apply", action="store_true", help="Persist recovered candidates & replay checkpoints transactionally (requires backup)")
    rp_p.add_argument("--create-backup", action="store_true", help="Create and verify a fresh SQLite backup before --apply")
    rp_p.add_argument("--backup-file", type=str, default="", help="Path to an existing verified SQLite backup file for --apply")
    rp_p.add_argument("--scope", choices=("source", "destination", "all"), default="all", help="Inventory scope to replay (default: all)")
    rp_p.add_argument("--limit", type=int, default=0, help="Maximum tracks to replay (0 for all; default: 0)")
    rp_p.add_argument("--batch-size", type=int, default=100, help="Batch size per transactional checkpoint (default: 100)")
    rp_p.add_argument("--file-id", action="append", default=[], help="Restrict replay to specific Drive file ID(s)")
    rp_p.add_argument("--resume", action="store_true", help="Resume an interrupted replay run from saved replay_work checkpoints")
    rp_p.add_argument("--run-id", type=str, default="", help="Explicit replay run ID for checkpointing / --resume")
    rp_p.add_argument("--sheet-snapshot", type=str, default="", help="Optional local read-only Tracks JSON snapshot for offline sheet reconciliation")
    rp_p.add_argument("--compare-disabled-stored", action="store_true", help="Also report counterfactual stored-candidate coverage for disabled providers")
    rp_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs in exports")
    rp_p.add_argument("--export-json", type=str, default="", help="Export full replay & coverage report to UTF-8 JSON")
    rp_p.add_argument("--export-csv", type=str, default="", help="Export before/after 10-field comparison to safe UTF-8 CSV")
    rp_p.add_argument("--export-review-csv", type=str, default="", help="Export 4 structured review queues to safe UTF-8 CSV")

    # preview
    pv_p = subparsers.add_parser("preview", help="Run read-only live Google Sheets & Drive organisation preview")
    pv_p.add_argument("--limit", type=int, default=25, help="Maximum live tracks to preview (0 for all; default: 25)")
    pv_p.add_argument("--wide", action="store_true", help="Force wide horizontal table output")
    pv_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")
    pv_p.add_argument("--export-json", type=str, default="", help="Export preview report to UTF-8 JSON")
    pv_p.add_argument("--export-csv", type=str, default="", help="Export preview report to formula-safe UTF-8 CSV")

    # preflight / reconcile-pilot (read-only production pilot readiness and reconciliation)
    pf_p = subparsers.add_parser(
        "preflight",
        help="Read-only production pilot preflight (workspace, evidence, artifacts; 0 writes)",
    )
    pf_p.add_argument(
        "--pilot-dir",
        type=str,
        default="",
        help="Optional isolated pilot config dir whose apply markers/journals are compared (read-only)",
    )
    pf_p.add_argument("--sample-limit", type=int, default=50, help="Maximum sample rows per section (default: 50)")
    pf_p.add_argument(
        "--remote",
        action="store_true",
        help="Also run read-only Google checks (folder ids, Tracks preview, move plan); still 0 writes",
    )
    pf_p.add_argument("--export-json", type=str, default="", help="Export the preflight report to UTF-8 JSON")

    rcp = subparsers.add_parser(
        "reconcile-pilot",
        help="Read-only per-file reconciliation of a Sheets apply and a Drive move journal",
    )
    rcp.add_argument("--sheets-manifest", type=str, default="", help="Sheets Tracks write manifest ID")
    rcp.add_argument("--drive-journal", type=str, default="", help="Drive move journal manifest ID")
    rcp.add_argument(
        "--expectations",
        type=str,
        default="",
        help="Optional JSON file of reviewed per-ID field expectations (read-only already-correct check)",
    )
    rcp.add_argument("--export-json", type=str, default="", help="Export reconciliation rows to UTF-8 JSON")
    rcp.add_argument("--export-csv", type=str, default="", help="Export reconciliation rows to safe UTF-8 CSV")

    rid = subparsers.add_parser(
        "reconcile-id-sets",
        help="Read-only local vs Tracks ID-set reconciliation (missing/duplicate/Sheets-only IDs)",
    )
    rid.add_argument("--sample-limit", type=int, default=50, help="Maximum IDs listed per section (default: 50)")
    rid.add_argument("--export-json", type=str, default="", help="Export the ID-set reconciliation to UTF-8 JSON")

    # acoustic-audit (read-only stale acoustic evidence audit)
    aa_audit = subparsers.add_parser(
        "acoustic-audit",
        help="Audit stored acoustic evidence, analyzer versions and stale candidates (read-only)",
    )
    aa_audit.add_argument("--sample-limit", type=int, default=100, help="Maximum file IDs listed per section (default: 100)")
    aa_audit.add_argument("--export-json", type=str, default="", help="Export the audit to UTF-8 JSON")

    # move-plan / move-execute / move-rollback (approved Drive move execution, default read-only)
    mp_p = subparsers.add_parser("move-plan", help="Build a read-only, digest-bound Drive move plan")
    mp_p.add_argument("--max-items", type=int, default=10, help="Maximum executable moves in this plan (1-10, default: 10)")
    # A normal move-plan never widens to parent-only items; that path is parent-route-plan.
    mp_p.add_argument("--allow-folder-id", action="append", default=[], help="Restrict destinations to these Vault folder IDs (repeatable)")
    mp_p.add_argument("--export-json", type=str, default="", help="Save the exact plan to review and approve")
    mp_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")

    me_p = subparsers.add_parser("move-execute", help="Execute exactly one approved Drive move plan")
    me_p.add_argument("--plan", type=str, default="", help="Path to the approved move plan JSON")
    me_p.add_argument("--confirm-sha256", type=str, default="", help="Exact plan digest being approved")
    me_p.add_argument("--max-items", type=int, default=10, help="Maximum items this run may execute (1-10)")
    me_p.add_argument("--journal", type=str, default="", help="Optional path for a per-item execution journal copy")

    mr_p = subparsers.add_parser("move-rollback", help="Build (read-only) or execute a separately approved rollback plan")
    mr_p.add_argument("--manifest", type=str, default="", help="Move journal manifest ID to build a rollback plan from")
    mr_p.add_argument("--plan", type=str, default="", help="Path to an approved rollback plan JSON")
    mr_p.add_argument("--confirm-sha256", type=str, default="", help="Exact rollback plan digest being approved")
    mr_p.add_argument("--export-json", type=str, default="", help="Save the rollback plan to review and approve")

    mrm = subparsers.add_parser(
        "move-repair-membership",
        help="Read live parents and converge local membership for a verified move journal (no remote move)",
    )
    mrm.add_argument("--manifest", type=str, required=True, help="Drive move/rollback journal manifest ID")
    mrm.add_argument("--apply", action="store_true", help="Apply the local-only repair (default: read-only report)")
    mrm.add_argument("--journal", type=str, default="", help="Optional path to write the updated journal copy")

    # routing-explain / route-compare (v2.1.6 shared routing contract, offline exact IDs)
    rex_p = subparsers.add_parser(
        "routing-explain",
        help="Explain the layered routing decision for exact IDs (offline; 0 network/writes)",
        description=(
            "Recompute one canonical routing decision for the requested exact Drive file IDs and "
            "report each layer separately: metadata resolution, recording identity, parent route, "
            "destination (offline: not checked), approval and execution. Candidates removed by "
            "provider policy or content-version mismatch are listed with their reason, so a blank "
            "parent is attributed instead of guessed. Reads the local database only; it never "
            "writes, contacts a provider or authorises a move."
        ),
    )
    rex_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    rex_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    rex_p.add_argument("--export-json", type=str, default="", help="Export the explanation to UTF-8 JSON")
    rex_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")
    rex_p.add_argument("--quiet", action="store_true", help="Suppress per-track rendering (exports unchanged)")

    rcmp_p = subparsers.add_parser(
        "route-compare",
        help="Compare a validation export with a move-plan export by exact ID (offline)",
        description=(
            "Join two existing JSON exports by exact stable Drive ID and classify every difference: "
            "consistent, a specific planner hold (missing parent, requires corroboration, missing "
            "destination, ...), or outside live plan scope. Offline only: no Drive/Sheet call, no "
            "database write. A missing record is reported as scoped out, never as a contradiction."
        ),
    )
    rcmp_p.add_argument("--validation", type=str, required=True, help="validate --export-json file")
    rcmp_p.add_argument("--plan", type=str, required=True, help="move-plan --export-json file")
    rcmp_p.add_argument("--sample-limit", type=int, default=25, help="Samples retained per category (default: 25)")
    rcmp_p.add_argument("--export-json", type=str, default="", help="Export the comparison to UTF-8 JSON")

    # parent-route-plan / parent-route-execute (v2.1.6 opt-in bounded parent-only path)
    prp_p = subparsers.add_parser(
        "parent-route-plan",
        help="Build a read-only, per-ID parent-only route plan (max 2 exact IDs)",
        description=(
            "The explicit opt-in path for a trusted parent whose subgenre is still under review. "
            "Every file must be named by exact Drive ID and be present in the live source listing; "
            "the destination must be exactly one existing Vault folder. Each item is bound to a "
            "decision digest. Nothing is moved: move_authorized and executable are always false."
        ),
    )
    prp_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable; max 2)")
    prp_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    prp_p.add_argument("--max-items", type=int, default=2, help="Pilot cap (1-2, default: 2)")
    prp_p.add_argument("--allow-folder-id", action="append", default=[], help="Restrict destinations to these Vault folder IDs")
    prp_p.add_argument("--export-json", type=str, default="", help="Save the exact plan to review and approve")
    prp_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")

    pre_p = subparsers.add_parser(
        "parent-route-execute",
        help="Execute exactly one approved parent-only plan (exact digest + per-ID approval)",
        description=(
            "Re-assess every item immediately before moving and fail closed when the decision "
            "digest, membership or destination changed. Requires the exact plan digest and an "
            "explicit --approve-file-id for every item. One attempt per file: an unknown transport "
            "outcome is reconciled from the read-back, never retried automatically."
        ),
    )
    pre_p.add_argument("--plan", type=str, required=True, help="Path to the approved parent-route plan JSON")
    pre_p.add_argument("--confirm-sha256", type=str, required=True, help="Exact plan digest being approved")
    pre_p.add_argument("--approve-file-id", action="append", default=[], help="Explicit per-ID approval (repeatable)")
    pre_p.add_argument("--max-items", type=int, default=2, help="Pilot cap (1-2, default: 2)")
    pre_p.add_argument("--journal", type=str, required=True, help="UTF-8 JSON journal path (required)")

    # v2.1.7: full-library audit, missing Sheet rows and bounded bulk parent routing.
    la_p = subparsers.add_parser(
        "library-audit",
        help="Read-only full-library audit of source AND Vault (scope all by default)",
        description=(
            "Audit the deduplicated exact-ID union of the configured source root and the Vault "
            "(including nested folders). Reports placement, metadata, BPM/key, filename, manual "
            "authority and hold reasons as separate axes with explicit denominators. Performs no "
            "scan, download, provider call, Sheet write, Drive move or database write."
        ),
    )
    la_p.add_argument(
        "--scope", choices=("source", "vault", "all"), default="all", help="Library scope (default: all)"
    )
    la_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    la_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    la_p.add_argument("--export-json", type=str, default="", help="Export the audit to UTF-8 JSON")
    la_p.add_argument("--export-csv", type=str, default="", help="Export one CSV row per exact ID")
    la_p.add_argument(
        "--export-summary",
        type=str,
        default="",
        help="Export a compact summary (counts and per-axis percentages, no per-record rows)",
    )
    la_p.add_argument("--sample-limit", type=int, default=10, help="Sample IDs retained per placement (default: 10)")
    la_p.add_argument(
        "--no-vault-map",
        action="store_true",
        help="Skip the read-only Vault folder map (placement is then reported as unknown)",
    )
    la_p.add_argument("--folder-limit", type=int, default=40, help="Max Vault folders inspected (default: 40)")

    srr_p = subparsers.add_parser(
        "sheet-row-repair",
        help="Preview, then separately approve, appending genuinely missing Tracks rows",
        description=(
            "Compare the stored library (source and Vault) with a freshly indexed Tracks sheet and "
            "propose additive identity rows for genuinely missing exact IDs. Existing rows, order, "
            "formulas, formatting, dropdown rules and manual cells are never overwritten. --apply "
            "requires the exact preview hash, a journal, an explicit per-ID approval, DRY_RUN=false "
            "and no concurrent sheet editing; rejected/unknown writes are reconciled, never retried."
        ),
    )
    srr_p.add_argument("--scope", choices=("source", "vault", "all"), default="all", help="Library scope (default: all)")
    srr_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    srr_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    srr_p.add_argument("--apply", action="store_true", help="Append the approved missing rows (one bounded write)")
    srr_p.add_argument("--approval-hash", type=str, default="", help="Exact preview digest being approved")
    srr_p.add_argument("--approve-file-id", action="append", default=[], help="Explicit per-ID approval (repeatable)")
    srr_p.add_argument("--journal", type=str, default="", help="UTF-8 JSON journal path (required to apply)")
    srr_p.add_argument("--max-items", type=int, default=None, help="Propose at most this many rows")
    srr_p.add_argument("--export-json", type=str, default="", help="Export the proposal/apply report")

    prb_p = subparsers.add_parser(
        "parent-route-batch-plan",
        help="Read-only bounded bulk parent plan: source -> Vault and wrong Vault parent -> correct",
        description=(
            "One bounded batch workflow, separate from the 2-ID pilot. Supports direct/nested source "
            "-> existing Vault parent and verified wrong Vault parent -> correct existing Vault "
            "parent. Correctly placed descendants are no-ops. Default batch 10, hard cap 25. "
            "Nothing is moved: the plan is non-authorising and bound to an exact digest."
        ),
    )
    prb_p.add_argument("--scope", choices=("source", "vault", "all"), default="all", help="Candidate scope (default: all)")
    prb_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    prb_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    prb_p.add_argument("--max-items", type=int, default=10, help="Batch size (1-25, default: 10)")
    prb_p.add_argument("--allow-folder-id", action="append", default=[], help="Restrict destinations to these Vault folder IDs")
    prb_p.add_argument(
        "--mapping",
        type=str,
        default="",
        help="Operator-approved alias mapping JSON for ambiguous destinations (bound into the plan digest)",
    )
    prb_p.add_argument("--export-json", type=str, default="", help="Save the exact plan to review and approve")
    prb_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")

    prbe_p = subparsers.add_parser(
        "parent-route-batch-execute",
        help="Execute exactly one approved bulk parent plan (digest + per-ID approval)",
        description=(
            "Revalidate every item immediately before its single PATCH, journal before the attempt, "
            "verify the exact destination on read-back, then commit local membership. Partial local "
            "failure leaves a pending repair state; an unknown outcome is reconciled, never retried."
        ),
    )
    prbe_p.add_argument("--plan", type=str, required=True, help="Path to the approved bulk plan JSON")
    prbe_p.add_argument("--confirm-sha256", type=str, required=True, help="Exact plan digest being approved")
    prbe_p.add_argument("--approve-file-id", action="append", default=[], help="Explicit per-ID approval (repeatable)")
    prbe_p.add_argument("--journal", type=str, required=True, help="UTF-8 JSON journal path (required)")

    prbr_p = subparsers.add_parser(
        "parent-route-batch-rollback",
        help="Preview or execute the exact journal-bound rollback of a bulk batch",
        description=(
            "Restore exactly the moves recorded in one bulk journal, including internal Vault moves "
            "whose original parent is verified from the journal (never guessed). Read-only until "
            "--confirm-sha256 matches the rollback digest."
        ),
    )
    prbr_p.add_argument("--journal-manifest", type=str, required=True, help="Bulk journal manifest ID")
    prbr_p.add_argument("--confirm-sha256", type=str, default="", help="Rollback digest to execute")
    prbr_p.add_argument("--journal", type=str, default="", help="UTF-8 JSON journal path for the rollback")
    prbr_p.add_argument("--export-json", type=str, default="", help="Export the rollback preview/report")

    # ----------------------------------------------------------------------------------------
    # v2.2.3 — whole-library master workflows, cached-evidence recovery and audits
    # ----------------------------------------------------------------------------------------
    mpp_p = subparsers.add_parser(
        "master-parent-plan",
        help="Read-only whole-library parent organisation preview (one approval, 25-file batches)",
        description=(
            "Evaluate the complete in-scope library (Source and existing Vault), list every proposed "
            "destination, and bind the master digest to the exact file IDs. Pilot, custom and "
            "all-eligible modes. Missing canonical folders are listed, never created here."
        ),
    )
    mpp_p.add_argument("--mode", choices=("pilot", "custom", "all"), default="pilot")
    mpp_p.add_argument("--limit", type=int, default=0, help="Item cap for pilot/custom mode (0 = all)")
    mpp_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    mpp_p.add_argument("--file-id", action="append", default=[], help="Restrict to exact Drive IDs (repeatable)")
    mpp_p.add_argument(
        "--legacy-eligibility",
        dest="field_level",
        action="store_false",
        help="Require terminal research (v2.2.2 behaviour) instead of field-level eligibility",
    )
    mpp_p.add_argument("--export-json", type=str, default="", help="Save the exact master plan for review")
    mpp_p.add_argument("--verbose", action="store_true")

    mpe_p = subparsers.add_parser(
        "master-parent-execute",
        help="Execute an approved master parent plan in automatic internal ≤25-file batches",
        description=(
            "One approval for the whole master digest. Each file is revalidated immediately before "
            "its single mutation, journaled first, verified by read-back, and committed locally "
            "only after success. Unknown outcomes are reconciled, never retried."
        ),
    )
    mpe_p.add_argument("--plan", type=str, required=True)
    mpe_p.add_argument("--confirm-sha256", type=str, required=True)
    mpe_p.add_argument("--approve-file-id", action="append", default=[], help="Optional explicit ID list (default: all planned)")
    mpe_p.add_argument("--approve-folder-key", action="append", default=[], help="Explicit approval of a proposed missing folder")
    mpe_p.add_argument("--journal", type=str, required=True)
    mpe_p.add_argument("--batch-size", type=int, default=25)

    mpr_p = subparsers.add_parser(
        "master-parent-reconcile",
        help="Read-back reconciliation of unresolved master items (no mutation, no retry)",
    )
    mpr_p.add_argument("--journal-manifest", type=str, required=True)
    mpr_p.add_argument("--journal", type=str, default="")

    mpb_p = subparsers.add_parser(
        "master-parent-rollback",
        help="Preview or execute the journal-bound rollback of every confirmed master batch",
    )
    mpb_p.add_argument("--journal-manifest", type=str, required=True)
    mpb_p.add_argument("--confirm-sha256", type=str, default="")
    mpb_p.add_argument("--journal", type=str, default="")
    mpb_p.add_argument("--export-json", type=str, default="")

    msp_p = subparsers.add_parser(
        "master-sheets-plan",
        help="One read-only whole-library Sheet write preview (all fields or a chosen subset)",
        description=(
            "List every eligible row and every before/after cell in one immutable preview. "
            "Field selection: all, bpm, key, parent_genre, subgenre, or a comma-separated subset."
        ),
    )
    msp_p.add_argument("--fields", type=str, default="all")
    msp_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID to scope the preview (repeatable)")
    msp_p.add_argument("--catalogue-only", action="store_true")
    msp_p.add_argument("--export-json", type=str, default="")

    mse_p = subparsers.add_parser(
        "master-sheets-execute",
        help="Execute an approved master Sheet plan in automatic internal ≤50-row batches",
    )
    mse_p.add_argument("--plan", type=str, required=True)
    mse_p.add_argument("--confirm-sha256", type=str, required=True)
    mse_p.add_argument("--journal", type=str, required=True)
    mse_p.add_argument("--batch-size", type=int, default=50)

    msb_p = subparsers.add_parser(
        "master-sheets-rollback",
        help="Preview or execute the rollback of every batch in a master Sheet journal",
    )
    msb_p.add_argument("--journal-manifest", type=str, required=True)
    msb_p.add_argument("--confirm-sha256", type=str, default="")
    msb_p.add_argument("--accept-manual-edit-overwrite", action="store_true")
    msb_p.add_argument("--export-json", type=str, default="")

    mprog_p = subparsers.add_parser(
        "master-progress",
        help="Machine-readable progress/status for master executions (stale runs are not active)",
    )
    mprog_p.add_argument("--journal-manifest", type=str, default="")
    mprog_p.add_argument("--export-json", type=str, default="")

    mrp_p = subparsers.add_parser(
        "metadata-recovery-plan",
        help="Deterministic cached-evidence recovery plan (0 provider calls, no cache deletion)",
    )
    mrp_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    mrp_p.add_argument("--fields", action="append", default=[])
    mrp_p.add_argument("--export-json", type=str, default="")

    mra_p = subparsers.add_parser(
        "metadata-recovery-apply",
        help="Apply an approved recovery plan to the local metadata authority only",
    )
    mra_p.add_argument("--plan", type=str, required=True)
    mra_p.add_argument("--confirm-sha256", type=str, required=True)
    mra_p.add_argument("--journal", type=str, default="")
    mra_p.add_argument("--export-json", type=str, default="")

    kha_p = subparsers.add_parser("key-hold-audit", help="Attribute every key hold to one primary reason")
    kha_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    kha_p.add_argument("--export-json", type=str, default="")

    kor_p = subparsers.add_parser(
        "key-only-recovery",
        help="Targeted key-only recovery from reusable cached evidence (BPM preserved)",
    )
    kor_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    kor_p.add_argument("--apply", action="store_true")
    kor_p.add_argument("--approval-hash", type=str, default="")
    kor_p.add_argument("--journal", type=str, default="")
    kor_p.add_argument("--allow-local-apply", action="store_true")
    kor_p.add_argument("--export-json", type=str, default="")

    ta_p = subparsers.add_parser("tempo-audit", help="Audit BPM evidence: half/double tempo, clustering, genre bias")
    ta_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    ta_p.add_argument("--sample-limit", type=int, default=500)
    ta_p.add_argument("--export-json", type=str, default="")

    hpa_p = subparsers.add_parser(
        "hdrr-policy-audit",
        help="Explain HDRR per-field licensing vs metadata confidence (read-only)",
    )
    hpa_p.add_argument("--export-json", type=str, default="")

    cr_p = subparsers.add_parser(
        "completion-report",
        help="Unified whole-library completion dashboard with JSON and CSV export",
    )
    cr_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    cr_p.add_argument("--export-json", type=str, default="")
    cr_p.add_argument("--export-csv", type=str, default="")

    ec_p = subparsers.add_parser(
        "eligibility-compare",
        help="Before/after parent-routing eligibility and exclusion attribution (read-only)",
    )
    ec_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    ec_p.add_argument("--export-json", type=str, default="")

    sd_p = subparsers.add_parser("subgenre-dropdown", help="Install the editable User Subgenre dropdown")

    sp_p = subparsers.add_parser(
        "subgenre-plan",
        help="Read-only plan of folder movements from the operator's User Subgenre selections",
    )
    sp_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    sp_p.add_argument("--max-items", type=int, default=None)
    sp_p.add_argument("--export-json", type=str, default="")

    se_p = subparsers.add_parser(
        "subgenre-execute",
        help="Execute an approved subgenre plan (folder creation verified first, resumable batches)",
    )
    se_p.add_argument("--plan", type=str, required=True)
    se_p.add_argument("--confirm-sha256", type=str, required=True)
    se_p.add_argument("--approve-file-id", action="append", default=[])
    se_p.add_argument("--approve-folder-key", action="append", default=[])
    se_p.add_argument("--journal", type=str, required=True)
    se_p.add_argument("--batch-size", type=int, default=25)

    sr_p = subparsers.add_parser("subgenre-rollback", help="Preview or execute a subgenre move rollback")
    sr_p.add_argument("--journal-manifest", type=str, required=True)
    sr_p.add_argument("--confirm-sha256", type=str, default="")
    sr_p.add_argument("--journal", type=str, default="")

    irc_p = subparsers.add_parser(
        "inventory-reconcile",
        help="Classify stored source IDs against live Drive listings (read-only)",
        description=(
            "Compare the stored live-source inventory with paginated direct and recursive Drive "
            "listings and classify every unlisted ID from observed metadata (nested, elsewhere "
            "under Vault, trashed, inaccessible, non-audio, unknown). Never infers deletion, never "
            "marks anything stale and never mutates inventory."
        ),
    )
    irc_p.add_argument("--sample-limit", type=int, default=50, help="Maximum IDs retained per sample list (default: 50)")
    irc_p.add_argument("--export-json", type=str, default="", help="Export the reconciliation to UTF-8 JSON")

    sug_p = subparsers.add_parser(
        "suggestion-sync",
        help="Preview or apply machine-owned Suggested*/State Tracks columns",
        description=(
            "Populate only Suggested Genre, Genre Source, Genre Sync State, Suggested Subgenre, "
            "Subgenre Source and Subgenre Sync State from canonical current evidence, joined by "
            "exact Drive ID. User columns, legacy fields and formulas are never overwritten. "
            "--apply requires the exact preview hash, SUGGESTION_SYNC_APPLY_ENABLED=true, "
            "DRY_RUN=false and a journal, then reads every written cell back."
        ),
    )
    sug_p.add_argument("--apply", action="store_true", help="Write the previewed suggestion cells (default: preview)")
    sug_p.add_argument("--approval-hash", type=str, default="", help="Exact preview hash printed by the preview")
    sug_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to apply)")
    sug_p.add_argument("--max-rows", type=int, default=25, help="Row cap per run (1-25, default: 25)")
    sug_p.add_argument("--file-id", action="append", default=[], help="Optional exact Drive ID allowlist (repeatable)")
    sug_p.add_argument("--export-json", type=str, default="", help="Export the preview/apply report to UTF-8 JSON")

    # v2.2.5 workstreams
    am_p = subparsers.add_parser(
        "acoustic-modes",
        help="Show the acoustic operating mode and the read-only acoustic work plan",
    )
    am_p.add_argument("--mode", choices=("disabled", "targeted", "missing_evidence", "outdated_evidence", "full"), default=None)
    am_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    am_p.add_argument("--request", action="append", default=[], help="Exact file ID to analyse on demand (repeatable)")
    am_p.add_argument("--limit", type=int, default=0)
    am_p.add_argument("--export", action="store_true")

    ca_p = subparsers.add_parser(
        "catalogue-authority",
        help="Catalogue-first BPM/key authority, provider permissions and reference cases",
    )
    ca_p.add_argument("--file-id", type=str, default="")
    ca_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    ca_p.add_argument("--export", action="store_true")

    rp_p = subparsers.add_parser(
        "research-plan",
        help="Field-specific research eligibility across the whole library (read-only)",
    )
    rp_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    rp_p.add_argument("--limit", type=int, default=0)
    rp_p.add_argument("--export", action="store_true")

    ha_p = subparsers.add_parser(
        "hdrr-authority",
        help="Evaluate HDRR specialist subgenre suggestions and parent reassessment",
    )
    ha_p.add_argument("--suggestions", type=str, default="")
    ha_p.add_argument("--include-fixtures", action="store_true")
    ha_p.add_argument("--export", action="store_true")

    au_p = subparsers.add_parser(
        "authority-report",
        help="Unified metadata authority across every consumer (read-only)",
    )
    au_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    au_p.add_argument("--limit", type=int, default=0)
    au_p.add_argument("--export", action="store_true")

    sf_p = subparsers.add_parser(
        "sheet-field-plan",
        help="Field-level Master Sheet correction plan with independent eligibility",
    )
    sf_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    sf_p.add_argument("--limit", type=int, default=0)
    sf_p.add_argument("--live", action="store_true", help="Read the real Tracks tab and plan field-level writes")
    sf_p.add_argument("--apply", action="store_true", help="Execute the approved live plan (default: preview)")
    sf_p.add_argument("--confirm-sha256", type=str, default="", help="Exact plan digest printed by the preview")
    sf_p.add_argument("--max-rows", type=int, default=25, help="Row cap per approved batch (1-25)")
    sf_p.add_argument("--export", action="store_true")

    pp_p = subparsers.add_parser(
        "parent-plan",
        help="Parent movement plan against the real roots and a verified folder inventory",
    )
    pp_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    pp_p.add_argument("--limit", type=int, default=0)
    pp_p.add_argument("--export", action="store_true")
    pp_p.add_argument(
        "--no-live-folders",
        dest="live_folders",
        action="store_false",
        help="Do not read live folder listings (every unresolved path is reported unknown)",
    )
    pp_p.add_argument(
        "--verify-limit",
        type=int,
        default=0,
        help="Bound the read-only per-file placement checks (0 = none; no track is ready without one)",
    )

    sb_p = subparsers.add_parser(
        "sheet-batches",
        help=(
            "Prepare, review, approve, run, resume, recover, reconcile or roll back bounded "
            "Sheet write batches"
        ),
    )
    sb_p.add_argument(
        "--action",
        choices=(
            "prepare",
            "preview",
            "approve",
            "run",
            "resume",
            "recover",
            "reconcile",
            "rollback",
        ),
        default="prepare",
    )
    sb_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    sb_p.add_argument("--max-rows", type=int, default=25, help="Changed rows per batch (1-25)")
    sb_p.add_argument("--max-batches", type=int, default=1)
    sb_p.add_argument("--file-id", action="append", default=[], help="Exact IDs for a pilot batch (repeatable)")
    sb_p.add_argument(
        "--field",
        action="append",
        default=[],
        help="Allowlist field(s) to queue before digest generation (repeatable: bpm, key, genre, subgenre)",
    )
    sb_p.add_argument(
        "--fill-only",
        action="store_true",
        help="Allow empty-cell fills only (refuse corrections and placeholder replacements)",
    )
    sb_p.add_argument("--queue-path", type=str, default="", help="Saved queue file for approve/run/resume")
    sb_p.add_argument("--journal", type=str, default="", help="Journal file (default: export directory)")
    sb_p.add_argument("--confirm-sha256", type=str, default="", help="Exact queue digest printed by prepare")
    sb_p.add_argument("--batch-id", type=str, default="")
    sb_p.add_argument("--label", type=str, default="bulk")
    sb_p.add_argument("--tab", type=str, default="Tracks", help="Tracks tab name")
    sb_p.add_argument("--export", action="store_true")

    gq_p = subparsers.add_parser(
        "genre-quality", help="Explain genre and HDRR quality from stored evidence (read-only)"
    )
    gq_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    gq_p.add_argument("--export", action="store_true")

    bta_p = subparsers.add_parser(
        "bpm-type-audit",
        help="Read-only audit of raw Google Sheets BPM cell types (with optional digest-bound type-only repair proposal)",
    )
    bta_p.add_argument("--tab", type=str, default="Tracks", help="Tracks tab name")
    bta_p.add_argument(
        "--propose-repair",
        action="store_true",
        help="Generate an optional digest-bound type-only repair queue (never executed automatically)",
    )
    bta_p.add_argument("--file-id", action="append", default=[], help="Exact file IDs to include in repair proposal")
    bta_p.add_argument("--max-rows", type=int, default=25, help="Rows per repair batch (1-25)")
    bta_p.add_argument("--label", type=str, default="bpm_type_repair")
    bta_p.add_argument("--export", action="store_true")

    tb_p = subparsers.add_parser(
        "trust-benchmark",
        help="Score cached metadata decisions against the frozen v2.2.8 trust benchmark (read-only, zero network)",
    )
    tb_p.add_argument("--reference", type=str, default="", help="Path to CSV/JSON reference dataset")
    tb_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    tb_p.add_argument("--export", action="store_true")

    wr_p = subparsers.add_parser("work-report", help="Reconcile the latest run's counts (read-only)")
    wr_p.add_argument("--export", action="store_true")

    ex_p = subparsers.add_parser("export-status", help="Show the export directory and manifest")
    ex_p.add_argument("--dir", type=str, default="")

    ga_p = subparsers.add_parser(
        "guided-advance",
        help="Guided advancement: assess, plan, approve, apply, report",
    )
    ga_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    ga_p.add_argument("--approve", type=str, default="")
    ga_p.add_argument("--apply", action="store_true")
    ga_p.add_argument("--export", action="store_true")

    # benchmark
    bm_p = subparsers.add_parser("benchmark", help="Run isolated offline benchmark regression check")
    bm_p.add_argument("--size", type=int, default=10, help="Benchmark sample size (10 or 50; default: 10)")
    bm_p.add_argument("--checkpoint", type=str, default="", help="Optional path to local JSON checkpoint fixture")
    bm_p.add_argument("--expected-rows", type=str, default="", help="Optional path to expected sheet rows JSON fixture")
    bm_p.add_argument("--wide", action="store_true", help="Force wide horizontal table output")
    bm_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs")

    # artist-rules
    ar_p = subparsers.add_parser(
        "artist-rules",
        help="Inspect configurable Artist_Rules, export Artist_Rules sheet CSV, or review learned rule suggestions",
    )
    ar_p.add_argument("--learn", action="store_true", help="Scan verified corrections to generate pending_approval rule suggestions")
    ar_p.add_argument("--approve", type=str, default="", help="Explicitly approve a pending suggestion ID")
    ar_p.add_argument("--reject", type=str, default="", help="Reject a suggestion ID while retaining it for manual review")
    ar_p.add_argument("--reason", type=str, default="", help="Optional rationale for suggestion approval/rejection")
    ar_p.add_argument("--sheet-snapshot", type=str, default="", help="Optional read-only Tracks JSON snapshot for offline learning")
    ar_p.add_argument("--export-sheet-csv", type=str, default="", help="Export 18-column Artist_Rules Google Sheets tab CSV")
    ar_p.add_argument("--export-json", type=str, default="", help="Export rules, suggestions, and audit log to UTF-8 JSON")

    # sheets-sync (controlled Google Sheets preview, Artist_Rules sync, approval-gated Tracks write, rollback)
    ss_p = subparsers.add_parser(
        "sheets-sync",
        help="Generate before/after Sheets write preview, sync approved Artist_Rules tab, or execute approved Tracks updates",
    )
    ss_p.add_argument("--export-json", type=str, default="", help="Export complete before-and-after write preview JSON")
    ss_p.add_argument("--export-csv", type=str, default="", help="Export proposed Tracks field changes CSV")
    ss_p.add_argument("--apply-artist-rules", action="store_true", help="Write approved Artist_Rules tab to Google Sheets (backed up)")
    ss_p.add_argument("--apply-tracks", action="store_true", help="Execute live Tracks updates (requires --approved-preview and --confirm-sha256)")
    ss_p.add_argument("--approved-preview", type=str, default="", help="Path to approved write-preview JSON file")
    ss_p.add_argument("--confirm-sha256", type=str, default="", help="Explicit preview_sha256 confirmation required for --apply-tracks")
    ss_p.add_argument("--rollback-manifest", type=str, default="", help="Restore pre-write Google Sheets cells from a saved rollback manifest ID")
    ss_p.add_argument(
        "--accept-manual-edit-overwrite",
        action="store_true",
        help="Allow a rollback to discard cell edits made after the apply (explicit review required)",
    )
    ss_p.add_argument("--max-row-updates", type=int, default=25, help="Maximum Tracks rows in one approved write (default: 25; hard cap: 50)")
    ss_p.add_argument("--batch-size", dest="max_row_updates", type=int, default=argparse.SUPPRESS, help="Alias for --max-row-updates (default: 25; hard cap: 50)")
    ss_p.add_argument(
        "--file-id",
        action="append",
        default=[],
        help="Restrict the preview to exact full Drive file ID(s) (repeatable; applies before the row cap)",
    )
    ss_p.add_argument(
        "--fields",
        type=str,
        default="",
        help="Comma-separated core fields a pilot may write (bpm,key,genre,subgenre; default: all)",
    )
    ss_p.add_argument(
        "--catalogue-only",
        action="store_true",
        help="Exclude local acoustic evidence entirely so the plan is independent of the acoustic gate",
    )
    ss_p.add_argument("--verbose", action="store_true", help="Show unmasked Drive IDs in console/exports")

    # analyze-acoustic (bounded ranged first-party local BPM & Camelot key analysis + stage plan)
    aa_p = subparsers.add_parser(
        "analyze-acoustic",
        help="Run bounded ranged first-party local acoustic BPM/key analysis or view resumable scan stage plan",
    )
    aa_p.add_argument("--scope", choices=("source", "destination", "all"), default="source")
    aa_p.add_argument("--folder-id", type=str, default="", help="Restrict analysis to a single Drive folder ID")
    aa_p.add_argument("--file-id", action="append", default=[], help="Restrict analysis to specific Drive file ID(s)")
    aa_p.add_argument("--limit", type=int, default=10, help="Maximum pending tracks to analyze (default: 10)")
    aa_p.add_argument("--max-mib", type=float, default=64.0, help="Total HTTP Range MiB budget (default: 64)")
    aa_p.add_argument("--max-file-mib", type=float, default=10.0, help="Per-track HTTP Range MiB cap (default: 10)")
    aa_p.add_argument("--force", action="store_true", help="Re-analyze tracks unconditionally")
    aa_p.add_argument(
        "--reanalyze-outdated",
        action="store_true",
        help="Re-analyze only tracks in the scoped folder/files with an older analyzer_version",
    )
    aa_p.add_argument(
        "--no-hydrate-headers",
        action="store_true",
        help="Disable paired 64-128 KiB header tag hydration during acoustic analysis",
    )
    aa_p.add_argument(
        "--header-cap-kib",
        type=int,
        default=128,
        help="Per-track header hydration byte cap in KiB (default: 128)",
    )
    aa_p.add_argument("--dry-run", action="store_true", help="Execute on a disposable temporary DB snapshot (0 mutations)")
    aa_p.add_argument("--plan-only", action="store_true", help="Inspect resumable multi-stage readiness with 0 network calls")
    aa_p.add_argument("--verbose", action="store_true", help="Show full Drive file IDs in exports")
    aa_p.add_argument("--export-json", type=str, default="", help="Export acoustic summary & track results to UTF-8 JSON")
    aa_p.add_argument("--export-csv", type=str, default="", help="Export acoustic track results to safe UTF-8 CSV")

    # sonovault-cleanup (SonoVault ToS Section 7 rolling TTL & derived provenance compliance)
    sv_p = subparsers.add_parser(
        "sonovault-cleanup",
        help="Audit SonoVault Section 7 cache expiration & derived provenance, optionally purging expired records",
    )
    sv_p.add_argument("--apply", action="store_true", help="Transactionally purge expired SonoVault records (requires backup)")
    sv_p.add_argument("--create-backup", action="store_true", help="Create and verify a fresh SQLite backup before --apply")
    sv_p.add_argument("--backup-file", type=str, default="", help="Path to an existing verified SQLite backup file for --apply")
    sv_p.add_argument("--purge-all-free-tier", action="store_true", help="Purge all free-tier transient SonoVault candidates immediately")
    sv_p.add_argument("--sheet-snapshot", type=str, default="", help="Optional read-only Tracks JSON snapshot for derived-lock audit")
    sv_p.add_argument("--export-json", type=str, default="", help="Export SonoVault compliance report to UTF-8 JSON")

    # providers (capability, licensing and availability registry; 0 network)
    pr_p = subparsers.add_parser(
        "providers",
        help="Show provider capabilities, licensing, persistence rights and availability (0 network)",
        description=(
            "Print the declarative provider registry: which fields each provider can supply, its "
            "hard-dance coverage, whether persistence is permitted, whether it needs a credential or "
            "a partner agreement, and the ordered key-capable list. No request is made."
        ),
    )
    pr_p.add_argument("--export-json", type=str, default="", help="Export the registry to UTF-8 JSON")

    # reliability (hydration stalls, phantom runs, honest progress; read-only by default)
    rel_p = subparsers.add_parser(
        "reliability",
        help="Diagnose hydration stalls, phantom runs and progress honesty (read-only by default)",
        description=(
            "Classify every non-terminal hydration record (never-attempted, past retry, deferral loop, "
            "version mismatch), compare persisted process_runs claims with the live process table, and "
            "report which runs are phantom. Abandoning a proven-dead run requires --reconcile-run-id, "
            "a journal and a readable process table; no process is signalled."
        ),
    )
    rel_p.add_argument("--scope", choices=("source", "vault", "destination", "all", "library"), default="all")
    rel_p.add_argument("--export-json", type=str, default="", help="Export the reliability report to UTF-8 JSON")
    rel_p.add_argument("--reconcile-run-id", action="append", type=int, default=[], help="Abandon this proven-dead run (repeatable)")
    rel_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to reconcile)")

    # key-recovery (dedicated key engine; preview by default)
    kr_p = subparsers.add_parser(
        "key-recovery",
        help="Plan, research or apply field-specific key recovery (preview by default)",
        description=(
            "Resolve each in-scope track's key state from stored evidence (manual lock, acoustic, "
            "licensed catalogue), report usable/provisional/conflict/missing with provenance, and "
            "select providers by missing field, licence and hard-dance capability. --research performs "
            "bounded opt-in provider lookups; --apply requires the exact preview hash, a journal and "
            "KEY_RECOVERY_APPLY_ENABLED=true with DRY_RUN=false. A missing key never blocks parent "
            "routing."
        ),
    )
    kr_p.add_argument("--scope", choices=("source", "vault", "destination", "all", "library"), default="all")
    kr_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable)")
    kr_p.add_argument("--limit", type=int, default=0, help="Maximum tracks to research (0 for all)")
    kr_p.add_argument("--research", action="store_true", help="Query the selected licensed key providers")
    kr_p.add_argument(
        "--execute-research",
        action="store_true",
        help=(
            "Research-only execution: perform bounded provider lookups and persist candidates even "
            "when global DRY_RUN=true. Never applies field decisions, writes a Sheet or moves files."
        ),
    )
    kr_p.add_argument("--apply", action="store_true", help="Persist decisions the stored evidence already supports")
    kr_p.add_argument("--approval-hash", type=str, default="", help="Exact preview hash")
    kr_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to apply)")
    kr_p.add_argument("--export-json", type=str, default="", help="Export the key recovery report to UTF-8 JSON")

    # recover-metadata (exact-ID operational BPM/key recovery; dry-run by default)
    rm_p = subparsers.add_parser(
        "recover-metadata",
        help="Exact-ID BPM/key recovery from GetSongBPM (dry-run by default)",
        description=(
            "Verify the owner selection files and exact stable Drive IDs, show a zero-network dry-run "
            "plan, or with --allow-network run a bounded direct GetSongBPM lookup (at most 25 initial "
            "plus 25 refinements) and persist only strong, attributable candidates transactionally "
            "into an isolated snapshot. Uses the existing resolver and read-only Sheet planner; never "
            "calls Serper, Sheet, Drive, AI or acoustics and never writes production."
        ),
    )
    rm_p.add_argument("--ids-file", type=str, default="", help="Exact ID list file (one stable Drive ID per line)")
    rm_p.add_argument("--file-id", action="append", default=[], help="Exact full Drive file ID (repeatable; alternative to --ids-file)")
    rm_p.add_argument("--selection-json", type=str, default="", help="Verified owner selection JSON")
    rm_p.add_argument(
        "--expected-selection-sha256",
        type=str,
        default=DEFAULT_SELECTION_SHA256,
        help="Exact SHA256 expected for --selection-json",
    )
    rm_p.add_argument("--expected-count", type=int, default=25, help="Exact unique ID count required")
    rm_p.add_argument("--fields", type=str, default="bpm-key", help="Fields to recover (bpm-key, bpm, key)")
    rm_p.add_argument("--provider", type=str, default="getsongbpm", help="Only getsongbpm is supported")
    rm_p.add_argument("--dry-run", action="store_true", help="Show the plan with zero network calls (default)")
    rm_p.add_argument(
        "--allow-network",
        action="store_true",
        help="Explicitly allow bounded direct GetSongBPM lookups on an isolated snapshot",
    )
    rm_p.add_argument("--max-initial", type=int, default=25, help="Maximum initial requests (0..25)")
    rm_p.add_argument("--max-refinements", type=int, default=25, help="Maximum bounded refinements (0..25)")
    rm_p.add_argument("--output-dir", type=str, default="", help="Directory for the context-named reports")
    rm_p.add_argument(
        "--copy-to-dir",
        action="append",
        default=[],
        help="Copy reports without overwrite to this directory (repeatable, e.g. Downloads separators)",
    )

    # key-override (manual 24-value Camelot lock)
    ko_p = subparsers.add_parser(
        "key-override",
        help="List, set or clear an explicit manual key override (24 Camelot values)",
        description=(
            "Persist an explicit manual key as a USER_LOCKED decision. The override is authoritative, "
            "is never overwritten by a research run and never blocks parent-genre routing. A non-Camelot "
            "value is refused rather than normalised to a guess."
        ),
    )
    ko_p.add_argument("--file-id", type=str, default="", help="Exact full Drive file ID")
    ko_p.add_argument("--key", type=str, default="", help="Camelot value (1A..12B), or musical notation accepted by the matcher")
    ko_p.add_argument("--note", type=str, default="", help="Optional note stored with the lock")
    ko_p.add_argument("--clear", action="store_true", help="Remove the manual lock (research is preserved)")
    ko_p.add_argument("--list", action="store_true", help="List every manual key lock")
    ko_p.add_argument("--export-json", type=str, default="", help="Export the report to UTF-8 JSON")

    # key-sync (User Key -> locks, machine key columns)
    ks_p = subparsers.add_parser(
        "key-sync",
        help="Preview/apply explicit User Key selections and machine key columns",
        description=(
            "Join Tracks rows by exact Drive ID, validate every User Key cell against the 24 Camelot "
            "values, and preview the locks it implies plus the Suggested Key/Key Source/Key State "
            "values. --apply persists only USER_LOCKED key locks; --write-sheet additionally writes the "
            "three machine columns through the controlled writer, one attempt each. User Key is never "
            "written by the engine."
        ),
    )
    ks_p.add_argument("--apply", action="store_true", help="Persist previewed User Key selections as locks")
    ks_p.add_argument("--approval-hash", type=str, default="", help="Exact preview hash")
    ks_p.add_argument("--journal", type=str, default="", help="UTF-8 JSONL journal path (required to apply)")
    ks_p.add_argument("--write-sheet", action="store_true", help="Also write Suggested Key/Key Source/Key Sync State")
    ks_p.add_argument("--export-json", type=str, default="", help="Export the key sync report to UTF-8 JSON")

    # vault-folder-plan / execute (canonical destination creation; deduplicated)
    vfp_p = subparsers.add_parser(
        "vault-folder-plan",
        help="Plan missing canonical Vault destination folders (read-only)",
        description=(
            "Derive canonical destinations from stored classifications or an existing route plan, "
            "collapse taxonomy aliases and case variants to one folder, and report exists/create/"
            "duplicate/unknown. Creates nothing and moves nothing."
        ),
    )
    vfp_p.add_argument("--scope", choices=("source", "vault", "destination", "all", "library"), default="all")
    vfp_p.add_argument("--plan", type=str, default="", help="Route/move plan JSON to derive destinations from")
    vfp_p.add_argument(
        "--mapping",
        type=str,
        default="",
        help="Operator-approved alias mapping JSON ({\"aliases\": {alias: \"Parent/Subgenre\"}})",
    )
    vfp_p.add_argument("--export-json", type=str, default="", help="Export the folder plan to UTF-8 JSON")

    vfe_p = subparsers.add_parser(
        "vault-folder-execute",
        help="Create exactly the approved canonical Vault folders, once each",
        description=(
            "Requires the exact plan digest, every planned folder key, a journal, DRY_RUN=false and "
            "VAULT_FOLDER_APPLY_ENABLED=true. Each folder is one attempt, verified by parent read-back; "
            "an unknown outcome is reconciled, never retried. No file is moved."
        ),
    )
    vfe_p.add_argument("--plan", type=str, required=True, help="Folder plan JSON from vault-folder-plan")
    vfe_p.add_argument("--confirm-sha256", type=str, required=True, help="Exact plan preview hash")
    vfe_p.add_argument("--approve-folder-key", action="append", default=[], help="Folder key to approve (repeatable; must equal the plan)")
    vfe_p.add_argument("--journal", type=str, required=True, help="UTF-8 JSONL journal path")
    vfe_p.add_argument("--max-folders", type=int, default=25, help="Per-run creation cap (default: 25)")

    # setup
    subparsers.add_parser("setup", help="Run credential & Google OAuth setup wizard")

    # v2.2.9 candidate: Legacy Metadata Reconciliation & Library Integrity (read-only first)
    laud_p = subparsers.add_parser(
        "legacy-audit",
        help="Read-only legacy metadata inventory, field reconciliation, and folder integrity audit",
        description=(
            "Audit every existing metadata field and folder placement written by earlier versions, "
            "including tracks already inside the Vault. Strictly read-only and offline by default "
            "(zero DB mutations, zero Sheet writes, zero Drive moves, zero network calls). "
            "Opt into read-only live Sheet/Drive inspection via --live-sheet / --live-drive."
        ),
    )
    laud_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    laud_p.add_argument("--file-id", action="append", default=[], help="Exact Drive file ID (repeatable)")
    laud_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    laud_p.add_argument("--run-id", type=str, default="", help="Stable run ID for atomic checkpoint/resume")
    laud_p.add_argument("--previous-audit", type=str, default="", help="Prior field_reconciliation.json for delta/regression tracking")
    laud_p.add_argument("--live-sheet", action="store_true", help="Read-only live Master Sheet + auxiliary tabs + typed BPM audit")
    laud_p.add_argument("--live-drive", action="store_true", help="Read-only live Drive Source & Vault ancestry walk")
    laud_p.add_argument("--tab", type=str, default="Tracks", help="Primary Tracks tab name (default: Tracks)")
    laud_p.add_argument("--max-sheet-rows", type=int, default=0, help="Optional row cap for sheet reads (0 = all)")
    laud_p.add_argument("--pilot-sample", type=int, default=40, help="Stratified pilot selection target size (default: 40)")
    laud_p.add_argument("--redact-public", action="store_true", help="Redact Drive/Sheet IDs in exported reports")
    laud_p.add_argument("--export-dir", type=str, default="", help="Override export root directory")
    laud_p.add_argument("--no-export", action="store_true", help="Skip writing exported JSON/CSV bundle")

    lrev_p = subparsers.add_parser(
        "legacy-review",
        help="Inspect latest (or specified) legacy reconciliation audit findings & tracker (read-only)",
    )
    lrev_p.add_argument("--audit-dir", type=str, default="", help="Specific legacy_reconciliation_* directory (default: latest)")
    lrev_p.add_argument("--export-dir", type=str, default="", help="Override export root for discovery")
    lrev_p.add_argument("--disposition", type=str, default="", help="Filter by disposition (e.g. PROPOSE_CORRECTION, REVIEW_CONFLICT)")
    lrev_p.add_argument("--field", type=str, default="", help="Filter by field (genre, subgenre, bpm, key)")
    lrev_p.add_argument("--flag", type=str, default="", help="Filter by substring match on flags")
    lrev_p.add_argument("--limit", type=int, default=25, help="Maximum items to display (default: 25)")

    lpre_p = subparsers.add_parser(
        "legacy-reconcile-preview",
        help="Generate separate, digest-bound read-only reconciliation proposal queues (never executes)",
    )
    lpre_p.add_argument(
        "--surface",
        choices=("state-registration", "metadata-corrections", "bpm-type-repair", "folder-integrity"),
        default="state-registration",
        help="Strictly separated proposal surface (default: state-registration)",
    )
    lpre_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    lpre_p.add_argument("--file-id", action="append", default=[], help="Exact Drive file ID (repeatable)")
    lpre_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    lpre_p.add_argument("--field", action="append", default=[], help="Allowlist field(s) for metadata-corrections")
    lpre_p.add_argument("--no-aliases", action="store_true", help="Exclude alias normalizations from metadata-corrections")
    lpre_p.add_argument("--max-rows", type=int, default=25, help="Batch/proposal cap (1-25, default: 25)")
    lpre_p.add_argument("--label", type=str, default="legacy_reconcile")
    lpre_p.add_argument("--tab", type=str, default="Tracks")
    lpre_p.add_argument("--live-sheet", action="store_true", help="Read-only live Tracks Sheet snapshot")
    lpre_p.add_argument("--live-drive", action="store_true", help="Read-only live Drive walk")
    lpre_p.add_argument("--export-dir", type=str, default="", help="Override export root directory")

    arec_p = subparsers.add_parser(
        "audit-reconcile",
        help="Reconcile standard library-audit, legacy-audit, guarded executor & Vault folder ambiguity (read-only)",
    )
    arec_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    arec_p.add_argument("--file-id", action="append", default=[], help="Exact Drive file ID (repeatable)")
    arec_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    arec_p.add_argument("--tab", type=str, default="Tracks")
    arec_p.add_argument("--live-sheet", action="store_true", help="Read-only live Tracks Sheet snapshot")
    arec_p.add_argument("--live-drive", action="store_true", help="Read-only live Drive walk")
    arec_p.add_argument(
        "--parent-folder-id-map",
        type=str,
        default="",
        help="Optional JSON file mapping ambiguous canonical parent genre -> verified Vault direct-child folder ID",
    )
    arec_p.add_argument("--export-dir", type=str, default="", help="Override export root directory")
    arec_p.add_argument("--no-export", action="store_true", help="Skip writing exported JSON/CSV bundle")

    # v2.2.9 candidate (freebuff/v229-ai-key-recovery): optional free-only OpenRouter AI verifier
    ais_p = subparsers.add_parser(
        "ai-status",
        help="Show redacted OpenRouter key status, free-only policy, local cache stats, and optional quota check",
    )
    ais_p.add_argument(
        "--check-quota",
        action="store_true",
        help="Explicit opt-in GET /api/v1/key quota check (zero inference calls)",
    )
    ais_p.add_argument(
        "--discover-models",
        action="store_true",
        help="Explicit opt-in GET /api/v1/models check for currently live zero-cost structured free models",
    )
    ais_p.add_argument(
        "--allow-key-file",
        action="store_true",
        help="Allow loading ~/.openrouter_key when OPENROUTER_API_KEY is unset (enforces 0600 regular file)",
    )
    ais_p.add_argument("--export-dir", type=str, default="", help="Override export root for local cache/ledger lookup")

    aiv_p = subparsers.add_parser(
        "ai-verify",
        help="Optional free-only evidence-grounded AI key verifier (offline preview by default, read-only)",
        description=(
            "Key-first evidence-grounded AI verification using OpenRouter free-only models. "
            "Default is strictly offline preview (zero network calls, zero DB/Sheet/Drive mutations). "
            "Pass --allow-network for bounded free-only inference (default max 25 requests including retries)."
        ),
    )
    aiv_p.add_argument("--field", choices=("key", "bpm", "genre", "all"), default="key")
    aiv_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    aiv_p.add_argument("--limit", type=int, default=25, help="Max candidate items to evaluate (default: 25)")
    aiv_p.add_argument("--file-id", action="append", default=[], help="Exact Drive file ID (repeatable)")
    aiv_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    aiv_p.add_argument("--missing-only", action="store_true", help="Restrict to missing-field candidates only")
    aiv_p.add_argument("--conflicts-only", action="store_true", help="Restrict to conflicting-field candidates only")
    aiv_p.add_argument(
        "--mode",
        choices=("evidence-review", "independent-discovery"),
        default="evidence-review",
        help="Mode A evidence-review (default, existing permitted sources) or Mode B independent-discovery",
    )
    aiv_p.add_argument(
        "--model",
        type=str,
        default="nvidia/nemotron-3.5-super-vl:free",
        help="Free-only OpenRouter model ID (or 'auto' to pick from verified live free catalogue)",
    )
    aiv_p.add_argument(
        "--discover-models",
        action="store_true",
        help="Query GET /api/v1/models and verify free structured-output capability before inference",
    )
    aiv_p.add_argument(
        "--max-output-tokens",
        type=int,
        default=2048,
        help="Bounded output token cap per inference call (256..4096, default: 2048)",
    )
    aiv_p.add_argument(
        "--allow-network",
        action="store_true",
        help="Explicit opt-in for bounded free-only OpenRouter inference (default OFF / offline preview)",
    )
    aiv_p.add_argument("--max-requests", type=int, default=25, help="Hard AI inference cap incl. retries (default: 25)")
    aiv_p.add_argument("--max-retrieval-calls", type=int, default=25, help="Separate bounded Mode B retrieval call cap (default: 25)")
    aiv_p.add_argument(
        "--deterministic-first",
        action="store_true",
        help="Resolve clean single-source normalization or clear bundle conflicts locally (0 AI calls) before inference",
    )
    aiv_p.add_argument(
        "--manual-reference-file",
        type=str,
        default="",
        help="Optional user-supplied JSON/CSV manual reference evidence (labelled separately from engine retrieval)",
    )
    aiv_p.add_argument("--refresh", action="store_true", help="Bypass local cache and re-evaluate selected items")
    aiv_p.add_argument("--resume", dest="run_id", type=str, default="", help="Run ID to checkpoint/resume cleanly")
    aiv_p.add_argument("--allow-key-file", action="store_true", help="Allow validated 0600 ~/.openrouter_key fallback")
    aiv_p.add_argument("--export", action="store_true", default=True, help="Auto-export JSON/CSV bundle (default: on)")
    aiv_p.add_argument("--no-export", dest="export", action="store_false", help="Skip writing export bundle")
    aiv_p.add_argument("--export-dir", type=str, default="", help="Override export root directory")

    # v2.2.10 candidate (freebuff/v2210-serper): Serper-first universal metadata intelligence
    sers_p = subparsers.add_parser(
        "serper-status",
        help="Show redacted Serper key presence, opt-in flags, field inventory & cache stats (offline)",
    )
    sers_p.add_argument("--export-dir", type=str, default="", help="Override export root for local cache lookup")
    sers_p.add_argument("--benchmark", type=str, default="", help="Benchmark name for the durable cumulative budget")

    serb_p = subparsers.add_parser(
        "serper-budget",
        help="Show or reconcile the durable cumulative Serper credit budget (offline, no network)",
    )
    serb_p.add_argument("--benchmark", type=str, default="", help="Benchmark name for the durable cumulative budget")
    serb_p.add_argument("--add-probe", action="append", default=[], help="Reconcile a manual probe as LABEL:CREDITS (repeatable)")
    serb_p.add_argument("--note", type=str, default="", help="Optional note stored with added probes")
    serb_p.add_argument("--cap", type=int, default=None, help="Set the cumulative credit cap for this benchmark")

    serpol_p = subparsers.add_parser(
        "serper-pilot-select",
        help="Deterministic read-only Stage D selection of up to 25 exact IDs (no network, no credits)",
    )
    serpol_p.add_argument("--limit", type=int, default=25, help="Maximum exact IDs to select (default: 25)")
    serpol_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    serpol_p.add_argument("--fields", type=str, default="bpm-key", help="Fields that define unresolved/held (default: bpm-key)")
    serpol_p.add_argument("--exclude-id", action="append", default=[], help="Exact ID to exclude (repeatable; e.g. the 3 benchmark IDs)")
    serpol_p.add_argument("--exclude-file", type=str, default="", help="UTF-8 file with IDs to exclude, one per line")
    serpol_p.add_argument("--legacy-regression-id", action="append", default=[], help="Optional separate legacy classification regression ID (kept out of the BPM/key sample)")
    serpol_p.add_argument("--ids-out", type=str, default="", help="Write exact IDs to this new file (refuses to overwrite)")
    serpol_p.add_argument("--export", action="store_true", default=True, help="Write the selection report JSON/CSV (default: on)")
    serpol_p.add_argument("--no-export", dest="export", action="store_false", help="Skip writing the selection report")
    serpol_p.add_argument("--export-dir", type=str, default="", help="Override export root directory")

    serr_p = subparsers.add_parser(
        "serper-research",
        help="Google Metadata Recovery (Serper-first, read-only; dry-run by default, bounded live with --allow-network)",
        description=(
            "Universal metadata discovery via Serper Google Search for missing/disputed fields. "
            "Default is an offline dry-run with zero network calls, zero credits and zero production writes. "
            "Live mode requires --allow-network and SERPER_API_KEY. No Sheet/Drive writes, no AI, no acoustic calls."
        ),
    )
    serr_p.add_argument(
        "--fields",
        type=str,
        default="all",
        help="Field group/name filter: all, bpm-key, genre, release, identity, label, isrc, duration, bpm, key",
    )
    serr_p.add_argument("--scope", choices=("source", "vault", "all"), default="all")
    serr_p.add_argument("--limit", type=int, default=10, help="Max eligible tracks to plan (default: 10)")
    serr_p.add_argument("--file-id", action="append", default=[], help="Exact Drive file ID allowlist (repeatable)")
    serr_p.add_argument("--ids-file", type=str, default="", help="UTF-8 file with one exact file ID per line")
    serr_p.add_argument("--missing-only", action="store_true", default=True, help="Missing fields only (default ON)")
    serr_p.add_argument("--disputed", action="store_true", help="Also include disputed/conflicted fields")
    serr_p.add_argument("--allow-network", action="store_true", help="Explicit opt-in for live bounded Serper queries")
    serr_p.add_argument("--offline", action="store_true", help="Force offline mode: cached results only, zero network")
    serr_p.add_argument("--dry-run", action="store_true", help="Plan only: zero network, zero credits, zero writes")
    serr_p.add_argument("--replay-cache", action="store_true", help="Replay cached responses offline (includes stale cache)")
    serr_p.add_argument("--refresh", action="store_true", help="Bypass fresh cache entries for live queries")
    serr_p.add_argument("--max-credits", "--credits", dest="max_credits", type=int, default=None, help="Per-run hard credit cap (default: config 25; also clamped by the durable cumulative cap)")
    serr_p.add_argument("--batch-size", type=int, default=1, help="Queries per HTTP batch (1-25, owner pilot default: 1)")
    serr_p.add_argument("--benchmark", type=str, default="", help="Benchmark name for the durable cumulative budget")
    serr_p.add_argument("--resume", type=str, default="", help="Run ID to checkpoint/resume cleanly")
    serr_p.add_argument("--export", action="store_true", default=True, help="Auto-export JSON/CSV bundle (default: on)")
    serr_p.add_argument("--no-export", dest="export", action="store_false", help="Skip writing export bundle")
    serr_p.add_argument("--export-dir", type=str, default="", help="Override export root directory")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "process":
        if args.limit < 0 or args.batch_size < 1 or not 0 <= args.cooldown < float("inf"):
            parser.error("process requires a non-negative limit and cooldown and a positive batch size")
        if args.provider and not args.resume:
            parser.error("--provider requires --resume")
        if args.dry_run and args.resume:
            parser.error("--dry-run starts a disposable run")
    if args.command == "run":
        if args.limit < 0 or args.batch_size < 1:
            parser.error("run requires a non-negative limit and a positive batch size")
        if args.max_acoustic_mib <= 0:
            parser.error("run requires a positive --max-acoustic-mib")
    if args.command == "progress":
        if args.interval <= 0:
            parser.error("progress requires a positive --interval")
        if args.width < 0:
            parser.error("progress requires a non-negative --width")
    if args.command == "migrate" and not args.preview and not args.confirm_stopped:
        parser.error("migrate requires --confirm-stopped (or use --preview for a read-only check)")
    config = Config()

    if args.command == "migrate" and args.preview:
        from .core.migration_impact import build_migration_impact, migration_impact_lines

        impact = build_migration_impact(Path(config.db_path))
        for line in migration_impact_lines(impact):
            print(config.redact(line))
        return 0

    if args.command == "setup":
        run_setup_wizard(config)
        return 0

    if args.command == "ai-status":
        st_res = run_ai_status(
            config,
            check_quota=bool(args.check_quota),
            discover_models=bool(args.discover_models),
            allow_file_fallback=bool(args.allow_key_file),
            export_dir=Path(args.export_dir) if args.export_dir else None,
        )
        return 1 if st_res.get("hard_failure") else 0

    if args.command == "serper-status":
        run_serper_status(
            config,
            export_dir=Path(args.export_dir) if args.export_dir else None,
            benchmark=args.benchmark or None,
        )
        return 0

    if args.command == "serper-budget":
        res = run_serper_budget(
            config,
            benchmark=args.benchmark or None,
            add_probes=args.add_probe or [],
            probe_note=args.note or "",
            set_cap=args.cap,
        )
        return 1 if res.get("error") else 0

    if args.command == "serper-pilot-select" and not Path(config.db_path).exists():
        print("HOLD: MusicVault database not found: " + str(config.db_path))
        print("This tool never creates or invents IDs. Create a read-only snapshot first, for example:")
        print("  python3 tools/stage_a_snapshot.py backup <OWNER_STAGE_A_DB> <SAFE_SNAPSHOT_DB>")
        print("  python3 tools/stage_a_snapshot.py check <SAFE_SNAPSHOT_DB>")
        print("  MUSICVAULT_CONFIG_DIR=<CFG_DIR> python3 -m musicvault serper-pilot-select --limit 25 ...")
        return 1

    if args.command == "legacy-review":
        res = run_legacy_review(
            config,
            audit_dir=Path(args.audit_dir) if args.audit_dir else None,
            export_dir=Path(args.export_dir) if args.export_dir else None,
            disposition=args.disposition,
            field=args.field,
            flag=args.flag,
            limit=args.limit,
        )
        return 0 if res.get("status") == "ok" else 1

    try:
        if args.command == "preflight" and not Path(config.db_path).exists():
            # Preflight is strictly read-only: report a missing workspace instead of initialising a
            # new schema (opening a sqlite connection would create the file).
            with database_lock(config.db_path, register_owner=True):
                return dispatch(args, config, Database(config.db_path, initialize=False))
        if args.command in ("process", "run") and args.dry_run:
            with TemporaryDirectory(prefix="musicvault-dry-run-") as directory:
                target = Path(directory) / "library.db"
                snapshot_database(config.db_path, target)
                return run_process_cli(args, config, Database(target))
        if args.command == "progress":
            # Strictly read-only monitor. It deliberately skips `database_lock`, which is exactly
            # what lets it observe a run that holds it: `mode=ro` in Database(read_only=True) makes a
            # write impossible, and no schema migration or additive extension is attempted. With
            # --live it also reads the engine's live progress records, which are plain files, so a
            # missing database is not an error there.
            from .cli.progress_report import run_progress

            db = (
                None
                if args.live and not Path(config.db_path).exists()
                else Database(config.db_path, initialize=False, read_only=True)
            )
            return run_progress(
                config,
                db,
                once=args.once,
                watch=args.watch,
                interval=args.interval,
                width=args.width,
                export_json=Path(args.export_json) if args.export_json else None,
                live=bool(args.live),
            )
        if args.command == "recover-metadata" and not Path(config.db_path).exists():
            print("HOLD: MusicVault database not found: " + str(config.db_path))
            print("Create an isolated snapshot/config directory first; this command never creates a database.")
            return 1
        if args.command == "recover-metadata" and (args.dry_run or not args.allow_network) and Path(config.db_path).exists():
            # Dry-run is strictly read-only and never constructs a network client.
            ro_db = Database(config.db_path, initialize=False, read_only=True)
            return dispatch(args, config, ro_db)
        if args.command in ("legacy-audit", "legacy-reconcile-preview", "audit-reconcile", "ai-verify", "serper-research", "serper-pilot-select") and Path(config.db_path).exists():
            # Strictly read-only: open SQLite mode=ro and skip database_lock so no DB write lock is ever
            # held across network calls or active jobs.
            ro_db = Database(config.db_path, initialize=False, read_only=True)
            return dispatch(args, config, ro_db)
        with database_lock(config.db_path, register_owner=True):
            db = Database(config.db_path, initialize=False)
            version = db.get_schema_version()
            if version > SCHEMA_VERSION:
                raise DatabaseMigrationError("Database schema is newer than this build.")
            if version and version < SCHEMA_VERSION and args.command not in {"status", "backup", "migrate"}:
                raise DatabaseMigrationError("Run musicvault migrate --confirm-stopped after shutting down old processes.")
            if args.command == "status" and version == 1:
                print("Schema 1 database. Back up and migrate after verifying shutdown.")
                return 0
            if not version or args.command == "migrate":
                db = Database(config.db_path)
            elif (
                version == SCHEMA_VERSION
                and args.command not in {"status", "backup"}
                and not (args.command == "replay-research" and not args.apply)
                and not (args.command == "analyze-acoustic" and args.dry_run)
                and not (args.command == "sonovault-cleanup" and not args.apply)
                and not (args.command == "validate" and args.dry_run)
                and args.command != "recover-metadata"
            ):
                db._ensure_additive_v3_extensions()
            if args.command == "migrate":
                print(f"Local schema version {db.get_schema_version()}")
                if db.last_backup_path:
                    print(f"Verified backup: {db.last_backup_path}")
                return 0
            return dispatch(args, config, db)
    except (DatabaseMigrationError, OSError, RuntimeError, ValueError) as exc:
        sys.stderr.write(f"[✗] {config.redact(exc)}\n")
        return 2
    except KeyboardInterrupt:
        return 130


def run_process_cli(args, config, db):
    policy = None if args.inventory_only or args.dry_run else ProviderPolicy(config)
    creds = GoogleAuthManager(config).get_credentials(
        allow_interactive=not args.dry_run, persist_refresh=not args.dry_run,
    )
    if not creds:
        print("Google authentication is required to read Drive inventory.")
        return 2
    drive = DriveService(creds)
    preview = None if args.inventory_only else lambda conn, _run_id: library_report(
        conn, db, config, args, SheetsService(creds), drive,
    )
    result = run_process(config, db, drive, args,
                         drive_factory=lambda: DriveService(creds), policy=policy, preview=preview)
    print(config.redact(result))
    if args.export_json and "coverage" not in result:
        export_safe_json(Path(args.export_json), result, config.known_secrets())
    if args.export_csv and "coverage" not in result:
        rows = [{"role": role, **info} for role, info in result["roots"].items()]
        fields = list(dict.fromkeys(key for row in rows for key in row))
        export_safe_csv(Path(args.export_csv), fields, rows, config.known_secrets())
    return {"failed": 1, "interrupted": 130}.get(result["status"], 0)


def dispatch(args: argparse.Namespace, config: Config, db: Database) -> int:
    try:
        if not args.command:
            main_menu(config, db)
        elif args.command == "clear-quota":
            family = canonical_provider_family(args.provider)
            state = db.get_provider_operational_state(family) or {}
            if state.get("last_status") != "quota_exceeded" or state.get("cooldown_until_utc"):
                print("No unknown quota block to clear for this provider.")
                return 1
            requeued = db.clear_provider_quota_block(family)
            print(f"Cleared the confirmed reset for {family} ({requeued} blocked track(s) re-opened).")
            return 0
        elif args.command == "process":
            return run_process_cli(args, config, db)
        elif args.command == "run":
            # Friendly defaults over the SAME orchestration. Resume and the bounded acoustic stage
            # are on; nothing is applied and an approved apply remains a separate command.
            args.acoustic = not args.no_acoustic
            args.resume = not args.fresh
            args.cooldown = 0.0
            args.concurrency = 1
            args.provider = ""
            return run_process_cli(args, config, db)
        elif args.command == "status":
            run_status(
                config,
                db,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
        elif args.command == "backup":
            bak = run_backup(config, db, label=args.label)
            return 0 if bak else 1
        elif args.command == "scan":
            res = run_scan(
                config,
                db,
                hydrate_after=args.hydrate,
                hydrate_limit=args.limit,
                hydrate_max_mib=args.max_mib,
                allow_full_download=args.allow_full_download,
                verbose=args.verbose,
            )
            return 0 if res.get("status") == "completed" else 1
        elif args.command == "hydrate":
            run_hydrate(
                config,
                db,
                limit=args.limit,
                max_mib=args.max_mib,
                max_file_mib=args.max_file_mib,
                allow_full_download=args.allow_full_download,
                use_sheet=args.use_sheet,
                force_rehydrate=args.force_rehydrate,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
        elif args.command == "research":
            run_research(
                config,
                db,
                limit=args.limit,
                force_refresh=args.force_refresh,
                include_title_only=args.include_title_only,
                enable_wikidata=not args.no_wikidata,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                quiet=args.quiet,
            )
        elif args.command == "research-status":
            run_research_status(
                config,
                db,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                samples=args.samples,
                scope=args.scope,
            )
        elif args.command == "validate":
            ids = list(args.file_id or [])
            if args.ids_file:
                try:
                    ids.extend(
                        line.strip()
                        for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines()
                        if line.strip() and not line.strip().startswith("#")
                    )
                except OSError as exc:
                    print(f"[✗] Could not read --ids-file: {exc}")
                    return 1
            val_res = run_validate(
                config,
                db,
                scope=args.scope,
                limit=args.limit,
                dry_run=args.dry_run,
                max_mib=args.max_mib,
                max_file_mib=args.max_file_mib,
                resume=args.resume,
                file_ids=ids or None,
                verbose=args.verbose,
                quiet=args.quiet,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
            return 1 if val_res.get("mode") == "error" else 0
        elif args.command == "diagnose":
            ids = list(args.file_id or [])
            if args.ids_file:
                try:
                    ids.extend(
                        line.strip()
                        for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines()
                        if line.strip() and not line.strip().startswith("#")
                    )
                except OSError as exc:
                    print(f"[✗] Could not read --ids-file: {exc}")
                    return 1
            dg_res = run_diagnose(
                config,
                db,
                file_ids=ids,
                names=args.name or None,
                verbose=args.verbose,
                quiet=args.quiet,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
            return 1 if dg_res.get("mode") == "error" else 0
        elif args.command == "benchmark-key":
            bk_res = run_benchmark_key(
                config,
                labels_path=Path(args.labels),
                measurements_path=Path(args.measurements),
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                quiet=args.quiet,
            )
            return 1 if bk_res.get("mode") == "error" else 0
        elif args.command == "resolve-preview":
            rsv_ids = list(args.file_id or [])
            if args.ids_file:
                try:
                    rsv_ids.extend(
                        line.strip()
                        for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines()
                        if line.strip() and not line.strip().startswith("#")
                    )
                except OSError as exc:
                    print(f"[✗] Could not read --ids-file: {exc}")
                    return 1
            rsv_res = run_resolve_preview(
                config,
                db,
                file_ids=rsv_ids,
                limit=args.limit,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                quiet=args.quiet,
            )
            return 1 if rsv_res.get("mode") == "error" else 0
        elif args.command == "resolver-parity":
            par_ids = list(args.file_id or [])
            if args.ids_file:
                try:
                    par_ids.extend(
                        line.strip()
                        for line in Path(args.ids_file).read_text(encoding="utf-8").splitlines()
                        if line.strip() and not line.strip().startswith("#")
                    )
                except OSError as exc:
                    print(f"[✗] Could not read --ids-file: {exc}")
                    return 1
            par_res = run_resolver_parity(
                config,
                db,
                file_ids=par_ids,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                quiet=args.quiet,
            )
            if par_res.get("mode") == "error":
                return 1
            return 0 if par_res.get("parity") else 1
        elif args.command == "subgenre-sync":
            sgs_res = run_subgenre_sync(
                config,
                db,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
                validation_json=Path(args.validation_json) if args.validation_json else None,
            )
            if args.apply and not (sgs_res.get("apply") or {}).get("applied"):
                return 1
            return 0
        elif args.command == "manual-classify":
            mc_res = run_manual_classify(
                config,
                db,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            if args.apply and not (mc_res.get("apply") or {}).get("applied"):
                return 1
            return 0
        elif args.command == "manual-subgenre-confirm":
            msc_res = run_manual_subgenre_confirmation(
                config,
                db,
                file_ids=args.file_id or None,
                subgenre=args.subgenre,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            if args.apply and not (msc_res.get("apply") or {}).get("applied"):
                return 1
            return 0
        elif args.command == "metadata-report":
            run_metadata_report(
                config,
                db,
                scope=args.scope,
                file_ids=args.file_id or None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "sheet-setup":
            ss_res = run_sheet_setup(
                config,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
                include_key_columns=args.key_columns,
            )
            if args.apply and not (ss_res.get("apply") or {}).get("applied"):
                return 1
            return 0
        elif args.command == "review-export":
            rve_ids = list(args.file_id or [])
            rve_res = run_review_export(
                config,
                db,
                scope=args.scope,
                file_ids=rve_ids,
                limit=args.limit,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                export_json=Path(args.export_json) if args.export_json else None,
                quiet=args.quiet,
            )
            return 0 if rve_res.get("mode") != "error" else 1
        elif args.command == "review-score":
            rvs_res = run_review_score(
                config,
                labels_path=Path(args.labels),
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                quiet=args.quiet,
            )
            return 0 if rvs_res.get("mode") != "error" else 1
        elif args.command == "recover-research":
            rec_res = run_recover_research(
                config,
                db,
                apply=args.apply,
                create_backup=args.create_backup,
                backup_file=Path(args.backup_file) if args.backup_file else None,
                verbose=args.verbose,
                wide=args.wide,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
            return 1 if rec_res.get("mode") == "error" else 0
        elif args.command == "replay-research":
            rep_res = run_replay_research(
                config,
                db,
                apply=args.apply,
                offline=args.offline,
                scope=args.scope,
                limit=args.limit,
                batch_size=args.batch_size,
                file_ids=args.file_id or None,
                resume=args.resume,
                run_id=args.run_id,
                create_backup=args.create_backup,
                backup_file=Path(args.backup_file) if args.backup_file else None,
                sheet_snapshot=Path(args.sheet_snapshot) if args.sheet_snapshot else None,
                include_disabled_stored_comparison=args.compare_disabled_stored,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                export_review_csv=Path(args.export_review_csv) if args.export_review_csv else None,
            )
            return 1 if rep_res.get("mode") == "error" else 0
        elif args.command == "preview":
            run_preview(
                config,
                db,
                limit=args.limit,
                wide=args.wide,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
        elif args.command == "benchmark":
            cp_path = Path(args.checkpoint) if args.checkpoint else None
            exp_path = Path(args.expected_rows) if args.expected_rows else None
            run_benchmark(
                config,
                db,
                sample_size=args.size,
                checkpoint_path=cp_path,
                expected_rows_path=exp_path,
                wide=args.wide,
                verbose=args.verbose,
            )
        elif args.command == "artist-rules":
            run_artist_rules(
                config,
                db,
                learn=args.learn,
                approve_id=args.approve,
                reject_id=args.reject,
                reason=args.reason,
                sheet_snapshot=Path(args.sheet_snapshot) if args.sheet_snapshot else None,
                export_sheet_csv=Path(args.export_sheet_csv) if args.export_sheet_csv else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
        elif args.command == "sheets-sync":
            run_sheets_sync(
                config,
                db,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                apply_artist_rules=args.apply_artist_rules,
                apply_tracks=args.apply_tracks,
                approved_preview_path=Path(args.approved_preview) if args.approved_preview else None,
                confirm_sha256=args.confirm_sha256,
                rollback_manifest_id=args.rollback_manifest,
                accept_manual_edit_overwrite=args.accept_manual_edit_overwrite,
                verbose=args.verbose,
                max_row_updates=args.max_row_updates,
                file_ids=args.file_id or None,
                writable_fields=[f for f in (args.fields or "").split(",") if f.strip()] or None,
                catalogue_only=args.catalogue_only,
            )
        elif args.command == "preflight":
            run_preflight(
                config,
                db,
                pilot_dir=Path(args.pilot_dir) if args.pilot_dir else None,
                sample_limit=args.sample_limit,
                remote=args.remote,
                export_json=Path(args.export_json) if args.export_json else None,
            )
        elif args.command == "reconcile-pilot":
            run_pilot_reconcile(
                config,
                db,
                sheets_manifest_id=args.sheets_manifest,
                drive_journal_id=args.drive_journal,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                expectations_path=Path(args.expectations) if args.expectations else None,
            )
        elif args.command == "reconcile-id-sets":
            run_reconcile_id_sets(
                config,
                db,
                export_json=Path(args.export_json) if args.export_json else None,
                sample_limit=args.sample_limit,
            )
        elif args.command == "acoustic-audit":
            run_acoustic_audit(
                config,
                db,
                sample_limit=args.sample_limit,
                export_json=Path(args.export_json) if args.export_json else None,
            )
        elif args.command == "move-plan":
            run_move_plan(
                config,
                db,
                export_json=Path(args.export_json) if args.export_json else None,
                max_items=args.max_items,
                allowlist_folder_ids=args.allow_folder_id or None,
                verbose=args.verbose,
            )
        elif args.command == "move-execute":
            run_move_execute(
                config,
                db,
                plan_path=Path(args.plan) if args.plan else None,
                confirm_sha256=args.confirm_sha256,
                max_items=args.max_items,
                journal_path=Path(args.journal) if args.journal else None,
            )
        elif args.command == "move-rollback":
            run_move_rollback(
                config,
                db,
                manifest_id=args.manifest,
                plan_path=Path(args.plan) if args.plan else None,
                confirm_sha256=args.confirm_sha256,
                export_json=Path(args.export_json) if args.export_json else None,
            )
        elif args.command == "move-repair-membership":
            run_move_repair_membership(
                config,
                db,
                manifest_id=args.manifest,
                apply=args.apply,
                journal_path=Path(args.journal) if args.journal else None,
            )
        elif args.command == "routing-explain":
            run_routing_explain(
                config,
                db,
                file_ids=args.file_id,
                ids_file=args.ids_file,
                export_json=Path(args.export_json) if args.export_json else None,
                verbose=args.verbose,
                quiet=args.quiet,
            )
        elif args.command == "route-compare":
            run_route_compare(
                validation_path=Path(args.validation),
                plan_path=Path(args.plan),
                export_json=Path(args.export_json) if args.export_json else None,
                sample_limit=args.sample_limit,
            )
        elif args.command == "parent-route-plan":
            prp_res = run_parent_route_plan(
                config,
                db,
                file_ids=args.file_id,
                ids_file=args.ids_file,
                export_json=Path(args.export_json) if args.export_json else None,
                max_items=args.max_items,
                allowlist_folder_ids=args.allow_folder_id or None,
                verbose=args.verbose,
            )
            if prp_res.get("mode") == "error":
                return 1
            # A plan with no executable item is a refusal, not a success.
            return 0 if (prp_res.get("counts") or {}).get("items") else 1
        elif args.command == "parent-route-execute":
            pre_res = run_parent_route_execute(
                config,
                db,
                plan_path=Path(args.plan) if args.plan else None,
                confirm_sha256=args.confirm_sha256,
                approve_file_ids=args.approve_file_id,
                max_items=args.max_items,
                journal_path=Path(args.journal) if args.journal else None,
            )
            if pre_res.get("mode") == "error":
                return 1
            return 1 if pre_res.get("status") in ("failed", "partial") else 0
        elif args.command == "library-audit":
            run_library_audit(
                config,
                db,
                scope=args.scope,
                file_ids=args.file_id,
                ids_file=args.ids_file,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
                export_summary=Path(args.export_summary) if args.export_summary else None,
                sample_limit=args.sample_limit,
                include_vault_map=not args.no_vault_map,
                folder_limit=args.folder_limit,
            )
            return 0
        elif args.command == "sheet-row-repair":
            srr_res = run_sheet_row_repair(
                config,
                db,
                scope=args.scope,
                file_ids=args.file_id,
                ids_file=args.ids_file,
                apply=args.apply,
                approval_hash=args.approval_hash,
                approve_file_ids=args.approve_file_id,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
                max_items=args.max_items,
            )
            if args.apply:
                apply_res = (srr_res or {}).get("apply") or {}
                return 1 if apply_res.get("status") in (
                    "failed",
                    "partial",
                    "stale_plan",
                    "held_recheck",
                    "unknown_needs_reconcile",
                ) else 0
            return 0
        elif args.command == "parent-route-batch-plan":
            prb_res = run_parent_route_batch_plan(
                config,
                db,
                scope=args.scope,
                file_ids=args.file_id,
                ids_file=args.ids_file,
                max_items=args.max_items,
                allowlist_folder_ids=args.allow_folder_id or None,
                mapping_path=args.mapping or None,
                export_json=Path(args.export_json) if args.export_json else None,
                verbose=args.verbose,
            )
            if prb_res.get("mode") == "error":
                return 1
            return 0 if (prb_res.get("counts") or {}).get("items") else 1
        elif args.command == "parent-route-batch-execute":
            prbe_res = run_parent_route_batch_execute(
                config,
                db,
                plan_path=Path(args.plan),
                confirm_sha256=args.confirm_sha256,
                approve_file_ids=args.approve_file_id,
                journal_path=Path(args.journal),
            )
            if prbe_res.get("mode") == "error":
                return 1
            return 1 if prbe_res.get("status") in ("failed", "partial") else 0
        elif args.command == "parent-route-batch-rollback":
            prbr_res = run_parent_route_batch_rollback(
                config,
                db,
                manifest_id=args.journal_manifest,
                export_json=Path(args.export_json) if args.export_json else None,
                confirm_sha256=args.confirm_sha256,
                journal_path=Path(args.journal) if args.journal else None,
            )
            if args.confirm_sha256:
                apply_res = (prbr_res or {}).get("apply") or {}
                return 1 if apply_res.get("status") in ("failed", "partial", "unknown_needs_reconcile") else 0
            return 0
        elif args.command == "master-parent-plan":
            mpp_res = run_master_parent_plan(
                config,
                db,
                mode=args.mode,
                limit=args.limit or None,
                scope=args.scope,
                field_level=args.field_level,
                file_ids=args.file_id or None,
                export_json=Path(args.export_json) if args.export_json else None,
                verbose=args.verbose,
            )
            if mpp_res.get("mode") == "error":
                return 1
            return 0 if (mpp_res.get("counts") or {}).get("items") else 1
        elif args.command == "master-parent-execute":
            mpe_res = run_master_parent_execute(
                config,
                db,
                plan_path=Path(args.plan),
                confirm_sha256=args.confirm_sha256,
                approve_file_ids=args.approve_file_id or None,
                approve_folder_keys=args.approve_folder_key or None,
                journal_path=Path(args.journal),
                batch_size=args.batch_size,
            )
            if mpe_res.get("mode") == "error":
                return 1
            return 1 if mpe_res.get("status") in ("failed", "partial") else 0
        elif args.command == "master-parent-reconcile":
            mpr_res = run_master_parent_reconcile(
                config,
                db,
                manifest_id=args.journal_manifest,
                journal_path=Path(args.journal) if args.journal else None,
            )
            return 1 if mpr_res.get("mode") == "error" else 0
        elif args.command == "master-parent-rollback":
            mpb_res = run_master_parent_rollback(
                config,
                db,
                manifest_id=args.journal_manifest,
                confirm_sha256=args.confirm_sha256,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            apply_res = (mpb_res or {}).get("apply") or {}
            return 1 if apply_res.get("status") in ("failed", "partial") else 0
        elif args.command == "master-sheets-plan":
            msp_res = run_master_sheet_plan(
                config,
                db,
                fields=args.fields,
                file_ids=args.file_id or None,
                catalogue_only=args.catalogue_only,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0 if msp_res.get("row_count") is not None else 1
        elif args.command == "master-sheets-execute":
            mse_res = run_master_sheet_execute(
                config,
                db,
                plan_path=Path(args.plan),
                confirm_sha256=args.confirm_sha256,
                journal_path=Path(args.journal),
                batch_size=args.batch_size,
            )
            return 1 if mse_res.get("status") in ("failed", "partial") else 0
        elif args.command == "master-sheets-rollback":
            msb_res = run_master_sheet_rollback(
                config,
                db,
                manifest_id=args.journal_manifest,
                confirm_sha256=args.confirm_sha256,
                accept_manual_edit_overwrite=args.accept_manual_edit_overwrite,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            apply_res = (msb_res or {}).get("apply") or {}
            return 1 if apply_res.get("status") in ("failed", "partial") else 0
        elif args.command == "master-progress":
            run_master_progress(
                config,
                db,
                manifest_id=args.journal_manifest,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "metadata-recovery-plan":
            run_evidence_recovery_plan(
                config,
                db,
                scope=args.scope,
                fields=args.fields or None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "metadata-recovery-apply":
            mra_res = run_evidence_recovery_apply(
                config,
                db,
                plan_path=Path(args.plan),
                confirm_sha256=args.confirm_sha256,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 1 if mra_res.get("mode") == "error" else 0
        elif args.command == "key-hold-audit":
            run_key_hold_audit(
                config,
                db,
                scope=args.scope,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "key-only-recovery":
            kor_res = run_key_only_recovery(
                config,
                db,
                scope=args.scope,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal_path=Path(args.journal) if args.journal else None,
                allow_local_apply=args.allow_local_apply,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            apply_res = (kor_res or {}).get("apply") or {}
            return 1 if apply_res.get("status") in ("refused", "failed") else 0
        elif args.command == "tempo-audit":
            run_tempo_audit(
                config,
                db,
                scope=args.scope,
                sample_limit=args.sample_limit,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "hdrr-policy-audit":
            run_hdrr_policy_audit(
                config,
                db,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "completion-report":
            run_completion_dashboard(
                config,
                db,
                scope=args.scope,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
            return 0
        elif args.command == "eligibility-compare":
            run_eligibility_comparison(
                config,
                db,
                scope=args.scope,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "subgenre-dropdown":
            run_subgenre_dropdown(config, db)
            return 0
        elif args.command == "subgenre-plan":
            sp_res = run_subgenre_plan(
                config,
                db,
                scope=args.scope,
                max_items=args.max_items,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 1 if sp_res.get("mode") == "error" else 0
        elif args.command == "subgenre-execute":
            se_res = run_subgenre_execute(
                config,
                db,
                plan_path=Path(args.plan),
                confirm_sha256=args.confirm_sha256,
                approve_file_ids=args.approve_file_id or None,
                approve_folder_keys=args.approve_folder_key or None,
                journal_path=Path(args.journal),
                batch_size=args.batch_size,
            )
            return 1 if se_res.get("status") in ("failed", "partial") else 0
        elif args.command == "subgenre-rollback":
            sr_res = run_subgenre_rollback(
                config,
                db,
                manifest_id=args.journal_manifest,
                confirm_sha256=args.confirm_sha256,
                journal_path=Path(args.journal) if args.journal else None,
            )
            apply_res = (sr_res or {}).get("apply") or {}
            return 1 if apply_res.get("status") in ("failed", "partial") else 0
        elif args.command == "inventory-reconcile":
            irc_res = run_inventory_reconcile(
                config,
                db,
                sample_limit=args.sample_limit,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 1 if irc_res.get("mode") == "error" else 0
        elif args.command == "suggestion-sync":
            sug_res = run_suggestion_sync(
                config,
                db,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal_path=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
                max_rows=args.max_rows,
                file_ids=args.file_id,
            )
            applied = (sug_res.get("apply") or {}) if isinstance(sug_res, dict) else {}
            if applied and not applied.get("applied", applied.get("status") in ("applied_verified",)):
                return 1
            return 0
        elif args.command == "acoustic-modes":
            run_acoustic_modes(
                config,
                db,
                mode=args.mode,
                scope=args.scope,
                requested=args.request or None,
                export=args.export,
                limit=args.limit,
            )
            return 0
        elif args.command == "catalogue-authority":
            run_catalogue_authority(
                config,
                db,
                file_id=args.file_id or None,
                scope=args.scope,
                export=args.export,
            )
            return 0
        elif args.command == "research-plan":
            run_research_plan(
                config, db, scope=args.scope, export=args.export, limit=args.limit
            )
            return 0
        elif args.command == "hdrr-authority":
            run_hdrr_authority(
                config,
                db,
                suggestions_path=Path(args.suggestions) if args.suggestions else None,
                include_fixtures=args.include_fixtures,
                export=args.export,
            )
            return 0
        elif args.command == "authority-report":
            run_authority_report(
                config, db, scope=args.scope, export=args.export, limit=args.limit
            )
            return 0
        elif args.command == "sheet-field-plan":
            run_sheet_field_plan(
                config,
                db,
                scope=args.scope,
                export=args.export,
                limit=args.limit,
                live=args.live,
                apply=args.apply,
                confirm_sha256=args.confirm_sha256,
                max_rows=args.max_rows,
            )
            return 0
        elif args.command == "parent-plan":
            run_parent_plan(
                config,
                db,
                scope=args.scope,
                export=args.export,
                limit=args.limit,
                live_folders=args.live_folders,
                verify_limit=args.verify_limit,
            )
            return 0
        elif args.command == "sheet-batches":
            run_sheet_batches(
                config,
                db,
                action=args.action,
                scope=args.scope,
                max_rows=args.max_rows,
                max_batches=args.max_batches,
                selected_file_ids=args.file_id or None,
                fields=args.field or None,
                fill_only=bool(args.fill_only),
                queue_path=Path(args.queue_path) if args.queue_path else None,
                journal_path=Path(args.journal) if args.journal else None,
                confirm_sha256=args.confirm_sha256,
                batch_id=args.batch_id,
                label=args.label,
                tab=args.tab,
                export=args.export,
            )
            return 0
        elif args.command == "bpm-type-audit":
            run_bpm_type_audit(
                config,
                db,
                tab=args.tab,
                propose_repair=bool(args.propose_repair),
                selected_file_ids=args.file_id or None,
                max_rows=args.max_rows,
                label=args.label,
                export=args.export,
            )
            return 0
        elif args.command == "trust-benchmark":
            run_trust_benchmark(
                config,
                db,
                reference_path=Path(args.reference) if args.reference else None,
                scope=args.scope,
                export=args.export,
            )
            return 0
        elif args.command == "genre-quality":
            run_genre_quality(config, db, scope=args.scope, export=args.export)
            return 0
        elif args.command == "work-report":
            run_work_report(config, db, export=args.export)
            return 0
        elif args.command == "export-status":
            run_export_status(config, override=Path(args.dir) if args.dir else None)
            return 0
        elif args.command == "guided-advance":
            run_guided_workflow(
                config,
                db,
                scope=args.scope,
                approve=args.approve or None,
                apply=args.apply,
                export=args.export,
            )
            return 0
        elif args.command == "analyze-acoustic":
            ac_res = run_analyze_acoustic(
                config,
                db,
                scope=args.scope,
                folder_id=args.folder_id,
                file_ids=args.file_id or None,
                limit=args.limit,
                max_mib=args.max_mib,
                max_file_mib=args.max_file_mib,
                force=args.force,
                reanalyze_outdated=args.reanalyze_outdated,
                hydrate_headers=not args.no_hydrate_headers,
                header_cap_kib=args.header_cap_kib,
                dry_run=args.dry_run,
                plan_only=args.plan_only,
                verbose=args.verbose,
                export_json=Path(args.export_json) if args.export_json else None,
                export_csv=Path(args.export_csv) if args.export_csv else None,
            )
            return 1 if ac_res.get("mode") == "error" else 0
        elif args.command == "sonovault-cleanup":
            sv_res = run_sonovault_cleanup(
                config,
                db,
                apply=args.apply,
                create_backup=args.create_backup,
                backup_file=Path(args.backup_file) if args.backup_file else None,
                purge_all_free_tier=args.purge_all_free_tier,
                sheet_snapshot=Path(args.sheet_snapshot) if args.sheet_snapshot else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 1 if sv_res.get("mode") == "error" else 0
        elif args.command == "providers":
            run_providers(
                config, export_json=Path(args.export_json) if args.export_json else None
            )
            return 0
        elif args.command == "reliability":
            rel_res = run_reliability(
                config,
                db,
                scope=args.scope,
                export_json=Path(args.export_json) if args.export_json else None,
                reconcile_run_ids=args.reconcile_run_id or None,
                journal=Path(args.journal) if args.journal else None,
            )
            rec = rel_res.get("reconcile") or {}
            return 1 if rec.get("status") in ("refused", "failed") else 0
        elif args.command == "key-recovery":
            krc_res = run_key_recovery(
                config,
                db,
                scope=args.scope,
                file_ids=args.file_id or None,
                limit=args.limit,
                research=bool(args.research or args.execute_research),
                execute_research=args.execute_research,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal=Path(args.journal) if args.journal else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            if args.apply:
                apply_res = krc_res.get("apply") or {}
                return 1 if apply_res.get("status") in ("refused", "failed") else 0
            return 0
        elif args.command == "recover-metadata":
            rec_res = run_recover_metadata(
                config,
                db,
                ids_file=Path(args.ids_file) if args.ids_file else None,
                file_ids=args.file_id or None,
                selection_json=Path(args.selection_json) if args.selection_json else None,
                expected_selection_sha256=args.expected_selection_sha256,
                expected_count=args.expected_count,
                fields=args.fields,
                provider=args.provider,
                dry_run=bool(args.dry_run or not args.allow_network),
                allow_network=bool(args.allow_network),
                max_initial=args.max_initial,
                max_refinements=args.max_refinements,
                output_dir=Path(args.output_dir) if args.output_dir else None,
                copy_to_dirs=[Path(p) for p in (args.copy_to_dir or [])],
            )
            return int(rec_res.get("exit_code") or 0)
        elif args.command == "key-override":
            run_key_override(
                config,
                db,
                file_id=args.file_id,
                key=args.key,
                note=args.note,
                clear=args.clear,
                list_all=args.list,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "key-sync":
            ks_res = run_key_sync(
                config,
                db,
                apply=args.apply,
                approval_hash=args.approval_hash,
                journal=Path(args.journal) if args.journal else None,
                write_sheet=args.write_sheet,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            if args.apply:
                locks = ks_res.get("locks") or {}
                sheet = ks_res.get("sheet") or {}
                if locks.get("status") == "refused" or sheet.get("status") == "refused":
                    return 1
            return 0
        elif args.command == "vault-folder-plan":
            run_vault_folder_plan(
                config,
                db,
                scope=args.scope,
                plan_path=Path(args.plan) if args.plan else None,
                mapping_path=Path(args.mapping) if args.mapping else None,
                export_json=Path(args.export_json) if args.export_json else None,
            )
            return 0
        elif args.command == "vault-folder-execute":
            vfe_res = run_vault_folder_execute(
                config,
                db,
                plan_path=Path(args.plan),
                confirm_sha256=args.confirm_sha256,
                approve_folder_keys=args.approve_folder_key or None,
                journal=Path(args.journal),
                max_folders=args.max_folders,
            )
            return 1 if vfe_res.get("status") in ("refused", "failed", "partial") else 0
        elif args.command == "legacy-audit":
            run_legacy_audit(
                config,
                db,
                scope=args.scope,
                file_ids=args.file_id or None,
                ids_file=Path(args.ids_file) if args.ids_file else None,
                run_id=args.run_id or None,
                previous_audit=Path(args.previous_audit) if args.previous_audit else None,
                live_sheet=bool(args.live_sheet),
                live_drive=bool(args.live_drive),
                tab=args.tab,
                max_sheet_rows=args.max_sheet_rows,
                pilot_sample_size=args.pilot_sample,
                redact_public=bool(args.redact_public),
                export=not bool(args.no_export),
                export_dir=Path(args.export_dir) if args.export_dir else None,
            )
            return 0
        elif args.command == "legacy-reconcile-preview":
            run_legacy_reconcile_preview(
                config,
                db,
                surface=args.surface,
                scope=args.scope,
                file_ids=args.file_id or None,
                ids_file=Path(args.ids_file) if args.ids_file else None,
                fields=args.field or None,
                include_aliases=not bool(args.no_aliases),
                max_rows=args.max_rows,
                label=args.label,
                tab=args.tab,
                live_sheet=bool(args.live_sheet),
                live_drive=bool(args.live_drive),
                export_dir=Path(args.export_dir) if args.export_dir else None,
            )
            return 0
        elif args.command == "audit-reconcile":
            run_audit_reconcile(
                config,
                db,
                scope=args.scope,
                file_ids=args.file_id or None,
                ids_file=Path(args.ids_file) if args.ids_file else None,
                tab=args.tab,
                live_sheet=bool(args.live_sheet),
                live_drive=bool(args.live_drive),
                parent_folder_id_map_file=Path(args.parent_folder_id_map) if args.parent_folder_id_map else None,
                export=not bool(args.no_export),
                export_dir=Path(args.export_dir) if args.export_dir else None,
            )
            return 0
        elif args.command == "ai-verify":
            aiv_res = run_ai_verify(
                config,
                db,
                field=args.field,
                scope=args.scope,
                limit=args.limit,
                file_ids=args.file_id or None,
                ids_file=Path(args.ids_file) if args.ids_file else None,
                missing_only=bool(args.missing_only),
                conflicts_only=bool(args.conflicts_only),
                mode=args.mode,
                model_id=args.model,
                allow_network=bool(args.allow_network),
                discover_models=bool(args.discover_models),
                max_output_tokens=args.max_output_tokens,
                max_requests=args.max_requests,
                max_retrieval_calls=args.max_retrieval_calls,
                deterministic_first=bool(args.deterministic_first),
                manual_reference_file=Path(args.manual_reference_file) if args.manual_reference_file else None,
                refresh_cache=bool(args.refresh),
                run_id=args.run_id or None,
                export=bool(args.export),
                export_dir=Path(args.export_dir) if args.export_dir else None,
                allow_file_fallback=bool(args.allow_key_file),
            )
            return 1 if (aiv_res.get("manifest") or {}).get("hard_failure") else 0
        elif args.command == "serper-research":
            ser_res = run_serper_research(
                config,
                db,
                fields=args.fields,
                scope=args.scope,
                limit=args.limit,
                file_ids=args.file_id or None,
                ids_file=Path(args.ids_file) if args.ids_file else None,
                include_disputed=bool(args.disputed),
                missing_only=bool(args.missing_only),
                allow_network=bool(args.allow_network),
                offline=bool(args.offline),
                dry_run=bool(args.dry_run),
                refresh_cache=bool(args.refresh),
                cache_replay=bool(args.replay_cache),
                max_credits=args.max_credits,
                batch_size=args.batch_size,
                resume=args.resume or None,
                export=bool(args.export),
                export_dir=Path(args.export_dir) if args.export_dir else None,
                benchmark=args.benchmark or None,
            )
            return serper_research_exit_code(ser_res)
        elif args.command == "serper-pilot-select":
            pol_res = run_serper_pilot_select(
                config,
                db,
                limit=args.limit,
                scope=args.scope,
                fields=args.fields,
                exclude_ids=args.exclude_id or None,
                exclude_file=Path(args.exclude_file) if args.exclude_file else None,
                legacy_regression_ids=args.legacy_regression_id or None,
                ids_file_out=Path(args.ids_out) if args.ids_out else None,
                export=bool(args.export),
                export_dir=Path(args.export_dir) if args.export_dir else None,
            )
            if pol_res.get("error") or pol_res.get("ids_file_error") or pol_res.get("query_guard_failures"):
                return 1
            exported = pol_res.get("exported_files") or {}
            if exported.get("error"):
                return 2
            return 0
    except KeyboardInterrupt:
        print("\n[i] Interrupted cleanly (Ctrl+C). Saved checkpoints preserved.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
