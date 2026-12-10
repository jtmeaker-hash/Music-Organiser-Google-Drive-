"""Read-only Google Sheets BPM cell raw-type audit & optional digest-bound type-only repair proposal (v2.2.8).

Operational background:
  v2.2.7.1 wrote BPM values through ``valueInputOption='RAW'`` as strings (``[["170"]]``), causing
  Google Sheets to store ``userEnteredValue.stringValue`` instead of ``numberValue``. Musical values
  were accurate, but formulas/sorting expecting numbers see text strings.

Design rules:
  1. ``audit_bpm_cell_types`` is strictly read-only — it inspects raw entered cell types via
     ``read_cells_user_entered`` (``userEnteredValue``) or ``UNFORMATTED_VALUE`` + ``FORMULA``
     checks and NEVER writes to Google Sheets.
  2. ``build_bpm_type_repair_queue`` optionally builds a bounded (<=25 rows/batch), digest-bound
     type-only repair proposal targeting ONLY unprotected, non-formula ``string_integer`` cells
     (preserving exact integer BPM value: e.g. ``"170"`` [string] -> ``170`` [number]).
  3. Repair proposals are NEVER executed automatically; they go through the same explicit queue
     preview, digest approval, pre-flight raw-type check, read-back verification, and
     type-preserving rollback contract as normal Sheet batches.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .sheet_batch_queue import BATCH_MAX_ROWS, build_batch_queue
from .sheet_live import (
    CELL_FORMULA,
    CELL_PROTECTED,
    CELL_UNKNOWN,
    FIELD_COLUMNS,
    enrich_snapshot_raw_types,
    read_sheet_snapshot,
    snapshot_fingerprint,
)

BPM_TYPE_AUDIT_VERSION = "v2.2.8_bpm_type_audit"
_INT_RE = re.compile(r"^\d+$")


def _classify_bpm_cell(
    *,
    formatted_value: str,
    raw_type: str,
    raw_value: Any,
    cell_state: str,
    locked: bool = False,
) -> Dict[str, Any]:
    """Classify one BPM cell by raw type, protection/lock state, and integer validity."""
    if cell_state == CELL_PROTECTED:
        return {"category": "protected", "canonical_int": None, "repairable": False}
    if locked:
        return {"category": "manual_locked", "canonical_int": None, "repairable": False}
    if cell_state == CELL_FORMULA or raw_type == "formula":
        return {"category": "formula", "canonical_int": None, "repairable": False}
    if cell_state == CELL_UNKNOWN or raw_type in ("", "unknown"):
        return {"category": "unknown", "canonical_int": None, "repairable": False}
    if raw_type in ("bool", "error"):
        return {"category": "other", "canonical_int": None, "repairable": False}

    text = str(formatted_value or "").strip()
    if raw_type == "empty":
        if text != "":
            return {"category": "unknown", "canonical_int": None, "repairable": False}
        return {"category": "empty", "canonical_int": None, "repairable": False}

    if raw_type == "number":
        if isinstance(raw_value, bool):
            return {"category": "other", "canonical_int": None, "repairable": False}
        try:
            fval = float(raw_value)
        except (TypeError, ValueError):
            return {"category": "other", "canonical_int": None, "repairable": False}
        if fval.is_integer():
            return {"category": "numeric_integer", "canonical_int": int(fval), "repairable": False}
        return {"category": "numeric_float", "canonical_int": None, "repairable": False}

    if raw_type == "string":
        raw_s = str(raw_value if raw_value is not None else text).strip()
        if raw_s == "":
            return {"category": "string_non_integer", "canonical_int": None, "repairable": False}
        if _INT_RE.fullmatch(raw_s):
            ival = int(raw_s)
            if 40 <= ival <= 350:
                return {"category": "string_integer", "canonical_int": ival, "repairable": True}
        return {"category": "string_non_integer", "canonical_int": None, "repairable": False}

    return {"category": "other", "canonical_int": None, "repairable": False}


def audit_bpm_cell_types(
    reader: Any,
    spreadsheet_id: str,
    *,
    tab: str = "Tracks",
    max_rows: int = 0,
    db: Any = None,
    locked_file_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Read-only audit of raw BPM cell types across the Tracks tab using the authoritative contract."""
    snapshot = read_sheet_snapshot(reader, spreadsheet_id, tab=tab, max_rows=max_rows)
    if snapshot.status != "ok":
        return {
            "version": BPM_TYPE_AUDIT_VERSION,
            "status": snapshot.status,
            "spreadsheet_id": str(spreadsheet_id),
            "tab": str(tab),
            "errors": list(snapshot.errors),
            "counts": {},
            "string_integer_cells": [],
            "rows_audited": 0,
            "type_inspection_method": "unavailable",
        }

    bpm_ranges = [
        row["cells"]["bpm"].range
        for row in snapshot.rows.values()
        if "bpm" in (row.get("cells") or {}) and row["cells"]["bpm"].range
    ]
    enrich = enrich_snapshot_raw_types(
        reader,
        snapshot,
        bpm_ranges,
        db=db,
        check_bpm_locks=True,
    )
    method = str(enrich.get("method") or "unavailable")
    explicit_locked = {str(f).strip() for f in (locked_file_ids or []) if str(f).strip()}

    if not enrich.get("ok"):
        return {
            "version": BPM_TYPE_AUDIT_VERSION,
            "status": "read_failed",
            "spreadsheet_id": str(spreadsheet_id),
            "tab": str(tab),
            "snapshot_fingerprint": snapshot_fingerprint(snapshot),
            "errors": list(snapshot.errors) + ([str(enrich.get("error"))] if enrich.get("error") else []),
            "counts": {
                "empty": 0,
                "numeric_integer": 0,
                "numeric_float": 0,
                "string_integer": 0,
                "string_non_integer": 0,
                "formula": 0,
                "protected": 0,
                "manual_locked": 0,
                "unknown": len(bpm_ranges),
                "other": 0,
            },
            "string_integer_cells": [],
            "anomalies": [],
            "rows_audited": len(snapshot.rows),
            "type_inspection_method": method,
            "read_only": True,
            "snapshot": snapshot.to_dict(),
        }

    counts: Counter = Counter()
    string_integer_cells: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    cell_status_by_id: Dict[str, str] = {}

    for fid, row in sorted(snapshot.rows.items()):
        cell = (row.get("cells") or {}).get("bpm")
        if cell is None:
            continue
        raw_type = str(cell.raw_type or ("empty" if not cell.value else "unknown"))
        raw_value = cell.raw_value
        if raw_type == "number" and (raw_value == "" or raw_value is None) and cell.value:
            try:
                fv = float(cell.value)
                raw_value = int(fv) if fv.is_integer() else fv
            except ValueError:
                raw_value = cell.value
        elif raw_type == "string" and (raw_value == "" or raw_value is None) and cell.value:
            raw_value = cell.value
        formatted = cell.value
        is_locked = bool(cell.locked or fid in explicit_locked)

        info = _classify_bpm_cell(
            formatted_value=formatted,
            raw_type=raw_type,
            raw_value=raw_value,
            cell_state=cell.state,
            locked=is_locked,
        )
        cat = info["category"]
        counts[cat] += 1
        cell_status_by_id[fid] = cat
        entry = {
            "file_id": fid,
            "name": str(row.get("name") or ""),
            "row_num": int(row["row_num"]),
            "col_index_0": int(cell.col_index_0),
            "drive_id_col_0": int(snapshot.drive_id_col),
            "range": cell.range,
            "raw_type": raw_type,
            "raw_value": raw_value,
            "formatted_value": formatted,
            "canonical_int": info["canonical_int"],
            "category": cat,
            "repairable": bool(info["repairable"]),
        }
        if cat == "string_integer":
            string_integer_cells.append(entry)
        elif cat in ("numeric_float", "string_non_integer", "other"):
            anomalies.append(entry)

    return {
        "version": BPM_TYPE_AUDIT_VERSION,
        "status": "ok",
        "spreadsheet_id": str(spreadsheet_id),
        "tab": str(tab),
        "snapshot_fingerprint": snapshot_fingerprint(snapshot),
        "type_inspection_method": method,
        "rows_audited": len(snapshot.rows),
        "counts": {
            "empty": int(counts["empty"]),
            "numeric_integer": int(counts["numeric_integer"]),
            "numeric_float": int(counts["numeric_float"]),
            "string_integer": int(counts["string_integer"]),
            "string_non_integer": int(counts["string_non_integer"]),
            "formula": int(counts["formula"]),
            "protected": int(counts["protected"]),
            "manual_locked": int(counts["manual_locked"]),
            "unknown": int(counts["unknown"]),
            "other": int(counts["other"]),
        },
        "string_integer_cells": string_integer_cells,
        "anomalies": anomalies,
        "cell_categories_by_id": cell_status_by_id,
        "read_only": True,
        "snapshot": snapshot.to_dict(),
    }


