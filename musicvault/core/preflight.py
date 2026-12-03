"""
Read-only production pilot preflight (v2.0.7 safety patch).

The preflight answers "is this workspace safe to plan a bounded pilot from?" without writing
anything: no schema change, no scan, no cache change, no Sheets write and no Drive mutation.
Remote checks are optional and only performed when a read-only Google client is supplied, because
reading the library is useful while *planning* and must never be confused with executing.

Every section states whether it was actually checked. A section that could not be checked reports
``status: "not_checked"`` with a reason instead of a zero, so "no eligible rows" is never confused
with "we could not look".
"""
import json
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Config
from ..db import Database
from .acoustic_audit import audit_acoustic_evidence
from .drive_moves import MAX_PLAN_ITEMS, build_move_plan
from .sheets_sync import (
    APPLY_MARKER_KIND,
    APPLY_MARKER_PREFIX,
    PILOT_MAX_ROW_UPDATES,
    apply_marker_id,
    apply_record_state,
    build_tracks_write_preview,
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_or_empty(raw: Any) -> Dict[str, Any]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _db_integrity(db: Database) -> Dict[str, Any]:
    try:
        with db._get_connection() as conn:
            result = str(conn.execute("PRAGMA quick_check").fetchone()[0])
    except Exception as exc:  # pragma: no cover - corrupted/unreadable database
        return {"status": "error", "detail": str(exc), "ok": False}
    return {"status": result, "ok": result.lower() == "ok"}


def _unique_file_ids(db: Database) -> Dict[str, Any]:
    """Distinct file IDs by inventory scope, independent of the membership summary."""
    try:
        with db._get_connection() as conn:
            total = int(conn.execute("SELECT COUNT(DISTINCT file_id) FROM tracks").fetchone()[0])
            live = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT file_id) FROM tracks WHERE is_live_source = 1 AND quarantined = 0"
                ).fetchone()[0]
            )
            by_role: Dict[str, int] = {}
            has_membership = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            if has_membership:
                by_role = {
                    str(r[0]): int(r[1])
                    for r in conn.execute(
                        "SELECT role, COUNT(DISTINCT file_id) FROM root_membership GROUP BY role"
                    )
                }
        return {"status": "checked", "total_distinct": total, "live_source_distinct": live, "by_role": by_role}
    except Exception as exc:  # pragma: no cover - partial/old schema
        return {"status": "not_checked", "detail": str(exc)}


def _scan_state(db: Database) -> Dict[str, Any]:
    try:
        with db._get_connection() as conn:
            active = int(conn.execute("SELECT COUNT(*) FROM scan_runs WHERE status = 'in_progress'").fetchone()[0])
            rows = list(
                conn.execute(
                    "SELECT scan_id, source_folder_id, started_utc, completed_utc, status, seen_count "
                    "FROM scan_runs ORDER BY scan_id DESC LIMIT 3"
                )
            )
    except Exception as exc:  # pragma: no cover - older/partial schema
        return {"status": "not_checked", "detail": str(exc), "in_progress_runs": None, "recent": []}
    return {
        "status": "checked",
        "in_progress_runs": active,
        "recent": [dict(r) for r in rows],
    }


