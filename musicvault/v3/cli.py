"""MusicVault V3 CLI (`musicvault v3 ...`) and menu integration."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import LEGACY_SHEET_ID, V3_PACKAGE_VERSION, V3_SHEET_TITLE
from .audit import audit_legacy, snapshot_sqlite
from .config import V3Config, legacy_config_dir
from .drive_live import GoogleDriveTransport, capture_drive_roots_readonly
from .export import (
    ExportError,
    compact_summary,
    recover_pending_exports,
    resolve_results_dir,
    unique_output_path,
    verify_export_location,
    write_csv_unique,
    write_json_unique,
)
from .filename_clean import (
    EXECUTION_CONFIRM_PHRASE,
    FilenameHold,
    execute_filename_plan,
    plan_filename_cleansing_from_db,
    rollback_filename_renames,
)
from .migrate import (
    CUTOVER_CONFIRMATION,
    MigrationError,
    MigrationHold,
    compare_migrations,
    cutover_preflight,
    deterministic_snapshot,
    dry_run_migration,
    execute_cutover,
    migrate_legacy,
    rollback_v3_config,
    validate_migration,
)
from .organise import (
    FULL_RUN_APPROVAL_REQUIRED_MESSAGE,
    FULL_RUN_CONFIRM_PHRASE,
    OrganisationError,
    OrganisationHold,
    SimulatedDriveTransport,
    execute_organisation,
    plan_organisation,
    persist_plan,
    rollback_organisation,
)
from .production_batch import (
    DEFAULT_TRANSPORT_CHUNK_SIZE,
    MAX_PRODUCTION_BATCH_IDS,
    PATH_REPAIR_CONFIRM_PHRASE,
    PRODUCTION_BATCH_CONFIRM_PHRASE,
    PRODUCTION_SCOPE_SOURCE_ONLY,
    ProductionBatchError,
    ProductionBatchHold,
    apply_production_path_repair,
    build_source_manifest,
    execute_production_batch,
    load_folder_index_from_capture,
    manifest_csv_rows,
    preview_csv_rows,
    preview_production_batch,
    preview_production_path_repair,
    reconcile_production_batch,
)
from .duplicate_control import DuplicateReviewError, build_duplicate_review, duplicate_review_csv_rows
from .recovery_control import (
    EXECUTION_CONFIRM_PHRASE as RECOVERY_CONFIRM_PHRASE,
    MAX_EXECUTION_IDS as RECOVERY_MAX_EXECUTION_IDS,
    RecoveryError,
    RecoveryHold,
    build_recovery_plan,
    execute_recovery_plan,
)
from .resolver import resolve_file
from .service import V3Service, V3ServiceError, V3ServiceHold
from .sheet_control import (
    MAX_SHEET_PRODUCTION_BATCH_ROWS,
    MAX_SHEET_ROWS_PER_RUN,
    SHEET_PRODUCTION_CHUNK_ROWS,
    SHEET_SYNC_CONFIRM_PHRASE,
    SheetControlError,
    SheetControlHold,
    preview_sheet_exact,
    preview_sheet_production_batch,
    preview_subgenre_dropdowns,
    production_sheet_preview_csv_rows,
    _public_preview as _sheet_public_preview,
    sync_sheet_exact,
    sync_sheet_production_batch,
)
from .sheet_v2 import FakeSheetTransport, GoogleSheetTransport, SheetV2Error, ensure_sheet_v2, sync_sheet_v2
from .util import canonical_json, sha256_file, utc_iso, write_json


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=False, default=str))


def _load_incoming_preview(path_text: str) -> List[Dict[str, Any]]:
    """Load existing read-only incoming capture rows for preview-only comparison."""
    if not str(path_text or "").strip():
        return []
    data = json.loads(Path(path_text).expanduser().read_text(encoding="utf-8"))
    incoming = data.get("incoming") if isinstance(data, dict) else None
    raw_items = []
    if isinstance(incoming, dict):
        raw_items = incoming.get("parsed_names") or []
    elif isinstance(incoming, list):
        raw_items = incoming
    elif isinstance(data, dict):
        raw_items = data.get("parsed_names") or data.get("items") or []
    out: List[Dict[str, Any]] = []
    for row in raw_items or []:
        if not isinstance(row, dict):
            continue
        fid = str(row.get("file_id") or row.get("incoming_file_id") or "")
        name = str(row.get("name") or row.get("incoming_name") or "")
        if not fid or not name:
            continue
        out.append({
            "file_id": fid, "file_name": name, "cohort": "incoming_preview", "preview_only": True,
            "parent_key": "incoming_preview_only:electric_fox",
            "observed_parent_id": "", "observed_path": f"Electric Fox/{name}",
            "embedded_artist": str(row.get("parsed_artist") or ""),
            "embedded_title": str(row.get("parsed_title") or ""),
            "embedded_version": "", "embedded_isrc": "",
            "md5": str(row.get("incoming_md5") or row.get("md5") or ""),
            "size": int(row.get("incoming_size_bytes") or row.get("size") or 0),
            "root_role": "incoming_preview", "membership_status": "pending_ingest_review",
            "manual_locks": [],
        })
    return out


def _filename_preview_rows(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for it in items:
        rows.append({
            "cohort": it.get("cohort"), "preview_only": it.get("preview_only"),
            "file_id": it.get("file_id"), "parent_id": it.get("parent_id"),
            "parent_key": (it.get("collision_checks") or {}).get("parent_key") or it.get("parent_key"),
            "root_role": it.get("root_role"), "current_filename": it.get("current_filename"),
            "observed_path": it.get("observed_path"), "proposed_filename": it.get("proposed_filename"),
            "resulting_path": it.get("resulting_path"), "changed": it.get("changed"),
            "status": it.get("status"), "actionable": it.get("actionable"),
            "transformations": canonical_json(it.get("transformations") or []),
            "artist_confidence": it.get("artist_confidence"), "artist_action": it.get("artist_action"),
            "artist_evidence": canonical_json(it.get("artist_evidence") or {}),
            "version_confidence": it.get("version_confidence"),
            "version_evidence": canonical_json(it.get("version_evidence") or {}),
            "hold_reasons": canonical_json(it.get("hold_reasons") or []),
            "blocking_holds": canonical_json(it.get("blocking_holds") or []),
            "collision": (it.get("collision_checks") or {}).get("collision"),
            "collisions": canonical_json((it.get("collision_checks") or {}).get("collisions") or []),
            "valid_filename": (it.get("collision_checks") or {}).get("valid_filename"),
            "extension_before": it.get("extension_before"), "extension_after": it.get("extension_after"),
            "current_md5": it.get("current_md5"), "current_size": it.get("current_size"),
            "current_content_version": it.get("content_version"),
            "orientation": it.get("orientation"), "manual_locks": canonical_json(it.get("manual_locks") or []),
            "auto_action": "none_no_live_rename_executed_in_this_preview" if it.get("changed") else "none",
        })
    return rows


def _load_excluded_ids(path_text: str) -> List[str]:
    raw = str(path_text or "").strip()
    if not raw:
        return []
    p = Path(raw).expanduser()
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        ids = data.get("completed_ids") or data.get("ids") or []
    elif isinstance(data, list):
        ids = data
    else:
        ids = []
    return [str(x).strip() for x in ids if str(x).strip()]


def _recovery_csv_rows(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for entry in plan.get("eligible_rows") or []:
        for c in entry.get("changes") or []:
            rows.append({
                "file_id": entry.get("file_id", ""),
                "file_name": entry.get("file_name", ""),
                "role": entry.get("role", ""),
                "field": c.get("field", ""),
                "before_value": (c.get("before") or {}).get("value", ""),
                "before_state": (c.get("before") or {}).get("state", ""),
                "before_confidence": (c.get("before") or {}).get("confidence", ""),
                "before_reason": (c.get("before") or {}).get("reason", ""),
                "preview_value": (c.get("preview") or {}).get("value", ""),
                "preview_state": (c.get("preview") or {}).get("state", ""),
                "preview_confidence": (c.get("preview") or {}).get("confidence", ""),
                "preview_reason": (c.get("preview") or {}).get("reason", ""),
                "eligible_digest": plan.get("eligible_digest", ""),
                "auto_action": "none_no_metadata_recovery_write_in_this_preview",
            })
    return rows


def _resolve_v3_sheet_id(args: argparse.Namespace, svc: V3Service) -> str:
    configured = (svc.config.sheet_id_v2 or "").strip()
    requested = str(getattr(args, "sheet_id", "") or "").strip()
    if configured and requested and requested != configured:
        raise SheetControlHold("sheet_id_override_not_permitted_for_bound_v3_sheet")
    sid = requested or configured
    if not sid:
        raise SheetControlHold("no_v3_sheet_id_configured")
    if sid == svc.config.legacy_sheet_id or sid == LEGACY_SHEET_ID:
        raise SheetControlHold("refusing_legacy_sheet_id")
    return sid


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config-dir", default="", help="Isolated V3 config directory (default ~/.config/musicvault-v3).")
    p.add_argument("--db", default="", help="Explicit V3 SQLite database path.")
    p.add_argument("--json", action="store_true", help="Print JSON output.")


def _service(args: argparse.Namespace) -> V3Service:
    cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
    return V3Service(cfg)


def _local_main(argv: List[str]) -> int:
    try:
        from .local_server import main as local_main
    except Exception as exc:  # optional [local-app] dependency error must be explicit
        print(f"Local app requires the optional [local-app] dependencies: pip install 'musicvault[local-app]' ({exc})", file=sys.stderr)
        return 1
    return local_main(argv)


def _resolve_token_path(args: argparse.Namespace, config: V3Config) -> Path:
    raw = str(getattr(args, "token_path", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    if config.token_path.exists():
        return config.token_path
    # Read-only fallback to the existing owner token; never copies or exposes secrets.
    legacy_token = legacy_config_dir() / "token.json"
    if legacy_token.exists():
        return legacy_token
    return config.token_path


def add_v3_parser(subparsers: Any) -> argparse.ArgumentParser:
    v3 = subparsers.add_parser(
        "v3",
        help="MusicVault v3.0.3.3 controlled release: bounded production batches, non-acoustic resolver, Sheet V2, exports",
        description=(
            "MusicVault v3.0.3.3 controlled production release. No acoustic subsystem exists in V3. Mutations remain "
            "scoped and disabled by default; owner cutover confirmation remains "
            f"--owner-confirm {CUTOVER_CONFIRMATION!r}."
        ),
    )
    sub = v3.add_subparsers(dest="v3_command")

    p = sub.add_parser("status", help="Show V3 identity, schema, integrity and safety gates")
    _add_common(p)

    p = sub.add_parser("snapshot", help="Take a consistent read-only SQLite snapshot (backup API)")
    _add_common(p)
    p.add_argument("--source-db", default=str(legacy_config_dir() / "musicvault.db"))
    p.add_argument("--out", required=True)

    p = sub.add_parser("audit", help="Read-only legacy baseline audit with optional captured Sheet/inventory JSON")
    _add_common(p)
    p.add_argument("--source-db", default=str(legacy_config_dir() / "musicvault.db"))
    p.add_argument("--sheet-json", default="", help="Read-only captured legacy Sheet JSON")
    p.add_argument("--inventory-json", default="", help="Read-only captured Drive inventory JSON")
    p.add_argument("--export-dir", default="", help="Optional explicit output dir override")
    p.add_argument("--run-stamp", default="", help="Run label encoded into unique audit export filenames")

    p = sub.add_parser("migrate-dry-run", help="Inspect legacy source and target safety without writing")
    _add_common(p)
    p.add_argument("--source-db", default=str(legacy_config_dir() / "musicvault.db"))
    p.add_argument("--target-db", default="", help="Fresh side-by-side V3 target path")

    p = sub.add_parser("migrate", help="Create/continue a fresh side-by-side V3 staging database from a legacy snapshot")
    _add_common(p)
    p.add_argument("--source-db", default=str(legacy_config_dir() / "musicvault.db"))
    p.add_argument("--target-db", default="", help="Fresh side-by-side V3 target path (never legacy DB)")
    p.add_argument("--mode", choices=("staging", "migrate", "resume"), default="staging")
    p.add_argument("--archive-dir", default="")
    p.add_argument("--run-id", default="")

    p = sub.add_parser("migrate-validate", help="Validate V3 target accounting, integrity, FKs, locks and exclusions")
    _add_common(p)
    p.add_argument("--target-db", default="")
    p.add_argument("--source-db", default="")

    p = sub.add_parser("migrate-compare", help="Deterministic compare of two V3 migration runs")
    _add_common(p)
    p.add_argument("--db-a", required=True)
    p.add_argument("--db-b", required=True)

    p = sub.add_parser("resolve", help="Re-resolve non-acoustic evidence offline (all files or exact IDs)")
    _add_common(p)
    p.add_argument("--file-id", action="append", default=[])
    p.add_argument("--preview", action="store_true", help="Compute would-be resolutions read-only; no DB/cache writes")

    p = sub.add_parser("lock", help="Set or clear an explicit manual lock (authoritative; conflict warnings visible)")
    _add_common(p)
    p.add_argument("--file-id", required=True)
    p.add_argument("--field", required=True, choices=("genre", "subgenre", "bpm", "key"))
    p.add_argument("--value", default="")
    p.add_argument("--clear", action="store_true")
    p.add_argument("--note", default="")

    p = sub.add_parser("plan-organisation", help="Build the canonical deterministic organisation plan (never moves)")
    _add_common(p)
    p.add_argument("--vault-root-id", default="")
    p.add_argument("--source-root-id", default="")
    p.add_argument("--persist", action="store_true", help="Persist planning state only (no moves)")
    p.add_argument("--export", action="store_true", help="Export plan JSON to the automatic export directory")

    p = sub.add_parser("execute-organisation", help="Execute an exact digest-bound plan with verified live transport (owner gate only)")
    _add_common(p)
    p.add_argument("--plan-digest", required=True)
    p.add_argument("--vault-root-id", default="")
    p.add_argument("--source-root-id", default="")
    p.add_argument("--confirm-execute", action="store_true")
    p.add_argument("--owner-move-confirm", default="", help="Must equal 'EXECUTE ORGANISATION MOVES'")
    p.add_argument("--token-path", default="")
    p.add_argument("--batch-size", type=int, default=50, help="Transport chunk size inside an explicit execution (never expands the subset; legacy full-run is still unbounded and requires explicit full-run approval)")
    p.add_argument("--canary-file-ids", default="", help="Optional comma-separated exact Drive IDs (max 3, or max 5 with --max-canary-moves 5) for a fail-closed, fail-fast canary subset")
    p.add_argument("--max-canary-moves", type=int, default=3, help="Exact-ID canary cap (default 3, hard max 5)")
    p.add_argument("--allow-canary-folder-creation", action="store_true", help="Opt in to creating missing canonical destination folders during the exact-ID canary (never arbitrary folders)")
    p.add_argument("--allow-full-run", action="store_true", help="LEGACY FULL-RUN PATH: explicitly approve executing every runnable plan item (not bounded; prefer the production-manifest/production-preview/production-execute workflow)")
    p.add_argument("--full-run-confirm", default="", help=f"Must equal {FULL_RUN_CONFIRM_PHRASE!r} with --allow-full-run for the labelled legacy full-run path")
    p.add_argument("--simulate", action="store_true", help="Offline simulated transport for tests/fixtures only (never live)")

    p = sub.add_parser("production-manifest", help="Read-only full source-only production review manifest (never truncated; JSON+CSV export)")
    _add_common(p)
    p.add_argument("--vault-root-id", default="")
    p.add_argument("--source-root-id", default="")
    p.add_argument("--scope", default=PRODUCTION_SCOPE_SOURCE_ONLY, choices=(PRODUCTION_SCOPE_SOURCE_ONLY,), help="Explicit source-only scope (Vault corrections remain out of scope)")
    p.add_argument("--drive-capture", default="", help="Optional read-only Drive folder capture JSON to verify canonical destination folders")
    p.add_argument("--suggest-count", type=int, default=MAX_PRODUCTION_BATCH_IDS)
    p.add_argument("--allow-folder-creation", action="store_true")
    p.add_argument("--expected-db", default="", help="Optional exact operational DB path guard")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export full manifest JSON plus human-reviewable CSV")

    p = sub.add_parser("production-preview", help="Read-only ordered 1..50 exact-ID production preview with subset-bound approval digest")
    _add_common(p)
    p.add_argument("--exact-file-ids", required=True, help="Ordered comma-separated exact Drive file IDs (1..50, never implicit)")
    p.add_argument("--vault-root-id", default="")
    p.add_argument("--source-root-id", default="")
    p.add_argument("--scope", default=PRODUCTION_SCOPE_SOURCE_ONLY, choices=(PRODUCTION_SCOPE_SOURCE_ONLY,))
    p.add_argument("--allow-folder-creation", action="store_true", help="Explicitly bind approval to canonical destination folder creation under Vault root")
    p.add_argument("--drive-capture", default="", help="Optional read-only Drive folder capture JSON")
    p.add_argument("--expected-db", default="")
    p.add_argument("--out-dir", default="")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export full preview JSON plus human-reviewable CSV")

    p = sub.add_parser("production-execute", help="Execute an approved ordered 1..50 exact-ID source-only production batch (dry gate; live auth + confirm required)")
    _add_common(p)
    p.add_argument("--approval-digest", required=True, help="Reviewed production-preview approval_digest for the exact ordered ID subset")
    p.add_argument("--exact-file-ids", required=True, help="Exact ordered comma-separated Drive file IDs bound to the approval digest (1..50)")
    p.add_argument("--vault-root-id", default="")
    p.add_argument("--source-root-id", default="")
    p.add_argument("--scope", default=PRODUCTION_SCOPE_SOURCE_ONLY, choices=(PRODUCTION_SCOPE_SOURCE_ONLY,))
    p.add_argument("--confirm-execute", action="store_true")
    p.add_argument("--owner-batch-confirm", default="", help=f"Must equal {PRODUCTION_BATCH_CONFIRM_PHRASE!r}")
    p.add_argument("--allow-folder-creation", action="store_true", help="Must match the reviewed preview; creates only missing canonical folders under Vault root")
    p.add_argument("--drive-capture", default="", help="Optional read-only Drive folder capture JSON used for the preview digest")
    p.add_argument("--transport-chunk-size", type=int, default=DEFAULT_TRANSPORT_CHUNK_SIZE, help="Journal/checkpoint chunk size only (1..50); never expands the selected subset or the 50-ID total cap")
    p.add_argument("--token-path", default="")
    p.add_argument("--expected-db", default="")
    p.add_argument("--out-dir", default="")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export execution receipt, per-phase receipts and remaining reconciliation IDs")

    p = sub.add_parser("production-reconcile", help="Read back exact in-flight production IDs; never replays uncertain writes")
    _add_common(p)
    p.add_argument("--job-id", default="")
    p.add_argument("--manifest-id", default="")
    p.add_argument("--confirm-reconcile", action="store_true")
    p.add_argument("--token-path", default="")
    p.add_argument("--expected-db", default="")
    p.add_argument("--out-dir", default="")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true")

    p = sub.add_parser("production-sheet-preview", help="Read-only <=50-row Sheet preview as independently digest-bound <=5-row exact chunks")
    _add_common(p)
    p.add_argument("--sheet-id", default="")
    p.add_argument("--exact-file-ids", required=True, help="Ordered comma-separated exact Drive file IDs (1..50; max 50 verified moved IDs)")
    p.add_argument("--live", action="store_true")
    p.add_argument("--chunk-size", type=int, default=SHEET_PRODUCTION_CHUNK_ROWS)
    p.add_argument("--token-path", default="")
    p.add_argument("--expected-db", default="")
    p.add_argument("--out-dir", default="")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true")

    p = sub.add_parser("production-sheet-sync", help="Apply reviewed <=5-row exact Sheet chunks fail-fast; closes only when Drive+DB+Sheet verify")
    _add_common(p)
    p.add_argument("--sheet-id", default="")
    p.add_argument("--exact-file-ids", required=True, help="Ordered comma-separated exact Drive file IDs (1..50)")
    p.add_argument("--chunk-digests", required=True, help="JSON list/object of independent reviewed chunk plan digests (from production-sheet-preview)")
    p.add_argument("--confirm-sync", action="store_true")
    p.add_argument("--owner-sheet-confirm", default="", help=f"Must equal {SHEET_SYNC_CONFIRM_PHRASE!r}")
    p.add_argument("--live", action="store_true")
    p.add_argument("--chunk-size", type=int, default=SHEET_PRODUCTION_CHUNK_ROWS)
    p.add_argument("--drive-job-id", default="", help="Optional approved Drive execution job id to re-verify against DB journals")
    p.add_argument("--token-path", default="")
    p.add_argument("--expected-db", default="")
    p.add_argument("--out-dir", default="")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true")

    p = sub.add_parser("production-repair-preview", help="Read-only exact 50-ID observed_path repair preview (no DB/Drive/Sheet writes)")
    _add_common(p)
    p.add_argument("--job-id", required=True, help="Reviewed exact production job ID (no default is embedded)")
    p.add_argument("--manifest-id", required=True, help="Reviewed exact rollback manifest ID (no default is embedded)")
    p.add_argument("--approval-digest", required=True, help="Reviewed approval digest for the exact job (no default is embedded)")
    p.add_argument("--plan-digest", required=True, help="Reviewed plan digest for the exact job (no default is embedded)")
    p.add_argument("--live", action="store_true", help="Read-only live Drive ID/parent/filename lookup (never writes)")
    p.add_argument("--token-path", default="")
    p.add_argument("--expected-db", default="")
    p.add_argument("--out", default="", help="Optional exact output JSON path for the preview")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export versioned preview JSON to the results directory")

    p = sub.add_parser("production-repair-apply", help="Apply approved exact 50-ID observed_path repair atomically (backup + live readback + guarded transaction)")
    _add_common(p)
    p.add_argument("--repair-digest", required=True, help="Reviewed repair_digest from production-repair-preview")
    p.add_argument("--exact-file-ids", required=True, help="Exact ordered 50 Drive file IDs from the reviewed preview")
    p.add_argument("--job-id", required=True, help="Reviewed exact production job ID (no default is embedded)")
    p.add_argument("--manifest-id", required=True, help="Reviewed exact rollback manifest ID (no default is embedded)")
    p.add_argument("--approval-digest", required=True, help="Reviewed approval digest for the exact job (no default is embedded)")
    p.add_argument("--plan-digest", required=True, help="Reviewed plan digest for the exact job (no default is embedded)")
    p.add_argument("--backup-path", required=True, help="Explicit path for the verified SQLite online backup (must not exist)")
    p.add_argument("--confirm-apply", action="store_true")
    p.add_argument("--owner-repair-confirm", default="", help=f"Must equal {PATH_REPAIR_CONFIRM_PHRASE!r}")
    p.add_argument("--token-path", default="")
    p.add_argument("--expected-db", default="")
    p.add_argument("--out-dir", default="")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true")

    p = sub.add_parser("rollback-organisation", help="Rollback an applied organisation manifest by exact IDs (owner gate only)")
    _add_common(p)
    p.add_argument("--manifest-id", required=True)
    p.add_argument("--confirm-rollback", action="store_true")
    p.add_argument("--token-path", default="")
    p.add_argument("--simulate", action="store_true")

    p = sub.add_parser("plan-filenames", help="Candidate read-only filename-cleansing preview plan (never renames; exact IDs/digest for review)")
    _add_common(p)
    p.add_argument("--incoming-json", default="", help="Optional existing read-only incoming capture JSON (preview-only; never mutable)")
    p.add_argument("--export", action="store_true", help="Automatically export preview JSON/CSV to the verified export directory")
    p.add_argument("--run-stamp", default="", help="Run label encoded into unique export filenames")

    p = sub.add_parser("execute-filenames", help="Candidate exact-ID/digest filename rename executor (owner gate; small pilot only)")
    _add_common(p)
    p.add_argument("--plan-digest", required=True)
    p.add_argument("--exact-file-ids", required=True, help="Comma-separated exact Drive file IDs from a reviewed preview")
    p.add_argument("--confirm-execute", action="store_true")
    p.add_argument("--owner-filename-confirm", default="", help=f"Must equal {EXECUTION_CONFIRM_PHRASE!r}")
    p.add_argument("--token-path", default="")
    p.add_argument("--max-files", type=int, default=3, help="Small pilot cap (default 3)")

    p = sub.add_parser("rollback-filenames", help="Rollback verified filename renames from an applied manifest by exact IDs")
    _add_common(p)
    p.add_argument("--manifest-id", required=True)
    p.add_argument("--confirm-rollback", action="store_true")
    p.add_argument("--token-path", default="")

    p = sub.add_parser("plan-recovery", help="Read-only deterministic metadata-recovery preview plan with eligible digest (no writes)")
    _add_common(p)
    p.add_argument("--completed-ids-file", default="", help="Optional JSON checkpoint of previously completed IDs to exclude from replay")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export preview JSON/CSV to the automatic results directory")

    p = sub.add_parser("execute-recovery", help="Execute exact-ID digest-bound metadata recovery through the existing resolver (bounded)")
    _add_common(p)
    p.add_argument("--plan-digest", required=True)
    p.add_argument("--exact-file-ids", required=True, help="Comma-separated exact Drive file IDs from a reviewed recovery preview")
    p.add_argument("--confirm-execute", action="store_true")
    p.add_argument("--owner-recovery-confirm", default="", help=f"Must equal {RECOVERY_CONFIRM_PHRASE!r}")
    p.add_argument("--max-files", type=int, default=10, help="Exact-ID cap for this run (default 10, hard session maximum 25)")
    p.add_argument("--completed-ids-file", default="", help="Optional JSON checkpoint of previously completed IDs to exclude")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export execution result JSON to the automatic results directory")

    p = sub.add_parser("sheet-preview", help="Read-only exact-ID Sheet projection preview with reviewed plan digest")
    _add_common(p)
    p.add_argument("--sheet-id", default="", help="Must be the configured V3 Sheet ID (never legacy)")
    p.add_argument("--exact-file-ids", required=True, help="Comma-separated exact Drive file IDs (max 5)")
    p.add_argument("--live", action="store_true", help="Read the real V3 Google Sheet (read-only)")
    p.add_argument("--token-path", default="")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export preview JSON to the automatic results directory")

    p = sub.add_parser("sheet-exact-sync", help="Apply a digest-bound exact-row Sheet projection sync (max 5 rows; no automatic retry)")
    _add_common(p)
    p.add_argument("--sheet-id", default="", help="Must be the configured V3 Sheet ID (never legacy)")
    p.add_argument("--plan-digest", required=True)
    p.add_argument("--exact-file-ids", required=True, help="Comma-separated exact Drive file IDs (max 5)")
    p.add_argument("--confirm-sync", action="store_true")
    p.add_argument("--owner-sheet-confirm", default="", help=f"Must equal {SHEET_SYNC_CONFIRM_PHRASE!r}")
    p.add_argument("--max-rows", type=int, default=MAX_SHEET_ROWS_PER_RUN, help="Exact row cap (default 5, hard max 5)")
    p.add_argument("--live", action="store_true", help="Use the real V3 Google Sheet")
    p.add_argument("--token-path", default="")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export sync result JSON to the automatic results directory")

    p = sub.add_parser("sheet-subgenre-preview", help="Read-only preview of owner-taxonomy subgenre dropdown options vs current Sheet")
    _add_common(p)
    p.add_argument("--sheet-id", default="", help="Must be the configured V3 Sheet ID (never legacy)")
    p.add_argument("--live", action="store_true", help="Read the real V3 Google Sheet (read-only)")
    p.add_argument("--token-path", default="")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export preview JSON to the automatic results directory")

    p = sub.add_parser("duplicate-review", help="Build compact read-only duplicate review from cached detailed ISRC evidence")
    _add_common(p)
    p.add_argument("--incoming-json", required=True, help="Existing detailed read-only ISRC/duplicate evidence JSON")
    p.add_argument("--incoming-label", default="Electric Fox")
    p.add_argument("--out-dir", default="", help="Explicit export root override")
    p.add_argument("--run-stamp", default="")
    p.add_argument("--export", action="store_true", help="Export compact review JSON/CSV to the automatic results directory")

    p = sub.add_parser("sheet-stage", help="Build/validate the deterministic local Sheet V2 XLSX staging template")
    _add_common(p)
    p.add_argument("--out", default="")
    p.add_argument("--run-stamp", default="")

    p = sub.add_parser("sheet-create-staging", help="Create/resume a distinct native Sheet V2 in authorised staging location (never legacy Sheet)")
    _add_common(p)
    p.add_argument("--live", action="store_true", help="Use real Google Sheets/Drive (requires credentials and explicit confirm)")
    p.add_argument("--confirm-create-sheet", action="store_true")
    p.add_argument("--parent-folder-id", default="")
    p.add_argument("--token-path", default="")

    p = sub.add_parser("sheet-sync", help="Sync user edits and safe DB projection with Sheet V2 (live transport only)")
    _add_common(p)
    p.add_argument("--sheet-id", default="")
    p.add_argument("--live", action="store_true")
    p.add_argument("--token-path", default="")
    p.add_argument("--canary-file-ids", default="", help="Optional comma-separated exact Drive IDs (max 5) to restrict Sheet sync to a canary scope; holds on out-of-scope edits or outbox rows")

    p = sub.add_parser("reports", help="Export coverage, dashboard, benchmark, taxonomy, schema, conflicts and ledger JSON/CSV")
    _add_common(p)
    p.add_argument("--run-stamp", default="")
    p.add_argument("--out-dir", default="", help="Explicit accessible export root override (default shared Downloads/MusicVault/<version>/results)")

    p = sub.add_parser("verify-export-location", help="Verify write/readback and report whether the export location is true shared Android storage")
    _add_common(p)
    p.add_argument("--out-dir", default="", help="Explicit export root override to verify")

    p = sub.add_parser("recover-pending-exports", help="Recover exports preserved in the private spool into verified shared/explicit storage")
    _add_common(p)
    p.add_argument("--out-dir", default="", help="Explicit export root override for recovery")
    p.add_argument("--run-stamp", default="", help="Optional run label for reporting")

    p = sub.add_parser("backup", help="Create a verified V3 SQLite backup")
    _add_common(p)
    p.add_argument("--label", default="manual")

    p = sub.add_parser("restore", help="Restore a V3 backup (requires explicit confirm)")
    _add_common(p)
    p.add_argument("--backup-path", required=True)
    p.add_argument("--confirm-restore", action="store_true")

    p = sub.add_parser("research", help="Targeted exact-version research workflow (offline by default; no acoustic fallback)")
    _add_common(p)
    p.add_argument("--file-id", action="append", required=True, help="Exact Drive file ID; repeat for a bounded multi-ID batch (no title search)")
    p.add_argument("--mode", choices=("offline", "preview", "persist"), default=None, help="offline=cache-only preview, zero network/writes; preview=dry-run (network only with --allow-network), zero writes; persist=confirm-gated bounded writes (cache-only unless --allow-network)")
    p.add_argument("--allow-network", action="store_true", help="Allow real configured network adapters (preview/persist only; offline never uses network)")
    p.add_argument("--dry-run", action="store_true", help="Explicit dry-run alias; preview/offline never mutate DB")
    p.add_argument("--confirm-persist", action="store_true", help="Required with --mode persist for opt-in bounded evidence/cache/journal writes; rejected for offline/preview")
    p.add_argument("--provider", action="append", default=[], help="Provider family or comma list (hdrr,musicbrainz,discogs,audiometa,sonovault,getsongbpm); default all configured adapters")
    p.add_argument("--max-files", type=int, default=10, help="Exact-ID batch cap (default 10)")
    p.add_argument("--max-requests-per-provider", type=int, default=8, help="Per-ID per-provider request budget (default 8)")
    p.add_argument("--out-dir", default="", help="Explicit accessible export root override for the automatic research JSON/CSV summary")
    p.add_argument("--run-stamp", default="", help="Run label encoded into unique export filenames")

    p = sub.add_parser("drive-capture", help="Read-only paginated Drive root inventory capture (no audio downloads, no mutations)")
    _add_common(p)
    p.add_argument("--token-path", default="")
    p.add_argument("--source-folder-id", default="")
    p.add_argument("--vault-folder-id", default="")
    p.add_argument("--out", default="")

    p = sub.add_parser("sheet-capture-legacy", help="Read-only capture of legacy Sheet values/formulas/tabs (never writes legacy Sheet)")
    _add_common(p)
    p.add_argument("--token-path", default="")
    p.add_argument("--sheet-id", default=LEGACY_SHEET_ID)
    p.add_argument("--out", default="")

    p = sub.add_parser("local", help="Launch the loopback mobile-friendly V3 Local app (mutations OFF by default)")
    _add_common(p)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--enable-mutations", action="store_true")

    p = sub.add_parser("cutover-preflight", help="Read-only owner cutover preflight (never changes production/legacy data)")
    _add_common(p)
    p.add_argument("--source-db", default="")
    p.add_argument("--target-sheet-id", default="")

    p = sub.add_parser("cutover", help="Single guided owner cutover switch for the isolated V3 config (requires exact owner confirmation)")
    _add_common(p)
    p.add_argument("--source-db", default="")
    p.add_argument("--target-sheet-id", default="")
    p.add_argument("--owner-confirm", default="", help=f"Must equal {CUTOVER_CONFIRMATION!r}")

    p = sub.add_parser("cutover-rollback", help="Rollback the V3 config switch (legacy config/DB/Sheet were never changed)")
    _add_common(p)
    p.add_argument("--env-backup", default="")

    p = sub.add_parser("menu", help="Interactive V3 menu (non-acoustic)")
    _add_common(p)
    return v3


def _capture_legacy_sheet_readonly(token_path: Path, sheet_id: str, out_path: Path, *, sheets_service: Any = None) -> Dict[str, Any]:
    if sheet_id == "":
        raise ValueError("Missing sheet_id")
    if not sheets_service:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        tp = Path(token_path).expanduser()
        if not tp.exists():
            raise FileNotFoundError(f"OAuth token file not found: {tp}")
        creds = Credentials.from_authorized_user_file(str(tp))
        sheets_service = build("sheets", "v4", credentials=creds, cache_discovery=False)
    meta = sheets_service.spreadsheets().get(spreadsheetId=sheet_id, includeGridData=False).execute()
    props = meta.get("properties", {})
    tabs = [str(s.get("properties", {}).get("title") or "") for s in meta.get("sheets", [])]
    tab_meta = []
    for s in meta.get("sheets", []):
        p = s.get("properties", {})
        tab_meta.append({
            "title": str(p.get("title") or ""), "sheetId": p.get("sheetId"), "index": p.get("index"),
            "gridProperties": p.get("gridProperties"), "hidden": p.get("hidden", False),
            "protectedRangesCount": len(s.get("protectedRanges", [])),
        })
    values_by_tab: Dict[str, Any] = {}
    formulas_by_tab: Dict[str, Any] = {}
    if tabs:
        quoted = [f"'{t.replace(chr(39), chr(39)*2)}'" for t in tabs]
        vals = sheets_service.spreadsheets().values().batchGet(
            spreadsheetId=sheet_id, ranges=quoted, valueRenderOption="UNFORMATTED_VALUE", majorDimension="ROWS"
        ).execute()
        for rng, vr in zip(quoted, vals.get("valueRanges", [])):
            values_by_tab[rng.strip("'").replace("''", "'")] = vr.get("values", [])
        forms = sheets_service.spreadsheets().values().batchGet(
            spreadsheetId=sheet_id, ranges=quoted, valueRenderOption="FORMULA", majorDimension="ROWS"
        ).execute()
        for rng, vr in zip(quoted, forms.get("valueRanges", [])):
            formulas_by_tab[rng.strip("'").replace("''", "'")] = vr.get("values", [])
    payload = {
        "capture_version": "v3_legacy_sheet_readonly_1",
        "captured_utc": utc_iso(),
        "read_only": True,
        "spreadsheet_id": sheet_id,
        "title": props.get("title", ""),
        "locale": props.get("locale", ""),
        "timeZone": props.get("timeZone", ""),
        "tabs": tab_meta,
        "values": values_by_tab,
        "formulas": formulas_by_tab,
    }
    out = Path(out_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, payload)
    return {"path": str(out), "sha256": sha256_file(out), "size": out.stat().st_size, "title": payload["title"], "tabs": len(tabs), "captured_utc": payload["captured_utc"]}


def _sheet_rows_from_capture(capture: Any) -> Optional[List[Dict[str, Any]]]:
    """Convert a captured Google Sheets values grid into header-keyed row mappings."""
    if not isinstance(capture, dict):
        return None
    values = capture.get("values")
    if not isinstance(values, dict) or not values:
        return None
    grid = values.get("Tracks") or next(iter(values.values()), None)
    if not isinstance(grid, list) or not grid:
        return []
    headers = [str(h).strip() for h in (grid[0] or [])]
    rows: List[Dict[str, Any]] = []
    for raw in grid[1:]:
        if not isinstance(raw, list):
            continue
        rows.append({headers[i]: (raw[i] if i < len(raw) else "") for i in range(len(headers)) if headers[i]})
    return rows


def _load_json_optional(path: str) -> Any:
    raw = str(path or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"File not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def _parse_id_list_arg(raw: Any) -> List[str]:
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def _load_folder_index_arg(path_text: str, vault_root_id: str) -> Optional[Dict[str, Any]]:
    raw = str(path_text or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.exists():
        raise ProductionBatchHold(f"drive_capture_not_found:{p}")
    capture = json.loads(p.read_text(encoding="utf-8"))
    vault_info = ((capture.get("roots") or {}).get("vault") or {}) if isinstance(capture, dict) else {}
    capture_root = str(vault_info.get("root_id") or "")
    if capture_root and capture_root != str(vault_root_id or ""):
        raise ProductionBatchHold(f"drive_capture_vault_root_mismatch:{capture_root}!={vault_root_id}")
    return load_folder_index_from_capture(capture, vault_root_id)


def _validate_production_db(svc: V3Service, args: argparse.Namespace, *, require_operational: bool = True) -> None:
    expected = str(getattr(args, "expected_db", "") or "").strip()
    if expected:
        exp = Path(expected).expanduser().resolve()
        actual = Path(svc.db_path).expanduser().resolve()
        if exp != actual:
            raise ProductionBatchHold(f"operational_db_mismatch:selected={actual}:expected={exp}")
    if require_operational:
        if not svc.db_available:
            raise ProductionBatchHold(f"operational_db_unavailable:{svc.db_path}:source={getattr(svc.config, 'db_source', '')}")
        ident = svc.identity()
        if str(ident.get("schema_id") or "") != "musicvault_v3_clean_foundation" or int(ident.get("schema_version") or 0) != 300:
            raise ProductionBatchHold(
                f"operational_db_identity_mismatch:schema={ident.get('schema_id')}:version={ident.get('schema_version')}"
            )


def _require_live_drive_gates(svc: V3Service) -> Dict[str, Any]:
    disabled_raw = svc.config.get("V3_DISABLED")
    if disabled_raw is not None and svc.config.get_bool_explicit("V3_DISABLED") is not False:
        raise ProductionBatchHold("v3_config_disabled_or_ambiguous")
    if svc.config.get_bool_explicit("V3_LIVE_DRIVE_AUTHORISED") is not True:
        raise ProductionBatchHold("live_drive_not_authorised")
    journal_path = svc.config.config_dir / "cutover_journal.json"
    if not journal_path.exists():
        raise ProductionBatchHold(f"cutover_gate_journal_missing:{journal_path}")
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ProductionBatchHold("cutover_gate_journal_invalid") from exc
    if not isinstance(journal, dict):
        raise ProductionBatchHold("cutover_gate_journal_invalid")
    preflight = journal.get("preflight") or {}
    if not isinstance(preflight, dict) or str(preflight.get("status") or "") != "PASS":
        raise ProductionBatchHold("cutover_gate_not_pass")
    journal_db = str(preflight.get("db_path") or "").strip()
    if not journal_db:
        raise ProductionBatchHold("cutover_gate_db_missing")
    try:
        journal_db_path = Path(journal_db).expanduser().resolve()
        selected_db_path = Path(svc.db_path).expanduser().resolve()
    except Exception as exc:
        raise ProductionBatchHold("cutover_gate_db_invalid") from exc
    if journal_db_path != selected_db_path:
        raise ProductionBatchHold("cutover_gate_db_mismatch")
    return {
        "live_drive_authorised": True,
        "cutover_journal": str(journal_path),
        "cutover_preflight_status": "PASS",
        "cutover_preflight_db_path": str(selected_db_path),
        "mutations_enabled_flag": svc.config.mutations_enabled,
        "dry_run_flag": svc.config.dry_run,
    }


def _require_live_production_gates(svc: V3Service) -> Dict[str, Any]:
    gates = _require_live_drive_gates(svc)
    if svc.config.get_bool_explicit("DRY_RUN") is not False:
        raise ProductionBatchHold("dry_run_enabled_or_ambiguous")
    if svc.config.get_bool_explicit("V3_MUTATIONS_ENABLED") is not True:
        raise ProductionBatchHold("mutations_disabled_or_ambiguous")
    gates["dry_run_flag"] = False
    gates["mutations_enabled_flag"] = True
    return gates


def _export_visibility(svc: V3Service, results_dir: Path, out_dir_override: Optional[str] = None) -> Dict[str, Any]:
    _resolved, diag = resolve_results_dir(svc.config, out_dir=out_dir_override)
    return {
        "results_dir": str(results_dir),
        "selected_kind": diag.get("selected_kind"),
        "shared_storage": bool(diag.get("selected_shared_storage")),
        "device_file_manager_results_path": diag.get("device_file_manager_results_path", ""),
        "warning": diag.get("warning", ""),
        "recovery_action": diag.get("recovery_action", ""),
    }


def _export_production_manifest_artifacts(svc: V3Service, args: argparse.Namespace, manifest: Dict[str, Any]) -> Dict[str, Any]:
    out_dir, _diag = resolve_results_dir(svc.config, out_dir=args.out_dir or None)
    run_stamp = args.run_stamp or None
    rows = manifest_csv_rows(manifest)
    jp = write_json_unique(out_dir, "production-source-manifest", manifest, run_stamp=run_stamp, cohort="source-only-full")
    cp = write_csv_unique(out_dir, "production-source-manifest", rows, run_stamp=run_stamp, cohort="source-only-full")
    return {
        "json": str(jp), "csv": str(cp), "rows": len(rows),
        **_export_visibility(svc, out_dir, args.out_dir or None),
    }


def _export_production_preview_artifacts(svc: V3Service, args: argparse.Namespace, preview: Dict[str, Any]) -> Dict[str, Any]:
    out_dir, _diag = resolve_results_dir(svc.config, out_dir=args.out_dir or None)
    run_stamp = args.run_stamp or None
    rows = preview_csv_rows(preview)
    jp = write_json_unique(out_dir, "production-batch-preview", preview, run_stamp=run_stamp, cohort=f"ids-{len(preview.get('ordered_file_ids') or [])}")
    cp = write_csv_unique(out_dir, "production-batch-preview", rows, run_stamp=run_stamp, cohort=f"ids-{len(preview.get('ordered_file_ids') or [])}")
    return {
        "json": str(jp), "csv": str(cp), "rows": len(rows),
        **_export_visibility(svc, out_dir, args.out_dir or None),
    }


def _export_production_result(svc: V3Service, args: argparse.Namespace, result: Dict[str, Any], command: str, name: str, cohort: str) -> Dict[str, Any]:
    out_dir, _diag = resolve_results_dir(svc.config, out_dir=args.out_dir or None)
    run_stamp = args.run_stamp or None
    files: Dict[str, str] = {}
    jp = write_json_unique(out_dir, name, result, run_stamp=run_stamp, cohort=cohort)
    files["json"] = str(jp)
    for phase, payload in (result.get("phase_receipts") or {}).items():
        pp = write_json_unique(
            out_dir, f"{name}-phase-{str(phase).replace('_', '-')}", payload,
            run_stamp=run_stamp, cohort=cohort,
        )
        files[f"phase_{phase}"] = str(pp)
    remaining = list(result.get("remaining_reconciliation_ids") or [])
    if remaining:
        rp = write_csv_unique(
            out_dir, f"{name}-remaining-reconciliation-ids",
            [{"file_id": fid} for fid in remaining], run_stamp=run_stamp, cohort=cohort,
        )
        files["remaining_reconciliation_csv"] = str(rp)
    return {"files": files, **_export_visibility(svc, out_dir, args.out_dir or None)}


def _parse_chunk_digests_arg(raw: str) -> Any:
    text = str(raw or "").strip()
    if text.startswith("@"):
        text = Path(text[1:]).expanduser().read_text(encoding="utf-8")
    elif text and not text.startswith(("{", "[")):
        p = Path(text).expanduser()
        if p.exists():
            text = p.read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except Exception as exc:
        raise SheetControlHold(f"chunk_digests_invalid_json:{exc}") from exc


def _run(args: argparse.Namespace) -> int:
    cmd = str(getattr(args, "v3_command", "") or "").strip()
    if not cmd:
        return v3_menu(args)
    if cmd == "status":
        svc = _service(args)
        h = svc.health()
        _print_json(h) if args.json else print(f"MusicVault V3 {V3_PACKAGE_VERSION}\nDB: {svc.db_path}\n{json.dumps(h, indent=2)}")
        return 0 if h.get("db", {}).get("integrity_ok") else 1
    if cmd == "snapshot":
        manifest = Path(args.out).expanduser().with_suffix(".manifest.json")
        res = snapshot_sqlite(args.source_db, args.out, manifest_path=manifest)
        _print_json(res)
        return 0
    if cmd == "audit":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        out_dir = cfg.resolve_export_dir(
            command="audit", cohort="legacy", out_dir=args.export_dir or None
        )
        sheet_capture = _load_json_optional(args.sheet_json)
        sheet_rows = _sheet_rows_from_capture(sheet_capture)
        inv = _load_json_optional(args.inventory_json)
        inventory_ids = None
        if isinstance(inv, dict) and isinstance(inv.get("roots"), dict):
            inventory_ids = []
            for root in inv["roots"].values():
                for f in root.get("files") or []:
                    if f.get("file_id"):
                        inventory_ids.append(str(f["file_id"]))
        res = audit_legacy(
            args.source_db, sheet_rows=sheet_rows, inventory_ids=inventory_ids,
            output_dir=out_dir, run_stamp=args.run_stamp or None, cohort="legacy",
        )
        if args.json:
            _print_json(res)
        else:
            _print_json({k: v for k, v in res.items() if k in ("artifacts", "printed_path_instruction", "summary")} or res)
            print(res.get("printed_path_instruction") or f"Audit outputs saved automatically to: {out_dir}")
        return 0
    if cmd == "migrate-dry-run":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        target = Path(args.target_db).expanduser() if args.target_db else cfg.db_path
        res = dry_run_migration(args.source_db, target)
        _print_json(res)
        return 0
    if cmd == "migrate":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        target = Path(args.target_db).expanduser() if args.target_db else cfg.db_path
        res = migrate_legacy(
            args.source_db, target, mode=args.mode, archive_dir=args.archive_dir or None,
            run_id=args.run_id or None, config=cfg,
        )
        out_dir = cfg.resolve_export_dir(command="migrate", run_stamp=args.run_id or None)
        out_path = write_json_unique(out_dir, "migration-result", res, run_stamp=args.run_id or None, cohort="migrate")
        _print_json(res)
        if not args.json:
            print(f"Migration result saved to: {out_path}")
        return 0 if res.get("status") == "completed" else 2
    if cmd == "migrate-validate":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        target = Path(args.target_db).expanduser() if args.target_db else cfg.db_path
        res = validate_migration(target, source_db=args.source_db or None, config=cfg)
        _print_json(res)
        return 0 if res.get("ok") else 2
    if cmd == "migrate-compare":
        res = compare_migrations(args.db_a, args.db_b)
        _print_json(res)
        return 0 if res.get("equal") else 2
    if cmd == "resolve":
        svc = _service(args)
        res = svc.resolve(file_ids=args.file_id or None, preview=bool(getattr(args, "preview", False)))
        _print_json(res) if args.json else print(json.dumps({k: v for k, v in res.items() if k != "results"}, indent=2))
        return 0
    if cmd == "lock":
        svc = _service(args)
        res = svc.clear_lock(args.file_id, args.field) if args.clear else svc.set_lock(args.file_id, args.field, args.value, note=args.note)
        _print_json(res)
        return 0
    if cmd == "plan-organisation":
        svc = _service(args)
        res = svc.organisation_plan(vault_root_id=args.vault_root_id, source_root_id=args.source_root_id, persist=bool(args.persist))
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="plan-organisation", cohort="all")
            out = write_json_unique(out_dir, "organisation-plan", res, cohort="all")
            exported = str(out)
        if args.json:
            _print_json(res if args.export else {**res, "items": (res.get("items") or [])[:50]})
        else:
            print(json.dumps({"plan_digest": res["plan_digest"], "counts": res["counts"], "folders": len(res["folders"]), "blocked_reasons": res["blocked_reasons"], "export": exported}, indent=2))
            if exported:
                print(f"Plan saved automatically to: {exported}")
        return 0
    if cmd == "execute-organisation":
        svc = _service(args)
        if not args.confirm_execute or args.owner_move_confirm != "EXECUTE ORGANISATION MOVES":
            print("HOLD: execution requires --confirm-execute --owner-move-confirm 'EXECUTE ORGANISATION MOVES' after the final owner cutover gate.")
            return 2
        canary_ids = _parse_id_list_arg(getattr(args, "canary_file_ids", "")) or None
        if canary_ids is None:
            if not bool(getattr(args, "allow_full_run", False)) or str(getattr(args, "full_run_confirm", "") or "") != FULL_RUN_CONFIRM_PHRASE:
                print("HOLD: " + FULL_RUN_APPROVAL_REQUIRED_MESSAGE)
                return 2
            print("WARNING: LEGACY FULL-RUN organisation path explicitly approved; this is unbounded and not the bounded production workflow.")
        if args.simulate:
            # Simulated execution is intentionally non-live and only usable with an in-memory transport.
            # Requires the DB inventory to be mirrored; used by tests via service functions, not production.
            print("HOLD: --simulate requires an explicit in-process SimulatedDriveTransport fixture; cannot invent live parent IDs from CLI.")
            return 2
        _require_live_production_gates(svc)
        _validate_production_db(svc, args, require_operational=True)
        with svc.db(read_only=False) as db:
            token_path = _resolve_token_path(args, svc.config)
            transport = GoogleDriveTransport(token_path)
            res = execute_organisation(
                db, args.plan_digest, transport=transport, vault_root_id=args.vault_root_id or svc.config.vault_folder_id,
                source_root_id=args.source_root_id or svc.config.source_folder_id, confirm=True, batch_size=args.batch_size,
                canary_file_ids=canary_ids,
                allow_canary_folder_creation=bool(getattr(args, "allow_canary_folder_creation", False)),
                max_canary_moves=int(getattr(args, "max_canary_moves", 3) or 3),
                allow_full_run=bool(getattr(args, "allow_full_run", False)),
            )
        _print_json(res)
        return 0 if res.get("status") == "completed" else 2
    if cmd == "production-manifest":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        vault_root_id = args.vault_root_id or svc.config.vault_folder_id
        source_root_id = args.source_root_id or svc.config.source_folder_id
        folder_index = _load_folder_index_arg(getattr(args, "drive_capture", ""), vault_root_id)
        with svc.db(read_only=True) as db:
            manifest = build_source_manifest(
                db, vault_root_id=vault_root_id, source_root_id=source_root_id,
                scope=getattr(args, "scope", PRODUCTION_SCOPE_SOURCE_ONLY),
                folder_index=folder_index,
                suggested_count=int(getattr(args, "suggest_count", MAX_PRODUCTION_BATCH_IDS) or MAX_PRODUCTION_BATCH_IDS),
                allow_folder_creation=bool(getattr(args, "allow_folder_creation", False)),
            )
        manifest["db_path"] = str(svc.db_path)
        manifest["db_source"] = getattr(svc.config, "db_source", "")
        manifest["db_identity"] = svc.identity()
        exported = None
        if getattr(args, "export", False):
            exported = _export_production_manifest_artifacts(svc, args, manifest)
        if args.json:
            _print_json({**manifest, "export": exported} if not getattr(args, "export", False) else {**manifest, "export": exported})
        else:
            print(json.dumps({
                "schema": manifest["schema"], "mode": manifest["mode"],
                "db_path": manifest["db_path"], "db_source": manifest["db_source"],
                "plan_digest": manifest["plan_digest"], "scope": manifest["scope"],
                "counts": manifest["counts"],
                "suggested_first_batch": manifest["suggested_first_batch"],
                "export": exported, "auto_action": manifest["auto_action"],
            }, indent=2))
        return 0
    if cmd == "production-preview":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        vault_root_id = args.vault_root_id or svc.config.vault_folder_id
        source_root_id = args.source_root_id or svc.config.source_folder_id
        folder_index = _load_folder_index_arg(getattr(args, "drive_capture", ""), vault_root_id)
        ids = _parse_id_list_arg(args.exact_file_ids)
        with svc.db(read_only=True) as db:
            preview = preview_production_batch(
                db, ids, vault_root_id=vault_root_id, source_root_id=source_root_id,
                scope=getattr(args, "scope", PRODUCTION_SCOPE_SOURCE_ONLY),
                allow_folder_creation=bool(getattr(args, "allow_folder_creation", False)),
                folder_index=folder_index,
            )
        preview["db_path"] = str(svc.db_path)
        preview["db_source"] = getattr(svc.config, "db_source", "")
        preview["db_identity"] = svc.identity()
        exported = None
        if getattr(args, "export", False):
            exported = _export_production_preview_artifacts(svc, args, preview)
        if args.json:
            _print_json({**preview, "export": exported})
        else:
            print(json.dumps({
                "approval_digest": preview["approval_digest"],
                "plan_digest": preview["plan_digest"], "scope": preview["scope"],
                "db_path": preview["db_path"], "db_source": preview["db_source"],
                "ordered_file_ids": preview["ordered_file_ids"],
                "counts": preview["counts"],
                "folder_creation_actions": preview["folder_creation_actions"],
                "blocked": preview["blocked"], "blocked_reasons": preview["blocked_reasons"],
                "valid_for_execution": preview["valid_for_execution"],
                "total_execution_cap": preview["total_execution_cap"],
                "export": exported, "auto_action": preview["auto_action"],
            }, indent=2))
        return 0 if not preview.get("blocked") else 2
    if cmd == "production-execute":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        gates = _require_live_production_gates(svc)
        if not args.confirm_execute or args.owner_batch_confirm != PRODUCTION_BATCH_CONFIRM_PHRASE:
            print(f"HOLD: bounded production execution requires --confirm-execute --owner-batch-confirm {PRODUCTION_BATCH_CONFIRM_PHRASE!r} after review of the exact-ID preview.")
            return 2
        ids = _parse_id_list_arg(args.exact_file_ids)
        vault_root_id = args.vault_root_id or svc.config.vault_folder_id
        source_root_id = args.source_root_id or svc.config.source_folder_id
        folder_index = _load_folder_index_arg(getattr(args, "drive_capture", ""), vault_root_id)
        transport = GoogleDriveTransport(_resolve_token_path(args, svc.config))
        with svc.db(read_only=False) as db:
            res = execute_production_batch(
                db, args.approval_digest, ids, transport=transport,
                vault_root_id=vault_root_id, source_root_id=source_root_id, confirm=True,
                allow_folder_creation=bool(getattr(args, "allow_folder_creation", False)),
                folder_index=folder_index,
                transport_chunk_size=int(getattr(args, "transport_chunk_size", DEFAULT_TRANSPORT_CHUNK_SIZE) or DEFAULT_TRANSPORT_CHUNK_SIZE),
                scope=getattr(args, "scope", PRODUCTION_SCOPE_SOURCE_ONLY),
            )
        res["db_path"] = str(svc.db_path)
        res["db_source"] = getattr(svc.config, "db_source", "")
        res["gates"] = gates
        exported = None
        if getattr(args, "export", False):
            exported = _export_production_result(svc, args, res, "production-execute", "production-batch-execute", f"ids-{len(ids)}")
        _print_json({**res, "export": exported})
        return 0 if res.get("ok") else 2
    if cmd == "production-reconcile":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        if not getattr(args, "confirm_reconcile", False):
            print("HOLD: production-reconcile requires --confirm-reconcile (readback only; never replays moves).")
            return 2
        transport = GoogleDriveTransport(_resolve_token_path(args, svc.config))
        with svc.db(read_only=False) as db:
            res = reconcile_production_batch(
                db, transport=transport, job_id=str(getattr(args, "job_id", "") or ""),
                manifest_id=str(getattr(args, "manifest_id", "") or ""), confirm=True,
            )
        res["db_path"] = str(svc.db_path)
        exported = None
        if getattr(args, "export", False):
            exported = _export_production_result(svc, args, res, "production-reconcile", "production-batch-reconcile", "readback")
        _print_json({**res, "export": exported})
        return 0 if res.get("status") == "reconciled_readback_only" else 2
    if cmd == "production-sheet-preview":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        if not getattr(args, "live", False):
            print("HOLD: production-sheet-preview requires --live for read-only access to the real V3 Sheet.")
            return 2
        sid = _resolve_v3_sheet_id(args, svc)
        ids = _parse_id_list_arg(args.exact_file_ids)
        transport = GoogleSheetTransport(token_path=_resolve_token_path(args, svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
        with svc.db(read_only=True) as db:
            preview = preview_sheet_production_batch(
                db, transport, sid, ids, legacy_sheet_id=svc.config.legacy_sheet_id,
                chunk_size=int(getattr(args, "chunk_size", SHEET_PRODUCTION_CHUNK_ROWS) or SHEET_PRODUCTION_CHUNK_ROWS),
            )
        preview["db_path"] = str(svc.db_path)
        exported = None
        if getattr(args, "export", False):
            out_dir, _diag = resolve_results_dir(svc.config, out_dir=args.out_dir or None)
            run_stamp = args.run_stamp or None
            rows = production_sheet_preview_csv_rows(preview)
            jp = write_json_unique(out_dir, "production-sheet-preview", preview, run_stamp=run_stamp, cohort=f"ids-{len(ids)}")
            cp = write_csv_unique(out_dir, "production-sheet-preview", rows, run_stamp=run_stamp, cohort=f"ids-{len(ids)}")
            exported = {"json": str(jp), "csv": str(cp), "rows": len(rows), **_export_visibility(svc, out_dir, args.out_dir or None)}
        if args.json:
            _print_json({**preview, "export": exported})
        else:
            print(json.dumps({
                "batch_digest": preview["batch_digest"], "spreadsheet_id": preview["spreadsheet_id"],
                "ordered_file_ids": preview["ordered_file_ids"], "chunk_count": preview["chunk_count"],
                "chunk_digests": preview["chunk_digests"],
                "chunk_digest_map": preview["chunk_digest_map"],
                "blocked": preview["blocked"], "blocked_reasons": preview["blocked_reasons"],
                "rows_with_changes": preview["rows_with_changes"], "cell_count": preview["cell_count"],
                "export": exported, "auto_action": preview["auto_action"],
            }, indent=2))
        return 0 if not preview.get("blocked") else 2
    if cmd == "production-sheet-sync":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        _require_live_production_gates(svc)
        if not getattr(args, "live", False):
            print("HOLD: production-sheet-sync requires --live for the real V3 Sheet.")
            return 2
        if not args.confirm_sync or args.owner_sheet_confirm != SHEET_SYNC_CONFIRM_PHRASE:
            print(f"HOLD: bounded Sheet sync requires --confirm-sync --owner-sheet-confirm {SHEET_SYNC_CONFIRM_PHRASE!r} after review of each <=5-row chunk digest.")
            return 2
        sid = _resolve_v3_sheet_id(args, svc)
        ids = _parse_id_list_arg(args.exact_file_ids)
        chunk_digests = _parse_chunk_digests_arg(args.chunk_digests)
        transport = GoogleSheetTransport(token_path=_resolve_token_path(args, svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
        with svc.db(read_only=False) as db:
            res = sync_sheet_production_batch(
                db, transport, sid, chunk_digests, ids, confirm=True,
                legacy_sheet_id=svc.config.legacy_sheet_id,
                chunk_size=int(getattr(args, "chunk_size", SHEET_PRODUCTION_CHUNK_ROWS) or SHEET_PRODUCTION_CHUNK_ROWS),
                drive_job_id=str(getattr(args, "drive_job_id", "") or ""),
            )
        res["db_path"] = str(svc.db_path)
        exported = None
        if getattr(args, "export", False):
            exported = _export_production_result(svc, args, res, "production-sheet-sync", "production-sheet-batch-sync", f"ids-{len(ids)}")
        _print_json({**res, "export": exported})
        return 0 if res.get("batch_closed") else 2
    if cmd == "production-repair-preview":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        repair_job_id = str(getattr(args, "job_id", "") or "").strip()
        repair_manifest_id = str(getattr(args, "manifest_id", "") or "").strip()
        repair_approval_digest = str(getattr(args, "approval_digest", "") or "").strip()
        repair_plan_digest = str(getattr(args, "plan_digest", "") or "").strip()
        if not all((repair_job_id, repair_manifest_id, repair_approval_digest, repair_plan_digest)):
            raise ProductionBatchHold("repair_identity_required:job_id,manifest_id,approval_digest,plan_digest")
        if getattr(args, "live", False):
            _require_live_drive_gates(svc)
            transport = GoogleDriveTransport(_resolve_token_path(args, svc.config))
        else:
            transport = None
        full_identity = svc.identity()
        identity = dict(full_identity)
        identity["db_path"] = str(svc.db_path)
        with svc.db(read_only=True) as db:
            preview = preview_production_path_repair(
                db, job_id=repair_job_id, manifest_id=repair_manifest_id,
                approval_digest=repair_approval_digest, plan_digest=repair_plan_digest,
                transport=transport, db_identity=identity,
                expected_job_id=repair_job_id, expected_manifest_id=repair_manifest_id,
                expected_approval_digest=repair_approval_digest,
                expected_plan_digest=repair_plan_digest,
            )
        preview["db_path"] = str(svc.db_path)
        preview["db_source"] = getattr(svc.config, "db_source", "")
        preview["db_identity_full"] = full_identity
        out_written = None
        out_file = str(getattr(args, "out", "") or "").strip()
        if out_file:
            op = Path(out_file).expanduser()
            op.parent.mkdir(parents=True, exist_ok=True)
            tmp = op.with_name(op.name + f".tmp-{os.getpid()}")
            tmp.write_text(json.dumps(preview, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, op)
            raw = op.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            out_written = {
                "path": str(op), "bytes": op.stat().st_size,
                "sha256": sha256_file(op), "valid_json": isinstance(parsed, dict),
            }
        exported = None
        if getattr(args, "export", False):
            out_dir, _diag = resolve_results_dir(svc.config, out_dir=args.out_dir or None)
            run_stamp = args.run_stamp or None
            jp = write_json_unique(out_dir, "production-path-repair-preview", preview, run_stamp=run_stamp, cohort="path-repair-ids-50")
            exported = {"json": str(jp), **_export_visibility(svc, out_dir, args.out_dir or None)}
        if args.json:
            _print_json({**preview, "export": exported, "out_file": out_written})
        else:
            print(json.dumps({
                "schema": preview["schema"], "mode": preview["mode"],
                "job_id": preview["job_id"], "manifest_id": preview["manifest_id"],
                "repair_digest": preview["repair_digest"],
                "item_count": preview["item_count"], "change_count": preview["change_count"],
                "no_op": preview["no_op"], "live_verified": preview["live_verified"],
                "live_verification": preview["live_verification"],
                "blocked": preview["blocked"], "blockers": preview["blockers"],
                "revision_effects": preview["revision_effects"],
                "metadata_effects": preview["metadata_effects"],
                "stale_source_membership_count": preview["stale_source_membership_diagnostics"]["count"],
                "db_path": preview["db_path"], "db_source": preview["db_source"],
                "out_file": out_written, "export": exported,
                "apply_confirm_phrase": preview["apply_confirm_phrase"],
                "note": preview["note"],
            }, indent=2))
        return 0 if not preview.get("blocked") else 2
    if cmd == "production-repair-apply":
        svc = _service(args)
        _validate_production_db(svc, args, require_operational=True)
        gates = _require_live_production_gates(svc)
        if not getattr(args, "confirm_apply", False) or str(getattr(args, "owner_repair_confirm", "") or "") != PATH_REPAIR_CONFIRM_PHRASE:
            print(f"HOLD: path repair apply requires --confirm-apply --owner-repair-confirm {PATH_REPAIR_CONFIRM_PHRASE!r} after review of the exact repair preview digest.")
            return 2
        repair_job_id = str(getattr(args, "job_id", "") or "").strip()
        repair_manifest_id = str(getattr(args, "manifest_id", "") or "").strip()
        repair_approval_digest = str(getattr(args, "approval_digest", "") or "").strip()
        repair_plan_digest = str(getattr(args, "plan_digest", "") or "").strip()
        if not all((repair_job_id, repair_manifest_id, repair_approval_digest, repair_plan_digest)):
            raise ProductionBatchHold("repair_identity_required:job_id,manifest_id,approval_digest,plan_digest")
        ids = _parse_id_list_arg(args.exact_file_ids)
        transport = GoogleDriveTransport(_resolve_token_path(args, svc.config))
        full_identity = svc.identity()
        identity = dict(full_identity)
        identity["db_path"] = str(svc.db_path)
        with svc.db(read_only=False) as db:
            res = apply_production_path_repair(
                db, args.repair_digest, ids, transport=transport, backup_path=args.backup_path,
                confirm=True, owner_confirm=str(getattr(args, "owner_repair_confirm", "")),
                job_id=repair_job_id, manifest_id=repair_manifest_id,
                approval_digest=repair_approval_digest, plan_digest=repair_plan_digest,
                db_identity=identity,
                expected_job_id=repair_job_id, expected_manifest_id=repair_manifest_id,
                expected_approval_digest=repair_approval_digest,
                expected_plan_digest=repair_plan_digest,
            )
        res["db_path"] = str(svc.db_path)
        res["db_source"] = getattr(svc.config, "db_source", "")
        res["gates"] = gates
        exported = None
        if getattr(args, "export", False):
            exported = _export_production_result(svc, args, res, "production-repair-apply", "production-path-repair-apply", "path-repair-ids-50")
        _print_json({**res, "export": exported})
        return 0 if res.get("ok") else 2
    if cmd == "rollback-organisation":
        svc = _service(args)
        if not args.confirm_rollback:
            print("HOLD: rollback requires --confirm-rollback")
            return 2
        _require_live_production_gates(svc)
        _validate_production_db(svc, args, require_operational=True)
        with svc.db(read_only=False) as db:
            transport = GoogleDriveTransport(_resolve_token_path(args, svc.config))
            res = rollback_organisation(db, args.manifest_id, transport=transport, confirm=True)
        _print_json(res)
        return 0 if res.get("status") in ("rolled_back", "already_rolled_back") else 2
    if cmd == "plan-filenames":
        svc = _service(args)
        incoming = _load_incoming_preview(args.incoming_json)
        with svc.db(read_only=True) as db:
            plan = plan_filename_cleansing_from_db(db, incoming_preview=incoming)
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="filename-cleansing", cohort="preview-all")
            run_stamp = args.run_stamp or None
            rows = _filename_preview_rows(plan.get("items") or [])
            jp = write_json_unique(out_dir, "filename-cleansing-preview-all", plan, run_stamp=run_stamp, cohort="active-plus-incoming-preview")
            cp = write_csv_unique(out_dir, "filename-cleansing-preview-all", rows, run_stamp=run_stamp, cohort="active-plus-incoming-preview")
            exported = {"json": str(jp), "csv": str(cp), "rows": len(rows)}
        if args.json:
            _print_json(plan if args.export else {**plan, "items": (plan.get("items") or [])[:50]})
        else:
            print(json.dumps({
                "plan_digest": plan["active_plan_digest"], "preview_digest": plan["preview_digest"],
                "counts": plan["counts"], "export": exported,
                "note": "Preview only; no rename executed. Incoming preview items are excluded from mutable exact-ID execution.",
            }, indent=2))
        return 0
    if cmd == "execute-filenames":
        svc = _service(args)
        if not args.confirm_execute or args.owner_filename_confirm != EXECUTION_CONFIRM_PHRASE:
            print(f"HOLD: execution requires --confirm-execute --owner-filename-confirm {EXECUTION_CONFIRM_PHRASE!r} after review of an exact-ID preview.")
            return 2
        exact_ids = [x.strip() for x in str(args.exact_file_ids or "").split(",") if x.strip()]
        _require_live_production_gates(svc)
        _validate_production_db(svc, args, require_operational=True)
        with svc.db(read_only=False) as db:
            transport = GoogleDriveTransport(_resolve_token_path(args, svc.config))
            res = execute_filename_plan(
                db, args.plan_digest, transport=transport, confirm=True, exact_file_ids=exact_ids,
                max_files=min(max(1, int(args.max_files or 3)), 3),
            )
        _print_json(res)
        return 0 if res.get("status") == "completed" else 2
    if cmd == "rollback-filenames":
        svc = _service(args)
        if not args.confirm_rollback:
            print("HOLD: rollback requires --confirm-rollback")
            return 2
        _require_live_production_gates(svc)
        _validate_production_db(svc, args, require_operational=True)
        with svc.db(read_only=False) as db:
            transport = GoogleDriveTransport(_resolve_token_path(args, svc.config))
            res = rollback_filename_renames(db, args.manifest_id, transport=transport, confirm=True)
        _print_json(res)
        return 0 if res.get("status") in ("rolled_back", "already_rolled_back") else 2
    if cmd == "plan-recovery":
        svc = _service(args)
        excluded = _load_excluded_ids(args.completed_ids_file)
        with svc.db(read_only=True) as db:
            plan = build_recovery_plan(db, exclude_ids=excluded)
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="recovery-preview", cohort="all", out_dir=args.out_dir or None)
            run_stamp = args.run_stamp or None
            jp = write_json_unique(out_dir, "metadata-recovery-preview-all", plan, run_stamp=run_stamp, cohort="all")
            cp = write_csv_unique(out_dir, "metadata-recovery-preview-all", _recovery_csv_rows(plan), run_stamp=run_stamp, cohort="eligible")
            exported = {"json": str(jp), "csv": str(cp), "rows": len(_recovery_csv_rows(plan))}
        if args.json:
            _print_json(plan if args.export else {**plan, "eligible_rows": (plan.get("eligible_rows") or [])[:20]})
        else:
            print(json.dumps({
                "generated_utc": plan["generated_utc"], "mode": plan["mode"],
                "full_plan": plan["full_plan"], "eligible": plan["eligible"],
                "eligible_digest": plan["eligible_digest"], "held_rows_count": plan["held_rows_count"],
                "held_excluded_counts": plan["held_excluded_counts"], "pilot_ids": plan["pilot_ids"],
                "export": exported, "auto_action": plan["auto_action"],
            }, indent=2))
        return 0
    if cmd == "execute-recovery":
        svc = _service(args)
        if not args.confirm_execute or args.owner_recovery_confirm != RECOVERY_CONFIRM_PHRASE:
            print(f"HOLD: execution requires --confirm-execute --owner-recovery-confirm {RECOVERY_CONFIRM_PHRASE!r} after review of an exact-ID preview.")
            return 2
        if int(args.max_files or 0) < 1 or int(args.max_files or 0) > RECOVERY_MAX_EXECUTION_IDS:
            print(f"HOLD: --max-files must be between 1 and {RECOVERY_MAX_EXECUTION_IDS}.")
            return 2
        exact_ids = [x.strip() for x in str(args.exact_file_ids or "").split(",") if x.strip()]
        excluded = _load_excluded_ids(args.completed_ids_file)
        with svc.db(read_only=False) as db:
            res = execute_recovery_plan(
                db, args.plan_digest, exact_ids, confirm=True, max_files=int(args.max_files),
                exclude_ids=excluded,
            )
        res["auto_action"] = "none_no_drive_or_sheet_write"
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="recovery-execute", cohort="exact-ids", out_dir=args.out_dir or None)
            jp = write_json_unique(out_dir, "metadata-recovery-execute", res, run_stamp=args.run_stamp or None, cohort=f"exact-ids-{len(exact_ids)}")
            exported = {"json": str(jp)}
        if args.json:
            _print_json({**res, "export": exported})
        else:
            print(json.dumps({
                "job_id": res["job_id"], "status": res["status"], "requested": res["requested"],
                "changed_files": res["changed_files"], "changed_fields": res["changed_fields"],
                "readback_verified": res["readback_verified"], "rollback_manifest_id": res["rollback_manifest_id"],
                "export": exported,
            }, indent=2))
        return 0 if res.get("status") == "completed" else 2
    if cmd == "sheet-preview":
        svc = _service(args)
        if not args.live:
            print("HOLD: sheet-preview requires --live for read-only access to the real V3 Sheet. Offline fake transport is not production evidence.")
            return 2
        sid = _resolve_v3_sheet_id(args, svc)
        exact_ids = [x.strip() for x in str(args.exact_file_ids or "").split(",") if x.strip()]
        transport = GoogleSheetTransport(token_path=_resolve_token_path(args, svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
        with svc.db(read_only=True) as db:
            preview = preview_sheet_exact(db, transport, sid, exact_ids, legacy_sheet_id=svc.config.legacy_sheet_id)
        public = _sheet_public_preview(preview)
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="sheet-preview", cohort="exact-ids", out_dir=args.out_dir or None)
            jp = write_json_unique(out_dir, "sheet-exact-preview", public, run_stamp=args.run_stamp or None, cohort=f"exact-ids-{len(exact_ids)}")
            exported = {"json": str(jp)}
        if args.json:
            _print_json({**public, "export": exported})
        else:
            print(json.dumps({
                "plan_digest": public["plan_digest"], "spreadsheet_id": public["spreadsheet_id"],
                "exact_file_ids": public["exact_file_ids"], "rows_with_changes": public["rows_with_changes"],
                "cell_count": public["cell_count"], "blocked": public["blocked"],
                "blocked_reasons": public["blocked_reasons"], "export": exported,
                "mode": public["mode"], "auto_action": public["auto_action"],
            }, indent=2))
        return 0 if not public.get("blocked") else 2
    if cmd == "sheet-exact-sync":
        svc = _service(args)
        if not args.live:
            print("HOLD: sheet-exact-sync requires --live for the real V3 Sheet.")
            return 2
        if not args.confirm_sync or args.owner_sheet_confirm != SHEET_SYNC_CONFIRM_PHRASE:
            print(f"HOLD: sync requires --confirm-sync --owner-sheet-confirm {SHEET_SYNC_CONFIRM_PHRASE!r} after review of the exact-row preview.")
            return 2
        max_rows = int(args.max_rows or MAX_SHEET_ROWS_PER_RUN)
        if max_rows < 1 or max_rows > MAX_SHEET_ROWS_PER_RUN:
            print(f"HOLD: --max-rows must be between 1 and {MAX_SHEET_ROWS_PER_RUN}.")
            return 2
        sid = _resolve_v3_sheet_id(args, svc)
        exact_ids = [x.strip() for x in str(args.exact_file_ids or "").split(",") if x.strip()]
        transport = GoogleSheetTransport(token_path=_resolve_token_path(args, svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
        with svc.db(read_only=False) as db:
            res = sync_sheet_exact(
                db, transport, sid, args.plan_digest, exact_ids, confirm=True,
                legacy_sheet_id=svc.config.legacy_sheet_id, max_rows=max_rows,
            )
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="sheet-exact-sync", cohort="exact-ids", out_dir=args.out_dir or None)
            jp = write_json_unique(out_dir, "sheet-exact-sync", res, run_stamp=args.run_stamp or None, cohort=f"exact-ids-{len(exact_ids)}")
            exported = {"json": str(jp)}
        _print_json({**res, "export": exported})
        return 0 if res.get("ok") else 2
    if cmd == "sheet-subgenre-preview":
        svc = _service(args)
        if not args.live:
            print("HOLD: sheet-subgenre-preview requires --live for read-only access to the real V3 Sheet.")
            return 2
        sid = _resolve_v3_sheet_id(args, svc)
        transport = GoogleSheetTransport(token_path=_resolve_token_path(args, svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
        res = preview_subgenre_dropdowns(transport, sid, legacy_sheet_id=svc.config.legacy_sheet_id)
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="subgenre-dropdown-preview", cohort="all", out_dir=args.out_dir or None)
            jp = write_json_unique(out_dir, "subgenre-dropdown-preview", res, run_stamp=args.run_stamp or None, cohort="owner-taxonomy")
            exported = {"json": str(jp)}
        _print_json({**res, "export": exported})
        return 0
    if cmd == "duplicate-review":
        svc = _service(args)
        review = build_duplicate_review(args.incoming_json, incoming_label=args.incoming_label or "Electric Fox")
        exported = None
        if args.export:
            out_dir = svc.config.resolve_export_dir(command="duplicate-review", cohort="electric-fox", out_dir=args.out_dir or None)
            run_stamp = args.run_stamp or None
            jp = write_json_unique(out_dir, "duplicate-review-electric-fox-compact", review, run_stamp=run_stamp, cohort="incoming-95-active-2365")
            cp = write_csv_unique(out_dir, "duplicate-review-electric-fox-compact", duplicate_review_csv_rows(review), run_stamp=run_stamp, cohort="incoming-95")
            exported = {"json": str(jp), "csv": str(cp), "rows": len(duplicate_review_csv_rows(review))}
        if args.json:
            _print_json(review if args.export else {**review, "active_trusted_recording_candidate_pairs": (review.get("active_trusted_recording_candidate_pairs") or [])[:20]})
        else:
            print(json.dumps({
                "schema": review["schema"], "incoming_review_summary": review["incoming_review_summary"],
                "pair_overview": review["pair_overview"], "upload_completeness_from_prior_evidence": review["upload_completeness_from_prior_evidence"],
                "export": exported, "auto_action": review["auto_action"],
                "next_owner_action": review["policy"]["next_owner_action"],
            }, indent=2))
        return 0
    if cmd == "sheet-stage":
        svc = _service(args)
        res = svc.stage_local_sheet(args.out or None, args.run_stamp or None)
        _print_json(res if args.json else {k: v for k, v in res.items() if k != "checks"})
        if not args.json:
            print(f"Staging workbook: {res['path']}\nSHA256: {res['sha256']}\nValidated: {res['ok']}")
        return 0 if res.get("ok") else 2
    if cmd == "sheet-create-staging":
        svc = _service(args)
        if not args.confirm_create_sheet:
            print("HOLD: pass --confirm-create-sheet to create/resume the distinct Sheet V2 staging workbook.")
            return 2
        if not args.live:
            res = svc.stage_sheet_fake()
            res["live_creation_performed"] = False
            res["note"] = "Offline fake staging only. Use --live for the authorised native Google Sheet V2 staging creation."
            _print_json(res)
            return 0
        token = _resolve_token_path(args, svc.config)
        transport = GoogleSheetTransport(token_path=token, legacy_sheet_id=svc.config.legacy_sheet_id)
        res = svc.ensure_staging_sheet(transport, confirm=True, parent_folder_id=args.parent_folder_id or "")
        _print_json(res)
        if res.get("spreadsheet_id") and not args.json:
            print(f"Sheet V2 URL: {res.get('url')}\nSpreadsheet ID: {res['spreadsheet_id']}\nDistinct from legacy: {res.get('distinct_from_legacy')}")
        return 0 if res.get("status") == "completed" else 2
    if cmd == "sheet-sync":
        svc = _service(args)
        if not args.live:
            print("HOLD: sheet-sync requires --live (real Google Sheets transport). Offline staging uses sheet-stage / fake transport.")
            return 2
        sid = (args.sheet_id or svc.config.sheet_id_v2 or "").strip()
        if not sid:
            print("HOLD: no V3 Sheet ID configured.")
            return 2
        if sid == svc.config.legacy_sheet_id or sid == LEGACY_SHEET_ID:
            print("HOLD: refusing legacy Sheet ID.")
            return 2
        svc.config.set("V3_SHEET_ID", sid, save=True)
        transport = GoogleSheetTransport(token_path=_resolve_token_path(args, svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
        canary_ids = [x.strip() for x in str(getattr(args, "canary_file_ids", "") or "").split(",") if x.strip()] or None
        res = svc.sync_sheet(transport, canary_file_ids=canary_ids)
        _print_json(res)
        return 0
    if cmd == "reports":
        svc = _service(args)
        res = svc.export_reports(args.run_stamp or None, out_dir=args.out_dir or None)
        if args.json:
            _print_json(res)
        else:
            _print_json({
                "export_dir": res["export_dir"],
                "summary": res.get("summary"),
                "files": res.get("files"),
                "selected_kind": res.get("selected_kind"),
                "shared_storage": res.get("shared_storage"),
                "device_file_manager_results_path": res.get("device_file_manager_results_path"),
                "warning": res.get("warning", ""),
                "recovery_action": res.get("recovery_action", ""),
            })
            print(res["printed_path_instruction"])
            if res.get("warning"):
                print(f"WARNING: {res['warning']}", file=sys.stderr)
            if res.get("recovery_action"):
                print(f"RECOVERY: {res['recovery_action']}", file=sys.stderr)
        return 0
    if cmd == "verify-export-location":
        svc = _service(args)
        res = verify_export_location(svc.config, out_dir=args.out_dir or None)
        if args.json:
            _print_json(res)
        else:
            print(f"Export verification: {res['status']}")
            print(f"Results dir: {res['results_dir']}")
            print(f"Storage kind: {res['selected_kind']} (shared={res['shared_storage']})")
            if res.get("device_file_manager_results_path"):
                print(f"Device file-manager path: {res['device_file_manager_results_path']}")
            if res.get("warning"):
                print(f"WARNING: {res['warning']}", file=sys.stderr)
            if res.get("recovery_action"):
                print(f"RECOVERY: {res['recovery_action']}", file=sys.stderr)
            if res.get("host_proof_command"):
                print(f"Native Termux proof (NOT run from this environment): {res['host_proof_command']}")
        return 0 if res.get("write_readback_verified") else 2
    if cmd == "recover-pending-exports":
        svc = _service(args)
        res = recover_pending_exports(svc.config, out_dir=args.out_dir or None)
        if args.json:
            _print_json(res)
        else:
            _print_json({
                "status": res.get("status"),
                "pending_count": res.get("pending_count"),
                "moved_count": len(res.get("moved_files") or []),
                "failed_count": len(res.get("failed_files") or []),
                "target_results_dir": res.get("target_results_dir"),
                "warning": res.get("warning", ""),
                "recovery_action": res.get("recovery_action", ""),
            })
            if res.get("warning"):
                print(f"WARNING: {res['warning']}", file=sys.stderr)
            if res.get("recovery_action") and res.get("status") == "HELD_IN_PRIVATE_SPOOL":
                print(f"RECOVERY: {res['recovery_action']}", file=sys.stderr)
        return 0 if res.get("status") in ("RECOVERED", "NO_PENDING_EXPORTS") else (2 if res.get("status") in ("FAILED", "PARTIAL") else 0)
    if cmd == "backup":
        svc = _service(args)
        res = svc.backup(args.label)
        _print_json(res)
        return 0
    if cmd == "restore":
        svc = _service(args)
        res = svc.restore_backup(args.backup_path, confirm=args.confirm_restore)
        _print_json(res)
        return 0
    if cmd == "research":
        svc = _service(args)
        provider_names: List[str] = []
        for raw in args.provider or []:
            provider_names.extend([p.strip() for p in str(raw).split(",") if p.strip()])
        res = svc.targeted_research(
            file_ids=args.file_id,
            providers=None,
            provider_names=provider_names or None,
            mode=args.mode,
            allow_network=bool(args.allow_network),
            dry_run=True if args.dry_run else None,
            confirm_persist=bool(args.confirm_persist),
            max_files=args.max_files,
            max_requests_per_provider=args.max_requests_per_provider,
            out_dir=args.out_dir or None,
            run_stamp=args.run_stamp or None,
            cohort=f"files-{len(args.file_id)}",
            export_summary=True,
        )
        if args.json:
            _print_json(res)
        else:
            _print_json(compact_summary(res))
            print("Per-file results:")
            for rep in res.get("reports") or []:
                s = rep.get("summary") or {}
                print(
                    f"  {rep.get('file_id')}: status={rep.get('status')} reason={rep.get('terminal_reason')} "
                    f"providers={s.get('providers_total', 0)} attempts={s.get('provider_attempts', 0)} "
                    f"network={s.get('network_attempts', 0)} cache_hits={s.get('cache_hits', 0)} "
                    f"candidates={s.get('candidates_evaluated', 0)} accepted={s.get('accepted_or_would_accept', 0)}"
                )
            exp = res.get("export") or {}
            if exp.get("ok") is False or exp.get("error"):
                print(f"EXPORT ERROR: {exp.get('error')}", file=sys.stderr)
                print(exp.get("explicit_alternative") or "Pass --out-dir <writable_dir>.", file=sys.stderr)
            elif exp:
                print(exp.get("printed_path_instruction") or "")
                for label, path in (exp.get("files") or {}).items():
                    print(f"  {label}: {path}")
                if exp.get("warning"):
                    print(f"WARNING: {exp['warning']}", file=sys.stderr)
                    print(f"RECOVERY: {exp.get('recovery_action', '')}", file=sys.stderr)
        return 0
    if cmd == "drive-capture":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        token = _resolve_token_path(args, cfg)
        out = Path(args.out).expanduser() if args.out else unique_output_path(cfg.resolve_export_dir(command="drive-capture", cohort="roots"), "drive-inventory-readonly", cohort="roots")
        roots = {
            "source": args.source_folder_id or cfg.source_folder_id,
            "vault": args.vault_folder_id or cfg.vault_folder_id,
        }
        res = capture_drive_roots_readonly(token, roots, out)
        _print_json(res)
        return 0 if res.get("complete") else 2
    if cmd == "sheet-capture-legacy":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        token = _resolve_token_path(args, cfg)
        out = Path(args.out).expanduser() if args.out else unique_output_path(cfg.resolve_export_dir(command="sheet-capture-legacy", cohort="legacy"), "legacy-sheet-readonly", cohort="legacy")
        res = _capture_legacy_sheet_readonly(token, args.sheet_id, out)
        _print_json(res)
        return 0
    if cmd == "local":
        argv = ["--config-dir", args.config_dir or "", "--db", args.db or "", "--host", args.host, "--port", str(args.port)]
        if args.enable_mutations:
            argv.append("--enable-mutations")
        return _local_main([a for a in argv if a != ""])
    if cmd == "cutover-preflight":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        res = cutover_preflight(cfg, source_db=args.source_db or None, target_sheet_id=args.target_sheet_id or None)
        _print_json(res)
        return 0 if res.get("status") == "PASS" else 2
    if cmd == "cutover":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        res = execute_cutover(cfg, owner_confirmation=args.owner_confirm, source_db=args.source_db or None, target_sheet_id=args.target_sheet_id or None)
        _print_json(res)
        print(f"Cutover journal: {cfg.config_dir / 'cutover_journal.json'}")
        print(f"Rollback: {res.get('rollback_command')}")
        return 0
    if cmd == "cutover-rollback":
        cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
        res = rollback_v3_config(cfg, env_backup=args.env_backup or None)
        _print_json(res)
        return 0
    if cmd == "menu":
        return v3_menu(args)
    print(f"Unknown v3 command: {cmd}", file=sys.stderr)
    return 2


def v3_menu(args: Optional[argparse.Namespace] = None) -> int:
    config_dir = getattr(args, "config_dir", "") if args else ""
    db_arg = getattr(args, "db", "") if args else ""

    def ask(label: str) -> Optional[str]:
        try:
            return input(label).strip()
        except EOFError:
            return None

    def cfg() -> V3Config:
        return V3Config(config_dir=config_dir or None, db_path=db_arg or None)

    def ask_repair_identity() -> Optional[Dict[str, str]]:
        job_id = ask("Reviewed production job_id: ")
        manifest_id = ask("Reviewed rollback manifest_id: ")
        approval_digest = ask("Reviewed approval_digest: ")
        plan_digest = ask("Reviewed plan_digest: ")
        if None in (job_id, manifest_id, approval_digest, plan_digest):
            return None
        identity = {
            "job_id": str(job_id or "").strip(),
            "manifest_id": str(manifest_id or "").strip(),
            "approval_digest": str(approval_digest or "").strip(),
            "plan_digest": str(plan_digest or "").strip(),
        }
        if not all(identity.values()):
            print("HOLD: all reviewed repair identifiers are required.")
            return {}
        return identity

    def export_json(svc: V3Service, payload: Any, command: str, name: str, cohort: str) -> str:
        out_dir = svc.config.resolve_export_dir(command=command, cohort=cohort)
        return str(write_json_unique(out_dir, name, payload, cohort=cohort))

    print("\nMusicVault V3.0.3.3 — Controlled Production Menu (non-acoustic)")
    while True:
        print("\n1. Dashboard / status")
        print("2. Field coverage summary")
        print("3. Preview parent routing plan (read-only, no moves)")
        print("4. Export reports (automatic accessible Downloads/MusicVault/<version>/results)")
        print("5. Stage local Sheet V2 XLSX")
        print("6. Launch V3 Local app (loopback, mutations OFF by default)")
        print("7. Validate V3 migration/DB")
        print("8. Owner cutover preflight (read-only)")
        print("9. Backup V3 DB (private)")
        print("10. Verify export location (write/readback + shared-storage check)")
        print("11. Recover pending exports from private spool")
        print("12. Preview filename cleansing plan (read-only candidate; no rename)")
        print("13. Preview metadata recovery plan (read-only; no field writes)")
        print("14. Execute metadata recovery (exact IDs + digest + typed confirm; bounded)")
        print("15. Preview exact-ID Sheet sync (read-only; live V3 Sheet)")
        print("16. Execute exact-ID Sheet sync (exact rows + digest + typed confirm; max 5)")
        print("17. Preview subgenre dropdown options (read-only)")
        print("18. Execute parent routing pilot (exact IDs <=5 + digest + typed confirm)")
        print("19. Duplicate review compact export (read-only cached ISRC evidence)")
        print("20. Execute filename cleansing pilot (exact IDs <=3 + digest + typed confirm)")
        print("21. Production manifest: full source-only review export (read-only JSON+CSV)")
        print("22. Preview bounded production batch (exact IDs <=50 + subset digest; read-only)")
        print("23. Execute bounded production batch (exact IDs <=50 + digest + typed confirm)")
        print("24. Reconcile bounded production batch readback only (never replays moves)")
        print("25. Preview bounded Sheet batch (exact IDs <=50; <=5-row exact chunk digests)")
        print("26. Execute bounded Sheet batch (chunk digests + typed confirm; closes batch)")
        print("27. Preview exact 50-ID path-reconciliation repair (read-only)")
        print("28. Apply approved exact 50-ID path-reconciliation repair (backup + live readback + typed confirm)")
        print("0. Exit")
        try:
            choice = input("Select: ").strip()
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print()
            return 0
        try:
            if choice == "0":
                return 0
            if choice == "1":
                _run(argparse.Namespace(v3_command="status", config_dir=config_dir, db=db_arg, json=False))
            elif choice == "2":
                svc = V3Service(cfg())
                _print_json(svc.coverage())
            elif choice == "3":
                svc = V3Service(cfg())
                plan = svc.organisation_plan()
                print(json.dumps({"plan_digest": plan["plan_digest"], "counts": plan["counts"], "folders": len(plan["folders"])}, indent=2))
            elif choice == "4":
                svc = V3Service(cfg())
                res = svc.export_reports()
                print(res["printed_path_instruction"])
                if res.get("warning"):
                    print(f"WARNING: {res['warning']}")
                if res.get("recovery_action"):
                    print(f"RECOVERY: {res['recovery_action']}")
            elif choice == "5":
                svc = V3Service(cfg())
                res = svc.stage_local_sheet()
                print(f"Staging workbook: {res['path']}\nValidated: {res['ok']}")
            elif choice == "6":
                _local_main(["--config-dir", config_dir, "--db", db_arg] if config_dir or db_arg else [])
            elif choice == "7":
                _run(argparse.Namespace(v3_command="migrate-validate", config_dir=config_dir, db=db_arg, target_db="", source_db="", json=False))
            elif choice == "8":
                _run(argparse.Namespace(v3_command="cutover-preflight", config_dir=config_dir, db=db_arg, source_db="", target_sheet_id="", json=False))
            elif choice == "9":
                svc = V3Service(cfg())
                print(json.dumps(svc.backup("menu"), indent=2))
            elif choice == "10":
                svc = V3Service(cfg())
                res = verify_export_location(svc.config)
                print(json.dumps({
                    "status": res["status"], "results_dir": res["results_dir"],
                    "selected_kind": res["selected_kind"], "shared_storage": res["shared_storage"],
                    "device_file_manager_results_path": res.get("device_file_manager_results_path"),
                    "warning": res.get("warning"), "recovery_action": res.get("recovery_action"),
                    "host_proof": res.get("host_proof"), "host_proof_command": res.get("host_proof_command"),
                }, indent=2))
            elif choice == "11":
                svc = V3Service(cfg())
                res = recover_pending_exports(svc.config)
                print(json.dumps({
                    "status": res.get("status"), "pending_count": res.get("pending_count"),
                    "moved_count": len(res.get("moved_files") or []),
                    "failed_count": len(res.get("failed_files") or []),
                    "moved_files": [m.get("destination") for m in (res.get("moved_files") or [])],
                    "target_results_dir": res.get("target_results_dir"),
                    "warning": res.get("warning"), "recovery_action": res.get("recovery_action"),
                }, indent=2))
            elif choice == "12":
                svc = V3Service(cfg())
                with svc.db(read_only=True) as db:
                    plan = plan_filename_cleansing_from_db(db)
                print(json.dumps({
                    "mode": "read_only_preview_no_rename",
                    "active_plan_digest": plan["active_plan_digest"],
                    "preview_digest": plan["preview_digest"],
                    "counts": plan["counts"],
                }, indent=2))
            elif choice == "13":
                svc = V3Service(cfg())
                with svc.db(read_only=True) as db:
                    plan = build_recovery_plan(db)
                out_dir = svc.config.resolve_export_dir(command="recovery-preview", cohort="all")
                jp = write_json_unique(out_dir, "metadata-recovery-preview-all", plan, cohort="all")
                cp = write_csv_unique(out_dir, "metadata-recovery-preview-all", _recovery_csv_rows(plan), cohort="eligible")
                print(json.dumps({
                    "mode": plan["mode"], "eligible_digest": plan["eligible_digest"],
                    "full_plan": plan["full_plan"], "eligible": plan["eligible"],
                    "held_rows_count": plan["held_rows_count"], "pilot_ids": plan["pilot_ids"],
                    "export_json": str(jp), "export_csv": str(cp),
                }, indent=2))
            elif choice == "14":
                svc = V3Service(cfg())
                ids_text = ask("Exact Drive file IDs (comma-separated): ")
                digest = ask("Reviewed eligible plan digest: ")
                max_text = ask("Max IDs for this exact run [10]: ")
                phrase = ask(f"Type {RECOVERY_CONFIRM_PHRASE!r} to confirm: ")
                if None in (ids_text, digest, max_text, phrase):
                    return 0
                if phrase != RECOVERY_CONFIRM_PHRASE:
                    print("HOLD: typed confirmation did not match.")
                    continue
                exact_ids = [x.strip() for x in str(ids_text).split(",") if x.strip()]
                max_files = int(max_text or 10)
                if max_files < 1 or max_files > RECOVERY_MAX_EXECUTION_IDS:
                    print(f"HOLD: max IDs must be between 1 and {RECOVERY_MAX_EXECUTION_IDS}.")
                    continue
                with svc.db(read_only=False) as db:
                    res = execute_recovery_plan(db, str(digest), exact_ids, confirm=True, max_files=max_files)
                path = export_json(svc, res, "recovery-execute", "metadata-recovery-execute", f"exact-ids-{len(exact_ids)}")
                print(json.dumps({
                    "job_id": res["job_id"], "status": res["status"], "requested": res["requested"],
                    "changed_files": res["changed_files"], "changed_fields": res["changed_fields"],
                    "readback_verified": res["readback_verified"], "rollback_manifest_id": res["rollback_manifest_id"],
                    "export_json": path,
                }, indent=2))
            elif choice == "15":
                svc = V3Service(cfg())
                ids_text = ask("Exact Drive file IDs (comma-separated, max 5): ")
                if ids_text is None:
                    return 0
                exact_ids = [x.strip() for x in str(ids_text).split(",") if x.strip()]
                sid = _resolve_v3_sheet_id(argparse.Namespace(sheet_id=""), svc)
                transport = GoogleSheetTransport(token_path=_resolve_token_path(argparse.Namespace(token_path=""), svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
                with svc.db(read_only=True) as db:
                    preview = preview_sheet_exact(db, transport, sid, exact_ids, legacy_sheet_id=svc.config.legacy_sheet_id)
                public = _sheet_public_preview(preview)
                path = export_json(svc, public, "sheet-preview", "sheet-exact-preview", f"exact-ids-{len(exact_ids)}")
                print(json.dumps({
                    "plan_digest": public["plan_digest"], "spreadsheet_id": public["spreadsheet_id"],
                    "exact_file_ids": public["exact_file_ids"], "rows_with_changes": public["rows_with_changes"],
                    "cell_count": public["cell_count"], "blocked": public["blocked"],
                    "blocked_reasons": public["blocked_reasons"], "export_json": path,
                }, indent=2))
            elif choice == "16":
                svc = V3Service(cfg())
                ids_text = ask("Exact Drive file IDs (comma-separated, max 5): ")
                digest = ask("Reviewed Sheet preview digest: ")
                max_text = ask("Max rows [5]: ")
                phrase = ask(f"Type {SHEET_SYNC_CONFIRM_PHRASE!r} to confirm: ")
                if None in (ids_text, digest, max_text, phrase):
                    return 0
                if phrase != SHEET_SYNC_CONFIRM_PHRASE:
                    print("HOLD: typed confirmation did not match.")
                    continue
                max_rows = int(max_text or MAX_SHEET_ROWS_PER_RUN)
                if max_rows < 1 or max_rows > MAX_SHEET_ROWS_PER_RUN:
                    print(f"HOLD: max rows must be between 1 and {MAX_SHEET_ROWS_PER_RUN}.")
                    continue
                exact_ids = [x.strip() for x in str(ids_text).split(",") if x.strip()]
                sid = _resolve_v3_sheet_id(argparse.Namespace(sheet_id=""), svc)
                transport = GoogleSheetTransport(token_path=_resolve_token_path(argparse.Namespace(token_path=""), svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
                with svc.db(read_only=False) as db:
                    res = sync_sheet_exact(db, transport, sid, str(digest), exact_ids, confirm=True, legacy_sheet_id=svc.config.legacy_sheet_id, max_rows=max_rows)
                path = export_json(svc, res, "sheet-exact-sync", "sheet-exact-sync", f"exact-ids-{len(exact_ids)}")
                print(json.dumps({
                    "status": res["status"], "ok": res["ok"], "rows_changed": res["rows_changed"],
                    "applied_cells_count": res["applied_cells_count"], "readback_errors": res["readback_errors"],
                    "export_json": path,
                }, indent=2))
            elif choice == "17":
                svc = V3Service(cfg())
                sid = _resolve_v3_sheet_id(argparse.Namespace(sheet_id=""), svc)
                transport = GoogleSheetTransport(token_path=_resolve_token_path(argparse.Namespace(token_path=""), svc.config), legacy_sheet_id=svc.config.legacy_sheet_id)
                res = preview_subgenre_dropdowns(transport, sid, legacy_sheet_id=svc.config.legacy_sheet_id)
                path = export_json(svc, res, "subgenre-dropdown-preview", "subgenre-dropdown-preview", "owner-taxonomy")
                print(json.dumps({
                    "mode": res["mode"], "desired_parent_count": res["desired_parent_count"],
                    "desired_subgenre_option_count": res["desired_subgenre_option_count"],
                    "current_subgenre_validations_count": len(res["current_subgenre_validations"]),
                    "sync_supported": res["sync_supported"], "note": res["note"], "export_json": path,
                }, indent=2))
            elif choice == "18":
                svc = V3Service(cfg())
                try:
                    _require_live_production_gates(svc)
                    _validate_production_db(svc, argparse.Namespace(expected_db=""), require_operational=True)
                except ProductionBatchHold as exc:
                    print(f"HOLD: {exc}")
                    continue
                ids_text = ask("Exact Drive file IDs (comma-separated, max 5): ")
                digest = ask("Reviewed parent routing plan digest: ")
                allow_text = ask("Allow creation of needed canonical folders under Vault root? [y/N]: ")
                phrase = ask("Type 'EXECUTE ORGANISATION MOVES' to confirm: ")
                if None in (ids_text, digest, allow_text, phrase):
                    return 0
                if phrase != "EXECUTE ORGANISATION MOVES":
                    print("HOLD: typed confirmation did not match.")
                    continue
                exact_ids = [x.strip() for x in str(ids_text).split(",") if x.strip()]
                if not exact_ids or len(exact_ids) > 5:
                    print("HOLD: 1 to 5 exact IDs are required.")
                    continue
                transport = GoogleDriveTransport(_resolve_token_path(argparse.Namespace(token_path=""), svc.config))
                with svc.db(read_only=False) as db:
                    res = execute_organisation(
                        db, str(digest), transport=transport, vault_root_id=svc.config.vault_folder_id,
                        source_root_id=svc.config.source_folder_id, confirm=True, canary_file_ids=exact_ids,
                        max_canary_moves=5, allow_canary_folder_creation=str(allow_text).strip().lower() in ("y", "yes"),
                    )
                path = export_json(svc, res, "parent-routing-execute", "parent-routing-pilot", f"exact-ids-{len(exact_ids)}")
                print(json.dumps({
                    "job_id": res["job_id"], "status": res["status"], "moved": res["moved"],
                    "moved_items": res["moved_items"], "folder_creations": res["folder_creations"],
                    "rollback_manifest_id": res["rollback_manifest_id"], "export_json": path,
                }, indent=2))
            elif choice == "19":
                svc = V3Service(cfg())
                path_text = ask("Path to detailed ISRC/duplicate evidence JSON: ")
                if path_text is None:
                    return 0
                review = build_duplicate_review(str(path_text), incoming_label="Electric Fox")
                out_dir = svc.config.resolve_export_dir(command="duplicate-review", cohort="electric-fox")
                jp = write_json_unique(out_dir, "duplicate-review-electric-fox-compact", review, cohort="incoming-95-active-2365")
                cp = write_csv_unique(out_dir, "duplicate-review-electric-fox-compact", duplicate_review_csv_rows(review), cohort="incoming-95")
                print(json.dumps({
                    "incoming_review_summary": review["incoming_review_summary"],
                    "pair_overview": review["pair_overview"],
                    "next_owner_action": review["policy"]["next_owner_action"],
                    "export_json": str(jp), "export_csv": str(cp),
                }, indent=2))
            elif choice == "20":
                svc = V3Service(cfg())
                try:
                    _require_live_production_gates(svc)
                    _validate_production_db(svc, argparse.Namespace(expected_db=""), require_operational=True)
                except ProductionBatchHold as exc:
                    print(f"HOLD: {exc}")
                    continue
                ids_text = ask("Exact Drive file IDs (comma-separated, max 3): ")
                digest = ask("Reviewed filename preview active_plan_digest: ")
                phrase = ask("Type 'EXECUTE FILENAME RENAMES' to confirm: ")
                if None in (ids_text, digest, phrase):
                    return 0
                if phrase != EXECUTION_CONFIRM_PHRASE:
                    print("HOLD: typed confirmation did not match.")
                    continue
                exact_ids = [x.strip() for x in str(ids_text).split(",") if x.strip()]
                if not exact_ids or len(exact_ids) > 3:
                    print("HOLD: 1 to 3 exact IDs are required.")
                    continue
                transport = GoogleDriveTransport(_resolve_token_path(argparse.Namespace(token_path=""), svc.config))
                with svc.db(read_only=False) as db:
                    res = execute_filename_plan(db, str(digest), transport=transport, confirm=True, exact_file_ids=exact_ids, max_files=3)
                path = export_json(svc, res, "filename-pilot-execute", "filename-cleansing-pilot", f"exact-ids-{len(exact_ids)}")
                print(json.dumps({
                    "job_id": res["job_id"], "status": res["status"], "renamed": res.get("renamed", 0),
                    "renamed_items": res.get("renamed_items") or [], "held": res.get("held", 0),
                    "rollback_manifest_id": res.get("rollback_manifest_id"), "export_json": path,
                }, indent=2))
            elif choice == "21":
                cap = ask("Optional Drive folder capture JSON path [blank]: ")
                if cap is None:
                    return 0
                _run(argparse.Namespace(
                    v3_command="production-manifest", config_dir=config_dir, db=db_arg, json=False,
                    vault_root_id="", source_root_id="", scope=PRODUCTION_SCOPE_SOURCE_ONLY,
                    drive_capture=str(cap or ""), suggest_count=MAX_PRODUCTION_BATCH_IDS,
                    allow_folder_creation=False, expected_db="", out_dir="", run_stamp="", export=True,
                ))
            elif choice == "22":
                ids_text = ask("Ordered exact Drive file IDs (comma-separated, 1..50): ")
                if ids_text is None:
                    return 0
                allow_text = ask("Authorize canonical destination folder creation under Vault root? [y/N]: ")
                cap = ask("Optional Drive folder capture JSON path [blank]: ")
                if None in (allow_text, cap):
                    return 0
                _run(argparse.Namespace(
                    v3_command="production-preview", config_dir=config_dir, db=db_arg, json=False,
                    exact_file_ids=str(ids_text), vault_root_id="", source_root_id="",
                    scope=PRODUCTION_SCOPE_SOURCE_ONLY,
                    allow_folder_creation=str(allow_text or "").strip().lower() in ("y", "yes"),
                    drive_capture=str(cap or ""), expected_db="", out_dir="", run_stamp="", export=True,
                ))
            elif choice == "23":
                ids_text = ask("Ordered exact Drive file IDs (comma-separated, 1..50): ")
                digest = ask("Reviewed production-preview approval_digest: ")
                allow_text = ask("Authorize canonical destination folder creation under Vault root? [y/N]: ")
                cap = ask("Optional Drive folder capture JSON path [blank]: ")
                phrase = ask(f"Type {PRODUCTION_BATCH_CONFIRM_PHRASE!r} to confirm: ")
                if None in (ids_text, digest, allow_text, cap, phrase):
                    return 0
                if phrase != PRODUCTION_BATCH_CONFIRM_PHRASE:
                    print("HOLD: typed confirmation did not match.")
                    continue
                _run(argparse.Namespace(
                    v3_command="production-execute", config_dir=config_dir, db=db_arg, json=False,
                    approval_digest=str(digest), exact_file_ids=str(ids_text),
                    vault_root_id="", source_root_id="", scope=PRODUCTION_SCOPE_SOURCE_ONLY,
                    confirm_execute=True, owner_batch_confirm=str(phrase),
                    allow_folder_creation=str(allow_text or "").strip().lower() in ("y", "yes"),
                    drive_capture=str(cap or ""), transport_chunk_size=DEFAULT_TRANSPORT_CHUNK_SIZE,
                    token_path="", expected_db="", out_dir="", run_stamp="", export=True,
                ))
            elif choice == "24":
                job_text = ask("Production job_id [blank if using manifest]: ")
                manifest_text = ask("Rollback manifest_id [blank if using job]: ")
                phrase = ask("Type 'RECONCILE PRODUCTION BATCH' to confirm readback only: ")
                if None in (job_text, manifest_text, phrase):
                    return 0
                if phrase != "RECONCILE PRODUCTION BATCH":
                    print("HOLD: typed confirmation did not match.")
                    continue
                _run(argparse.Namespace(
                    v3_command="production-reconcile", config_dir=config_dir, db=db_arg, json=False,
                    job_id=str(job_text or ""), manifest_id=str(manifest_text or ""),
                    confirm_reconcile=True, token_path="", expected_db="", out_dir="", run_stamp="", export=True,
                ))
            elif choice == "25":
                ids_text = ask("Ordered exact Drive file IDs (comma-separated, 1..50): ")
                if ids_text is None:
                    return 0
                _run(argparse.Namespace(
                    v3_command="production-sheet-preview", config_dir=config_dir, db=db_arg, json=False,
                    sheet_id="", exact_file_ids=str(ids_text), live=True,
                    chunk_size=SHEET_PRODUCTION_CHUNK_ROWS, token_path="", expected_db="",
                    out_dir="", run_stamp="", export=True,
                ))
            elif choice == "26":
                ids_text = ask("Ordered exact Drive file IDs (comma-separated, 1..50): ")
                digests_text = ask("Reviewed chunk digests JSON (from menu 25): ")
                job_text = ask("Approved Drive job_id [blank if not binding]: ")
                phrase = ask(f"Type {SHEET_SYNC_CONFIRM_PHRASE!r} to confirm: ")
                if None in (ids_text, digests_text, job_text, phrase):
                    return 0
                if phrase != SHEET_SYNC_CONFIRM_PHRASE:
                    print("HOLD: typed confirmation did not match.")
                    continue
                _run(argparse.Namespace(
                    v3_command="production-sheet-sync", config_dir=config_dir, db=db_arg, json=False,
                    sheet_id="", exact_file_ids=str(ids_text), chunk_digests=str(digests_text),
                    confirm_sync=True, owner_sheet_confirm=str(phrase), live=True,
                    chunk_size=SHEET_PRODUCTION_CHUNK_ROWS, drive_job_id=str(job_text or ""),
                    token_path="", expected_db="", out_dir="", run_stamp="", export=True,
                ))
            elif choice == "27":
                live_text = ask("Perform read-only live Drive lookup too? [y/N]: ")
                if live_text is None:
                    return 0
                repair_identity = ask_repair_identity()
                if repair_identity is None:
                    return 0
                if not repair_identity:
                    continue
                _run(argparse.Namespace(
                    v3_command="production-repair-preview", config_dir=config_dir, db=db_arg, json=False,
                    **repair_identity,
                    live=str(live_text or "").strip().lower() in ("y", "yes"), token_path="",
                    expected_db="", out="", out_dir="", run_stamp="", export=True,
                ))
            elif choice == "28":
                digest = ask("Reviewed production-repair-preview repair_digest: ")
                backup = ask("Explicit SQLite online backup path (must not exist): ")
                phrase = ask(f"Type {PATH_REPAIR_CONFIRM_PHRASE!r} to confirm: ")
                if None in (digest, backup, phrase):
                    return 0
                if phrase != PATH_REPAIR_CONFIRM_PHRASE:
                    print("HOLD: typed confirmation did not match.")
                    continue
                repair_identity = ask_repair_identity()
                if repair_identity is None:
                    return 0
                if not repair_identity:
                    continue
                svc = V3Service(cfg())
                full_identity = svc.identity()
                identity = dict(full_identity)
                identity["db_path"] = str(svc.db_path)
                with svc.db(read_only=True) as db:
                    pv = preview_production_path_repair(
                        db, db_identity=identity, **repair_identity,
                        expected_job_id=repair_identity["job_id"],
                        expected_manifest_id=repair_identity["manifest_id"],
                        expected_approval_digest=repair_identity["approval_digest"],
                        expected_plan_digest=repair_identity["plan_digest"],
                    )
                if pv.get("blocked"):
                    print("HOLD: repair preview blocked: " + ";".join(pv.get("blockers") or ["unknown"]))
                    continue
                ids_text = ",".join(pv.get("ordered_file_ids") or [])
                _run(argparse.Namespace(
                    v3_command="production-repair-apply", config_dir=config_dir, db=db_arg, json=False,
                    repair_digest=str(digest), exact_file_ids=ids_text,
                    **repair_identity,
                    backup_path=str(backup or ""), confirm_apply=True, owner_repair_confirm=str(phrase),
                    token_path="", expected_db="", out_dir="", run_stamp="", export=True,
                ))
            else:
                print("Invalid selection.")
        except Exception as exc:
            print(f"HOLD/ERROR: {exc}")


def run_v3_command(args: argparse.Namespace) -> int:
    try:
        return _run(args)
    except ExportError as exc:
        print(f"EXPORT ERROR: {exc}", file=sys.stderr)
        diag = getattr(exc, "diagnostics", {}) or {}
        if diag:
            _print_json(diag)
        return 2
    except (V3ServiceHold, V3ServiceError, OrganisationHold, OrganisationError, FilenameHold, SheetV2Error, MigrationHold, MigrationError, RecoveryHold, RecoveryError, SheetControlHold, SheetControlError, DuplicateReviewError, ProductionBatchHold, ProductionBatchError) as exc:
        print(f"HOLD: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted; no uncontrolled write performed.", file=sys.stderr)
        return 130