def build_bpm_type_repair_queue(
    audit: Mapping[str, Any],
    *,
    selected_file_ids: Optional[Sequence[str]] = None,
    max_rows: int = BATCH_MAX_ROWS,
    label: str = "bpm_type_repair",
) -> Dict[str, Any]:
    """Build an optional, digest-bound type-only repair queue from a read-only BPM type audit.

    Preserves exact original raw strings for rollback and exact canonical integer BPM values
    (e.g. ``"170"`` [string] -> ``170`` [number]), and NEVER modifies formulas, protected cells,
    manual-locked cells, booleans, errors, floats, non-integer strings, duplicate/missing IDs,
    or unrelated columns. NEVER executes.
    """
    if str(audit.get("status") or "") != "ok":
        return {
            "status": str(audit.get("status") or "audit_failed"),
            "detail": "BPM type audit did not complete cleanly; no repair proposal generated.",
            "batches": [],
            "queue_sha256": "",
        }
    candidates = [
        dict(item)
        for item in (audit.get("string_integer_cells") or [])
        if item.get("repairable") and item.get("canonical_int") is not None
    ]
    ineligible_selected: List[Dict[str, str]] = []
    if selected_file_ids is not None:
        wanted_ordered = list(dict.fromkeys(str(fid).strip() for fid in selected_file_ids if str(fid).strip()))
        wanted = set(wanted_ordered)
        if not wanted:
            return {
                "status": "no_selection",
                "detail": "No valid exact file IDs were provided; no repair proposal generated.",
                "batches": [],
                "queue_sha256": "",
            }
        cand_by_id = {str(c["file_id"]): c for c in candidates}
        cat_by_id = dict(audit.get("cell_categories_by_id") or {})
        duplicates = set((audit.get("snapshot") or {}).get("duplicates") or {})
        for fid in wanted_ordered:
            if fid not in cand_by_id:
                reason = (
                    "duplicate_file_id"
                    if fid in duplicates
                    else str(cat_by_id.get(fid) or "missing_from_sheet")
                )
                ineligible_selected.append({"file_id": fid, "reason": reason})
        candidates = [c for c in candidates if str(c["file_id"]) in wanted]

    write_rows: List[Dict[str, Any]] = []
    proposals: List[Dict[str, Any]] = []
    for item in sorted(candidates, key=lambda x: str(x["file_id"])):
        ival = int(item["canonical_int"])
        sval = str(ival)
        # Preserve exact original raw string (not just canonical BPM) for preflight & rollback.
        orig_raw = str(item.get("raw_value")) if item.get("raw_value") is not None and str(item.get("raw_value")) != "" else sval
        if not _INT_RE.fullmatch(orig_raw.strip()) or int(orig_raw.strip()) != ival:
            continue
        rng = str(item["range"])
        cw = {
            "range": rng,
            "col_index_0": int(item.get("col_index_0", FIELD_COLUMNS["bpm"])),
            "before": orig_raw,
            "after": sval,
            "field": "bpm",
            "value_type": "number",
            "before_value_type": "string",
            "type_only_repair": True,
        }
        fc = {
            "field": "bpm",
            "range": rng,
            "before": orig_raw,
            "after": sval,
            "value_type": "number",
            "before_value_type": "string",
            "confidence": "HIGH",
            "provenance": ["bpm_type_audit"],
            "correction": False,
            "category": "type_only_repair",
            "placeholder": False,
            "type_only_repair": True,
        }
        write_rows.append(
            {
                "row_num": int(item["row_num"]),
                "file_id": str(item["file_id"]),
                "drive_id_col_0": int(item.get("drive_id_col_0", 14)),
                "name": str(item.get("name") or ""),
                "cell_writes": [cw],
                "field_changes": [fc],
            }
        )
        proposals.append(
            {
                "file_id": str(item["file_id"]),
                "name": str(item.get("name") or ""),
                "field": "bpm",
                "row_num": int(item["row_num"]),
                "range": rng,
                "current_value": orig_raw,
                "current_raw_type": "string",
                "proposed_value": sval,
                "canonical_bpm": ival,
                "value_type": "number",
                "outcome": "write",
                "reason": "type_only_repair",
                "category": "type_only_repair",
            }
        )

    plan = {
        "status": "ok",
        "spreadsheet_id": str(audit.get("spreadsheet_id") or ""),
        "snapshot_fingerprint": str(audit.get("snapshot_fingerprint") or ""),
        "write_rows": write_rows,
        "proposed_row_updates": write_rows,
        "proposals": proposals,
        "holds": [],
        "allowed_fields": ["bpm"],
        "fill_only": False,
        "type_only_repair": True,
    }
    queue = build_batch_queue(
        plan,
        max_rows=max_rows,
        selected_file_ids=selected_file_ids,
        label=label,
        tab=str(audit.get("tab") or "Tracks"),
    )
    queue["type_only_repair"] = True
    if ineligible_selected:
        queue["ineligible_selected_ids"] = ineligible_selected
    return queue