def _marker_audit(db: Database, sample_limit: int, db_path: Path) -> Dict[str, Any]:
    """Summarise durable Sheets apply markers and Drive journals without changing them."""
    try:
        with db._get_connection() as conn:
            rows = list(
                conn.execute(
                    "SELECT manifest_id, status, created_utc, manifest_json FROM rollback_manifests "
                    "ORDER BY created_utc DESC"
                )
            )
    except Exception as exc:  # pragma: no cover - unreadable database
        return {"status": "not_checked", "detail": str(exc)}

    markers: List[Dict[str, Any]] = []
    write_manifests = 0
    drive_journals: List[Dict[str, Any]] = []
    drive_journal_count = 0
    drive_rollbacks = 0
    other_workspace = 0
    apply_states: Dict[str, int] = {}

    for row in rows:
        record = dict(row)
        manifest_id = str(record.get("manifest_id") or "")
        payload = _json_or_empty(record.get("manifest_json"))
        kind = str(payload.get("kind") or "")
        if kind == APPLY_MARKER_KIND or manifest_id.startswith(APPLY_MARKER_PREFIX):
            state = apply_record_state(payload) or "unknown"
            apply_states[state] = apply_states.get(state, 0) + 1
            workspace = payload.get("workspace") or {}
            workspace_db = str(workspace.get("db_path") or "")
            if workspace_db and Path(workspace_db).resolve() != db_path.resolve():
                other_workspace += 1
            if len(markers) < sample_limit:
                markers.append({
                    "marker_id": manifest_id,
                    "state": state,
                    "approval_id": str(payload.get("current_approval_id") or payload.get("approval_id") or ""),
                    "manifest_id": str(payload.get("manifest_id") or ""),
                    "spreadsheet_id": str(payload.get("spreadsheet_id") or ""),
                    "preview_sha256": str(payload.get("preview_sha256") or ""),
                    "verification_status": str((payload.get("verification") or {}).get("status") or ""),
                    "cells": len(payload.get("cells") or []),
                    "workspace_db_path": workspace_db,
                })
        elif kind == "tracks_approved_write":
            write_manifests += 1
        elif kind == "drive_move_execution":
            drive_journal_count += 1
            items = payload.get("items") or {}
            states = [str((rec or {}).get("state") or "") for rec in items.values()]
            if len(drive_journals) < sample_limit:
                drive_journals.append({
                    "journal_id": manifest_id,
                    "status": str(payload.get("status") or ""),
                    "plan_sha256": str(payload.get("plan_sha256") or ""),
                    "items": len(items),
                    "moved": states.count("moved"),
                    "already_correct": states.count("already_correct"),
                    "failed": states.count("failed"),
                    "conflict": states.count("conflict"),
                    "unknown_needs_reconcile": states.count("unknown_needs_reconcile"),
                    "created_utc": str(payload.get("created_utc") or ""),
                })
        elif kind == "drive_move_rollback":
            drive_rollbacks += 1

    return {
        "status": "checked",
        "sheets_apply_markers": {
            "total": sum(apply_states.values()),
            "by_state": apply_states,
            "sample": markers,
            "recorded_in_other_workspace": other_workspace,
        },
        "sheets_write_manifests": write_manifests,
        "drive_move_journals": {"total": drive_journal_count, "sample": drive_journals},
        "drive_rollback_journals": drive_rollbacks,
    }


def _pilot_db_markers(pilot_dir: Path) -> Dict[str, Any]:
    """Read marker ids from an isolated pilot database without copying or modifying it."""
    pilot_db = pilot_dir / "musicvault.db"
    if not pilot_db.is_file():
        return {"status": "not_found", "db_path": str(pilot_db), "marker_ids": []}
    # Presence only: the contents may contain credentials and are never read here.
    env_present = (pilot_dir / ".env").is_file()
    try:
        with sqlite3.connect(f"file:{pilot_db}?mode=ro", uri=True) as conn:
            ids = [str(r[0]) for r in conn.execute("SELECT manifest_id FROM rollback_manifests")]
    except Exception as exc:
        return {"status": "error", "db_path": str(pilot_db), "detail": str(exc), "marker_ids": [], "env_present": env_present}
    return {"status": "checked", "db_path": str(pilot_db), "marker_ids": ids, "env_present": env_present}


def _sheets_plan(
    db: Database,
    config: Config,
    sheets: Any,
    max_row_updates: int,
    sample_limit: int,
) -> Dict[str, Any]:
    """Read the Tracks tab and compute the bounded preview. Never writes."""
    from ..services.sheets import _col_letter, validate_and_index_tracks_sheet

    try:
        header_row = sheets.fetch_header_row(config.sheet_id, "Tracks!1:1")
        last_col = _col_letter(max(27, len(header_row)))
        raw_rows = sheets.fetch_master_rows(config.sheet_id, f"Tracks!A2:{last_col}")
        index = validate_and_index_tracks_sheet(header_row, raw_rows)
        if not index.schema_valid:
            return {
                "status": "checked",
                "schema_valid": False,
                "schema_error": index.schema_error,
                "writes_performed": False,
            }
        raw_by_num = {i + 2: [str(c) if c is not None else "" for c in r] for i, r in enumerate(raw_rows)}
        preview = build_tracks_write_preview(
            db, config, index, raw_rows_by_num=raw_by_num, max_row_updates=max_row_updates
        )
        summary = preview["summary"]
        return {
            "status": "checked",
            "schema_valid": True,
            "sheet_rows": len(raw_rows),
            "max_row_updates": preview.get("max_row_updates"),
            "eligible_row_updates": summary.get("eligible_row_updates", 0),
            "planned_row_updates": summary.get("planned_row_updates", 0),
            "deferred_row_updates": summary.get("rows_deferred_by_limit", 0),
            "deferred_row_nums": preview.get("deferred_row_nums", [])[:sample_limit],
            "held": {
                "locked_fields_protected": summary.get("locked_fields_protected", 0),
                "existing_values_protected": summary.get("existing_values_protected", 0),
                "terms_held": summary.get("terms_held_field_candidates_count", 0),
                "discrepancy_held": summary.get("discrepancy_flags_held", 0),
                "low_or_conflict_held": summary.get("low_or_conflict_fields_held", 0),
                "malformed_lock_rows": summary.get("malformed_lock_rows_held", 0),
                "quarantined_or_stale": summary.get("quarantined_or_stale_skipped", 0),
                "stale_acoustic_evidence": summary.get("stale_acoustic_candidates_skipped", 0),
            },
            "preview_sha256": preview.get("preview_sha256", ""),
            "writes_performed": False,
            "note": "Planning only. Run sheets-sync --export-json to create an approvable artifact.",
        }
    except Exception as exc:
        return {"status": "error", "detail": str(exc), "writes_performed": False}


