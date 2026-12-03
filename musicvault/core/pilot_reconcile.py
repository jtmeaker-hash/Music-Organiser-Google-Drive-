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


def _expectation_states(sheet_index: Any, expectations: Optional[Dict[str, Dict[str, Any]]]) -> Dict[str, Any]:
    """Check explicit per-ID field expectations against the Tracks rows read this run (read-only)."""
    from .rules import COL

    checked: Dict[str, Any] = {}
    for fid, expected_fields in (expectations or {}).items():
        fid = str(fid)
        row = (sheet_index.unique_rows_by_id or {}).get(fid) if sheet_index is not None else None
        if row is None:
            checked[fid] = {"status": "missing_row", "fields": {}}
            continue
        _row_num, canon = row
        fields: Dict[str, Any] = {}
        for field, expected in (expected_fields or {}).items():
            if field not in COL:
                fields[str(field)] = {"status": "unsupported_field"}
                continue
            idx = COL[field]
            actual = canon[idx].strip() if idx < len(canon) else ""
            fields[str(field)] = {
                "expected": str(expected),
                "actual": actual,
                "match": actual == str(expected),
            }
        ok = bool(fields) and all(bool(v.get("match")) for v in fields.values())
        checked[fid] = {"status": "verified" if ok else "mismatch", "fields": fields}
    return checked


def _next_action(sheets_state: Optional[str], drive_state: Optional[str]) -> str:
    if sheets_state == "already_correct_verified":
        if not drive_state:
            return "await_drive_verification"
        if drive_state in _DRIVE_ORGANISED_STATES:
            return "none"
        return "review_drive_state"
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
    expectations: Optional[Dict[str, Dict[str, Any]]] = None,
    sheet_index: Any = None,
) -> Dict[str, Any]:
    """Merge the Sheets apply artifact and the Drive move journal into per-file outcomes."""
    sheets = _sheets_outcome(db, sheets_manifest_id) if sheets_manifest_id else {"status": "not_supplied", "files": {}}
    drive = _drive_outcome(db, drive_journal_id) if drive_journal_id else {"status": "not_supplied", "files": {}}
    expected = _expectation_states(sheet_index, expectations)

    rows: List[Dict[str, Any]] = []
    all_ids = sorted(
        set(sheets.get("files") or {}) | set(drive.get("files") or {}) | set(expected)
    )
    for fid in all_ids:
        s = (sheets.get("files") or {}).get(fid)
        d = (drive.get("files") or {}).get(fid)
        exp = expected.get(fid)
        sheets_state = s["state"] if s else None
        if sheets_state is None and exp and exp.get("status") == "verified":
            sheets_state = "already_correct_verified"
        elif sheets_state is None and exp and exp.get("status") == "mismatch":
            sheets_state = "expectation_mismatch"
        elif sheets_state is None and exp and exp.get("status") == "missing_row":
            sheets_state = "missing_row"
        drive_state = d["state"] if d else None
        organised = sheets_state in ("applied_verified", "already_correct_verified") and drive_state in _DRIVE_ORGANISED_STATES
        rows.append({
            "file_id": fid,
            "name": (s or d or {}).get("name", ""),
            "sheets_state": sheets_state or "not_in_sheets_manifest",
            "drive_state": drive_state or "not_in_drive_journal",
            "organised": organised,
            "next_action": _next_action(sheets_state, drive_state),
            "sheets_row_num": (s or {}).get("row_num"),
            "drive_detail": (d or {}).get("detail", ""),
            "expectation": exp,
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
        "sheets_expectations": {
            "checked": bool(expectations),
            "ids": sorted(expected),
            "statuses": {
                status: sum(1 for item in expected.values() if item.get("status") == status)
                for status in sorted({str(item.get("status")) for item in expected.values()})
            },
            "note": "Expectations are only trusted when the exact IDs and fields were read this run.",
        },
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
            "A file is fully organised only when the sheet write (or an explicitly verified already-correct "
            "expectation by ID) and the drive move are both verified.",
            "A move that succeeded but whose journal write failed appears as in_progress/unknown; "
            "inspect its current parent once rather than retrying the move.",
            "Nothing is retried or compensated automatically: replan from current evidence.",
        ],
    }


