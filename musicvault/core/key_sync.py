"""Manual key classification and Sheet synchronisation (v2.2.0).

Two directions, deliberately separated:

**Sheet -> engine.** An explicit ``User Key`` cell is a human decision. Preview validates it against
the 24-value Camelot vocabulary, resolves duplicate/missing Drive IDs and holds parent-incompatible or
unreadable rows. Apply persists only ``USER_LOCKED`` key locks; it never rewrites a Sheet cell.

**Engine -> Sheet.** A bounded, separately approved writer can fill the three machine columns
(``Suggested Key``, ``Key Source``, ``Key State``) so the reviewer can see what is unresolved,
suggested, verified or in conflict. It never touches ``User Key``, a formula, or an unrelated column.

Every row reports which of the four states it is in, so "blank" is never confused with "verified".
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .camelot import CAMELOT_DROPDOWN_VALUES, canonical_camelot, camelot_to_musical
from .key_recovery import KEY_FIELD, collect_key_states, set_key_override
from .sheet_setup import (
    KEY_SOURCE_HEADER,
    KEY_STATE_HEADER,
    SUGGESTED_KEY_HEADER,
    USER_KEY_HEADER,
)
from .subgenre_sync import a1_column_letter

KEY_SYNC_VERSION = "v2.2.0"
KEY_SYNC_APPLY_ENABLED = "KEY_SYNC_APPLY_ENABLED"
MAX_ROW_UPDATES = 25

KEY_MACHINE_HEADERS: Tuple[str, ...] = (SUGGESTED_KEY_HEADER, KEY_SOURCE_HEADER, KEY_STATE_HEADER)
KEY_SYNC_HEADERS: Tuple[str, ...] = (USER_KEY_HEADER,) + KEY_MACHINE_HEADERS
_ID_HEADERS = ("Drive File ID", "Drive File Id", "File ID", "File Id", "Drive ID")


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def resolve_key_columns(headers: Sequence[Any]) -> Dict[str, Any]:
    """Locate every key column and the Drive ID column by exact normalised header text."""
    normalized = [_norm(h) for h in headers]
    found: Dict[str, int] = {}
    duplicates: Dict[str, List[int]] = {}
    for name in KEY_SYNC_HEADERS:
        matches = [i for i, label in enumerate(normalized) if label == _norm(name)]
        if len(matches) > 1:
            duplicates[name] = matches
        elif matches:
            found[name] = matches[0]
    id_col: Optional[int] = None
    id_duplicates: List[int] = []
    for candidate in _ID_HEADERS:
        matches = [i for i, label in enumerate(normalized) if label == _norm(candidate)]
        if len(matches) == 1:
            id_col = matches[0]
            break
        if len(matches) > 1:
            id_duplicates = matches
            break
    return {
        "headers": [str(h or "") for h in headers],
        "columns": found,
        "duplicate_headers": duplicates,
        "user_key_col": found.get(USER_KEY_HEADER),
        "suggested_key_col": found.get(SUGGESTED_KEY_HEADER),
        "key_source_col": found.get(KEY_SOURCE_HEADER),
        "key_state_col": found.get(KEY_STATE_HEADER),
        "id_col": id_col,
        "id_duplicate_headers": id_duplicates,
        "missing_headers": [name for name in KEY_SYNC_HEADERS if name not in found],
    }


def _cell(row: Sequence[Any], column: Optional[int]) -> str:
    if column is None or int(column) >= len(row):
        return ""
    return str(row[int(column)] or "").strip()


def build_key_sync_plan(
    db: Any,
    *,
    config: Any = None,
    headers: Sequence[Any],
    data_rows: Sequence[Sequence[Any]],
    sheet_title: str = "Tracks",
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Validate explicit User Key cells and prepare machine-column suggestions (read-only)."""
    columns = resolve_key_columns(headers)
    holds: List[Dict[str, Any]] = []
    changes: List[Dict[str, Any]] = []
    unchanged = 0
    unresolved_rows = 0
    if columns["duplicate_headers"]:
        holds.append(
            {
                "action": "duplicate_key_headers",
                "headers": columns["duplicate_headers"],
                "reason": "a key column appears more than once; no row can be addressed safely",
            }
        )
    if columns["id_duplicate_headers"]:
        holds.append(
            {
                "action": "duplicate_drive_id_headers",
                "columns": columns["id_duplicate_headers"],
                "reason": "the Drive ID header appears more than once",
            }
        )
    if columns["id_col"] is None:
        holds.append(
            {
                "action": "missing_drive_id_column",
                "reason": "the Sheet has no usable Drive ID header, so rows cannot be joined",
            }
        )
        return _finish_plan(columns, holds, changes, unchanged, unresolved_rows, sheet_title, now_utc)

    ids: List[str] = []
    rows_by_id: Dict[str, List[int]] = {}
    row_numbers: List[int] = []
    for index, row in enumerate(data_rows):
        row_number = index + 2
        file_id = _cell(row, columns["id_col"])
        row_numbers.append(row_number)
        if not file_id:
            holds.append(
                {"row": row_number, "action": "missing_drive_id", "reason": "row has no Drive ID and cannot be joined"}
            )
            continue
        ids.append(file_id)
        rows_by_id.setdefault(file_id, []).append(row_number)

    states = collect_key_states(config, db, scope="all", file_ids=list(rows_by_id), now_utc=now_utc)
    return _plan_rows(
        db,
        columns,
        data_rows,
        rows_by_id,
        states,
        holds,
        changes,
        unchanged,
        unresolved_rows,
        sheet_title,
        now_utc,
    )


