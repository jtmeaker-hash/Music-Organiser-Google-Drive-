"""Live Tracks Sheet reads and the v2.2.5 field plan in the production write shape (RC2).

The v2.2.5 candidate planned Sheet writes from resolved values only. This module connects that plan
to the real Sheet:

* :func:`read_sheet_snapshot` reads the actual ``Tracks`` tab through the existing Sheets service,
  validates the header layout with the production header contract, and records one *fact* per cell:
  ``confirmed_empty``, ``present``, ``formula``, ``protected`` or ``unknown``.
* :func:`build_live_field_plan` turns the snapshot plus the unified authority contract into the exact
  payload shape that :func:`musicvault.core.sheets_sync.execute_approved_tracks_writes` already
  executes: ``proposed_row_updates`` with ``cell_writes`` and a ``preview_sha256``.
* :func:`execute_live_field_plan` delegates to that production executor, so the digest gate, the
  optimistic concurrency check, the pre-write backup, the journal and the rollback manifest are the
  existing ones and are not reimplemented here.

Safety rules:

1. A missing API value, a failed read, a short row, an unread range or an absent snapshot is never
   read as empty. Only a successful bounded read can confirm an empty cell.
2. A formula, a protected cell, a manual lock, a user value or a value of unknown origin is never
   overwritten automatically.
3. A value that already matches is a no-op.
4. A conflict holds that field only. Other eligible fields still proceed.
5. Rows are matched by exact Drive file ID only. A duplicate or missing ID holds the affected rows.

The Sheets API is not transactional. A concurrent edit between the plan and the write is detected by
the executor's optimistic check, which fails closed; this module never claims atomicity.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..services.sheets import _col_letter, resolve_tracks_headers
from .authority_contract import track_authority
from .field_contract import values_agree
from .genre_diagnostics import is_placeholder_value
from .matcher import norm

SHEET_LIVE_VERSION = "v2.2.6_sheet_live"

CATEGORY_FILL = "fill"
CATEGORY_CORRECTION = "correction"
CATEGORY_PLACEHOLDER = "placeholder_replacement"

CELL_CONFIRMED_EMPTY = "confirmed_empty"
CELL_PRESENT = "present"
CELL_FORMULA = "formula"
CELL_PROTECTED = "protected"
CELL_UNKNOWN = "unknown"

CELL_STATES: tuple = (
    CELL_CONFIRMED_EMPTY,
    CELL_PRESENT,
    CELL_FORMULA,
    CELL_PROTECTED,
    CELL_UNKNOWN,
)

# Canonical field -> the header-contract column slot it lives in.
FIELD_COLUMNS: Dict[str, int] = {"genre": 2, "subgenre": 3, "bpm": 4, "key": 5}

OUTCOME_WRITE = "write"
OUTCOME_NOOP = "noop"
OUTCOME_HOLD = "hold"

HOLD_ROW_MISSING = "row_missing"
HOLD_ROW_DUPLICATE = "duplicate_file_id"
HOLD_CELL_UNKNOWN = "cell_read_unknown"
HOLD_CELL_FORMULA = "cell_is_formula"
HOLD_CELL_PROTECTED = "cell_is_protected"
HOLD_MANUAL = "manual_authority"
HOLD_UNKNOWN_ORIGIN = "unknown_origin_populated_value"
HOLD_CONFLICT = "genuine_conflict"
HOLD_NO_VALUE = "no_resolved_value"
HOLD_LOW_CONFIDENCE = "confidence_below_write_floor"
HOLD_SCHEMA = "schema_invalid"
HOLD_READ_FAILED = "sheet_read_failed"
HOLD_PLACEHOLDER_UNRESOLVED = "placeholder_without_resolved_value"
HOLD_PLACEHOLDER_ORIGIN = "placeholder_origin_not_machine"
HOLD_PROVENANCE_EMPTY = "empty_structured_provenance"
HOLD_PROVIDER_DISABLED = "provider_disabled_by_policy"
HOLD_PROVIDER_TERMS = "provider_terms_not_cleared"
HOLD_PROVIDER_RESTRICTED = "provider_restricted"
HOLD_STALE_ACOUSTIC = "stale_acoustic_evidence"
HOLD_TEMPO_CONFLICT = "tempo_conflict"
HOLD_KEY_RECOVERY_CONFLICT = "key_recovery_conflict"
HOLD_IDENTITY = "stale_or_unverified_identity"
HOLD_QUARANTINE = "quarantined_content"
HOLD_AUTHORITY_UNREADABLE = "manual_authority_unreadable"

_LEVEL_RANK = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
WRITE_FLOOR = "MEDIUM"


@dataclass
class CellFact:
    """One observed Sheet cell and how it was observed."""

    value: str = ""
    state: str = CELL_UNKNOWN
    row_num: int = 0
    col_index_0: int = 0
    range: str = ""
    detail: str = ""
    raw_type: str = ""
    raw_value: Any = ""
    locked: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "value": self.value,
            "state": self.state,
            "row_num": self.row_num,
            "col_index_0": self.col_index_0,
            "range": self.range,
            "detail": self.detail,
            "raw_type": self.raw_type,
            "raw_value": self.raw_value,
            "locked": self.locked,
        }


@dataclass
class SheetSnapshot:
    """A read-only snapshot of the Tracks tab."""

    status: str = "ok"
    spreadsheet_id: str = ""
    tab: str = "Tracks"
    headers: List[str] = field(default_factory=list)
    columns: Dict[int, int] = field(default_factory=dict)
    drive_id_col: int = 14
    rows: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    duplicates: Dict[str, List[int]] = field(default_factory=dict)
    missing_id_rows: List[int] = field(default_factory=list)
    protected_ranges: List[Dict[str, Any]] = field(default_factory=list)
    protection_read_ok: bool = True
    coverage: Dict[str, Any] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "spreadsheet_id": self.spreadsheet_id,
            "tab": self.tab,
            "headers": list(self.headers),
            "columns": {str(k): v for k, v in self.columns.items()},
            "drive_id_col": self.drive_id_col,
            "rows": len(self.rows),
            "duplicates": {k: list(v) for k, v in self.duplicates.items()},
            "missing_id_rows": list(self.missing_id_rows),
            "protected_ranges": list(self.protected_ranges),
            "coverage": dict(self.coverage),
            "errors": list(self.errors),
        }


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _read_range(
    reader: Any, spreadsheet_id: str, range_name: str, *, render: Optional[str] = None
) -> Tuple[Optional[List[List[Any]]], str]:
    """Read one bounded range, returning ``(rows, error)``. A failure is never an empty list."""
    try:
        if hasattr(reader, "read_values"):
            try:
                rows = reader.read_values(spreadsheet_id, range_name, value_render_option=render)
            except TypeError:
                rows = reader.read_values(spreadsheet_id, range_name)
        elif hasattr(reader, "fetch_master_rows"):
            rows = reader.fetch_master_rows(spreadsheet_id, range_name)
        else:
            return None, "the reader exposes no range read method"
        if rows is None:
            return None, f"the read of {range_name} returned no value"
        if not isinstance(rows, list):
            return None, f"the read of {range_name} was not a list"
        return rows, ""
    except Exception as exc:  # noqa: BLE001 - reported, never treated as empty
        return None, f"{type(exc).__name__}: {exc}"[:300]


def _parse_grid_range(rng: Mapping[str, Any]) -> Dict[str, int]:
    return {
        "start_row": int(rng.get("startRowIndex") or rng.get("start_row") or 0),
        "end_row": int(rng.get("endRowIndex") or rng.get("end_row") or 0),
        "start_col": int(rng.get("startColumnIndex") or rng.get("start_col") or 0),
        "end_col": int(rng.get("endColumnIndex") or rng.get("end_col") or 0),
    }


def _protected_ranges(reader: Any, spreadsheet_id: str, tab: str) -> Tuple[List[Dict[str, Any]], bool, str]:
    """Read protected ranges for one tab, returning ``(ranges, ok, error)``.

    If the reader exposes ``get_spreadsheet_metadata`` and it raises, returns ``ok=False`` so
    ``read_sheet_snapshot`` fails closed rather than silently treating protections as absent.
    """
    getter = getattr(reader, "get_spreadsheet_metadata", None)
    if not callable(getter):
        return [], True, ""
    try:
        meta = getter(spreadsheet_id)
    except Exception as exc:  # noqa: BLE001
        return [], False, f"protected range read failed: {type(exc).__name__}: {exc}"[:300]
    if meta is None:
        return [], False, "protected range metadata read returned None"
    out: List[Dict[str, Any]] = []
    for sheet in (meta or {}).get("sheets") or []:
        props = sheet.get("properties") or {}
        if _text(props.get("title")) != tab:
            continue
        for protected in sheet.get("protectedRanges") or []:
            rng = protected.get("range") or {}
            parsed = _parse_grid_range(rng)
            unprotected = [
                _parse_grid_range(u) for u in (protected.get("unprotectedRanges") or []) if isinstance(u, Mapping)
            ]
            out.append(
                {
                    **parsed,
                    "unprotected_ranges": unprotected,
                    "warning_only": bool(protected.get("warningOnly", False)),
                    "description": _text(protected.get("description")),
                }
            )
    return out, True, ""


def _range_contains(row_index: int, col_index_0: int, rng: Mapping[str, Any]) -> bool:
    """Google Sheets GridRange containment: omitted/0 end bounds mean unbounded (whole row/col/sheet)."""
    start_row = int(rng.get("start_row") or 0)
    end_row = int(rng.get("end_row") or 0)
    start_col = int(rng.get("start_col") or 0)
    end_col = int(rng.get("end_col") or 0)
    if row_index < start_row:
        return False
    if end_row > 0 and row_index >= end_row:
        return False
    if col_index_0 < start_col:
        return False
    if end_col > 0 and col_index_0 >= end_col:
        return False
    return True


def _is_protected(row_num: int, col_index_0: int, ranges: Sequence[Mapping[str, Any]]) -> bool:
    row_index = max(0, int(row_num) - 1)
    col = int(col_index_0)
    for rng in ranges:
        if not _range_contains(row_index, col, rng):
            continue
        # Conservatively honour explicit unprotectedRanges only when both start/end bounds are explicit.
        unprotected = rng.get("unprotected_ranges") or []
        exempt = any(
            (int(u.get("end_row") or 0) > 0 and int(u.get("end_col") or 0) > 0 and _range_contains(row_index, col, u))
            for u in unprotected
        )
        if not exempt:
            return True
    return False


def read_sheet_snapshot(
    reader: Any,
    spreadsheet_id: str,
    *,
    tab: str = "Tracks",
    max_rows: int = 0,
) -> SheetSnapshot:
    """Read the Tracks tab and record one fact per cell.

    ``reader`` is a Sheets service (read-only or controlled). It must expose
    ``fetch_header_row`` and one of ``read_values`` / ``fetch_master_rows``.
    """
    snapshot = SheetSnapshot(spreadsheet_id=str(spreadsheet_id), tab=str(tab))
    try:
        header_row = reader.fetch_header_row(spreadsheet_id, f"{tab}!1:1")
    except Exception as exc:  # noqa: BLE001
        snapshot.status = "read_failed"
        snapshot.errors.append(f"header read failed: {type(exc).__name__}: {exc}"[:300])
        return snapshot
    if isinstance(header_row, (list, tuple)) and header_row and isinstance(header_row[0], (list, tuple)):
        header_row = list(header_row[0])
    index = resolve_tracks_headers(list(header_row or []))
    snapshot.headers = list(index.headers)
    snapshot.columns = dict(index.columns)
    snapshot.drive_id_col = int(index.drive_id_col)
    if not index.schema_valid:
        snapshot.status = "schema_invalid"
        snapshot.errors.append(str(index.schema_error or "the Tracks header layout is not recognised"))
        return snapshot

    last_col = _col_letter(max(27, len(snapshot.headers)))
    limit = int(max_rows or 0)
    end_row = f"{limit + 1}" if limit > 0 else ""
    range_name = f"{tab}!A2:{last_col}{end_row}"
    rows, error = _read_range(reader, spreadsheet_id, range_name)
    if rows is None:
        snapshot.status = "read_failed"
        snapshot.errors.append(f"row read failed: {error}")
        return snapshot

    formula_rows: Optional[List[List[Any]]] = None
    formula_error = ""
    if any(_text(cell).strip() for row in rows for cell in (row or [])):
        formula_rows, formula_error = _read_range(
            reader, spreadsheet_id, range_name, render="FORMULA"
        )

    # Best-effort UNFORMATTED_VALUE read to capture raw cell types (number vs string) without ever
    # failing legacy readers that don't expose UNFORMATTED_VALUE.
    unformatted_rows: Optional[List[List[Any]]] = None
    if hasattr(reader, "read_values"):
        try:
            import inspect

            sig_params = inspect.signature(reader.read_values).parameters
            if "value_render_option" in sig_params:
                u_rows, _u_err = _read_range(
                    reader, spreadsheet_id, range_name, render="UNFORMATTED_VALUE"
                )
                if isinstance(u_rows, list):
                    unformatted_rows = u_rows
        except Exception:  # noqa: BLE001 - raw type inspection is optional during snapshot
            unformatted_rows = None

    protected_ranges, prot_ok, prot_err = _protected_ranges(reader, spreadsheet_id, tab)
    snapshot.protected_ranges = protected_ranges
    snapshot.protection_read_ok = prot_ok
    if not prot_ok:
        snapshot.errors.append(prot_err)
    drive_col = snapshot.drive_id_col
    norm_headers = [norm(h) for h in snapshot.headers]
    name_col: Optional[int] = None
    for aliases in (
        {"originalfilename", "originalname", "originalfile", "filename"},
        {"title", "tracktitle", "songtitle"},
    ):
        matches = [i for i, h in enumerate(norm_headers) if h in aliases]
        if len(matches) == 1:
            name_col = matches[0]
            break
    bpm_state_col = next((i for i, h in enumerate(norm_headers) if h == "bpmstate"), None)
    lock_json_col = next((i for i, h in enumerate(norm_headers) if h == "metadatalockjson"), None)

    def _sheet_bpm_manual_locked(row_vals: Sequence[Any]) -> bool:
        import json as _json

        manual_states = {"USER_LOCKED", "MANUAL_OVERRIDE", "MANUAL"}
        if bpm_state_col is not None and bpm_state_col < len(row_vals):
            if _text(row_vals[bpm_state_col]).strip().upper() in manual_states:
                return True
        if lock_json_col is not None and lock_json_col < len(row_vals):
            raw_lock = _text(row_vals[lock_json_col]).strip()
            if raw_lock:
                try:
                    parsed = _json.loads(raw_lock)
                except (TypeError, ValueError):
                    return True  # Fail closed on malformed lock JSON
                if not isinstance(parsed, Mapping):
                    return True
                bpm_entry = parsed.get("bpm")
                if isinstance(bpm_entry, Mapping):
                    if _text(bpm_entry.get("state")).strip().upper() in manual_states:
                        return True
                elif bpm_entry is True:
                    return True
        return False

    seen: Dict[str, List[int]] = {}
    for offset, raw in enumerate(rows):
        row_num = offset + 2
        values = list(raw or [])
        if not any(_text(cell).strip() for cell in values):
            continue
        fid = _text(values[drive_col]).strip() if drive_col < len(values) else ""
        if not fid:
            snapshot.missing_id_rows.append(row_num)
            continue
        seen.setdefault(fid, []).append(row_num)
        row_name = _text(values[name_col]).strip() if (name_col is not None and name_col < len(values)) else ""
        bpm_sheet_locked = _sheet_bpm_manual_locked(values)
        formula_values = (
            list(formula_rows[offset] or [])
            if formula_rows is not None and offset < len(formula_rows)
            else []
        )
        unformatted_values = (
            list(unformatted_rows[offset] or [])
            if unformatted_rows is not None and offset < len(unformatted_rows)
            else []
        )
        cells: Dict[str, CellFact] = {}
        for name, slot in FIELD_COLUMNS.items():
            col = int(snapshot.columns.get(slot, slot))
            raw_value = _text(values[col]).strip() if col < len(values) else ""
            formula_value = (
                _text(formula_values[col]).strip() if col < len(formula_values) else ""
            )
            unfmt_cell = unformatted_values[col] if col < len(unformatted_values) else None
            cell_raw_val: Any = ""
            if not raw_value:
                cell_raw_type = "empty"
                cell_raw_val = ""
            elif formula_value.startswith("="):
                cell_raw_type = "formula"
                cell_raw_val = formula_value
            elif isinstance(unfmt_cell, bool):
                cell_raw_type = "bool"
                cell_raw_val = unfmt_cell
            elif isinstance(unfmt_cell, (int, float)):
                cell_raw_type = "number"
                cell_raw_val = int(unfmt_cell) if isinstance(unfmt_cell, float) and unfmt_cell.is_integer() else unfmt_cell
            elif unformatted_rows is not None and isinstance(unfmt_cell, str) and unfmt_cell != "":
                cell_raw_type = "string"
                cell_raw_val = unfmt_cell
            else:
                cell_raw_type = "unknown"
                cell_raw_val = ""
            is_locked = bool(name == "bpm" and bpm_sheet_locked)
            cell_range = f"{tab}!{_col_letter(col + 1)}{row_num}"
            if not snapshot.protection_read_ok:
                cells[name] = CellFact(
                    value=raw_value,
                    state=CELL_UNKNOWN,
                    row_num=row_num,
                    col_index_0=col,
                    range=cell_range,
                    detail=prot_err or "protected range metadata could not be read",
                    raw_type=cell_raw_type,
                    raw_value=cell_raw_val,
                    locked=is_locked,
                )
                continue
            if _is_protected(row_num, col, snapshot.protected_ranges):
                cells[name] = CellFact(
                    value=raw_value,
                    state=CELL_PROTECTED,
                    row_num=row_num,
                    col_index_0=col,
                    range=cell_range,
                    detail="the cell is inside a protected range",
                    raw_type=cell_raw_type,
                    raw_value=cell_raw_val,
                    locked=is_locked,
                )
                continue
            if formula_value.startswith("="):
                cells[name] = CellFact(
                    value=raw_value,
                    state=CELL_FORMULA,
                    row_num=row_num,
                    col_index_0=col,
                    range=cell_range,
                    detail="the cell holds a formula",
                    raw_type="formula",
                    raw_value=formula_value,
                    locked=is_locked,
                )
                continue
            if formula_rows is None and raw_value:
                # A non-empty cell whose formula state could not be read is not safe to overwrite.
                cells[name] = CellFact(
                    value=raw_value,
                    state=CELL_UNKNOWN,
                    row_num=row_num,
                    col_index_0=col,
                    range=cell_range,
                    detail=formula_error or "the formula render read was unavailable",
                    raw_type=cell_raw_type,
                    raw_value=cell_raw_val,
                    locked=is_locked,
                )
                continue
            cells[name] = CellFact(
                value=raw_value,
                state=CELL_PRESENT if raw_value else CELL_CONFIRMED_EMPTY,
                row_num=row_num,
                col_index_0=col,
                range=cell_range,
                detail="" if raw_value else "a successful bounded read returned no value",
                raw_type=cell_raw_type,
                raw_value=cell_raw_val,
                locked=is_locked,
            )
        snapshot.rows[fid] = {"row_num": row_num, "name": row_name, "cells": cells}

    for fid, row_numbers in seen.items():
        if len(row_numbers) > 1:
            snapshot.duplicates[fid] = row_numbers
            snapshot.rows.pop(fid, None)
    snapshot.coverage = {
        "range": range_name,
        "requested_rows": limit or None,
        "returned_rows": len(rows),
        "formula_read": formula_rows is not None,
        "formula_error": formula_error,
        "protected_ranges": len(snapshot.protected_ranges),
        "rows_indexed": len(snapshot.rows),
        "duplicate_ids": len(snapshot.duplicates),
        "missing_id_rows": len(snapshot.missing_id_rows),
    }
    return snapshot


def enrich_snapshot_raw_types(
    reader: Any,
    snapshot: SheetSnapshot,
    target_ranges: Optional[Sequence[str]] = None,
    *,
    db: Any = None,
    check_bpm_locks: bool = False,
) -> Dict[str, Any]:
    """Authoritatively populate raw ``userEnteredValue`` storage types on ``snapshot`` cells.

    Shared single contract used by both ``bpm-type-audit`` and all type-sensitive ``sheet-batches``
    lifecycle stages (``run``, ``resume``, ``reconcile``, ``recover``).

    Fail-closed rules:
    * When ``reader`` exposes ``read_cells_user_entered``, queries exact ``userEnteredValue`` for
      every requested range. Transport/permission errors or omitted ranges mark affected cells as
      ``raw_type='unknown'`` (never silently falling back to ``'empty'`` or inferring ``'string'``
      from formatted text).
    * Existing ``CELL_PROTECTED`` and ``CELL_FORMULA`` states are strictly preserved.
    * Optionally applies durable DB ``manual_field_locks`` for BPM targets (failing closed on DB
      read error).
    """
    if snapshot.status != "ok":
        return {"ok": False, "method": "unavailable", "checked": 0, "unknown_count": 0, "error": "; ".join(snapshot.errors)}

    cell_by_range: Dict[str, Tuple[str, str, CellFact]] = {}
    for fid, row in snapshot.rows.items():
        for field_name, cell in (row.get("cells") or {}).items():
            if cell.range:
                cell_by_range[cell.range] = (fid, field_name, cell)

    if target_ranges is None:
        unique_ranges = list(cell_by_range.keys())
    else:
        seen_r: set = set()
        unique_ranges = []
        for rng in target_ranges:
            r_text = _text(rng).strip()
            if r_text and r_text not in seen_r:
                seen_r.add(r_text)
                unique_ranges.append(r_text)

    if check_bpm_locks and db is not None:
        try:
            if callable(getattr(db, "get_manual_field_locks", None)):
                target_fids = sorted(
                    {
                        cell_by_range[r][0]
                        for r in unique_ranges
                        if r in cell_by_range and cell_by_range[r][1] == "bpm"
                    }
                )
                locked_map: Dict[str, Any] = {}
                for idx in range(0, len(target_fids), 400):
                    locked_map.update(db.get_manual_field_locks(file_ids=target_fids[idx : idx + 400], field_name="bpm"))
                for r in unique_ranges:
                    item = cell_by_range.get(r)
                    if item and item[1] == "bpm" and item[0] in locked_map:
                        item[2].locked = True
        except Exception as exc:  # noqa: BLE001 - fail closed if lock authority cannot be read
            err = f"manual lock read failed: {type(exc).__name__}: {exc}"[:300]
            for r in unique_ranges:
                item = cell_by_range.get(r)
                if item:
                    cell = item[2]
                    cell.raw_type = "unknown"
                    cell.raw_value = ""
                    if cell.state not in (CELL_PROTECTED, CELL_FORMULA):
                        cell.state = CELL_UNKNOWN
                        cell.detail = err
            return {"ok": False, "method": "manual_lock_error", "checked": len(unique_ranges), "unknown_count": len(unique_ranges), "error": err}

    if not unique_ranges:
        return {"ok": True, "method": "none", "checked": 0, "unknown_count": 0, "error": ""}

    uev_reader = getattr(reader, "read_cells_user_entered", None)
    if callable(uev_reader):
        try:
            uev_map = uev_reader(snapshot.spreadsheet_id, unique_ranges)
        except Exception as exc:  # noqa: BLE001 - fail closed on transport/permission error
            err = f"raw grid read failed: {type(exc).__name__}: {exc}"[:300]
            for r in unique_ranges:
                item = cell_by_range.get(r)
                if item:
                    cell = item[2]
                    cell.raw_type = "unknown"
                    cell.raw_value = ""
                    if cell.state not in (CELL_PROTECTED, CELL_FORMULA):
                        cell.state = CELL_UNKNOWN
                        cell.detail = err
            return {
                "ok": False,
                "method": "user_entered_value",
                "checked": len(unique_ranges),
                "unknown_count": len(unique_ranges),
                "error": err,
            }
        if not isinstance(uev_map, Mapping):
            err = "raw grid read returned a non-mapping response"
            for r in unique_ranges:
                item = cell_by_range.get(r)
                if item:
                    cell = item[2]
                    cell.raw_type = "unknown"
                    cell.raw_value = ""
                    if cell.state not in (CELL_PROTECTED, CELL_FORMULA):
                        cell.state = CELL_UNKNOWN
                        cell.detail = err
            return {
                "ok": False,
                "method": "user_entered_value",
                "checked": len(unique_ranges),
                "unknown_count": len(unique_ranges),
                "error": err,
            }

        unknown_count = 0
        for r in unique_ranges:
            item = cell_by_range.get(r)
            if not item:
                continue
            _fid, _fname, cell = item
            info = uev_map.get(r)
            if not isinstance(info, Mapping):
                cell.raw_type = "unknown"
                cell.raw_value = ""
                if cell.state not in (CELL_PROTECTED, CELL_FORMULA):
                    cell.state = CELL_UNKNOWN
                    cell.detail = "raw userEnteredValue missing for range"
                unknown_count += 1
                continue

            raw_type = _text(info.get("raw_type")) or "unknown"
            raw_val = info.get("raw_value", "")
            fmt_val = _text(info.get("formatted_value"))
            cell.raw_type = raw_type
            cell.raw_value = raw_val

            if cell.state == CELL_PROTECTED:
                continue
            if not snapshot.protection_read_ok:
                cell.state = CELL_UNKNOWN
                if raw_type == "unknown":
                    unknown_count += 1
                continue
            if raw_type == "formula" or cell.state == CELL_FORMULA:
                cell.state = CELL_FORMULA
                cell.raw_type = "formula"
                cell.detail = cell.detail or "the cell holds a formula"
                continue
            if raw_type == "unknown":
                cell.state = CELL_UNKNOWN
                cell.detail = _text(info.get("detail")) or "raw userEnteredValue unavailable"
                unknown_count += 1
                continue
            if raw_type == "empty":
                if cell.value or fmt_val:
                    cell.raw_type = "unknown"
                    cell.raw_value = ""
                    cell.state = CELL_UNKNOWN
                    cell.detail = "raw grid reported empty for a cell with non-empty formatted value"
                    unknown_count += 1
                else:
                    cell.state = CELL_CONFIRMED_EMPTY
                    cell.value = ""
                    cell.raw_value = ""
                continue
            cell.state = CELL_PRESENT
            if not cell.value and fmt_val:
                cell.value = fmt_val.strip()

        return {
            "ok": True,
            "method": "user_entered_value",
            "checked": len(unique_ranges),
            "unknown_count": unknown_count,
            "error": "",
        }

    # Fallback when a test transport does not expose read_cells_user_entered: preserve any
    # UNFORMATTED_VALUE raw types already read on snapshot, never inventing a type from display text.
    unknown_count = sum(
        1
        for r in unique_ranges
        if r in cell_by_range and cell_by_range[r][2].raw_type in ("", "unknown")
    )
    has_any_known = any(
        r in cell_by_range and cell_by_range[r][2].raw_type not in ("", "unknown")
        for r in unique_ranges
    )
    return {
        "ok": True,
        "method": "unformatted_value" if has_any_known else "unavailable",
        "checked": len(unique_ranges),
        "unknown_count": unknown_count,
        "error": "",
    }


def snapshot_fingerprint(snapshot: SheetSnapshot) -> str:
    """One stable fingerprint of the exact cells this plan was built from.

    A batch carries this value. If the live Sheet changed after planning, every batch is stale and
    the queue refuses to execute it.
    """
    import hashlib
    import json

    payload = {
        "spreadsheet_id": snapshot.spreadsheet_id,
        "tab": snapshot.tab,
        "headers": list(snapshot.headers),
        "rows": [
            {
                "file_id": fid,
                "row_num": int(row.get("row_num") or 0),
                "cells": {
                    name: [cell.state, cell.value]
                    for name, cell in sorted((row.get("cells") or {}).items())
                },
            }
            for fid, row in sorted(snapshot.rows.items())
        ],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _machine_owned(
    field: str,
    cell_value: str,
    *,
    resolved: str,
    durable: Optional[Mapping[str, Any]],
) -> bool:
    """Whether a populated cell is demonstrably machine-written.

    A cell that equals the current resolved value is a no-op. A cell that equals a durable machine
    decision is machine-owned and may be corrected. Anything else is of unknown origin.
    """
    if not cell_value:
        return False
    if resolved and values_agree(field, cell_value, resolved):
        return True
    durable_value = _text((durable or {}).get("value"))
    state = _text((durable or {}).get("state")).upper()
    if durable_value and values_agree(field, cell_value, durable_value):
        return state not in ("USER_LOCKED", "MANUAL_OVERRIDE", "MANUAL", "VERIFIED")
    return False


def build_live_field_plan(
    snapshot: SheetSnapshot,
    records: Iterable[Mapping[str, Any]],
    *,
    fields: Sequence[str] = ("bpm", "key", "genre", "subgenre"),
    fill_only: bool = False,
    approval_id: str = "",
    max_row_updates: int = 25,
) -> Dict[str, Any]:
    """Build the production write payload from a live snapshot and the authority contract.

    ``records`` are the loader records from :func:`musicvault.core.library_authority.load_authority_records`.
    When ``fields`` is narrowed (e.g. ``("bpm",)``) or ``fill_only=True``, executable cell writes
    and digests are filtered BEFORE batching while the complete 4-field audit is preserved in
    ``full_ledger`` / ``full_counts``.
    """
    valid_fields = ("bpm", "key", "genre", "subgenre")
    allowed_fields = tuple(
        f for f in dict.fromkeys(str(x).strip().lower() for x in (fields or valid_fields)) if f in valid_fields
    )
    if not allowed_fields:
        raise ValueError(f"fields must select at least one of {valid_fields}")
    allowed_set = set(allowed_fields)
    if snapshot.status != "ok":
        return {
            "version": SHEET_LIVE_VERSION,
            "status": snapshot.status,
            "schema_valid": False,
            "spreadsheet_id": snapshot.spreadsheet_id,
            "proposed_row_updates": [],
            "header_writes": [],
            "preview_sha256": "",
            "approval_id": approval_id,
            "allowed_fields": list(allowed_fields),
            "fill_only": bool(fill_only),
            "holds": [{"reason": HOLD_SCHEMA if snapshot.status == "schema_invalid" else HOLD_READ_FAILED,
                       "detail": "; ".join(snapshot.errors)}],
            "counts": {"write": 0, "noop": 0, "hold": 1, "rows": 0},
            "snapshot": snapshot.to_dict(),
        }

    proposals: List[Dict[str, Any]] = []
    full_ledger: List[Dict[str, Any]] = []
    filtered_out_writes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    full_holds: List[Dict[str, Any]] = []
    row_updates: List[Dict[str, Any]] = []
    counts = {
        "write": 0,
        "noop": 0,
        "hold": 0,
        "rows": 0,
        "placeholder_write": 0,
        "correction_write": 0,
        "fill_write": 0,
        "by_category": {CATEGORY_FILL: 0, CATEGORY_CORRECTION: 0, CATEGORY_PLACEHOLDER: 0},
    }
    full_counts = {
        "write": 0,
        "noop": 0,
        "hold": 0,
        "rows": 0,
        "placeholder_write": 0,
        "correction_write": 0,
        "fill_write": 0,
        "by_category": {CATEGORY_FILL: 0, CATEGORY_CORRECTION: 0, CATEGORY_PLACEHOLDER: 0},
    }
    floor = _LEVEL_RANK[WRITE_FLOOR]

    for record in records or []:
        fid = _text(record.get("file_id"))
        if not fid:
            continue
        counts["rows"] += 1
        full_counts["rows"] += 1
        authority = track_authority(record)
        if fid in snapshot.duplicates:
            dup_hold = {
                "file_id": fid,
                "reason": HOLD_ROW_DUPLICATE,
                "rows": snapshot.duplicates[fid],
                "detail": "the exact file ID appears on more than one row",
            }
            holds.append(dup_hold)
            full_holds.append(dup_hold)
            counts["hold"] += 1
            full_counts["hold"] += 1
            continue
        row = snapshot.rows.get(fid)
        if row is None:
            miss_hold = {
                "file_id": fid,
                "reason": HOLD_ROW_MISSING,
                "detail": "no Tracks row carries this exact file ID",
            }
            holds.append(miss_hold)
            full_holds.append(miss_hold)
            counts["hold"] += 1
            full_counts["hold"] += 1
            continue
        cell_writes: List[Dict[str, Any]] = []
        field_changes: List[Dict[str, Any]] = []
        for name in valid_fields:
            in_scope = name in allowed_set
            entry = authority["fields"].get(name) or {}
            cell: CellFact = row["cells"].get(name) or CellFact()
            resolved = _text(entry.get("resolved_value"))
            confidence = _text(entry.get("confidence")).upper()
            durable = entry.get("durable_decision") or None
            base = {
                "file_id": fid,
                "field": name,
                "row_num": int(row["row_num"]),
                "cell_state": cell.state,
                "current_value": cell.value,
                "current_raw_type": cell.raw_type,
                "proposed_value": resolved,
                "confidence": confidence,
                "provenance": list(entry.get("provenance") or []),
                "range": cell.range,
            }

            def _record_hold(reason: str, detail: str) -> None:
                h = {**base, "reason": reason, "detail": detail}
                full_holds.append(h)
                full_counts["hold"] += 1
                if in_scope:
                    holds.append(h)
                    counts["hold"] += 1

            def _record_noop(reason: str) -> None:
                p = {**base, "outcome": OUTCOME_NOOP, "reason": reason}
                full_ledger.append(p)
                full_counts["noop"] += 1
                if in_scope:
                    proposals.append(p)
                    counts["noop"] += 1

            if cell.state == CELL_UNKNOWN:
                _record_hold(HOLD_CELL_UNKNOWN, cell.detail)
                continue
            if cell.state == CELL_FORMULA:
                _record_hold(HOLD_CELL_FORMULA, cell.detail)
                continue
            if cell.state == CELL_PROTECTED:
                _record_hold(HOLD_CELL_PROTECTED, cell.detail)
                continue
            auth_hold = _text(entry.get("hold_reason"))
            if auth_hold == "manual_lock":
                _record_hold(HOLD_MANUAL, "a manual lock owns this field")
                continue
            if entry.get("conflicts") or auth_hold == "genuine_recording_conflict":
                _record_hold(HOLD_CONFLICT, "an unresolved conflict holds this field")
                continue
            if auth_hold in (
                HOLD_PROVIDER_DISABLED,
                HOLD_PROVIDER_TERMS,
                HOLD_PROVIDER_RESTRICTED,
                HOLD_STALE_ACOUSTIC,
                HOLD_TEMPO_CONFLICT,
                HOLD_KEY_RECOVERY_CONFLICT,
                HOLD_IDENTITY,
                HOLD_QUARANTINE,
                HOLD_AUTHORITY_UNREADABLE,
            ):
                _record_hold(auth_hold, f"held by shared authority policy: {auth_hold}")
                continue
            if cell.value and is_placeholder_value(name, cell.value) and (
                not resolved or is_placeholder_value(name, resolved)
            ):
                _record_hold(HOLD_PLACEHOLDER_UNRESOLVED, "no non-placeholder resolved value is available")
                continue
            if not resolved:
                _record_noop(HOLD_NO_VALUE)
                continue
            if cell.value and values_agree(name, cell.value, resolved):
                _record_noop("already_correct")
                continue
            placeholder = bool(cell.value) and is_placeholder_value(name, cell.value)
            if placeholder and is_placeholder_value(name, resolved):
                _record_hold(HOLD_PLACEHOLDER_UNRESOLVED, "the resolved value is also a placeholder")
                continue
            category = (
                CATEGORY_PLACEHOLDER
                if placeholder
                else CATEGORY_CORRECTION
                if cell.value
                else CATEGORY_FILL
            )
            if _LEVEL_RANK.get(confidence, 0) < floor:
                _record_hold(HOLD_LOW_CONFIDENCE, f"confidence {confidence or 'unknown'}")
                continue
            if not base["provenance"]:
                _record_hold(HOLD_PROVENANCE_EMPTY, "no truthful structured provenance backs this proposed write")
                continue
            if (
                cell.value
                and not placeholder
                and not _machine_owned(name, cell.value, resolved=resolved, durable=durable)
            ):
                _record_hold(HOLD_UNKNOWN_ORIGIN, "the populated value is not demonstrably machine-written")
                continue

            # Record on the complete 4-field ledger regardless of field/fill filter.
            value_type = "number" if name == "bpm" else "string"
            full_prop = {
                **base,
                "outcome": OUTCOME_WRITE,
                "reason": category,
                "category": category,
                "placeholder": placeholder,
                "value_type": value_type,
            }
            full_ledger.append(full_prop)
            full_counts["write"] += 1
            full_counts["by_category"][category] += 1
            if placeholder:
                full_counts["placeholder_write"] += 1
            elif cell.value:
                full_counts["correction_write"] += 1
            else:
                full_counts["fill_write"] += 1

            # Apply explicit field allowlist and fill-only filter BEFORE executable batch/digest!
            if not in_scope:
                filtered_out_writes.append({**full_prop, "filtered_reason": "field_not_in_allowlist"})
                continue
            if fill_only and category != CATEGORY_FILL:
                filtered_out_writes.append({**full_prop, "filtered_reason": "fill_only_policy"})
                proposals.append({**base, "outcome": OUTCOME_NOOP, "reason": "filtered_by_fill_only_policy"})
                counts["noop"] += 1
                continue

            cell_writes.append(
                {
                    "range": cell.range,
                    "col_index_0": int(cell.col_index_0),
                    "before": cell.value,
                    "after": resolved,
                    "field": name,
                    "value_type": value_type,
                    "before_value_type": cell.raw_type or ("empty" if not cell.value else "unknown"),
                }
            )
            field_changes.append(
                {
                    "field": name,
                    "range": cell.range,
                    "before": cell.value,
                    "after": resolved,
                    "value_type": value_type,
                    "confidence": confidence,
                    "provenance": list(entry.get("provenance") or []),
                    "correction": bool(cell.value),
                    "category": category,
                    "placeholder": placeholder,
                }
            )
            proposals.append(full_prop)
            counts["write"] += 1
            counts["by_category"][category] += 1
            if placeholder:
                counts["placeholder_write"] += 1
            elif cell.value:
                counts["correction_write"] += 1
            else:
                counts["fill_write"] += 1
        if cell_writes:
            row_updates.append(
                {
                    "row_num": int(row["row_num"]),
                    "file_id": fid,
                    "drive_id_col_0": int(snapshot.drive_id_col),
                    "name": _text(record.get("name")),
                    "cell_writes": cell_writes,
                    "field_changes": field_changes,
                }
            )

    from .sheets_sync import _compute_preview_sha256

    scope: Dict[str, Any] = {
        "selected_file_ids": sorted({item["file_id"] for item in row_updates}),
        "fields": sorted(allowed_fields),
        "catalogue_only": False,
    }
    if fill_only:
        scope["fill_only"] = True
    digest = _compute_preview_sha256(snapshot.spreadsheet_id, row_updates, [], scope=scope)
    fingerprint = snapshot_fingerprint(snapshot)
    # The full ledger is always returned. A bounded plan never truncates or omits a proposal; the
    # over-limit case keeps every write row so the batch queue can cover it exactly once.
    ledger = {
        "write_rows": row_updates,
        "ledger": proposals,
        "full_ledger": full_ledger,
        "full_holds": full_holds,
        "full_counts": full_counts,
        "filtered_out_writes": filtered_out_writes,
        "allowed_fields": list(allowed_fields),
        "fill_only": bool(fill_only),
        "eligible_row_count": len(row_updates),
        "snapshot_fingerprint": fingerprint,
    }
    if len(row_updates) > int(max_row_updates):
        return {
            "version": SHEET_LIVE_VERSION,
            "status": "over_limit",
            "schema_valid": True,
            "spreadsheet_id": snapshot.spreadsheet_id,
            "proposed_row_updates": [],
            "header_writes": [],
            "preview_sha256": "",
            "approval_id": approval_id,
            "holds": holds,
            "proposals": proposals,
            "counts": counts,
            "detail": (
                f"{len(row_updates)} rows exceed the bounded limit of {max_row_updates}; "
                "prepare bounded batches from the full ledger"
            ),
            "batch_estimate": (
                (len(row_updates) + int(max_row_updates) - 1) // int(max_row_updates)
                if int(max_row_updates) > 0
                else 0
            ),
            **ledger,
            "snapshot": snapshot.to_dict(),
        }
    return {
        "version": SHEET_LIVE_VERSION,
        "status": "ok",
        "schema_valid": True,
        "spreadsheet_id": snapshot.spreadsheet_id,
        "proposed_row_updates": row_updates,
        "header_writes": [],
        "preview_sha256": digest,
        "approval_id": approval_id or f"v225-{digest[:16]}",
        "selected_file_ids": scope["selected_file_ids"],
        "pilot_fields": scope["fields"],
        "fill_only": bool(fill_only),
        "catalogue_only": False,
        "metadata_only": True,
        "max_row_updates": int(max_row_updates),
        "holds": holds,
        "proposals": proposals,
        "counts": counts,
        "rows_planned": len(row_updates),
        "cells_planned": sum(len(item["cell_writes"]) for item in row_updates),
        **ledger,
        "snapshot": snapshot.to_dict(),
        "note": (
            "The Sheets API is not transactional. The executor re-reads every target cell and fails "
            "closed if it changed after this plan was made."
        ),
    }


def execute_live_field_plan(
    config: Any,
    db: Any,
    controlled_sheets: Any,
    plan: Mapping[str, Any],
    *,
    confirm_sha256: str,
    backup_dir: Optional[Any] = None,
    max_row_updates: int = 25,
) -> Dict[str, Any]:
    """Execute an approved live plan through the existing production executor."""
    from .sheets_sync import execute_approved_tracks_writes

    return execute_approved_tracks_writes(
        config,
        db,
        controlled_sheets,
        dict(plan),
        confirm_sha256,
        backup_dir=backup_dir,
        max_row_updates=max_row_updates,
    )