def reconcile_id_sets(
    db: Database,
    sheet_index: Any,
    config: Any,
    *,
    sample_limit: int = 50,
) -> Dict[str, Any]:
    """
    Read-only ID-set comparison between local membership and indexed Tracks rows.

    Reports both directions (missing from Sheets and Sheets-only), duplicate/physical rows, rows
    without a Drive ID and excluded records. It never inserts, deletes or "fixes" a row, and never
    assumes a target difference such as 27 is the number of files to add.
    """
    limit = max(1, int(sample_limit))
    sheet_ids = set((sheet_index.unique_rows_by_id or {}).keys())
    duplicates = {str(fid): len(rows) for fid, rows in (sheet_index.duplicate_ids or {}).items()}
    with db._get_connection() as conn:
        has_rm = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
        ).fetchone()
        if has_rm:
            rows = conn.execute(
                """
                SELECT t.file_id, t.name, t.quarantined, t.content_stale, t.is_live_source,
                       t.configured_source_id,
                       EXISTS(SELECT 1 FROM root_membership rm
                              WHERE rm.file_id=t.file_id AND rm.role='source' AND rm.root_id=?) AS in_source,
                       EXISTS(SELECT 1 FROM root_membership rm
                              WHERE rm.file_id=t.file_id AND rm.role='destination' AND rm.root_id=?) AS in_destination
                FROM tracks t
                """,
                (config.source_folder_id, config.vault_folder_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT file_id, name, quarantined, content_stale, is_live_source, configured_source_id, 0 AS in_source, 0 AS in_destination FROM tracks"
            ).fetchall()

    local: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        fid = str(row["file_id"])
        in_source = bool(row["in_source"]) or (
            bool(row["is_live_source"]) and str(row["configured_source_id"] or "") == config.source_folder_id
        )
        in_destination = bool(row["in_destination"])
        scope = "both" if (in_source and in_destination) else "source" if in_source else "destination" if in_destination else "neither"
        local[fid] = {
            "file_id": fid,
            "name": str(row["name"] or ""),
            "scope": scope,
            "quarantined": bool(row["quarantined"]),
            "stale": bool(row["content_stale"]),
        }

    missing_ids = sorted(set(local) - sheet_ids)
    sheets_only_ids = sorted(sheet_ids - set(local))
    excluded_missing = [fid for fid in missing_ids if local[fid]["quarantined"] or local[fid]["stale"]]

    def _scope_counts(ids):
        out = {"source": 0, "destination": 0, "both": 0, "neither": 0}
        for fid in ids:
            out[local[fid]["scope"]] += 1
        return out

    def _sample(ids):
        return [local[fid] for fid in ids[:limit]]

    return {
        "generated_utc": _utc_iso(),
        "read_only": True,
        "mutations_performed": False,
        "scope": {
            "source_folder_id": str(config.source_folder_id or ""),
            "vault_folder_id": str(config.vault_folder_id or ""),
            "spreadsheet_id": str(getattr(config, "sheet_id", "") or ""),
        },
        "totals": {
            "local_inventory_ids": len(local),
            "local_source_ids": sum(1 for v in local.values() if v["scope"] in ("source", "both")),
            "local_destination_ids": sum(1 for v in local.values() if v["scope"] in ("destination", "both")),
            "local_overlap_ids": sum(1 for v in local.values() if v["scope"] == "both"),
            "sheet_indexed_unique_ids": len(sheet_ids),
            "sheet_duplicate_rows": sum(duplicates.values()),
            "sheet_rows_without_id": len(sheet_index.missing_id_rows or []),
            "missing_from_sheets": len(missing_ids),
            "sheets_only": len(sheets_only_ids),
            "missing_from_sheets_excluded": len(excluded_missing),
            "net_sheet_minus_local": len(sheet_ids) - len(local),
        },
        "missing_from_sheets_by_scope": _scope_counts(missing_ids),
        "missing_from_sheets_sample": _sample(missing_ids),
        "sheets_only_sample": sheets_only_ids[:limit],
        "duplicate_id_rows": dict(list(duplicates.items())[:limit]),
        "rows_without_id_sample": list((sheet_index.missing_id_rows or [])[:limit]),
        "excluded_from_missing_sample": _sample(excluded_missing),
        "notes": [
            "Missing-from-Sheets and Sheets-only are independent sets; neither proves a row must be added or removed.",
            "Duplicate physical rows and rows without a Drive ID reduce indexed coverage but never trigger writes.",
            "This report never inserts, deletes or updates a Tracks row.",
        ],
    }