def _plan_rows(
    db: Any,
    columns: Dict[str, Any],
    data_rows: Sequence[Sequence[Any]],
    rows_by_id: Mapping[str, List[int]],
    states: Sequence[Any],
    holds: List[Dict[str, Any]],
    changes: List[Dict[str, Any]],
    unchanged: int,
    unresolved_rows: int,
    sheet_title: str,
    now_utc: Optional[datetime],
) -> Dict[str, Any]:
    by_id = {getattr(s, "file_id", ""): s for s in states}
    duplicates = {fid: rows for fid, rows in rows_by_id.items() if len(rows) > 1}
    for file_id, rows in sorted(duplicates.items()):
        holds.append(
            {
                "file_id": file_id,
                "rows": rows,
                "action": "duplicate_drive_id",
                "reason": "ambiguous Drive ID appears on multiple rows; no row can be selected safely",
            }
        )
    row_index = {fid: rows[0] for fid, rows in rows_by_id.items() if len(rows) == 1}
    for file_id, row_number in sorted(row_index.items(), key=lambda kv: kv[1]):
        row = list(data_rows[row_number - 2]) if 0 <= row_number - 2 < len(data_rows) else []
        raw = _cell(row, columns["user_key_col"])
        state = by_id.get(file_id)
        if state is None:
            unresolved_rows += 1
            holds.append(
                {
                    "file_id": file_id,
                    "row": row_number,
                    "action": "unknown_file_id",
                    "reason": "Drive ID is not in the local library; nothing can be locked",
                }
            )
            continue
        if raw:
            canonical = canonical_camelot(raw)
            if not canonical:
                holds.append(
                    {
                        "file_id": file_id,
                        "row": row_number,
                        "action": "invalid_key",
                        "value": raw,
                        "reason": "not one of the 24 Camelot values (1A..12B)",
                    }
                )
                continue
            if canonical == canonical_camelot(state.current_key) and state.manual_locked:
                unchanged += 1
                continue
            conflicts = [
                c
                for c in getattr(state, "conflicts", [])
                if c.get("kind") in ("manual_vs_acoustic", "manual_vs_provider")
            ]
            changes.append(
                {
                    "file_id": file_id,
                    "row": row_number,
                    "action": "set_manual_key",
                    "key": canonical,
                    "musical_key": camelot_to_musical(canonical),
                    "previous_key": state.current_key,
                    "previous_status": state.status,
                    "overrides_conflict": bool(
                        state.acoustic_key and canonical_camelot(state.acoustic_key) != canonical
                    ),
                    "reason": "explicit User Key is authoritative and is locked against later runs",
                }
            )
        else:
            if state.status == "missing":
                unresolved_rows += 1

    # Machine suggestion rows are preview only; they tell the reviewer what the engine knows.
    suggestions: List[Dict[str, Any]] = []
    for file_id, row_number in sorted(row_index.items(), key=lambda kv: kv[1]):
        state = by_id.get(file_id)
        if state is None:
            continue
        key = canonical_camelot(state.current_key)
        if not key:
            continue
        suggestions.append(
            {
                "file_id": file_id,
                "row": row_number,
                "suggested_key": key,
                "key_source": state.provenance,
                "key_state": state.status,
                "row_values": {
                    SUGGESTED_KEY_HEADER: key,
                    KEY_SOURCE_HEADER: str(state.provenance)[:200],
                    KEY_STATE_HEADER: state.status,
                },
            }
        )
    return _finish_plan(
        columns, holds, changes, unchanged, unresolved_rows, sheet_title, now_utc, suggestions=suggestions
    )


