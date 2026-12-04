"""Idempotent, preflighted setup of the additive manual-classification columns.

The owner's Tracks tab is never restructured. This module:

* reads the real numeric ``sheetId`` from spreadsheet metadata instead of using a placeholder;
* locates every owned header by its exact normalized text, so reordered or partially present
  columns are handled without assuming fixed positions;
* appends only the missing headers after the last occupied header column, never into a gap that may
  hold unrelated data, and refuses when the target column already contains values;
* checks for duplicate, ambiguous or overlapping owned headers and holds instead of guessing;
* records the prior header state, the exact A1 ranges, the required grid expansion and a rollback
  record in the preview;
* re-reads the header and target ranges before writing and rejects a stale preview;
* requires the exact preview digest, an explicit enable switch, ``DRY_RUN=false`` and a journal.

Planning performs no write. Applying writes only the missing header cells; it never writes data
rows, formulas, validations or unrelated columns, and it never moves files.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .genre import SUBGENRE_PARENT
from .subgenre_sync import (
    SUBGENRE_SOURCE_HEADER,
    SUGGESTED_SUBGENRE_HEADER,
    SUBGENRE_STATE_HEADER,
    USER_SUBGENRE_HEADER,
)

SHEET_SETUP_VERSION = "v2.1.5"
SHEET_SETUP_APPLY_ENABLED = "SHEET_SETUP_APPLY_ENABLED"
TRACKS_TAB = "Tracks"

USER_GENRE_HEADER = "User Genre"
SUGGESTED_GENRE_HEADER = "Suggested Genre"
GENRE_SOURCE_HEADER = "Genre Source"
GENRE_STATE_HEADER = "Genre Sync State"

# User-owned columns are the only ones a user edits; engine columns are populated by a separately
# approved suggestion sync. Nothing here treats the legacy machine ``Genre``/``Subgenre`` as intent.
MANUAL_HEADERS: tuple = (
    USER_GENRE_HEADER,
    SUGGESTED_GENRE_HEADER,
    GENRE_SOURCE_HEADER,
    GENRE_STATE_HEADER,
    USER_SUBGENRE_HEADER,
    SUGGESTED_SUBGENRE_HEADER,
    SUBGENRE_SOURCE_HEADER,
    SUBGENRE_STATE_HEADER,
)

USER_OWNED_HEADERS = (USER_GENRE_HEADER, USER_SUBGENRE_HEADER)

SETUP_LIMITATION = (
    "Google Sheets cannot enforce a dependent parent/subgenre dropdown natively. The flat "
    "ONE_OF_LIST validations assist entry only; the engine independently validates the pair and "
    "holds an incompatible selection."
)


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def column_letter(index: int) -> str:
    """0-based column index to spreadsheet letters."""
    if index < 0:
        raise ValueError("column index must be >= 0")
    letters = ""
    value = index + 1
    while value:
        value, rem = divmod(value - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def resolve_tracks_sheet_id(metadata: Dict[str, Any], tab_title: str = TRACKS_TAB) -> Dict[str, Any]:
    """Read the real numeric Tracks sheet id from spreadsheet metadata.

    A placeholder (``0``) is never returned as a usable id for a real spreadsheet unless the
    metadata itself reports it; if Tracks is missing or the id is not a non-negative integer the
    result is a hold.
    """
    for sheet in (metadata or {}).get("sheets", []) or []:
        props = sheet.get("properties") or {}
        if str(props.get("title") or "") != tab_title:
            continue
        raw = props.get("sheetId")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return {
                "ok": False,
                "reason": "tracks_sheet_id_missing_or_invalid",
                "tab": tab_title,
                "raw": raw,
            }
        return {
            "ok": True,
            "sheet_id": int(raw),
            "tab": tab_title,
            "grid": dict(props.get("gridProperties") or {}),
        }
    return {"ok": False, "reason": "tracks_tab_not_found", "tab": tab_title, "raw": None}


def inspect_headers(headers: Sequence[Any], data_rows: Sequence[Sequence[Any]]) -> Dict[str, Any]:
    """Locate owned headers without assuming positions, and detect unsafe conditions."""
    normalized = [_norm(h) for h in headers]
    found: Dict[str, List[int]] = {}
    for name in MANUAL_HEADERS:
        key = _norm(name)
        found[name] = [i for i, label in enumerate(normalized) if label == key]

    issues: List[Dict[str, Any]] = []
    columns: Dict[str, int] = {}
    for name, positions in found.items():
        if len(positions) > 1:
            issues.append(
                {
                    "action": "duplicate_header",
                    "header": name,
                    "positions": positions,
                    "reason": "the owned header appears more than once; refusing to guess which is authoritative",
                }
            )
            continue
        if positions:
            columns[name] = positions[0]

    last_occupied = -1
    for index, label in enumerate(headers):
        if str(label or "").strip():
            last_occupied = index
    append_start = last_occupied + 1
    missing = [name for name in MANUAL_HEADERS if name not in columns]

    writes: List[Dict[str, Any]] = []
    cursor = append_start
    for name in missing:
        writes.append(
            {
                "header": name,
                "column_index": cursor,
                "range": f"'{TRACKS_TAB}'!{column_letter(cursor)}1",
                "value": name,
            }
        )
        cursor += 1

    data_below: List[Dict[str, Any]] = []
    widest = max([len(r) for r in data_rows] + [len(headers), cursor])
    for write in writes:
        col = int(write["column_index"])
        populated = [
            row_number
            for row_number, row in enumerate(data_rows, start=2)
            if col < len(row) and str(row[col] or "").strip()
        ]
        if populated:
            data_below.append(
                {
                    "header": write["header"],
                    "column_index": col,
                    "rows": populated[:10],
                    "count": len(populated),
                }
            )

    return {
        "headers": list(headers),
        "columns": columns,
        "missing_headers": missing,
        "duplicate_headers": {
            name: positions for name, positions in found.items() if len(positions) > 1
        },
        "issues": issues,
        "last_occupied_column_index": last_occupied,
        "append_start_index": append_start,
        "writes": writes,
        "required_end_column_index": max(cursor - 1, widest - 1, 0),
        "data_below_target_columns": data_below,
        "owned_headers_are_contiguous": not missing
        or writes[0]["column_index"] == last_occupied + 1,
    }


def build_validation_requests(sheet_id: int) -> Dict[str, Any]:
    """Flat native validations for the user-owned intent columns (numeric sheet id, not 0)."""
    if isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or sheet_id < 0:
        raise ValueError("a real numeric Tracks sheet id is required")
    parents = sorted({p for p in SUBGENRE_PARENT.values() if p})
    subgenres = sorted(SUBGENRE_PARENT)
    requests = []
    for header, values in ((USER_GENRE_HEADER, parents), (USER_SUBGENRE_HEADER, subgenres)):
        # The caller replaces the column index with the resolved one; this template is emitted with
        # an explicit range only when the header exists.
        requests.append(
            {
                "header": header,
                "condition": "ONE_OF_LIST",
                "values": values,
                "strict": True,
            }
        )
    return {
        "sheet_id": sheet_id,
        "requests": requests,
        "limitation": SETUP_LIMITATION,
    }


def build_data_validation_request(sheet_id: int, column_index: int, header: str) -> Dict[str, Any]:
    """Sheets API batchUpdate body for one user-owned column."""
    if header == USER_GENRE_HEADER:
        allowed = sorted({p for p in SUBGENRE_PARENT.values() if p})
    elif header == USER_SUBGENRE_HEADER:
        allowed = sorted(SUBGENRE_PARENT)
    else:
        raise ValueError(f"{header!r} is not a user-owned classification column")
    return {
        "setDataValidation": {
            "range": {
                "sheetId": int(sheet_id),
                "startRowIndex": 1,
                "startColumnIndex": int(column_index),
                "endColumnIndex": int(column_index) + 1,
            },
            "rule": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [{"userEnteredValue": v} for v in allowed],
                },
                "showCustomUi": True,
                "strict": True,
            },
        }
    }


def plan_sheet_setup(
    *,
    spreadsheet_id: str,
    metadata: Dict[str, Any],
    headers: Sequence[Any],
    data_rows: Sequence[Sequence[Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a pure, read-only setup preview for the additive manual-classification columns."""
    resolved = resolve_tracks_sheet_id(metadata)
    inspection = inspect_headers(headers, data_rows)
    grid = resolved.get("grid") or {}
    current_columns = int(grid.get("columnCount") or 0)

    holds: List[Dict[str, Any]] = list(inspection["issues"])
    if not resolved.get("ok"):
        holds.append(
            {
                "action": "sheet_id_unavailable",
                "reason": resolved.get("reason"),
                "detail": "read spreadsheet metadata and target the real numeric Tracks sheetId",
            }
        )
    if not str(spreadsheet_id or "").strip():
        holds.append({"action": "spreadsheet_id_missing", "reason": "SHEET_ID is not configured"})
    duplicate_columns = sorted(
        {int(w["column_index"]) for w in inspection["writes"]}
        & set(inspection["columns"].values())
    )
    if duplicate_columns:
        holds.append(
            {
                "action": "overlapping_owned_columns",
                "columns": duplicate_columns,
                "reason": "a proposed header column already holds another owned header",
            }
        )
    for below in inspection["data_below_target_columns"]:
        holds.append(
            {
                "action": "data_below_proposed_header",
                "header": below["header"],
                "column_index": below["column_index"],
                "rows": below["rows"],
                "count": below["count"],
                "reason": "the target column contains data; refusing to overwrite it",
            }
        )

    writes = inspection["writes"]
    required_columns = max(0, int(inspection["required_end_column_index"]) + 1)
    expansion = max(0, required_columns - current_columns)
    prior_state = [
        {
            "range": f"'{TRACKS_TAB}'!{column_letter(int(w['column_index']))}1",
            "column_index": int(w["column_index"]),
            "prior_value": (
                str(headers[int(w["column_index"])] or "")
                if int(w["column_index"]) < len(headers)
                else ""
            ),
        }
        for w in writes
    ]
    new_state = [
        {
            "range": w["range"],
            "column_index": int(w["column_index"]),
            "value": w["value"],
        }
        for w in writes
    ]
    fingerprint = _digest(
        {
            "version": SHEET_SETUP_VERSION,
            "spreadsheet_id": str(spreadsheet_id or ""),
            "sheet_id": resolved.get("sheet_id"),
            "headers": [str(h or "") for h in headers],
            "writes": new_state,
            "expansion": expansion,
        }
    )
    already_set_up = not writes and not holds
    return {
        "version": SHEET_SETUP_VERSION,
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "spreadsheet_id": str(spreadsheet_id or ""),
        "tab": TRACKS_TAB,
        "sheet_id": resolved.get("sheet_id"),
        "sheet_id_ok": bool(resolved.get("ok")),
        "columns": inspection["columns"],
        "missing_headers": inspection["missing_headers"],
        "headers_present": [name for name in MANUAL_HEADERS if name in inspection["columns"]],
        "writes": writes,
        "prior_state": prior_state,
        "new_state": new_state,
        "grid": {
            "current_column_count": current_columns,
            "required_column_count": required_columns,
            "columns_to_append": expansion,
            "row_count": int(grid.get("rowCount") or 0),
        },
        "data_below_target_columns": inspection["data_below_target_columns"],
        "holds": holds,
        "hold_count": len(holds),
        "already_set_up": bool(already_set_up),
        "no_op": bool(already_set_up),
        "fingerprint": fingerprint,
        # Private precondition snapshot: compared again immediately before any write.
        "_headers_snapshot": [str(h or "") for h in headers],
        "rollback": {
            "restore": [
                {"range": p["range"], "value": p["prior_value"]} for p in prior_state
            ],
            "note": "headers are the only cells written; data rows are never touched",
        },
        "validation": build_validation_requests(int(resolved["sheet_id"])) if resolved.get("ok") else None,
        "limitation": SETUP_LIMITATION,
        "safety": {
            "planning_writes": 0,
            "preserves_existing_columns_order_data_formulas_and_validations": True,
            "writes_only_missing_header_cells": True,
            "requires": "exact fingerprint, SHEET_SETUP_APPLY_ENABLED=true, DRY_RUN=false, journal",
        },
    }


