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

    def to_dict(self) -> Dict[str, Any]:
        return {
            "value": self.value,
            "state": self.state,
            "row_num": self.row_num,
            "col_index_0": self.col_index_0,
            "range": self.range,
            "detail": self.detail,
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

    protected_ranges, prot_ok, prot_err = _protected_ranges(reader, spreadsheet_id, tab)
    snapshot.protected_ranges = protected_ranges
    snapshot.protection_read_ok = prot_ok
    if not prot_ok:
        snapshot.errors.append(prot_err)
    drive_col = snapshot.drive_id_col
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
        formula_values = (
            list(formula_rows[offset] or [])
            if formula_rows is not None and offset < len(formula_rows)
            else []
        )
        cells: Dict[str, CellFact] = {}
        for name, slot in FIELD_COLUMNS.items():
            col = int(snapshot.columns.get(slot, slot))
            raw_value = _text(values[col]).strip() if col < len(values) else ""
            formula_value = (
                _text(formula_values[col]).strip() if col < len(formula_values) else ""
            )
            cell_range = f"{tab}!{_col_letter(col + 1)}{row_num}"
            if not snapshot.protection_read_ok:
                cells[name] = CellFact(
                    value=raw_value,
                    state=CELL_UNKNOWN,
                    row_num=row_num,
                    col_index_0=col,
                    range=cell_range,
                    detail=prot_err or "protected range metadata could not be read",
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
                )
                continue
            cells[name] = CellFact(
                value=raw_value,
                state=CELL_PRESENT if raw_value else CELL_CONFIRMED_EMPTY,
                row_num=row_num,
                col_index_0=col,
                range=cell_range,
                detail="" if raw_value else "a successful bounded read returned no value",
            )
        snapshot.rows[fid] = {"row_num": row_num, "cells": cells}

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
    approval_id: str = "",
    max_row_updates: int = 25,
) -> Dict[str, Any]:
    """Build the production write payload from a live snapshot and the authority contract.

    ``records`` are the loader records from :func:`musicvault.core.library_authority.load_authority_records`.
    """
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
            "holds": [{"reason": HOLD_SCHEMA if snapshot.status == "schema_invalid" else HOLD_READ_FAILED,
                       "detail": "; ".join(snapshot.errors)}],
            "counts": {"write": 0, "noop": 0, "hold": 1, "rows": 0},
            "snapshot": snapshot.to_dict(),
        }

    proposals: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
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
    floor = _LEVEL_RANK[WRITE_FLOOR]

    for record in records or []:
        fid = _text(record.get("file_id"))
        if not fid:
            continue
        counts["rows"] += 1
        authority = track_authority(record)
        if fid in snapshot.duplicates:
            holds.append(
                {
                    "file_id": fid,
                    "reason": HOLD_ROW_DUPLICATE,
                    "rows": snapshot.duplicates[fid],
                    "detail": "the exact file ID appears on more than one row",
                }
            )
            counts["hold"] += 1
            continue
        row = snapshot.rows.get(fid)
        if row is None:
            holds.append(
                {
                    "file_id": fid,
                    "reason": HOLD_ROW_MISSING,
                    "detail": "no Tracks row carries this exact file ID",
                }
            )
            counts["hold"] += 1
            continue
        cell_writes: List[Dict[str, Any]] = []
        field_changes: List[Dict[str, Any]] = []
        for name in fields:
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
                "proposed_value": resolved,
                "confidence": confidence,
                "provenance": list(entry.get("provenance") or []),
                "range": cell.range,
            }
            if cell.state == CELL_UNKNOWN:
                holds.append({**base, "reason": HOLD_CELL_UNKNOWN, "detail": cell.detail})
                counts["hold"] += 1
                continue
            if cell.state == CELL_FORMULA:
                holds.append({**base, "reason": HOLD_CELL_FORMULA, "detail": cell.detail})
                counts["hold"] += 1
                continue
            if cell.state == CELL_PROTECTED:
                holds.append({**base, "reason": HOLD_CELL_PROTECTED, "detail": cell.detail})
                counts["hold"] += 1
                continue
            auth_hold = _text(entry.get("hold_reason"))
            if auth_hold == "manual_lock":
                holds.append({**base, "reason": HOLD_MANUAL, "detail": "a manual lock owns this field"})
                counts["hold"] += 1
                continue
            if entry.get("conflicts") or auth_hold == "genuine_recording_conflict":
                holds.append({**base, "reason": HOLD_CONFLICT, "detail": "an unresolved conflict holds this field"})
                counts["hold"] += 1
                continue
            if auth_hold in (
                HOLD_PROVIDER_DISABLED,
                HOLD_PROVIDER_TERMS,
                HOLD_PROVIDER_RESTRICTED,
                HOLD_STALE_ACOUSTIC,
                HOLD_TEMPO_CONFLICT,
                HOLD_IDENTITY,
                HOLD_QUARANTINE,
                HOLD_AUTHORITY_UNREADABLE,
            ):
                holds.append({**base, "reason": auth_hold, "detail": f"held by shared authority policy: {auth_hold}"})
                counts["hold"] += 1
                continue
            if cell.value and is_placeholder_value(name, cell.value) and (
                not resolved or is_placeholder_value(name, resolved)
            ):
                # A placeholder with no real replacement stays visible as a hold, not as a no-op.
                holds.append(
                    {
                        **base,
                        "reason": HOLD_PLACEHOLDER_UNRESOLVED,
                        "detail": "no non-placeholder resolved value is available",
                    }
                )
                counts["hold"] += 1
                continue
            if not resolved:
                proposals.append({**base, "outcome": OUTCOME_NOOP, "reason": HOLD_NO_VALUE})
                counts["noop"] += 1
                continue
            if cell.value and values_agree(name, cell.value, resolved):
                proposals.append({**base, "outcome": OUTCOME_NOOP, "reason": "already_correct"})
                counts["noop"] += 1
                continue
            # The three exact field placeholders are unfinished metadata. They are a separate,
            # reviewable category. A placeholder is never a blanket permission to overwrite, and a
            # manual lock or conflict above still holds it.
            placeholder = bool(cell.value) and is_placeholder_value(name, cell.value)
            if placeholder and is_placeholder_value(name, resolved):
                holds.append(
                    {
                        **base,
                        "reason": HOLD_PLACEHOLDER_UNRESOLVED,
                        "detail": "the resolved value is also a placeholder",
                    }
                )
                counts["hold"] += 1
                continue
            category = (
                CATEGORY_PLACEHOLDER
                if placeholder
                else CATEGORY_CORRECTION
                if cell.value
                else CATEGORY_FILL
            )
            if _LEVEL_RANK.get(confidence, 0) < floor:
                holds.append({**base, "reason": HOLD_LOW_CONFIDENCE, "detail": f"confidence {confidence or 'unknown'}"})
                counts["hold"] += 1
                continue
            if not base["provenance"]:
                holds.append(
                    {
                        **base,
                        "reason": HOLD_PROVENANCE_EMPTY,
                        "detail": "no truthful structured provenance backs this proposed write",
                    }
                )
                counts["hold"] += 1
                continue
            if (
                cell.value
                and not placeholder
                and not _machine_owned(name, cell.value, resolved=resolved, durable=durable)
            ):
                holds.append(
                    {
                        **base,
                        "reason": HOLD_UNKNOWN_ORIGIN,
                        "detail": "the populated value is not demonstrably machine-written",
                    }
                )
                counts["hold"] += 1
                continue
            cell_writes.append(
                {
                    "range": cell.range,
                    "col_index_0": int(cell.col_index_0),
                    "before": cell.value,
                    "after": resolved,
                }
            )
            field_changes.append(
                {
                    "field": name,
                    "range": cell.range,
                    "before": cell.value,
                    "after": resolved,
                    "confidence": confidence,
                    "provenance": list(entry.get("provenance") or []),
                    "correction": bool(cell.value),
                    "category": category,
                    "placeholder": placeholder,
                }
            )
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_WRITE,
                    "reason": category,
                    "category": category,
                    "placeholder": placeholder,
                }
            )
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

    scope = {
        "selected_file_ids": sorted({item["file_id"] for item in row_updates}),
        "fields": sorted({str(name) for name in fields}),
        "catalogue_only": False,
    }
    digest = _compute_preview_sha256(snapshot.spreadsheet_id, row_updates, [], scope=scope)
    fingerprint = snapshot_fingerprint(snapshot)
    # The full ledger is always returned. A bounded plan never truncates or omits a proposal; the
    # over-limit case keeps every write row so the batch queue can cover it exactly once.
    ledger = {
        "write_rows": row_updates,
        "ledger": proposals,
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