def _finish_plan(
    columns: Dict[str, Any],
    holds: List[Dict[str, Any]],
    changes: List[Dict[str, Any]],
    unchanged: int,
    unresolved_rows: int,
    sheet_title: str,
    now_utc: Optional[datetime],
    *,
    suggestions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    payload = {
        "version": KEY_SYNC_VERSION,
        "sheet_title": sheet_title,
        "columns": columns,
        "user_key_values": CAMELOT_DROPDOWN_VALUES,
        "changes": [
            {k: c.get(k) for k in ("file_id", "row", "action", "key", "musical_key", "previous_key")}
            for c in changes
        ],
        "holds": [
            {k: h.get(k) for k in ("file_id", "row", "action", "value", "reason")}
            for h in holds
        ],
        "suggestions": suggestions or [],
        "unchanged": unchanged,
        "unresolved_rows": unresolved_rows,
    }
    counts = {
        "changes": len(changes),
        "holds": len(holds),
        "unchanged": unchanged,
        "unresolved": unresolved_rows,
        "machine_rows": len(suggestions or []),
    }
    payload["counts"] = counts
    payload["preview_hash"] = _digest(payload)
    payload["states_explained"] = {
        "unresolved": "no key evidence at all",
        "suggested": "a licensed catalogue value; not verified",
        "verified": "HIGH-confidence evidence for this recording",
        "conflict": "independent sources disagree and are held",
        "locked": "an explicit User Key override",
    }
    return payload


def _gate(config: Any, attribute: str, setting: str) -> bool:
    if bool(getattr(config, "dry_run", True)):
        return False
    if bool(getattr(config, attribute, False)):
        return True
    try:
        return bool(config.get_bool(setting, False))
    except Exception:
        return False


def apply_key_locks(
    config: Any,
    db: Any,
    plan: Mapping[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Persist the previewed User Key overrides as locks. Never writes a Sheet cell."""
    if str(approval_hash or "").strip() != str(plan.get("preview_hash") or ""):
        return {"version": KEY_SYNC_VERSION, "status": "refused", "applied": False, "reason": "approval hash does not match this preview"}
    if journal_path is None:
        return {"version": KEY_SYNC_VERSION, "status": "refused", "applied": False, "reason": "a journal path is required"}
    if not _gate(config, "key_sync_apply_enabled", KEY_SYNC_APPLY_ENABLED):
        return {
            "version": KEY_SYNC_VERSION,
            "status": "refused",
            "applied": False,
            "reason": "DRY_RUN must be false and KEY_SYNC_APPLY_ENABLED=true",
        }
    journal = Path(journal_path)
    journal.parent.mkdir(parents=True, exist_ok=True)
    now = _utc_iso(now_utc)
    applied: List[Dict[str, Any]] = []
    for change in plan.get("changes", []):
        file_id = str(change.get("file_id") or "")
        key = canonical_camelot(change.get("key"))
        if not file_id or not key:
            continue
        result = set_key_override(db, file_id, key, note="sheet User Key", actor="user", now_utc=now_utc)
        record = {"file_id": file_id, "key": result["key"], "utc": now}
        applied.append(record)
        with journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "lock_sheet_key", **record}, sort_keys=True) + "\n")
    summary = {
        "version": KEY_SYNC_VERSION,
        "status": "completed",
        "applied": len(applied),
        "items": applied,
        "wrote_sheet_cells": False,
        "journal": str(journal),
    }
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "lock_sheet_key_summary", "utc": now, **summary}, sort_keys=True) + "\n")
    return summary


def build_key_sheet_updates(plan: Mapping[str, Any], *, limit: int = MAX_ROW_UPDATES) -> List[Dict[str, Any]]:
    """A1 updates for the three machine columns only, capped by the caller."""
    columns = plan.get("columns") or {}
    title = str(plan.get("sheet_title") or "Tracks")
    if columns.get("suggested_key_col") is None:
        return []
    updates: List[Dict[str, Any]] = []
    for item in list(plan.get("suggestions") or [])[: int(limit)]:
        row = int(item["row"])
        for header in KEY_MACHINE_HEADERS:
            column = columns.get("suggested_key_col") if header == SUGGESTED_KEY_HEADER else (
                columns.get("key_source_col") if header == KEY_SOURCE_HEADER else columns.get("key_state_col")
            )
            if column is None:
                continue
            value = str((item.get("row_values") or {}).get(header) or "")
            if not value:
                continue
            updates.append(
                {
                    "range": f"'{title}'!{a1_column_letter(int(column))}{row}",
                    "value": value,
                    "file_id": item["file_id"],
                    "header": header,
                }
            )
    return updates


def apply_key_sheet_updates(
    config: Any,
    plan: Mapping[str, Any],
    writer: Any,
    *,
    approval_hash: str,
    journal_path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Write the machine key columns through a controlled writer, once each.

    The caller supplies the already-authenticated controlled service. This function refuses a
    read-only writer, a mismatched digest, a missing journal or a disabled gate, and never writes
    ``User Key`` or a formula.
    """
    if str(approval_hash or "").strip() != str(plan.get("preview_hash") or ""):
        return {"version": KEY_SYNC_VERSION, "status": "refused", "applied": False, "reason": "approval hash does not match this preview"}
    if journal_path is None:
        return {"version": KEY_SYNC_VERSION, "status": "refused", "applied": False, "reason": "a journal path is required"}
    if not _gate(config, "key_sync_apply_enabled", KEY_SYNC_APPLY_ENABLED):
        return {"version": KEY_SYNC_VERSION, "status": "refused", "applied": False, "reason": "DRY_RUN must be false and KEY_SYNC_APPLY_ENABLED=true"}
    if writer is None or not hasattr(writer, "write_values_raw_once"):
        return {"version": KEY_SYNC_VERSION, "status": "refused", "applied": False, "reason": "no controlled Sheets writer is available"}
    updates = build_key_sheet_updates(plan)
    if not updates:
        return {"version": KEY_SYNC_VERSION, "status": "noop", "applied": False, "written": 0}
    if len(updates) > MAX_ROW_UPDATES * len(KEY_MACHINE_HEADERS):
        return {"version": KEY_SYNC_VERSION, "status": "refused", "applied": False, "reason": "update set exceeds the per-run cap"}
    journal = Path(journal_path)
    journal.parent.mkdir(parents=True, exist_ok=True)
    now = _utc_iso(now_utc)
    written: List[Dict[str, Any]] = []
    for update in updates:
        writer.write_values_raw_once(update["range"], [[update["value"]]])
        written.append({"range": update["range"], "value": update["value"], "file_id": update["file_id"]})
        with journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "write_key_cell", "utc": now, **update}, sort_keys=True) + "\n")
    return {
        "version": KEY_SYNC_VERSION,
        "status": "completed",
        "applied": True,
        "written": len(written),
        "items": written,
        "journal": str(journal),
        "user_key_written": False,
    }