def _gate(config: Any, allow_writes: bool) -> bool:
    if allow_writes:
        return True
    enabled = False
    try:
        enabled = bool(config.get_bool(SHEET_SETUP_APPLY_ENABLED, False))
    except Exception:
        enabled = bool(getattr(config, SHEET_SETUP_APPLY_ENABLED.lower(), False))
    return enabled and not bool(getattr(config, "dry_run", True))


def apply_sheet_setup(
    service: Any,
    config: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[str] = None,
    allow_writes: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply a previewed setup after the exact digest is approved.

    The header row and every target cell are re-read immediately before the write. A header that
    changed since the preview rejects the apply rather than overwriting an intervening edit.
    """
    expected = str(plan.get("fingerprint") or "")
    supplied = str(approval_hash or "").strip()
    if not expected or supplied != expected:
        return {
            "applied": False,
            "refused": "approval_hash_mismatch",
            "expected_fingerprint": expected,
            "supplied": supplied,
            "writes": 0,
        }
    if plan.get("holds"):
        return {
            "applied": False,
            "refused": "preview_has_holds",
            "holds": plan.get("holds"),
            "writes": 0,
        }
    if plan.get("already_set_up"):
        return {
            "applied": True,
            "refused": "",
            "already_applied": True,
            "writes": 0,
            "status": "already_set_up",
        }
    if not _gate(config, allow_writes):
        return {
            "applied": False,
            "refused": "apply_disabled",
            "detail": (
                f"Set {SHEET_SETUP_APPLY_ENABLED}=true and DRY_RUN=false, and pass the explicit "
                "apply switch, before any header is written"
            ),
            "writes": 0,
        }
    if not journal_path:
        return {
            "applied": False,
            "refused": "journal_required",
            "detail": "refusing an unauditable write; supply a journal path",
            "writes": 0,
        }
    spreadsheet_id = str(plan.get("spreadsheet_id") or "")
    sheet_id = plan.get("sheet_id")
    if isinstance(sheet_id, bool) or not isinstance(sheet_id, int) or sheet_id < 0:
        return {
            "applied": False,
            "refused": "sheet_id_unavailable",
            "detail": "refusing to write with a placeholder sheet id",
            "writes": 0,
        }

    # Precondition: the header snapshot must still match what was previewed.
    try:
        live_headers = list(service.read_values(spreadsheet_id, f"'{TRACKS_TAB}'!1:1") or [[]])[0]
    except Exception as exc:
        return {
            "applied": False,
            "refused": "header_read_failed",
            "detail": str(exc),
            "writes": 0,
        }
    live_snapshot = {
        "version": SHEET_SETUP_VERSION,
        "spreadsheet_id": spreadsheet_id,
        "sheet_id": sheet_id,
        "headers": [str(h or "") for h in live_headers],
    }
    preview_snapshot = {
        "version": SHEET_SETUP_VERSION,
        "spreadsheet_id": spreadsheet_id,
        "sheet_id": sheet_id,
        "headers": [str(h or "") for h in (plan.get("_headers_snapshot") or [])],
    }
    if plan.get("_headers_snapshot") is not None and _digest(live_snapshot) != _digest(preview_snapshot):
        return {
            "applied": False,
            "refused": "stale_preview",
            "detail": "the Tracks header changed since the preview; regenerate the preview",
            "writes": 0,
        }

    normalized_live = {_norm(h) for h in live_headers}
    pending = [w for w in plan.get("writes") or [] if _norm(w.get("value")) not in normalized_live]
    if not pending:
        return {
            "applied": True,
            "already_applied": True,
            "writes": 0,
            "status": "already_set_up",
        }
    # Precondition: every pending target cell must still be empty and inside the resolved grid.
    for write in pending:
        try:
            values = service.read_values(spreadsheet_id, write["range"])
        except Exception as exc:
            return {
                "applied": False,
                "refused": "target_read_failed",
                "detail": str(exc),
                "writes": 0,
            }
        current = values[0][0] if values and values[0] else ""
        if str(current or "").strip():
            return {
                "applied": False,
                "refused": "target_not_empty",
                "range": write["range"],
                "observed": str(current),
                "writes": 0,
            }

    expansion = int((plan.get("grid") or {}).get("columns_to_append") or 0)
    if expansion:
        try:
            service.ensure_tab_min_columns(
                spreadsheet_id, TRACKS_TAB, int((plan.get("grid") or {}).get("required_column_count") or 0)
            )
        except Exception as exc:
            return {
                "applied": False,
                "refused": "grid_expansion_failed",
                "detail": str(exc),
                "writes": 0,
            }

    stamp = _utc_iso(now)
    journal = Path(journal_path)
    journal.parent.mkdir(parents=True, exist_ok=True)
    entries: List[Dict[str, Any]] = []
    for write in pending:
        try:
            service.batch_write_values_raw(
                spreadsheet_id,
                [{"range": write["range"], "values": [[write["value"]]]}],
            )
        except Exception as exc:
            entries.append(
                {
                    "utc": stamp,
                    "range": write["range"],
                    "header": write["value"],
                    "outcome": "write_failed",
                    "error": str(exc),
                    "approval_hash": expected,
                }
            )
            with closing(journal.open("a", encoding="utf-8")) as handle:
                for entry in entries:
                    handle.write(json.dumps(entry, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            return {
                "applied": False,
                "refused": "write_failed",
                "detail": str(exc),
                "writes": len([e for e in entries if e["outcome"] == "written"]),
                "status": "partial_write",
                "journal": str(journal_path),
            }
        entries.append(
            {
                "utc": stamp,
                "range": write["range"],
                "header": write["value"],
                "before": "",
                "after": write["value"],
                "approval_hash": expected,
                "outcome": "written",
            }
        )
        with closing(journal.open("a", encoding="utf-8")) as handle:
            handle.write(json.dumps(entries[-1], sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    try:
        observed = service.read_values(spreadsheet_id, f"'{TRACKS_TAB}'!1:1") or [[]]
        observed_headers = [str(h or "") for h in (observed[0] if observed else [])]
    except Exception:
        observed_headers = []
    verified = all(any(_norm(h) == _norm(w["value"]) for h in observed_headers) for w in pending)
    return {
        "applied": True,
        "already_applied": False,
        "writes": len(entries),
        "entries": entries,
        "status": "applied_verified" if verified else "applied_unverified",
        "verified": verified,
        "journal": str(journal_path),
        "rollback": plan.get("rollback"),
    }
