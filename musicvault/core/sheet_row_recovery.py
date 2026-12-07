"""v2.1.7 P0B: safe recovery of genuinely missing ``Tracks`` rows.

The Sheet is the human review surface, so a library record that exists in Drive but has no row is
invisible to the operator. This module adds a dedicated read-only preview and a separately approved
apply for exactly those records, across **both** configured populations (source and existing Vault).

Design rules:

1. **Read-only until explicitly approved.** :func:`build_row_recovery_plan` performs no writes and
   returns a digest-bound proposal. :func:`execute_row_recovery_plan` writes only when it receives
   the exact plan digest *and* an explicit ``--file-id`` approval for every planned item.
2. **Additive only.** A missing row is written after the last used row. No existing row is moved,
   rewritten, deduplicated or reordered, and no column/header/grid structural change is made here.
3. **Fail closed.** A stale Sheet, a changed header, a duplicate ID, an ambiguous membership or a
   grid that cannot hold the rows is a hold, never a partial guess. An unverifiable write outcome is
   reported as ``unknown_needs_reconcile`` and is never retried.
4. **One bounded write.** All approved rows go in a single ``values.update`` (``RAW``), preceded by
   the journal and followed by an exact read-back of every planned ID.
5. **No Drive access at all.** This module never constructs a Drive client.

Concurrent insertion cannot be made transactional: Google Sheets has no cross-writer lock and no
conditional insert. The plan therefore binds the complete Sheet state (IDs, duplicates, row counts,
header digest) and applies only if that state is unchanged; the resulting race is disclosed in the
plan and in the release notes rather than hidden.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import Config
from ..db import Database
from ..services.sheets import (
    _col_letter,
    resolve_row_payload_columns,
    validate_and_index_tracks_sheet,
)
from .manual_state import (
    REASON_PAIR_CONFLICT,
    REASON_ROW_DUPLICATE,
    snapshot_record,
)
from .validation import (
    LOCATION_BOTH,
    LOCATION_DESTINATION,
    LOCATION_SOURCE,
    _membership_map,
    classify_location,
)

SHEET_ROW_RECOVERY_VERSION = "v1"
SHEET_ROW_RECOVERY_MODE = "sheet_row_recovery_plan"
TRACKS_TAB = "Tracks"

# A reviewed recovery batch stays small; the hard cap is enforced even if a caller asks for more.
ROW_RECOVERY_DEFAULT_MAX_ITEMS = 25
ROW_RECOVERY_HARD_CAP_ITEMS = 50

SCOPE_CHOICES = ("source", "vault", "all")

# Reasons a requested ID is reported instead of planned. Every one of them is actionable.
HOLD_NOT_IN_INVENTORY = "not_in_inventory"
HOLD_QUARANTINED = "quarantined"
HOLD_CONTENT_STALE = "content_stale"
HOLD_AMBIGUOUS_LOCATION = "ambiguous_location"
HOLD_AMBIGUOUS_MEMBERSHIP = "ambiguous_membership"
HOLD_NO_AUTHORIZED_ROOT = "no_authorized_root_membership"
HOLD_OUT_OF_SCOPE = "out_of_scope"
HOLD_SHEET_DUPLICATE = "sheet_duplicate_id"
HOLD_INVALID_DRIVE_ID = "invalid_drive_id"
HOLD_IDENTITY_INCOMPLETE = "identity_incomplete"
HOLD_MANUAL_CONFLICT = "manual_conflict"
HOLD_BATCH_LIMIT = "batch_limit"
HOLD_GRID_LIMIT = "grid_limit_exceeded"

_TARGET_WIDTH_MIN = 15  # A..O carries Title, Artist and Drive ID in the canonical layout.
_DRIVE_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _safe_error(exc: BaseException, spreadsheet_id: str = "") -> str:
    """Bounded error text for a journal/report; the spreadsheet identifier is never echoed."""
    text = str(exc or "").strip().replace(spreadsheet_id, "<sheet>") if spreadsheet_id else str(exc or "").strip()
    return text[:400]


def _http_status(exc: BaseException) -> Optional[int]:
    for attr in ("status", "status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    resp = getattr(exc, "resp", None)
    value = getattr(resp, "status", None)
    return int(value) if isinstance(value, int) and 100 <= value <= 599 else None


def _cell_text(value: Any) -> str:
    return str(value if value is not None else "").strip()


# ---------------------------------------------------------------------------------------------
# Sheet reading (duck-typed across the read-only and controlled services)
# ---------------------------------------------------------------------------------------------

def _read_header(sheets: Any, spreadsheet_id: str, tab: str) -> List[str]:
    if hasattr(sheets, "read_values"):
        rows = sheets.read_values(spreadsheet_id, f"{tab}!1:1") or []
        return [str(v) for v in (rows[0] if rows else [])]
    rows = sheets.fetch_header_row(spreadsheet_id, f"{tab}!1:1") or []
    return [str(v) for v in rows]


def _read_rows(sheets: Any, spreadsheet_id: str, tab: str, last_col: str) -> List[List[Any]]:
    range_name = f"{tab}!A2:{last_col}"
    if hasattr(sheets, "read_values"):
        return [list(r) for r in (sheets.read_values(spreadsheet_id, range_name) or [])]
    return [list(r) for r in (sheets.fetch_master_rows(spreadsheet_id, range_name) or [])]


def _read_grid(sheets: Any, spreadsheet_id: str, tab: str) -> Dict[str, Any]:
    """Grid dimensions for the Tracks tab, or ``checked=False`` when they cannot be read."""
    out: Dict[str, Any] = {
        "checked": False,
        "row_count": 0,
        "column_count": 0,
        "sheet_id": None,
        "error": "",
    }
    meta: Optional[Dict[str, Any]] = None
    try:
        if hasattr(sheets, "get_spreadsheet_metadata"):
            meta = sheets.get_spreadsheet_metadata(spreadsheet_id)
        elif hasattr(sheets, "service"):
            meta = (
                sheets.service.spreadsheets()
                .get(
                    spreadsheetId=spreadsheet_id,
                    fields="sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))",
                )
                .execute(num_retries=3)
            )
    except Exception as exc:
        out["error"] = _safe_error(exc, spreadsheet_id)
        return out
    for entry in (meta or {}).get("sheets", []):
        props = (entry or {}).get("properties") or {}
        if str(props.get("title") or "") != tab:
            continue
        grid = props.get("gridProperties") or {}
        out.update(
            {
                "checked": True,
                "row_count": int(grid.get("rowCount") or 0),
                "column_count": int(grid.get("columnCount") or 0),
                "sheet_id": int(props["sheetId"]) if props.get("sheetId") is not None else None,
                "error": "",
            }
        )
        return out
    out["error"] = f"the '{tab}' tab was not present in the spreadsheet metadata"
    return out


def _read_sheet_state(sheets: Any, spreadsheet_id: str, tab: str = TRACKS_TAB) -> Dict[str, Any]:
    """Read headers + every data row and derive the digests a plan is bound to."""
    state: Dict[str, Any] = {
        "ok": False,
        "error": "",
        "detail": "",
        "headers": [],
        "header_digest": "",
        "state_digest": "",
        "data_row_count": 0,
        "last_data_row": 1,
        "unique_ids": {},
        "duplicate_ids": {},
        "missing_id_rows": [],
        "columns": {},
        "identity": {},
        "drive_id_column": 14,
        "grid": {"checked": False, "row_count": 0, "column_count": 0, "sheet_id": None, "error": ""},
        "rows": [],
    }
    try:
        headers = _read_header(sheets, spreadsheet_id, tab)
        last_col = _col_letter(max(27, len(headers)))
        rows = _read_rows(sheets, spreadsheet_id, tab, last_col)
    except Exception as exc:
        state["error"] = "sheet_read_failed"
        state["detail"] = _safe_error(exc, spreadsheet_id)
        return state
    index = validate_and_index_tracks_sheet(headers, rows)
    state["headers"] = [str(h or "") for h in headers]
    state["header_digest"] = _digest([str(h or "").strip() for h in headers])
    state["identity"] = resolve_row_payload_columns(state["headers"])
    state["grid"] = _read_grid(sheets, spreadsheet_id, tab)
    if not index.schema_valid:
        state["error"] = "sheet_schema_invalid"
        state["detail"] = str(index.schema_error or "the Tracks header layout is not recognised")
        state["data_row_count"] = len(rows)
        return state

    last_data_row = 1
    for offset, row in enumerate(rows):
        if any(_cell_text(cell) for cell in (row or [])):
            last_data_row = offset + 2
    unique_ids = {str(fid): int(row_num) for fid, (row_num, _vals) in index.unique_rows_by_id.items()}
    duplicates = {str(fid): [int(r) for r in nums] for fid, nums in index.duplicate_ids.items()}
    missing_id_rows = [int(r) for r in index.missing_id_rows]
    state.update(
        {
            "ok": True,
            "error": "",
            "detail": "",
            "data_row_count": len(rows),
            "last_data_row": last_data_row,
            "unique_ids": unique_ids,
            "duplicate_ids": duplicates,
            "missing_id_rows": missing_id_rows,
            "columns": {int(k): int(v) for k, v in (index.columns or {}).items()},
            "drive_id_column": int(index.drive_id_col),
            "rows": rows,
        }
    )
    state["state_digest"] = _digest(
        {
            "header_digest": state["header_digest"],
            "unique_ids": sorted(unique_ids),
            "duplicate_ids": duplicates,
            "missing_id_rows": missing_id_rows,
            "data_row_count": len(rows),
            "last_data_row": last_data_row,
        }
    )
    return state


# ---------------------------------------------------------------------------------------------
# Inventory (source ∪ Vault, exact IDs, no inference from folder names)
# ---------------------------------------------------------------------------------------------

def _authorized_memberships(entry: Dict[str, Any], config: Config) -> Tuple[List[Dict[str, Any]], bool]:
    """Memberships inside the two configured roots, plus an ambiguity flag."""
    roots = {str(config.source_folder_id or ""), str(config.vault_folder_id or "")} - {""}
    authorized = [m for m in (entry.get("memberships") or []) if str(m.get("root_id") or "") in roots]
    roles_seen: Dict[Tuple[str, str], int] = {}
    ambiguous = False
    for m in authorized:
        key = (str(m.get("role") or ""), str(m.get("root_id") or ""))
        roles_seen[key] = roles_seen.get(key, 0) + 1
        if m.get("ambiguous"):
            ambiguous = True
    if any(count > 1 for count in roles_seen.values()):
        ambiguous = True
    return authorized, ambiguous


def _collect_inventory(db: Database, config: Config, scope: str) -> Dict[str, Any]:
    """Every stored exact ID with its authorised membership, tagged by source/Vault scope."""
    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    with closing(db._get_connection()) as conn:
        memberships = _membership_map(conn)
    records: List[Dict[str, Any]] = []
    for fid, track in tracks.items():
        entry = memberships.get(fid) or []
        authorized, ambiguous = _authorized_memberships({"memberships": entry}, config)
        location, parent = classify_location(entry, config.source_folder_id, config.vault_folder_id)
        in_source = location in (LOCATION_SOURCE, LOCATION_BOTH)
        in_vault = location in (LOCATION_DESTINATION, LOCATION_BOTH)
        in_scope = (
            scope == "all"
            or (scope == "source" and in_source)
            or (scope == "vault" and in_vault)
        )
        path: List[str] = []
        if authorized:
            path = [str(p) for p in (authorized[0].get("path") or [])]
        source_path: List[str] = []
        source_members = [
            m
            for m in authorized
            if str(m.get("role") or "") == "source"
            and str(m.get("root_id") or "") == str(config.source_folder_id or "")
        ]
        if len(source_members) == 1:
            source_path = [str(p) for p in (source_members[0].get("path") or [])]
        records.append(
            {
                "file_id": str(fid),
                "track": track,
                "location": location,
                "in_source": bool(in_source),
                "in_vault": bool(in_vault),
                "in_scope": bool(in_scope),
                "current_parent_id": str(parent or ""),
                "current_path": path,
                "source_path": source_path,
                "authorized_memberships": len(authorized),
                "ambiguous": bool(ambiguous or not authorized),
            }
        )
    counts = {
        "tracks": len(records),
        "source": sum(1 for r in records if r["in_source"]),
        "vault": sum(1 for r in records if r["in_vault"]),
        "both": sum(1 for r in records if r["in_source"] and r["in_vault"]),
        "in_scope": sum(1 for r in records if r["in_scope"]),
    }
    return {"records": records, "counts": counts}


def _source_folder_value(record: Dict[str, Any], name: str) -> str:
    """The verified source folder path recorded for this exact ID, or blank.

    Only the stored source membership's own path is used, with the trailing file name dropped when it
    matches. A root-level file or a Vault-only row has no verified source folder, so the cell stays
    blank instead of being invented.
    """
    parts = [str(p) for p in (record.get("source_path") or [])]
    if parts and name and parts[-1].strip() == name.strip():
        parts = parts[:-1]
    return " / ".join(_cell_text(part) for part in parts if _cell_text(part))


def _payload_values(record: Dict[str, Any], name: str) -> Dict[str, str]:
    """Every value a recovered row may carry; unavailable values stay empty strings."""
    track = record["track"]
    return {
        "original_filename": _cell_text(name),
        "source_folder": _source_folder_value(record, name),
        "title": _cell_text(getattr(track.metadata, "title", "") or ""),
        "artist": _cell_text(getattr(track.metadata, "artist", "") or ""),
        # The inventory stores no Drive share URL; there is no established builder, so it stays blank.
        "drive_url": "",
        "drive_id": str(track.file_id),
    }


# ---------------------------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------------------------

def _hold(file_id: str, name: str, reason: str, detail: str = "") -> Dict[str, Any]:
    return {"file_id": str(file_id), "name": str(name or ""), "reason": str(reason), "detail": str(detail)}


def _row_positions(payload: Dict[str, Any]) -> Dict[str, int]:
    """The exact columns a recovered row writes, from the resolved explicit-header contract.

    Never defaulted to A/B/O: a column is written only when its own header says what it holds, so
    the live sheet's A (Original Filename) and B (Source Folder) can never receive a title or artist.
    """
    return {role: int(position) for role, position in (payload.get("positions") or {}).items()}


def _build_row_values(values: Dict[str, str], positions: Dict[str, int]) -> Tuple[List[str], int]:
    """One additive row: only the mapped cells, everything else left blank for the sheet's own cells."""
    width = max([_TARGET_WIDTH_MIN] + [int(position) + 1 for position in positions.values()])
    row = [""] * width
    for role, position in positions.items():
        row[int(position)] = str(values.get(role) or "")
    return row, width