def _drive_plan(db: Database, config: Config, drive: Any, max_items: int, sample_limit: int) -> Dict[str, Any]:
    """Build the bounded read-only Drive move plan from a live read-only listing."""
    try:
        plan = build_move_plan(
            db,
            config,
            drive,
            source_folder_id=config.source_folder_id,
            vault_folder_id=config.vault_folder_id,
            max_items=max_items,
        )
        counts = plan.get("counts") or {}
        return {
            "status": "checked",
            "plan_sha256": plan.get("plan_sha256", ""),
            "move_authorized": plan.get("move_authorized"),
            "executable": plan.get("executable"),
            "counts": counts,
            "holds_by_reason": counts.get("holds_by_reason", {}),
            "already_correct": (plan.get("already_correct") or [])[:sample_limit],
            "items": [
                {
                    "file_id": i.get("file_id"),
                    "source_parent_id": i.get("source_parent_id"),
                    "destination_parent_id": i.get("destination_parent_id"),
                    "evidence": i.get("evidence"),
                }
                for i in (plan.get("items") or [])[:sample_limit]
            ],
            "moves_performed": False,
            "note": "Planning only. Run move-plan --export-json to create an approvable artifact.",
        }
    except Exception as exc:
        return {"status": "error", "detail": str(exc), "moves_performed": False}


def _remote_folders(drive: Any, config: Config) -> Dict[str, Any]:
    """Check that the configured remote targets are reachable, without changing them."""
    out: Dict[str, Any] = {}
    for label, folder_id in (("source_folder", config.source_folder_id), ("vault_folder", config.vault_folder_id)):
        try:
            info = drive.inspect_file(folder_id)
            out[label] = {
                "status": "checked",
                "id": folder_id,
                "name": str(info.get("name") or ""),
                "trashed": bool(info.get("trashed")),
                "parents": list(info.get("parents") or []),
            }
        except Exception as exc:
            out[label] = {"status": "error", "id": folder_id, "detail": str(exc)}
    try:
        folders = drive.get_children_folders(config.vault_folder_id) or {}
        out["vault_child_folders"] = {
            "status": "checked",
            "count": sum(len(v) for v in folders.values()),
            "names_sample": sorted(folders)[:25],
        }
    except Exception as exc:
        out["vault_child_folders"] = {"status": "error", "detail": str(exc)}
    out["account_identity"] = {
        "status": "not_checked",
        "detail": "This client exposes no account/identity endpoint; verify the signed-in Google account in the browser.",
    }
    return out


