"""
Deterministic cross-system reconciliation for a Sheets + Drive pilot (read-only).

Sheets and Drive are not one transaction. A pilot can end with the sheet written but the move failed,
the move performed but the local journal not finalised, or a file that was already at its destination.
This module reads the durable artifacts that already exist (the Sheets apply marker/write manifest and
the Drive move journal) and produces one row per file with an explicit state and next action.

Nothing here writes, moves, retries or compensates. A file is reported as fully organised only when
both required remote outcomes are verified.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..db import Database
from .sheets_sync import (
    APPLY_STATE_APPLIED,
    APPLY_STATE_ROLLBACK_FAILED,
    APPLY_STATE_ROLLBACK_IN_PROGRESS,
    APPLY_STATE_ROLLBACK_PARTIAL,
    APPLY_STATE_ROLLED_BACK,
    APPLY_STATE_ROLLED_BACK_UNVERIFIED,
    apply_marker_id,
    apply_record_state,
)

_DRIVE_ORGANISED_STATES = frozenset({"moved", "already_correct"})


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sheets_outcome(db: Database, manifest_id: str) -> Dict[str, Any]:
    manifest = db.get_rollback_manifest(str(manifest_id or "")) or {}
    if not manifest:
        return {"status": "not_available", "manifest_id": str(manifest_id or ""), "files": {}}
    if manifest.get("kind") != "tracks_approved_write":
        return {
            "status": "not_available",
            "manifest_id": str(manifest_id or ""),
            "detail": f"manifest kind is {manifest.get('kind')!r}, not a Tracks write",
            "files": {},
        }
    marker_id = str(manifest.get("apply_marker") or "").strip() or apply_marker_id(str(manifest.get("preview_sha256") or ""))
    marker = db.get_rollback_manifest(marker_id) or {}
    state = apply_record_state(marker)
    verification = dict(marker.get("verification") or manifest.get("verification") or {})
    verification_status = str(verification.get("status") or "")

    if state == APPLY_STATE_ROLLED_BACK:
        file_state = "rolled_back"
    elif state == APPLY_STATE_ROLLED_BACK_UNVERIFIED:
        file_state = "rolled_back_unverified"
    elif state in (APPLY_STATE_ROLLBACK_IN_PROGRESS, APPLY_STATE_ROLLBACK_FAILED, APPLY_STATE_ROLLBACK_PARTIAL):
        file_state = state
    elif state == "in_progress":
        file_state = "apply_in_progress_uncertain"
    elif state == APPLY_STATE_APPLIED or verification:
        if verification_status == "verified":
            file_state = "applied_verified"
        elif verification_status == "mismatch":
            file_state = "applied_verification_mismatch"
        else:
            file_state = "applied_unverified"
    else:
        file_state = "not_applied"

    files: Dict[str, Dict[str, Any]] = {}
    for item in manifest.get("row_updates") or []:
        fid = str(item.get("file_id") or "").strip()
        if not fid:
            continue
        files[fid] = {
            "name": str(item.get("track_name") or ""),
            "row_num": int(item.get("row_num") or 0),
            "state": file_state,
            "confidence_fields": sorted({str(fc.get("field") or "") for fc in item.get("field_changes") or []}),
        }
    return {
        "status": "checked",
        "manifest_id": str(manifest_id),
        "kind": manifest.get("kind"),
        "apply_marker": marker_id,
        "apply_state": state or "missing_marker",
        "verification": verification,
        "preview_sha256": str(manifest.get("preview_sha256") or ""),
        "files": files,
    }


def _drive_outcome(db: Database, journal_id: str) -> Dict[str, Any]:
    journal = db.get_rollback_manifest(str(journal_id or "")) or {}
    if not journal or journal.get("kind") != "drive_move_execution":
        return {"status": "not_available", "journal_id": str(journal_id or ""), "files": {}}
    files: Dict[str, Dict[str, Any]] = {}
    for fid, record in (journal.get("items") or {}).items():
        rec = record or {}
        files[str(fid)] = {
            "name": str(rec.get("name") or ""),
            "state": str(rec.get("state") or ""),
            "detail": str(rec.get("detail") or ""),
            "destination_parent_id": str(rec.get("destination_parent_id") or ""),
            "original_parents": list(rec.get("original_parents") or []),
        }
    return {
        "status": "checked",
        "journal_id": str(journal_id),
        "journal_status": str(journal.get("status") or ""),
        "plan_sha256": str(journal.get("plan_sha256") or ""),
        "files": files,
    }


def _next_action(sheets_state: Optional[str], drive_state: Optional[str]) -> str:
    if not sheets_state:
        return "await_sheets_write"
    if sheets_state != "applied_verified":
        if sheets_state.startswith("rolled_back") or sheets_state.startswith("rollback"):
            return "sheets_rolled_back"
        return "verify_or_repair_sheets"
    if not drive_state:
        return "await_drive_move"
    if drive_state in _DRIVE_ORGANISED_STATES:
        return "none"
    if drive_state in ("unknown_needs_reconcile",):
        return "inspect_drive_state"
    if drive_state in ("conflict", "failed"):
        return "review_drive_failure_and_replan"
    return "review_drive_state"


def reconcile_pilot(
    db: Database,
    *,
    sheets_manifest_id: str = "",
    drive_journal_id: str = "",
) -> Dict[str, Any]:
    """Merge the Sheets apply artifact and the Drive move journal into per-file outcomes."""
    sheets = _sheets_outcome(db, sheets_manifest_id) if sheets_manifest_id else {"status": "not_supplied", "files": {}}
    drive = _drive_outcome(db, drive_journal_id) if drive_journal_id else {"status": "not_supplied", "files": {}}

    rows: List[Dict[str, Any]] = []
    all_ids = sorted(set(sheets.get("files") or {}) | set(drive.get("files") or {}))
    for fid in all_ids:
        s = (sheets.get("files") or {}).get(fid)
        d = (drive.get("files") or {}).get(fid)
        sheets_state = s["state"] if s else None
        drive_state = d["state"] if d else None
        organised = sheets_state == "applied_verified" and drive_state in _DRIVE_ORGANISED_STATES
        rows.append({
            "file_id": fid,
            "name": (s or d or {}).get("name", ""),
            "sheets_state": sheets_state or "not_in_sheets_manifest",
            "drive_state": drive_state or "not_in_drive_journal",
            "organised": organised,
            "next_action": _next_action(sheets_state, drive_state),
            "sheets_row_num": (s or {}).get("row_num"),
            "drive_detail": (d or {}).get("detail", ""),
        })

    sheets_counts: Dict[str, int] = {}
    drive_counts: Dict[str, int] = {}
    action_counts: Dict[str, int] = {}
    for row in rows:
        sheets_counts[row["sheets_state"]] = sheets_counts.get(row["sheets_state"], 0) + 1
        drive_counts[row["drive_state"]] = drive_counts.get(row["drive_state"], 0) + 1
        action_counts[row["next_action"]] = action_counts.get(row["next_action"], 0) + 1

    organised = sum(1 for r in rows if r["organised"])
    return {
        "generated_utc": _utc_iso(),
        "read_only": True,
        "mutations_performed": False,
        "sheets": {k: v for k, v in sheets.items() if k != "files"},
        "drive": {k: v for k, v in drive.items() if k != "files"},
        "totals": {
            "files": len(rows),
            "organised": organised,
            "not_organised": len(rows) - organised,
            "sheets_states": sheets_counts,
            "drive_states": drive_counts,
            "next_actions": action_counts,
        },
        "rows": rows,
        "notes": [
            "A file is fully organised only when the sheet write is verified and the drive move is "
            "verified (moved or already at the destination).",
            "A move that succeeded but whose journal write failed appears as in_progress/unknown; "
            "inspect its current parent once rather than retrying the move.",
            "Nothing is retried or compensated automatically: replan from current evidence.",
        ],
    }