def build_row_recovery_plan(
    config: Config,
    db: Database,
    sheets: Any,
    *,
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    max_items: Optional[int] = None,
    manual_snapshot: Optional[Dict[str, Any]] = None,
    spreadsheet_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only preview of the exact rows a recovery would add, with holds kept separate.

    ``sheets`` is the read-only Sheets service (or the controlled one for its read helpers). It is
    read, never written. ``scope`` selects source members, Vault members, or the deduplicated union.
    """
    scope = str(scope or "all").strip().lower()
    if scope not in SCOPE_CHOICES:
        raise ValueError(f"row recovery scope must be one of {SCOPE_CHOICES}, got '{scope}'")
    sheet_id = str(spreadsheet_id if spreadsheet_id is not None else getattr(config, "sheet_id", ""))
    if not sheet_id:
        raise ValueError("row recovery requires a configured sheet ID")
    limit = ROW_RECOVERY_DEFAULT_MAX_ITEMS if max_items is None else int(max_items)
    if limit < 1 or limit > ROW_RECOVERY_HARD_CAP_ITEMS:
        raise ValueError(
            f"row recovery max_items must be between 1 and {ROW_RECOVERY_HARD_CAP_ITEMS}"
        )
    requested = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if len(set(requested)) != len(requested):
        raise ValueError("row recovery received duplicate --file-id values")

    base: Dict[str, Any] = {
        "version": SHEET_ROW_RECOVERY_VERSION,
        "mode": SHEET_ROW_RECOVERY_MODE,
        "created_utc": _utc_iso(),
        "spreadsheet_id": sheet_id,
        "tab": TRACKS_TAB,
        "scope": scope,
        "max_items": limit,
        "requested_file_ids": requested,
        "move_authorized": False,
        "executable": False,
        "wrote": False,
    }

    state = _read_sheet_state(sheets, sheet_id)
    grid = state["grid"]
    base["sheet"] = {
        "ok": bool(state["ok"]),
        "error": state["error"],
        "detail": state["detail"],
        "data_rows": int(state["data_row_count"]),
        "last_data_row": int(state["last_data_row"]),
        "unique_ids": len(state["unique_ids"]),
        "duplicate_ids": len(state["duplicate_ids"]),
        "missing_id_rows": len(state["missing_id_rows"]),
        "header_digest": state["header_digest"],
        "state_digest": state["state_digest"],
        "grid_row_count": int(grid.get("row_count") or 0),
        "grid_column_count": int(grid.get("column_count") or 0),
        "grid_checked": bool(grid.get("checked")),
        "grid_error": str(grid.get("error") or ""),
    }
    if not state["ok"]:
        base.update(
            {
                "status": "refused",
                "refused_reason": state["error"] or "sheet_read_failed",
                "refused_detail": state["detail"],
                "items": [],
                "holds": [],
                "counts": {"items": 0, "holds": 0},
                "target_range": "",
                "expected_row_count": 0,
            }
        )
        base["plan_sha256"] = compute_row_recovery_sha256(base)
        return base

    sheet_identity = state.get("identity") or resolve_row_payload_columns(state.get("headers") or [])
    base["identity_columns"] = sheet_identity
    if not sheet_identity.get("ok"):
        # Never write into a column just because it is nonblank: an unrecognised, duplicate or
        # conflicting header is a refusal, and the diagnostics name the actual headers.
        base.update(
            {
                "status": "refused",
                "refused_reason": "sheet_identity_columns_missing",
                "refused_detail": (
                    str(sheet_identity.get("detail") or "")
                    or "the row-payload columns cannot be resolved from explicit headers"
                ),
                "items": [],
                "holds": [],
                "counts": {"items": 0, "holds": 0},
                "target_range": "",
                "expected_row_count": 0,
            }
        )
        base["plan_sha256"] = compute_row_recovery_sha256(base)
        return base

    inventory = _collect_inventory(db, config, scope)
    records = inventory["records"]
    by_id = {r["file_id"]: r for r in records}

    holds: List[Dict[str, Any]] = []
    candidates: List[Dict[str, Any]] = []
    if requested:
        ordered: List[Dict[str, Any]] = []
        for fid in requested:
            record = by_id.get(fid)
            if record is None:
                holds.append(
                    _hold(fid, "", HOLD_NOT_IN_INVENTORY, "the exact ID is not present in the stored inventory")
                )
                continue
            ordered.append(record)
    else:
        ordered = records
    for record in ordered:
        fid = record["file_id"]
        track = record["track"]
        name = _cell_text(getattr(track, "name", ""))
        if not record["in_scope"]:
            holds.append(
                _hold(fid, name, HOLD_OUT_OF_SCOPE, f"the exact ID is not a {scope} member of the library")
            )
            continue
        if record["location"] == "unmapped" or record["authorized_memberships"] == 0:
            holds.append(
                _hold(fid, name, HOLD_NO_AUTHORIZED_ROOT, "no membership inside the configured source or Vault root")
            )
            continue
        if record["ambiguous"]:
            holds.append(
                _hold(fid, name, HOLD_AMBIGUOUS_MEMBERSHIP, "duplicate or ambiguous root membership; reconcile first")
            )
            continue
        if bool(getattr(track, "quarantined", False)):
            holds.append(
                _hold(
                    fid,
                    name,
                    HOLD_QUARANTINED,
                    str(getattr(track, "quarantine_reason", "") or "the track is quarantined"),
                )
            )
            continue
        if bool(getattr(track, "content_stale", False)):
            holds.append(_hold(fid, name, HOLD_CONTENT_STALE, "the stored content version is stale"))
            continue
        if bool(getattr(track, "location_ambiguous", False)):
            holds.append(_hold(fid, name, HOLD_AMBIGUOUS_LOCATION, "the stored location is marked ambiguous"))
            continue
        if fid in state["duplicate_ids"]:
            holds.append(
                _hold(
                    fid,
                    name,
                    HOLD_SHEET_DUPLICATE,
                    "the Sheet already carries this exact ID on rows "
                    + ", ".join(str(r) for r in state["duplicate_ids"][fid])
                    + "; duplicates are never deduplicated or extended by this operation",
                )
            )
            continue
        if fid in state["unique_ids"]:
            # Already present: nothing to recover. This is reported as a no-op, not as a hold.
            continue
        if not _DRIVE_ID_TOKEN_RE.fullmatch(fid):
            holds.append(_hold(fid, name, HOLD_INVALID_DRIVE_ID, "the stored file ID is not a valid Drive ID"))
            continue
        values = _payload_values(record, name)
        payload_layout = str(sheet_identity.get("layout") or "")
        if payload_layout == "original_filename":
            identity_ready = bool(values["original_filename"])
            identity_detail = (
                "the original filename is unavailable; this layout identifies a row by it"
            )
        else:
            identity_ready = bool(values["title"] and values["artist"])
            identity_detail = (
                "the stored title/artist is incomplete; resolve identity before adding a Sheet row"
            )
        if not identity_ready:
            holds.append(_hold(fid, name, HOLD_IDENTITY_INCOMPLETE, identity_detail))
            continue
        if manual_snapshot is not None:
            manual = snapshot_record(manual_snapshot, fid) or {}
            if str(manual.get("reason") or "") in (REASON_ROW_DUPLICATE, REASON_PAIR_CONFLICT):
                holds.append(
                    _hold(
                        fid,
                        name,
                        HOLD_MANUAL_CONFLICT,
                        f"manual state reports {manual.get('reason')}: {manual.get('detail') or ''}".strip(),
                    )
                )
                continue
        candidates.append(
            {
                "record": record,
                "identity": values,
                "current_parent_id": record["current_parent_id"],
                "current_path": record["current_path"],
                "location": record["location"],
            }
        )

    positions = _row_positions(sheet_identity)
    width = max([_TARGET_WIDTH_MIN] + [position + 1 for position in positions.values()])
    items: List[Dict[str, Any]] = []
    next_row = int(state["last_data_row"]) + 1
    grid_rows = int(grid.get("row_count") or 0)
    for candidate in sorted(
        candidates,
        key=lambda c: (
            c["identity"]["artist"].casefold(),
            c["identity"]["title"].casefold(),
            c["record"]["file_id"],
        ),
    ):
        record = candidate["record"]
        fid = record["file_id"]
        name = _cell_text(getattr(record["track"], "name", ""))
        if len(items) >= limit:
            holds.append(
                _hold(
                    fid,
                    name,
                    HOLD_BATCH_LIMIT,
                    f"the reviewed batch is capped at {limit} rows; re-preview after this batch",
                )
            )
            continue
        if grid_rows and next_row > grid_rows:
            holds.append(
                _hold(
                    fid,
                    name,
                    HOLD_GRID_LIMIT,
                    f"the Tracks grid ends at row {grid_rows}; expand the grid in a separate approved step",
                )
            )
            continue
        row_values, _width = _build_row_values(candidate["identity"], positions)
        items.append(
            {
                "file_id": fid,
                "name": name,
                "original_filename": candidate["identity"]["original_filename"],
                "source_folder": candidate["identity"]["source_folder"],
                "title": candidate["identity"]["title"],
                "artist": candidate["identity"]["artist"],
                "scope_membership": candidate["location"],
                "current_parent_id": candidate["current_parent_id"],
                "current_path": candidate["current_path"],
                "target_row": int(next_row),
                "target_range": f"'{TRACKS_TAB}'!A{next_row}:{_col_letter(width)}{next_row}",
                "row_values": row_values,
                "columns": dict(positions),
                "provenance": {
                    "original_filename": "inventory:track.name (Drive file name, extension preserved)",
                    "source_folder": "inventory:root_membership(source).path",
                    "title": "inventory:track.metadata.title" if "title" in positions else "not written (no Title header)",
                    "artist": "inventory:track.metadata.artist" if "artist" in positions else "not written (no Artist header)",
                    "drive_url": "blank (no established URL builder in the inventory)",
                    "drive_id": "inventory:track.file_id",
                    "metadata_deferred": "genre/BPM/key are not asserted by row recovery; suggestion sync owns them",
                },
                "manual_authority_preserved": True,
            }
        )
        next_row += 1

    expected_rows = len(items)
    target_range = (
        f"'{TRACKS_TAB}'!A{items[0]['target_row']}:{_col_letter(width)}{items[-1]['target_row']}"
        if items
        else ""
    )
    base.update(
        {
            "status": "preview" if items else "noop",
            "items": items,
            "holds": holds,
            "counts": {
                "inventory": inventory["counts"],
                "requested": len(requested),
                "already_present": len(
                    [r for r in ordered if r["in_scope"] and r["file_id"] in state["unique_ids"]]
                ),
                "items": expected_rows,
                "holds": len(holds),
                "holds_by_reason": {
                    reason: sum(1 for h in holds if h["reason"] == reason)
                    for reason in sorted({h["reason"] for h in holds})
                },
            },
            "target_range": target_range,
            "expected_row_count": expected_rows,
            "sheet_rows_after": int(state["last_data_row"]) + expected_rows,
            "preconditions": {
                "spreadsheet_id": sheet_id,
                "tab": TRACKS_TAB,
                "scope": scope,
                "header_digest": state["header_digest"],
                "state_digest": state["state_digest"],
                "sheet_data_rows": int(state["data_row_count"]),
                "last_data_row": int(state["last_data_row"]),
                "grid_row_count": grid_rows,
                "grid_checked": bool(grid.get("checked")),
                "manual_digest": str((manual_snapshot or {}).get("digest") or ""),
            },
            "safety": {
                "additive_only": True,
                "existing_rows_modified": False,
                "duplicates_deduplicated": False,
                "header_or_grid_structure_changed": False,
                "drive_operations": False,
                "conditional_insert": False,
                "requires": (
                    "the exact plan digest, an explicit --file-id approval for every item, "
                    "DRY_RUN=false and a journal path"
                ),
            },
            "limitations": [
                "The preview is not an authorization: move_authorized and executable are always false.",
                "Google Sheets has no cross-writer lock or conditional insert; apply requires no concurrent editing.",
                "A state change between preview and apply fails closed instead of writing into shifted rows.",
                "Recovered rows carry identity only; genre/BPM/key arrive through the suggestion sync.",
                "Dropdown validation coverage for the new rows is reported, never installed here.",
                "No rollback is executed by this module: the journal records the exact appended range for review.",
            ],
        }
    )
    base["plan_sha256"] = compute_row_recovery_sha256(base)
    return base


def _canonical_item(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "file_id": str(item.get("file_id") or ""),
        "target_row": int(item.get("target_row") or 0),
        "row_values": [str(v) for v in (item.get("row_values") or [])],
    }


def compute_row_recovery_sha256(plan: Dict[str, Any]) -> str:
    """Digest of exactly what a human approves: IDs, payloads, Sheet identity and preconditions."""
    preconditions = plan.get("preconditions") or {}
    payload = {
        "version": str(plan.get("version") or ""),
        "mode": str(plan.get("mode") or ""),
        "spreadsheet_id": str(plan.get("spreadsheet_id") or ""),
        "tab": str(plan.get("tab") or ""),
        "scope": str(plan.get("scope") or ""),
        "max_items": int(plan.get("max_items") or 0),
        "header_digest": str(preconditions.get("header_digest") or ""),
        "state_digest": str(preconditions.get("state_digest") or ""),
        "manual_digest": str(preconditions.get("manual_digest") or ""),
        "items": [_canonical_item(item) for item in (plan.get("items") or [])],
    }
    return _digest(payload)


# ---------------------------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------------------------

def _write_journal(
    db: Database,
    manifest_id: str,
    journal: Dict[str, Any],
    journal_path: Optional[Path],
) -> None:
    db.save_rollback_manifest(manifest_id, str(journal.get("status") or "planned"), journal)
    if journal_path is not None:
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(json.dumps(journal, indent=2, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(journal_path, 0o600)
        except OSError:
            pass


def _validation_coverage(
    sheets: Any,
    spreadsheet_id: str,
    headers: Sequence[str],
    first_row: int,
    last_row: int,
) -> Dict[str, Any]:
    """Best-effort: do the newly appended rows sit inside the owned dropdown ranges?"""
    from .sheet_setup import USER_GENRE_HEADER, USER_SUBGENRE_HEADER, _norm

    out: Dict[str, Any] = {"checked": False, "covered": None, "columns": {}, "detail": ""}
    if not hasattr(sheets, "read_data_validation_span"):
        out["detail"] = "the service cannot read validation rules; coverage is unknown"
        return out
    positions: Dict[str, int] = {}
    for name in (USER_GENRE_HEADER, USER_SUBGENRE_HEADER):
        found = [i for i, label in enumerate(headers) if _norm(label) == _norm(name)]
        if found:
            positions[name] = int(found[0])
    if len(positions) != 2:
        out["checked"] = True
        out["covered"] = False
        out["detail"] = "one or both owned dropdown headers are absent; run sheet-setup before relying on them"
        return out
    covered = True
    details: List[str] = []
    for name, column in positions.items():
        letter = _col_letter(column + 1)
        try:
            span = sheets.read_data_validation_span(
                spreadsheet_id, TRACKS_TAB, f"'{TRACKS_TAB}'!{letter}{first_row}:{letter}{last_row}"
            )
        except Exception as exc:
            out["detail"] = f"validation read failed: {_safe_error(exc, spreadsheet_id)}"
            return out
        missing = [row for row in (span.get("rows") or []) if not row.get("rule")]
        out["columns"][name] = {"column": letter, "rows_without_rule": len(missing)}
        if missing:
            covered = False
            details.append(f"{name}: {len(missing)} appended row(s) carry no rule")
    out["checked"] = True
    out["covered"] = covered
    out["detail"] = "; ".join(details)
    return out


def execute_row_recovery_plan(
    config: Config,
    db: Database,
    sheets: Any,
    plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    approve_file_ids: Sequence[str],
    journal_path: Optional[str] = None,
    manual_snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Append exactly the approved missing rows, after re-reading everything that authorised them.

    Contract violations (wrong mode, wrong digest, incomplete approval, DRY_RUN still enabled, no
    journal) raise ``RuntimeError`` and write nothing. Operational outcomes (stale Sheet, a ID that
    appeared meanwhile, a rejected or unreconcilable write) return a status dict and change nothing
    beyond the journal.
    """
    if not isinstance(plan, dict):
        raise RuntimeError("Refusing row recovery: plan must be a parsed JSON object.")
    if str(plan.get("mode") or "") != SHEET_ROW_RECOVERY_MODE:
        raise RuntimeError("Refusing row recovery: plan mode is not a sheet_row_recovery_plan.")
    if str(plan.get("version") or "") != SHEET_ROW_RECOVERY_VERSION:
        raise RuntimeError("Refusing row recovery: unsupported plan version.")
    if plan.get("executable") is not False or plan.get("move_authorized") is not False:
        raise RuntimeError("Refusing row recovery: a plan must carry executable=False and move_authorized=False.")
    sheet_id = str(getattr(config, "sheet_id", "") or "")
    if str(plan.get("spreadsheet_id") or "") != sheet_id:
        raise RuntimeError("Refusing row recovery: the plan's spreadsheet does not match the configured SHEET_ID.")
    if str(plan.get("tab") or "") != TRACKS_TAB:
        raise RuntimeError("Refusing row recovery: the plan targets a tab other than Tracks.")
    if bool(getattr(config, "dry_run", True)):
        raise RuntimeError("Refusing row recovery: DRY_RUN is enabled; a live append needs DRY_RUN=false.")
    if not journal_path:
        raise RuntimeError("Refusing row recovery: supply a journal path; an unauditable append is not allowed.")
    if not hasattr(sheets, "write_values_raw"):
        raise RuntimeError(
            "Refusing row recovery: writes require the controlled Sheets service (write_values_raw)."
        )

    items = list(plan.get("items") or [])
    if not items:
        raise RuntimeError("Refusing row recovery: plan has no rows to append.")
    if len(items) > ROW_RECOVERY_HARD_CAP_ITEMS:
        raise RuntimeError(
            f"Refusing row recovery: plan has {len(items)} rows, the hard cap is {ROW_RECOVERY_HARD_CAP_ITEMS}."
        )
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing row recovery: plan contains duplicate file IDs.")
    approved = {str(f).strip() for f in (approve_file_ids or []) if str(f).strip()}
    item_ids = {str(i.get("file_id")) for i in items}
    if approved != item_ids:
        raise RuntimeError(
            "Refusing row recovery: approvals must name exactly the planned IDs "
            f"(missing={sorted(item_ids - approved)}, unknown={sorted(approved - item_ids)})."
        )
    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_row_recovery_sha256(plan) != expected:
        raise RuntimeError("Refusing row recovery: --confirm-sha256 does not match the approved plan digest.")

    created = str(plan.get("created_utc") or "")
    manifest_id = f"sheet_row_recovery_{expected[:12]}"
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": "sheet_row_recovery",
        "mode": SHEET_ROW_RECOVERY_MODE,
        "version": SHEET_ROW_RECOVERY_VERSION,
        "plan_sha256": expected,
        "spreadsheet_id": sheet_id,
        "tab": TRACKS_TAB,
        "scope": str(plan.get("scope") or ""),
        "plan_created_utc": created,
        "created_utc": _utc_iso(),
        "updated_utc": _utc_iso(),
        "status": "planned",
        "target_range": str(plan.get("target_range") or ""),
        "items": {
            str(i["file_id"]): {
                "file_id": str(i["file_id"]),
                "name": str(i.get("name") or ""),
                "target_row": int(i.get("target_row") or 0),
                "row_values": [str(v) for v in (i.get("row_values") or [])],
                "state": "planned",
                "detail": "",
            }
            for i in items
        },
        "validation_coverage": {},
        "wrote": False,
    }
    journal_file = Path(journal_path)
    _write_journal(db, manifest_id, journal, journal_file)

    def _finish(
        status: str,
        counts: Optional[Dict[str, Any]] = None,
        *,
        verification: Optional[Dict[str, Any]] = None,
        detail: str = "",
    ) -> Dict[str, Any]:
        journal["status"] = status
        journal["updated_utc"] = _utc_iso()
        if counts is not None:
            journal["counts"] = counts
        if verification is not None:
            journal["verification"] = verification
        if detail:
            journal["detail"] = detail
        _write_journal(db, manifest_id, journal, journal_file)
        return {
            "manifest_id": manifest_id,
            "status": status,
            "plan_sha256": expected,
            "scope": journal["scope"],
            "counts": counts or {},
            "verification": verification or {},
            "validation_coverage": journal.get("validation_coverage") or {},
            "journal": str(journal_file),
            "wrote": bool(journal.get("wrote")),
            "detail": detail,
            "rows": list(journal["items"].values()),
        }

    # --- Precondition: the Sheet must still be the one that was previewed. -------------------
    fresh = _read_sheet_state(sheets, sheet_id)
    if not fresh["ok"]:
        for row in journal["items"].values():
            row.update(state="failed", detail="the Sheet could not be re-read before applying")
        return _finish(
            "failed",
            {"approved": len(items), "appended": 0, "held_recheck": 0, "stale": len(items)},
            detail=f"pre-apply read failed: {fresh['detail']}",
        )
    preconditions = plan.get("preconditions") or {}
    if fresh["header_digest"] != str(preconditions.get("header_digest") or ""):
        for row in journal["items"].values():
            row.update(state="stale_plan", detail="the Tracks header changed")
        return _finish(
            "stale_plan",
            {"approved": len(items), "appended": 0, "held_recheck": 0, "stale": len(items)},
            detail="the Tracks header changed since the preview; re-preview and re-approve",
        )

    # An ID that appeared since the preview is held, never appended a second time.
    already_present = sorted(fid for fid in item_ids if fid in fresh["unique_ids"])
    if already_present:
        for fid in already_present:
            journal["items"][fid].update(
                state="held_recheck",
                detail="this exact ID is already on the Tracks sheet; it was not appended again",
            )
    remaining = [i for i in items if str(i.get("file_id")) not in set(already_present)]
    if not remaining:
        counts = {
            "approved": len(items),
            "appended": 0,
            "held_recheck": len(already_present),
            "stale": 0,
            "failed": 0,
        }
        return _finish("noop_already_present", counts, detail="every approved ID is already present")

    if fresh["state_digest"] != str(preconditions.get("state_digest") or ""):
        for row in journal["items"].values():
            if row["state"] == "planned":
                row.update(state="stale_plan", detail="the Tracks sheet changed since the preview")
        return _finish(
            "stale_plan",
            {"approved": len(items), "appended": 0, "held_recheck": len(already_present), "stale": len(remaining)},
            detail="the Tracks sheet changed since the preview; re-preview and re-approve",
        )

    # Target rows must be exactly the ones previewed (the state digest makes this tautological,
    # but a recomputation keeps a hand-edited plan from silently shifting rows).
    expected_first = int(fresh["last_data_row"]) + 1
    expected_rows = list(range(expected_first, expected_first + len(remaining)))
    if [int(i.get("target_row") or 0) for i in remaining] != expected_rows:
        for fid in [str(i["file_id"]) for i in remaining]:
            journal["items"][fid].update(state="stale_plan", detail="the planned target rows no longer match the Sheet")
        return _finish(
            "stale_plan",
            {"approved": len(items), "appended": 0, "held_recheck": len(already_present), "stale": len(remaining)},
            detail="the planned target rows no longer match the Sheet; re-preview and re-approve",
        )

    grid = fresh["grid"]
    grid_rows = int(grid.get("row_count") or 0)
    if not grid.get("checked"):
        for fid in [str(i["file_id"]) for i in remaining]:
            journal["items"][fid].update(state="held_recheck", detail="the Tracks grid dimensions could not be read")
        return _finish(
            "held_recheck",
            {"approved": len(items), "appended": 0, "held_recheck": len(already_present) + len(remaining), "stale": 0},
            detail="the grid dimensions are unknown; an append cannot be proven to fit",
        )
    if grid_rows and expected_rows[-1] > grid_rows:
        for fid in [str(i["file_id"]) for i in remaining]:
            journal["items"][fid].update(
                state="held_recheck",
                detail=f"the Tracks grid ends at row {grid_rows}; expand the grid first",
            )
        return _finish(
            "held_recheck",
            {"approved": len(items), "appended": 0, "held_recheck": len(remaining), "stale": 0},
            detail="the approved rows do not fit the current grid; expand the grid in a separate approved step",
        )

    # Manual authority: only a changed *classification* invalidates the plan; a durable lock is
    # reported, never cleared, and a row that is merely missing is the reason this operation exists.
    planned_manual = str(preconditions.get("manual_digest") or "")
    if planned_manual:
        from .manual_state import build_manual_snapshot

        snapshot = manual_snapshot
        if snapshot is None:
            snapshot = build_manual_snapshot(
                db,
                sheets=sheets,
                spreadsheet_id=sheet_id,
                file_ids=[str(i["file_id"]) for i in remaining],
            )
        current = str((snapshot or {}).get("digest") or "")
        if current != planned_manual:
            for fid in [str(i["file_id"]) for i in remaining]:
                journal["items"][fid].update(
                    state="stale_plan",
                    detail="manual classification changed since the preview",
                )
            return _finish(
                "stale_plan",
                {"approved": len(items), "appended": 0, "held_recheck": len(already_present), "stale": len(remaining)},
                detail="manual state changed since the preview; re-preview and re-approve",
            )

    def _values_match(expected_values: Sequence[str], observed: Sequence[Any]) -> bool:
        for index, wanted in enumerate(expected_values):
            got = _cell_text(observed[index]) if index < len(observed) else ""
            if _cell_text(wanted) != got:
                return False
        return True

    # --- The single bounded write. -----------------------------------------------------------
    block = [[str(v) for v in (item.get("row_values") or [])] for item in remaining]
    first_row = expected_rows[0]
    last_row = expected_rows[-1]
    width = max(len(row) for row in block)
    range_name = f"'{TRACKS_TAB}'!A{first_row}:{_col_letter(width)}{last_row}"
    # ``write_values_raw`` retries transport failures (num_retries=3); the controlled service also
    # offers a strictly one-attempt write, which is what this executor's journal promises. Prefer
    # it when present so "one attempt, never retried" is a fact rather than an assumption.
    write_transport = (
        "single_attempt" if hasattr(sheets, "write_values_raw_once") else "service_default"
    )
    journal["status"] = "in_progress"
    journal["intended_range"] = range_name
    journal["intended_rows"] = len(block)
    journal["write_transport"] = write_transport
    for item in remaining:
        journal["items"][str(item["file_id"])]["state"] = "in_progress"
    journal["updated_utc"] = _utc_iso()
    _write_journal(db, manifest_id, journal, journal_file)

    write_error: Optional[BaseException] = None
    try:
        if write_transport == "single_attempt":
            sheets.write_values_raw_once(sheet_id, range_name, block)
        else:
            sheets.write_values_raw(sheet_id, range_name, block)
        journal["wrote"] = True
    except Exception as exc:  # one attempt only: classify, never blindly retry
        write_error = exc

    # --- Read-back: every planned ID exactly once, at its planned row, with its values. ------
    after = _read_sheet_state(sheets, sheet_id)
    if not after["ok"]:
        for item in remaining:
            journal["items"][str(item["file_id"])].update(
                state="unknown_needs_reconcile",
                detail="the write could not be verified because the Sheet re-read failed",
            )
        counts = {
            "approved": len(items),
            "appended": 0,
            "held_recheck": len(already_present),
            "stale": 0,
            "failed": 0,
            "unknown": len(remaining),
        }
        return _finish(
            "unknown_needs_reconcile",
            counts,
            detail="the append outcome is unknown; inspect the Sheet before re-previewing",
        )

    verified_rows: Dict[str, int] = {}
    mismatched: List[Dict[str, Any]] = []
    duplicates_now: Dict[str, List[int]] = {}
    for item in remaining:
        fid = str(item["file_id"])
        rows_for_id = [
            int(offset) + 2
            for offset, raw in enumerate(after["rows"])
            if len(raw) > int(fresh["drive_id_column"])
            and _cell_text(raw[int(fresh["drive_id_column"])]) == fid
        ]
        if len(rows_for_id) > 1:
            duplicates_now[fid] = rows_for_id
            journal["items"][fid].update(
                state="conflict",
                detail=f"the exact ID now appears on rows {rows_for_id}; investigate before any further action",
            )
            continue
        if not rows_for_id:
            journal["items"][fid].update(
                state="unknown_needs_reconcile",
                detail="the exact ID is not on the Sheet after the write",
            )
            continue
        row_num = rows_for_id[0]
        observed = after["rows"][row_num - 2] if 0 <= row_num - 2 < len(after["rows"]) else []
        if row_num != int(item.get("target_row") or 0) or not _values_match(item.get("row_values") or [], observed):
            mismatched.append({"file_id": fid, "row": row_num, "expected_row": item.get("target_row")})
            journal["items"][fid].update(
                state="readback_mismatch",
                detail=f"the row is at {row_num} and its values differ from the approved payload",
            )
            continue
        verified_rows[fid] = row_num
        journal["items"][fid].update(state="appended", detail=f"verified at row {row_num}")

    # Prior content must be untouched: every previously indexed ID still present, same count.
    missing_prior = [
        fid
        for fid in (fresh["unique_ids"].keys())
        if fid not in after["unique_ids"] and fid not in set(already_present)
    ]
    prior_duplicates = {
        fid: rows for fid, rows in after["duplicate_ids"].items() if fid in fresh["unique_ids"]
    }

    verification = {
        "status": "verified" if verified_rows and not mismatched and not duplicates_now and not write_error else (
            "verified_partial" if verified_rows else "unverified"
        ),
        "expected_rows": len(remaining),
        "verified_rows": len(verified_rows),
        "verified": dict(sorted(verified_rows.items())),
        "mismatched": mismatched,
        "duplicate_after_write": duplicates_now,
        "prior_rows_missing": missing_prior,
        "prior_duplicates_preserved": bool(prior_duplicates),
        "target_range": range_name,
        "sheet_data_rows_before": int(fresh["data_row_count"]),
        "sheet_data_rows_after": int(after["data_row_count"]),
        "header_unchanged": after["header_digest"] == fresh["header_digest"],
        "write_error": _safe_error(write_error, sheet_id) if write_error else "",
        "write_requests": 1,
        "retried": False,
        "write_transport": write_transport,
        "prior_ids_checked": len(fresh["unique_ids"]),
    }
    journal["validation_coverage"] = _validation_coverage(
        sheets, sheet_id, after["headers"], expected_rows[0], expected_rows[-1]
    )

    counts = {
        "approved": len(items),
        "appended": len(verified_rows),
        "held_recheck": len(already_present),
        "stale": 0,
        "failed": 0,
        "mismatch": len(mismatched),
        "conflict": len(duplicates_now),
        "unknown": sum(
            1 for r in journal["items"].values() if r["state"] == "unknown_needs_reconcile"
        ),
    }
    if write_error is not None and not verified_rows:
        status = "failed" if _http_status(write_error) is not None else "unknown_needs_reconcile"
        for item in remaining:
            fid = str(item["file_id"])
            if journal["items"][fid]["state"] in ("in_progress", "unknown_needs_reconcile"):
                journal["items"][fid].update(
                    state="failed" if status == "failed" else "unknown_needs_reconcile",
                    detail=f"the append was rejected or failed and was not retried: {_safe_error(write_error, sheet_id)}",
                )
    elif mismatched or duplicates_now or missing_prior:
        status = "partial"
    elif len(verified_rows) == len(remaining) and not already_present:
        status = "applied"
    elif verified_rows:
        status = "partial"
    else:
        status = "unknown_needs_reconcile"
    return _finish(status, counts, verification=verification)
