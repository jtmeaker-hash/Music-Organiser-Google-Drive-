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
) -> Dict[str, Any]:
    """Classify one BPM cell by raw type and integer validity."""
    if cell_state == CELL_PROTECTED:
        return {"category": "protected", "canonical_int": None, "repairable": False}
    if cell_state == CELL_FORMULA or raw_type == "formula":
        return {"category": "formula", "canonical_int": None, "repairable": False}
    if cell_state == CELL_UNKNOWN or raw_type == "unknown":
        return {"category": "unknown", "canonical_int": None, "repairable": False}

    text = str(formatted_value or "").strip()
    if raw_type == "empty" or text == "":
        return {"category": "empty", "canonical_int": None, "repairable": False}

    if raw_type == "number":
        try:
            fval = float(raw_value)
        except (TypeError, ValueError):
            return {"category": "other", "canonical_int": None, "repairable": False}
        if fval.is_integer():
            return {"category": "numeric_integer", "canonical_int": int(fval), "repairable": False}
        return {"category": "numeric_float", "canonical_int": None, "repairable": False}

    if raw_type == "string":
        raw_s = str(raw_value if raw_value is not None else text).strip()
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
) -> Dict[str, Any]:
    """Read-only audit of raw BPM cell types across the Tracks tab."""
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

    # Prefer exact userEnteredValue when the reader exposes read_cells_user_entered.
    bpm_ranges = [
        row["cells"]["bpm"].range
        for row in snapshot.rows.values()
        if "bpm" in (row.get("cells") or {}) and row["cells"]["bpm"].range
    ]
    uev_by_range: Dict[str, Dict[str, Any]] = {}
    method = "unformatted_value"
    if callable(getattr(reader, "read_cells_user_entered", None)) and bpm_ranges:
        try:
            uev_by_range = dict(reader.read_cells_user_entered(spreadsheet_id, bpm_ranges) or {})
            method = "user_entered_value"
        except Exception:  # noqa: BLE001 - fall back to snapshot UNFORMATTED_VALUE facts
            uev_by_range = {}
            method = "unformatted_value"

    counts: Counter = Counter()
    string_integer_cells: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []

    for fid, row in sorted(snapshot.rows.items()):
        cell = (row.get("cells") or {}).get("bpm")
        if cell is None:
            continue
        uev = uev_by_range.get(cell.range)
        if uev is not None:
            raw_type = str(uev.get("raw_type") or "unknown")
            raw_value = uev.get("raw_value", "")
            formatted = str(uev.get("formatted_value") or cell.value or "")
        else:
            raw_type = str(cell.raw_type or ("empty" if not cell.value else "unknown"))
            raw_value = cell.value
            if raw_type == "number" and cell.value:
                try:
                    fv = float(cell.value)
                    raw_value = int(fv) if fv.is_integer() else fv
                except ValueError:
                    raw_value = cell.value
            formatted = cell.value

        info = _classify_bpm_cell(
            formatted_value=formatted,
            raw_type=raw_type,
            raw_value=raw_value,
            cell_state=cell.state,
        )
        cat = info["category"]
        counts[cat] += 1
        entry = {
            "file_id": fid,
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
            "unknown": int(counts["unknown"]),
            "other": int(counts["other"]),
        },
        "string_integer_cells": string_integer_cells,
        "anomalies": anomalies,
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

    Preserves exact integer BPM values (``"170"`` string -> ``170`` number) and NEVER modifies
    formulas, protected cells, floats, non-integer strings, or unrelated columns. NEVER executes.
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
    if selected_file_ids is not None:
        wanted = {str(fid).strip() for fid in selected_file_ids if str(fid).strip()}
        candidates = [c for c in candidates if str(c["file_id"]) in wanted]

    write_rows: List[Dict[str, Any]] = []
    proposals: List[Dict[str, Any]] = []
    for item in sorted(candidates, key=lambda x: str(x["file_id"])):
        ival = int(item["canonical_int"])
        sval = str(ival)
        rng = str(item["range"])
        cw = {
            "range": rng,
            "col_index_0": int(item.get("col_index_0", FIELD_COLUMNS["bpm"])),
            "before": sval,
            "after": sval,
            "field": "bpm",
            "value_type": "number",
            "before_value_type": "string",
            "type_only_repair": True,
        }
        fc = {
            "field": "bpm",
            "range": rng,
            "before": sval,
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
                "field": "bpm",
                "row_num": int(item["row_num"]),
                "range": rng,
                "current_value": sval,
                "current_raw_type": "string",
                "proposed_value": sval,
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
    return queue