def build_pilot_preflight(
    config: Config,
    db: Database,
    *,
    drive: Optional[Any] = None,
    sheets: Optional[Any] = None,
    pilot_dir: Optional[Path] = None,
    sample_limit: int = 50,
    max_sheet_rows: int = PILOT_MAX_ROW_UPDATES,
    max_drive_items: int = MAX_PLAN_ITEMS,
) -> Dict[str, Any]:
    """
    Build the complete read-only preflight report. Performs no Sheets/Drive mutation and no DB write.
    """
    limit = max(1, int(sample_limit))
    db_exists = Path(config.db_path).is_file()
    integrity = _db_integrity(db) if db_exists else {"status": "missing", "ok": False}
    disk = shutil.disk_usage(config.config_dir)
    lock_path = Path(config.db_path).resolve().with_suffix(".lock")

    inventory: Dict[str, Any] = {"status": "not_checked"}
    acoustic: Dict[str, Any] = {"status": "not_checked"}
    if db_exists:
        try:
            inventory = {"status": "checked", **db.get_inventory_summary()}
            inventory["unique_file_ids"] = _unique_file_ids(db)
        except Exception as exc:  # pragma: no cover - partial/old schema
            inventory = {"status": "error", "detail": str(exc)}
        try:
            with db._get_connection() as conn:
                acoustic = {"status": "checked", **audit_acoustic_evidence(conn, sample_limit=limit)}
        except Exception as exc:  # pragma: no cover - partial/old schema
            acoustic = {"status": "error", "detail": str(exc)}

    markers = (
        _marker_audit(db, limit, Path(config.db_path))
        if db_exists
        else {"status": "not_checked", "detail": "database does not exist"}
    )

    pilot_check: Dict[str, Any] = {"status": "not_requested"}
    if pilot_dir is not None:
        pilot = _pilot_db_markers(Path(pilot_dir))
        if pilot.get("status") == "checked" and markers.get("status") == "checked":
            current_ids = {m["marker_id"] for m in markers["sheets_apply_markers"]["sample"]}
            # The sample is bounded; read the full id set for an exact comparison.
            with db._get_connection() as conn:
                current_ids = {str(r[0]) for r in conn.execute("SELECT manifest_id FROM rollback_manifests")}
            pilot_ids = set(pilot["marker_ids"])
            pilot_check = {
                "status": "checked",
                "pilot_db_path": pilot["db_path"],
                "pilot_env_present": bool(pilot.get("env_present")),
                "pilot_markers": len(pilot_ids),
                "missing_in_current_workspace": sorted(pilot_ids - current_ids)[:limit],
                "only_in_current_workspace": sorted(current_ids - pilot_ids)[:limit],
                "note": (
                    "Apply markers and Drive journals are database-local. If the pilot ran against an "
                    "isolated database, import those rollback_manifests rows into the production database "
                    "before switching back; never copy the whole isolated database over production."
                ),
            }
        else:
            pilot_check = {
                "status": pilot.get("status", "error"),
                "pilot_db_path": pilot.get("db_path", str(Path(pilot_dir) / "musicvault.db")),
                "detail": pilot.get("detail", "no marker table in the pilot database"),
            }

    backup_files = sorted(
        p for p in Path(config.config_dir).glob("*.sqlite") if p.is_file()
    )
    last_backup = db.last_backup_path if hasattr(db, "last_backup_path") else None

    def _backup_integrity(path: Optional[Path]) -> str:
        """Read-only quick_check of a backup file; never opens it read-write."""
        if path is None or not Path(path).is_file():
            return "not_checked"
        try:
            conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)
            try:
                row = conn.execute("PRAGMA quick_check").fetchone()
            finally:
                conn.close()
            return "ok" if row and str(row[0]).lower() == "ok" else f"failed:{row[0] if row else 'no_result'}"
        except Exception as exc:  # pragma: no cover - unreadable backup path
            return f"unreadable:{type(exc).__name__}"

    latest_integrity = _backup_integrity(backup_files[-1] if backup_files else None)
    last_exists = bool(last_backup and Path(last_backup).is_file())
    last_integrity = _backup_integrity(Path(last_backup)) if last_exists else "not_checked"
    if last_exists and last_integrity == "ok":
        backup_status = "verified"
    elif last_exists:
        backup_status = "present_failed_integrity"
    elif backup_files and latest_integrity == "ok":
        backup_status = "verified_on_disk"
    elif backup_files:
        backup_status = "present_unverified"
    else:
        backup_status = "missing"
    backups = {
        "last_backup_path": str(last_backup) if last_backup else "",
        "last_backup_exists": last_exists,
        "last_backup_integrity": last_integrity,
        "backup_files_in_config_dir": len(backup_files),
        "latest_backup_file": backup_files[-1].name if backup_files else "",
        "latest_backup_integrity": latest_integrity,
        "backup_status": backup_status,
        "backup_status_detail": (
            "A prior process recorded this backup and it passes quick_check."
            if backup_status == "verified"
            else "No in-process backup record, but a backup file exists and passes quick_check."
            if backup_status == "verified_on_disk"
            else "A backup file exists but could not be verified in this read; treat its status as unknown."
            if backup_status == "present_unverified"
            else "The recorded backup file failed integrity checking."
            if backup_status == "present_failed_integrity"
            else "No backup file was found in the configured workspace."
        ),
    }

    sheets_plan = (
        _sheets_plan(db, config, sheets, min(int(max_sheet_rows), PILOT_MAX_ROW_UPDATES), limit)
        if sheets is not None
        else {
            "status": "not_checked",
            "reason": "no read-only Google Sheets client available in this environment",
            "writes_performed": False,
        }
    )
    drive_plan = (
        _drive_plan(db, config, drive, min(int(max_drive_items), MAX_PLAN_ITEMS), limit)
        if drive is not None
        else {
            "status": "not_checked",
            "reason": "no read-only Google Drive client available in this environment",
            "moves_performed": False,
        }
    )
    remote_targets = (
        _remote_folders(drive, config)
        if drive is not None
        else {
            "source_folder": {"status": "not_checked", "id": config.source_folder_id},
            "vault_folder": {"status": "not_checked", "id": config.vault_folder_id},
            "account_identity": {"status": "not_checked"},
        }
    )

    blocking: List[str] = []
    warnings: List[str] = []
    not_checked: List[str] = []
    if not db_exists:
        blocking.append("database_missing")
    if db_exists and not integrity.get("ok"):
        blocking.append(f"database_integrity_{integrity.get('status')}")
    if not (Path(config.config_dir) / ".env").is_file():
        blocking.append("config_env_missing")
    if backups["backup_status"] == "missing":
        warnings.append("no_verified_backup_recorded")
    elif backups["backup_status"] in ("present_unverified", "present_failed_integrity"):
        warnings.append(f"backup_status_{backups['backup_status']}")
    if markers.get("status") == "checked":
        if markers["sheets_apply_markers"]["recorded_in_other_workspace"]:
            warnings.append("markers_recorded_in_other_workspace")
        for journal in markers["drive_move_journals"]["sample"]:
            if journal.get("unknown_needs_reconcile"):
                warnings.append(f"drive_journal_needs_reconcile:{journal['journal_id']}")
    if pilot_check.get("status") == "checked" and pilot_check.get("missing_in_current_workspace"):
        warnings.append("pilot_markers_missing_from_current_workspace")
    for label, section in (("sheets_pilot", sheets_plan), ("drive_pilot", drive_plan)):
        if section.get("status") == "not_checked":
            not_checked.append(label)
        elif section.get("status") == "error":
            blocking.append(f"{label}_error")

    return {
        "generated_utc": _utc_iso(),
        "read_only": True,
        "mutations_performed": False,
        "environment": {
            "config_dir": str(config.config_dir),
            "db_path": str(config.db_path),
            "db_exists": db_exists,
            "db_size_bytes": Path(config.db_path).stat().st_size if db_exists else 0,
            "database_integrity": integrity,
            "database_lock_file_present": lock_path.is_file(),
            "config_files": {
                "env": (Path(config.config_dir) / ".env").is_file(),
                "token": Path(config.token_path).is_file(),
                "client_secrets": Path(config.client_secrets_path).is_file(),
            },
            "storage_free_bytes": int(disk.free),
            "storage_free_mib": round(disk.free / (1024 * 1024), 1),
            "scan_state": _scan_state(db) if db_exists else {"status": "not_checked"},
        },
        "remote_targets": {
            **remote_targets,
            "spreadsheet_id": config.sheet_id,
            "tracks_tab": "Tracks",
            "note": (
                "These Google ids come from this workspace's config. An isolated database does not "
                "isolate Google resources: confirm every id before any separately approved write."
            ),
        },
        "inventory": inventory,
        "acoustic": acoustic,
        "review": {
            "unresolved_conflicts": (inventory.get("unresolved_conflicts") if inventory.get("status") == "checked" else None),
            "status": inventory.get("status", "not_checked"),
        },
        "sheets_pilot": sheets_plan,
        "drive_pilot": drive_plan,
        "live_write_gate": {
            "preflight_performed_writes": False,
            "sheets_apply_requires_exact_digest_and_fresh_approval": True,
            "drive_move_requires_exact_digest_and_fresh_approval": True,
            "config_dry_run": config.dry_run,
            "allow_provisional_moves": config.allow_provisional_moves,
            "pilot_caps": {
                "sheets_max_rows_per_apply": PILOT_MAX_ROW_UPDATES,
                "drive_max_items_per_plan": MAX_PLAN_ITEMS,
            },
            "caps_measured": False,
        },
        "durability": {
            "backups": backups,
            "markers_and_journals": markers,
            "markers_are_database_local": True,
            "pilot_workspace_check": pilot_check,
            "sheets_write_backups_dir": str(Path(config.config_dir) / "sheets_write_backups"),
        },
        "verdict": {
            "read_only_planning_ready": not blocking,
            "live_writes_enabled": False,
            "blocking_issues": blocking,
            "warnings": warnings,
            "not_checked": not_checked,
            "note": (
                "This preflight never enables writes. Any apply or move still requires a saved artifact, "
                "its exact digest, and separate authorization."
            ),
        },
    }
