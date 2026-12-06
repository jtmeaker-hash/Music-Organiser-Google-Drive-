"""Preview-first machine suggestion sync for the Tracks review columns.

The module owns exactly six *machine* columns: ``Suggested Genre``, ``Genre Source``,
``Genre Sync State``, ``Suggested Subgenre``, ``Subgenre Source`` and ``Subgenre Sync State``.
It never writes ``User Genre`` / ``User Subgenre`` or any legacy cell, never clears a user value and
never rewrites a formula.

A suggestion is only ever a *trusted* parent (``accepted_parent`` with
``accepted_parent_trusted``). A provisional, artist-derived or unresolved value remains a hint in the
row detail; it is not promoted into a Sheet cell. Existing machine suggestions are preserved and
marked ``held`` when current evidence no longer supports them, so a temporary evidence outage cannot
silently blank a reviewer's screen.

Apply is bounded (at most 25 rows), requires the exact preview digest, an explicit write switch, a
non-dry-run deployment and a journal path, re-reads every target cell before writing (a changed cell
is a stale preview, a formula is a hold), and verifies the written cells afterwards. There is no
automatic retry: an unknown transport outcome is reported, never replayed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .subgenre_sync import a1_column_letter
from .validation import plan_validation

SUGGESTION_SYNC_VERSION = "v2.1.6"
SUGGESTION_SYNC_APPLY_ENABLED = "SUGGESTION_SYNC_APPLY_ENABLED"
MAX_ROW_UPDATES = 25

GENRE_HEADER = "Suggested Genre"
GENRE_SOURCE_HEADER = "Genre Source"
GENRE_STATE_HEADER = "Genre Sync State"
SUB_HEADER = "Suggested Subgenre"
SUB_SOURCE_HEADER = "Subgenre Source"
SUB_STATE_HEADER = "Subgenre Sync State"

SUGGESTION_HEADERS: Tuple[str, ...] = (
    GENRE_HEADER,
    GENRE_SOURCE_HEADER,
    GENRE_STATE_HEADER,
    SUB_HEADER,
    SUB_SOURCE_HEADER,
    SUB_STATE_HEADER,
)

# User-owned columns are deliberately listed so the preview can prove they are untouched.
USER_HEADERS: Tuple[str, ...] = ("User Genre", "User Subgenre")

# Machine states. A blank suggestion is never reported as a value.
STATE_SUGGESTED = "suggested"
STATE_CONFIRMED = "confirmed"
STATE_CONFLICT = "conflict"
STATE_UNAVAILABLE = "unavailable"
STATE_PENDING = "pending"
STATE_HELD = "held"
STATES = frozenset(
    {STATE_SUGGESTED, STATE_CONFIRMED, STATE_CONFLICT, STATE_UNAVAILABLE, STATE_PENDING, STATE_HELD}
)


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _cell_str(value: Any) -> str:
    return "" if value is None else str(value).strip()


def resolve_suggestion_columns(headers: Sequence[Any]) -> Dict[str, Any]:
    """Locate the six machine columns by exact header text (never by assumed position)."""
    normalized = [_norm(h) for h in headers]
    found: Dict[str, int] = {}
    duplicates: Dict[str, List[int]] = {}
    for name in SUGGESTION_HEADERS:
        matches = [i for i, label in enumerate(normalized) if label == _norm(name)]
        if matches:
            found[name] = matches[0]
        if len(matches) > 1:
            duplicates[name] = matches
    user_columns = {
        name: [i for i, label in enumerate(normalized) if label == _norm(name)][:1]
        for name in USER_HEADERS
    }
    return {
        "headers": [str(h or "") for h in headers],
        "columns": found,
        "duplicate_headers": duplicates,
        "missing_headers": [name for name in SUGGESTION_HEADERS if name not in found],
        "user_columns": {name: (idx[0] if idx else None) for name, idx in user_columns.items()},
    }


def _user_locks(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, str]]:
    """Read persisted USER/HIGH locks. A lock is user intent, not a machine suggestion."""
    ids = [str(f) for f in file_ids]
    if not ids:
        return {}
    locks: Dict[str, Dict[str, str]] = {}
    placeholders = ",".join("?" for _ in ids)
    try:
        with db._get_connection() as conn:
            rows = conn.execute(
                "SELECT file_id, field_name, value, state FROM field_decisions "
                f"WHERE file_id IN ({placeholders}) AND field_name IN ('genre','subgenre')",
                ids,
            ).fetchall()
    except sqlite3.Error:
        # Pre-schema databases have no field_decisions table; that is "no user lock", not an error.
        return {}
    for row in rows:
        if str(row["state"] or "").upper() not in ("USER_LOCKED", "HIGH_LOCKED", "VERIFIED"):
            continue
        value = str(row["value"] or "").strip()
        if value:
            locks.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = value
    return locks


def _used_families(record: Dict[str, Any], *, subgenre: str = "") -> List[str]:
    families = set()
    for entry in record.get("evidence_used") or []:
        if not isinstance(entry, dict):
            continue
        family = str(entry.get("source_family") or "")
        if not family:
            continue
        if subgenre:
            if str(entry.get("contributed_subgenre") or "") != subgenre:
                continue
        elif not entry.get("contributed_parent"):
            continue
        families.add(family)
    return sorted(families)


def _hint_parent(record: Dict[str, Any]) -> str:
    hints = record.get("parent_hints") or {}
    primary = (hints.get("primary_suggestion") or {}) if isinstance(hints, dict) else {}
    parent = str((primary or {}).get("parent") or "")
    if parent:
        return canonical_genre(parent)
    for hint in record.get("non_promotion_hints") or []:
        if isinstance(hint, dict) and hint.get("genre"):
            return canonical_genre(str(hint["genre"]))
    genre = (record.get("fields") or {}).get("genre") or {}
    return canonical_genre(str(genre.get("hint") or ""))


def _suggestion_for(record: Dict[str, Any], lock: Dict[str, str]) -> Dict[str, Any]:
    """Compute the six target values from one canonical validation record."""
    fields = record.get("fields") or {}
    genre = fields.get("genre") or {}
    sub = fields.get("subgenre") or {}
    resolution = record.get("genre_resolution") or {}
    policy = record.get("hdrr_subgenre_policy") or {}

    trusted_parent = (
        canonical_genre(str(record.get("accepted_parent") or ""))
        if record.get("accepted_parent_trusted")
        else ""
    )
    locked_genre = canonical_genre(lock.get("genre") or "")
    locked_sub = canonical_subgenre(lock.get("subgenre") or "")
    genre_reason = str(genre.get("reason") or "")
    genre_prov = str(genre.get("provenance") or "")
    parent_conflict = (
        str(resolution.get("state") or "") == "parent_conflict"
        or str(genre.get("state") or "") == "conflicting"
        or bool(record.get("user_override_conflicts"))
    )

    detail: Dict[str, Any] = {
        "accepted_parent": trusted_parent,
        "parent_trusted": bool(trusted_parent),
        "genre_resolution_state": str(resolution.get("state") or ""),
        "genre_evidence_kind": str(genre.get("genre_evidence_kind") or ""),
    }

    # --- parent / genre suggestion -------------------------------------------------------------
    if locked_genre:
        genre_value, genre_source, genre_state = locked_genre, "user_confirmed", STATE_CONFIRMED
    elif parent_conflict:
        genre_value, genre_source, genre_state = "", "conflict", STATE_CONFLICT
        detail["conflict_reason"] = (
            str(resolution.get("reason") or "")
            or "; ".join(str(x) for x in (record.get("user_override_conflicts") or []))
            or "parent genre evidence conflicts"
        )
    elif trusted_parent:
        families = _used_families(record)
        if "artist_rule" in genre_prov or "artist rule" in genre_reason.lower():
            genre_source = "artist_derived"
        elif "cache" in genre_reason.lower():
            genre_source = "cached"
        elif families:
            genre_source = "recording_verified:" + ",".join(families)
        else:
            genre_source = "recording_verified"
        genre_value, genre_state = trusted_parent, STATE_SUGGESTED
    elif _hint_parent(record):
        genre_value, genre_state = "", STATE_PENDING
        genre_source = "suggestion_only:" + _hint_parent(record)
        detail["suggested_parent_hint"] = _hint_parent(record)
    elif str((record.get("stages") or {}).get("research", {}).get("state") or "") not in (
        "complete",
        "terminal",
    ) and not record.get("engine_researched"):
        genre_value, genre_source, genre_state = "", "pending_research", STATE_PENDING
    else:
        genre_value, genre_source, genre_state = "", "unavailable", STATE_UNAVAILABLE

    # --- subgenre suggestion -------------------------------------------------------------------
    sub_value_raw = canonical_subgenre(str(sub.get("value") or ""))
    sub_conf = str(sub.get("confidence") or "").upper()
    sub_state = str(sub.get("state") or "")
    sub_prov = str(sub.get("provenance") or "")
    hint_sub = canonical_subgenre(str(sub.get("hint") or policy.get("suggested_subgenre") or ""))

    if locked_sub:
        if trusted_parent and SUBGENRE_PARENT.get(locked_sub) == trusted_parent:
            sub_value, sub_source, sub_state_out = locked_sub, "user_confirmed", STATE_CONFIRMED
        else:
            sub_value, sub_source, sub_state_out = "", "conflict", STATE_CONFLICT
            detail["subgenre_conflict"] = (
                f"locked subgenre {locked_sub} is not compatible with parent "
                f"{trusted_parent or 'unresolved'}"
            )
    elif sub_state == "conflicting":
        sub_value, sub_source, sub_state_out = "", "conflict", STATE_CONFLICT
        detail["subgenre_conflict"] = str(sub.get("reason") or "subgenre evidence conflicts")
    elif (
        sub_value_raw
        and trusted_parent
        and SUBGENRE_PARENT.get(sub_value_raw) == trusted_parent
        and sub_conf in ("HIGH", "MEDIUM")
        and sub_state not in ("provisional", "retained")
    ):
        families = _used_families(record, subgenre=sub_value_raw)
        if "artist_rule" in sub_prov or "artist rule" in str(sub.get("reason") or "").lower():
            sub_source = "artist_derived"
        elif families:
            sub_source = "recording_verified:" + ",".join(families)
        else:
            sub_source = "engine_suggestion"
        sub_value, sub_state_out = sub_value_raw, STATE_SUGGESTED
    elif hint_sub and trusted_parent and SUBGENRE_PARENT.get(hint_sub) == trusted_parent:
        sub_value, sub_source, sub_state_out = "", "suggestion_only:" + hint_sub, STATE_PENDING
        detail["suggested_subgenre_hint"] = hint_sub
    elif not trusted_parent:
        sub_value, sub_source, sub_state_out = "", "parent_unresolved", STATE_PENDING
    elif hint_sub:
        sub_value, sub_source, sub_state_out = "", "suggestion_outside_parent", STATE_PENDING
        detail["rejected_subgenre_hint"] = hint_sub
    else:
        sub_value, sub_source, sub_state_out = "", "unavailable", STATE_UNAVAILABLE

    # A subgenre implies a parent; expose it so a reviewer can see the proposed route.
    implied = SUBGENRE_PARENT.get(sub_value or hint_sub or "", "")
    detail["suggested_parent_for_subgenre"] = implied
    if implied and trusted_parent and implied != trusted_parent:
        detail["subgenre_parent_mismatch"] = f"{implied} != {trusted_parent}"

    return {
        GENRE_HEADER: genre_value,
        GENRE_SOURCE_HEADER: genre_source,
        GENRE_STATE_HEADER: genre_state,
        SUB_HEADER: sub_value,
        SUB_SOURCE_HEADER: sub_source,
        SUB_STATE_HEADER: sub_state_out,
        "detail": detail,
    }


def _read_current_rows(
    sheets: Any,
    spreadsheet_id: str,
    sheet_title: str,
    row_nums: Sequence[int],
    first_col: int,
    last_col: int,
) -> Tuple[Optional[Dict[int, List[str]]], str]:
    """Read target rows with ``FORMULA`` rendering so a formula can never be mistaken for blank."""
    if not row_nums:
        return {}, ""
    first_letter, last_letter = a1_column_letter(first_col), a1_column_letter(last_col)
    out: Dict[int, List[str]] = {}
    for row_num in row_nums:
        rng = f"'{sheet_title}'!{first_letter}{int(row_num)}:{last_letter}{int(row_num)}"
        try:
            values = sheets.read_values(
                spreadsheet_id, rng, value_render_option="FORMULA"
            )
        except Exception as exc:
            return None, f"read_failed:{type(exc).__name__}"
        row = values[0] if values and isinstance(values[0], list) else []
        out[int(row_num)] = [_cell_str(v) for v in row]
    return out, ""


def _build_digest_payload(
    sheet_title: str, rows: Sequence[Dict[str, Any]], holds: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    return {
        "version": SUGGESTION_SYNC_VERSION,
        "sheet_title": sheet_title,
        "headers": list(SUGGESTION_HEADERS),
        "rows": [
            {
                "file_id": str(row["file_id"]),
                "row": int(row["row"]),
                "cells": [
                    {"range": str(cell["range"]), "before": str(cell["before"]), "after": str(cell["after"])}
                    for cell in row.get("cells") or []
                ],
            }
            for row in sorted(rows, key=lambda r: int(r["row"]))
            if row.get("cells")
        ],
        "holds": [
            {"file_id": str(h.get("file_id") or ""), "row": int(h.get("row") or 0), "action": str(h.get("action") or "")}
            for h in sorted(holds, key=lambda h: (int(h.get("row") or 0), str(h.get("file_id") or "")))
        ],
    }


def plan_suggestions(
    db: Any,
    config: Any,
    sheets: Any,
    *,
    max_rows: int = MAX_ROW_UPDATES,
    file_ids: Optional[Sequence[str]] = None,
    sheet_title: str = "Tracks",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a read-only suggestion plan. Zero Sheet writes, zero provider calls."""
    if not isinstance(max_rows, int) or not (1 <= max_rows <= MAX_ROW_UPDATES):
        raise ValueError(f"max_rows must be an integer between 1 and {MAX_ROW_UPDATES}.")
    spreadsheet_id = str(getattr(config, "sheet_id", "") or "").strip()
    if not spreadsheet_id:
        raise ValueError("SHEET_ID is not configured; suggestion preview needs the Tracks spreadsheet.")
    header_row = sheets.fetch_header_row(spreadsheet_id, f"'{sheet_title}'!1:1")
    columns = resolve_suggestion_columns(header_row)
    last_col_letter = a1_column_letter(max(27, len(columns["headers"])) - 1)
    data_rows = sheets.fetch_master_rows(spreadsheet_id, f"'{sheet_title}'!A2:{last_col_letter}")

    # Index exact Drive IDs with the same validator the rest of the app uses.
    from ..services.sheets import validate_and_index_tracks_sheet

    index = validate_and_index_tracks_sheet(list(header_row), list(data_rows))
    if not index.schema_valid:
        raise ValueError(f"Tracks schema is not valid: {index.schema_error}")

    selected = sorted(index.unique_rows_by_id)
    if file_ids is not None:
        wanted = [str(f).strip() for f in file_ids if str(f).strip()]
        if not wanted or len(set(wanted)) != len(wanted):
            raise ValueError("A --file-id selection must contain at least one unique non-empty Drive ID.")
        selected = [fid for fid in wanted if fid in index.unique_rows_by_id]

    rows_to_plan = selected[:max_rows]
    capped = max(0, len(selected) - len(rows_to_plan))

    holds: List[Dict[str, Any]] = []
    for fid, dup_rows in sorted(index.duplicate_ids.items()):
        if file_ids is not None and fid not in set(str(f) for f in file_ids):
            continue
        holds.append(
            {
                "file_id": fid,
                "row": dup_rows[0] if dup_rows else 0,
                "rows": list(dup_rows),
                "action": "duplicate_drive_id",
                "reason": "ambiguous Drive ID appears on multiple rows; no row can be selected safely",
            }
        )
    for row_num in index.missing_id_rows:
        holds.append(
            {
                "file_id": "",
                "row": int(row_num),
                "action": "missing_drive_id",
                "reason": "row has no Drive ID and cannot be joined by exact ID",
            }
        )

    records = {
        str(r.get("file_id") or ""): r
        for r in plan_validation(
            db, config, scope="library", file_ids=rows_to_plan, sample_limit=0
        ).get("records", [])
    }
    locks = _user_locks(db, rows_to_plan)

    # Read current target cells only for rows that can be joined to a record.
    readable_rows = [index.unique_rows_by_id[fid][0] for fid in rows_to_plan if fid in records]
    columns_present = all(name in columns["columns"] for name in SUGGESTION_HEADERS)
    current_rows: Dict[int, List[str]] = {}
    read_error = ""
    first_idx = last_idx = 0
    if columns_present and readable_rows:
        present_idx = [columns["columns"][name] for name in SUGGESTION_HEADERS]
        first_idx, last_idx = min(present_idx), max(present_idx)
        current_rows, read_error = _read_current_rows(
            sheets, spreadsheet_id, sheet_title, readable_rows, first_idx, last_idx
        )

    rows_out: List[Dict[str, Any]] = []
    for fid in rows_to_plan:
        row_num, _canonical = index.unique_rows_by_id[fid]
        record = records.get(fid)
        if record is None:
            holds.append(
                {
                    "file_id": fid,
                    "row": row_num,
                    "action": "not_in_inventory",
                    "reason": "Drive ID has no reconciled track record; no decision can be validated",
                }
            )
            continue
        suggestion = _suggestion_for(record, locks.get(fid) or {})
        entry: Dict[str, Any] = {
            "file_id": fid,
            "row": row_num,
            "artist": str((record.get("identity") or {}).get("artist") or ""),
            "title": str(record.get("name") or ""),
            "suggested_genre": suggestion[GENRE_HEADER],
            "genre_source": suggestion[GENRE_SOURCE_HEADER],
            "genre_sync_state": suggestion[GENRE_STATE_HEADER],
            "suggested_subgenre": suggestion[SUB_HEADER],
            "subgenre_source": suggestion[SUB_SOURCE_HEADER],
            "subgenre_sync_state": suggestion[SUB_STATE_HEADER],
            "suggested_parent_for_subgenre": suggestion["detail"].get("suggested_parent_for_subgenre", ""),
            "detail": suggestion["detail"],
            "cells": [],
        }
        if not columns_present:
            entry["action"] = "held_missing_columns"
            holds.append(
                {
                    "file_id": fid,
                    "row": row_num,
                    "action": "missing_suggestion_headers",
                    "reason": "one or more suggestion/status headers are absent; run sheet-setup first",
                }
            )
            rows_out.append(entry)
            continue
        if read_error or current_rows is None:
            entry["action"] = "held_unreadable"
            holds.append(
                {
                    "file_id": fid,
                    "row": row_num,
                    "action": "target_read_failed",
                    "reason": read_error or "target rows could not be read",
                }
            )
            rows_out.append(entry)
            continue

        current = current_rows.get(row_num) or []
        row_values: Dict[str, str] = {}
        for name in SUGGESTION_HEADERS:
            idx = columns["columns"][name]
            offset = idx - first_idx
            row_values[name] = current[offset] if 0 <= offset < len(current) else ""

        if any(str(v).startswith("=") for v in row_values.values()):
            entry["action"] = "held_formula"
            holds.append(
                {
                    "file_id": fid,
                    "row": row_num,
                    "action": "target_has_formula",
                    "reason": "a machine-owned target cell holds a formula; refusing to overwrite it",
                }
            )
            rows_out.append(entry)
            continue

        targets = {name: str(suggestion[name] or "") for name in SUGGESTION_HEADERS}
        retained: Dict[str, str] = {}
        for value_header, source_header, state_header in (
            (GENRE_HEADER, GENRE_SOURCE_HEADER, GENRE_STATE_HEADER),
            (SUB_HEADER, SUB_SOURCE_HEADER, SUB_STATE_HEADER),
        ):
            if not targets[value_header] and row_values[value_header]:
                # Never blank an existing suggestion during an evidence outage; mark it held.
                retained[value_header] = row_values[value_header]
                targets[value_header] = row_values[value_header]
                targets[source_header] = "retained_previous_suggestion"
                targets[state_header] = STATE_HELD
        entry["retained"] = retained
        # Report the effective target (including a retained previous suggestion), not the raw
        # computed value, so the preview describes the cell a reviewer would actually see.
        entry["suggested_genre"] = targets[GENRE_HEADER]
        entry["genre_source"] = targets[GENRE_SOURCE_HEADER]
        entry["genre_sync_state"] = targets[GENRE_STATE_HEADER]
        entry["suggested_subgenre"] = targets[SUB_HEADER]
        entry["subgenre_source"] = targets[SUB_SOURCE_HEADER]
        entry["subgenre_sync_state"] = targets[SUB_STATE_HEADER]

        cells: List[Dict[str, Any]] = []
        for name in SUGGESTION_HEADERS:
            before = row_values[name]
            after = targets[name]
            if after == before:
                continue
            cells.append(
                {
                    "header": name,
                    "col_index_0": int(columns["columns"][name]),
                    "range": f"'{sheet_title}'!{a1_column_letter(int(columns['columns'][name]))}{row_num}",
                    "before": before,
                    "after": after,
                }
            )
        entry["cells"] = cells
        entry["action"] = "update" if cells else "no_change"
        rows_out.append(entry)

    digest_payload = _build_digest_payload(sheet_title, rows_out, holds)
    updates = [r for r in rows_out if r["action"] == "update"]
    return {
        "version": SUGGESTION_SYNC_VERSION,
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "sheet_title": sheet_title,
        "sheet_id_configured": bool(spreadsheet_id),
        "columns": columns,
        "missing_headers": list(columns["missing_headers"]),
        "rows": rows_out,
        "holds": holds,
        "counts": {
            "rows_planned": len(rows_out),
            "rows_updated": len(updates),
            "cells_updated": sum(len(r["cells"]) for r in updates),
            "no_change": sum(1 for r in rows_out if r["action"] == "no_change"),
            "holds": len(holds),
            "rows_capped_by_limit": capped,
        },
        "preview_hash": _digest(digest_payload),
        "apply_contract": {
            "requires": (
                f"exact preview_hash, {SUGGESTION_SYNC_APPLY_ENABLED}=true, DRY_RUN=false and a journal path"
            ),
            "writes": "only the six machine-owned columns, only changed cells",
            "never": (
                "User Genre/User Subgenre, legacy cells, formulas, rows, Drive files or provider calls"
            ),
            "max_row_updates": MAX_ROW_UPDATES,
        },
    }


def _gate(config: Any) -> bool:
    try:
        enabled = bool(config.get_bool(SUGGESTION_SYNC_APPLY_ENABLED, False))
    except Exception:
        enabled = bool(getattr(config, SUGGESTION_SYNC_APPLY_ENABLED.lower(), False))
    return enabled and not bool(getattr(config, "dry_run", True))


def _journal_append(path: Path, entry: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _refused(status: str, detail: str = "", **extra: Any) -> Dict[str, Any]:
    return {"applied": False, "status": "refused", "refused": status, "detail": detail, "writes": 0, **extra}


def apply_suggestions(
    config: Any,
    db: Any,
    sheets: Any,
    preview: Dict[str, Any],
    approval_hash: str,
    journal_path: Optional[str],
    *,
    max_row_updates: int = MAX_ROW_UPDATES,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply an approved suggestion preview, verifying every written cell."""
    if not isinstance(preview, dict) or preview.get("preview_only") is not True:
        return _refused("invalid_preview", "apply accepts only a fresh, unapplied preview")
    expected = str(preview.get("preview_hash") or "")
    supplied = str(approval_hash or "").strip()
    if not expected or supplied != expected:
        return _refused("approval_hash_mismatch", expected_preview_hash=expected, supplied=supplied)
    recomputed = _digest(
        _build_digest_payload(
            str(preview.get("sheet_title") or "Tracks"),
            preview.get("rows") or [],
            preview.get("holds") or [],
        )
    )
    if recomputed != expected:
        return _refused("preview_hash_invalid", "the preview was modified after it was generated")
    if not _gate(config):
        return _refused(
            "apply_disabled",
            f"set {SUGGESTION_SYNC_APPLY_ENABLED}=true and DRY_RUN=false before applying suggestions",
        )
    if not journal_path:
        return _refused("journal_required", "refusing an unauditable write; supply a journal path")
    if preview.get("missing_headers"):
        return _refused(
            "missing_headers", "install the suggestion/status headers with sheet-setup first"
        )

    rows = [r for r in (preview.get("rows") or []) if r.get("cells")]
    if len(rows) > min(int(max_row_updates), MAX_ROW_UPDATES):
        return _refused(
            "row_cap_exceeded",
            f"{len(rows)} rows planned; the bounded apply limit is "
            f"{min(int(max_row_updates), MAX_ROW_UPDATES)}",
        )
    if not rows:
        return _refused(
            "no_writable_rows",
            "no changed cells in this preview",
            holds=preview.get("holds") or [],
        )

    spreadsheet_id = str(getattr(config, "sheet_id", "") or "").strip()
    if not spreadsheet_id:
        return _refused("sheet_id_missing", "SHEET_ID is not configured")
    sheet_title = str(preview.get("sheet_title") or "Tracks")
    journal = Path(journal_path)
    stamp = _utc_iso(now)

    cells: List[Dict[str, Any]] = []
    for row in rows:
        for cell in row.get("cells") or []:
            cells.append(
                {
                    "file_id": str(row["file_id"]),
                    "row": int(row["row"]),
                    "range": str(cell["range"]),
                    "header": str(cell["header"]),
                    "col_index_0": int(cell["col_index_0"]),
                    "before": str(cell["before"]),
                    "after": str(cell["after"]),
                }
            )

    # Re-read every target cell before writing: a changed cell is a stale preview, and a formula is
    # never overwritten. This is a check, not a lock; a collaborator can still edit immediately after.
    guard_ranges: Dict[int, Tuple[int, int]] = {}
    for cell in cells:
        lo, hi = guard_ranges.get(cell["row"], (cell["col_index_0"], cell["col_index_0"]))
        guard_ranges[cell["row"]] = (min(lo, cell["col_index_0"]), max(hi, cell["col_index_0"]))
    observed: Dict[str, str] = {}
    for row_num, (lo, hi) in sorted(guard_ranges.items()):
        current, err = _read_current_rows(sheets, spreadsheet_id, sheet_title, [row_num], lo, hi)
        if current is None:
            _journal_append(
                journal,
                {
                    "utc": stamp,
                    "event": "apply_refused",
                    "reason": "readback_unavailable",
                    "preview_hash": expected,
                    "detail": err,
                },
            )
            return _refused("readback_unavailable", err, journal=str(journal_path))
        row_values = current.get(row_num) or []
        for cell in [c for c in cells if c["row"] == row_num]:
            offset = cell["col_index_0"] - lo
            found = row_values[offset] if 0 <= offset < len(row_values) else ""
            observed[cell["range"]] = found

    stale = [
        {**cell, "found": observed.get(cell["range"], "")}
        for cell in cells
        if observed.get(cell["range"], "") != cell["before"]
    ]
    if stale:
        _journal_append(
            journal,
            {
                "utc": stamp,
                "event": "apply_refused",
                "reason": "stale_preview",
                "preview_hash": expected,
                "cells": [
                    {"range": c["range"], "expected": c["before"], "found": c["found"]}
                    for c in stale[:20]
                ],
            },
        )
        return _refused(
            "stale_preview",
            "target cells changed since the preview; generate and approve a fresh preview",
            cells=[{"range": c["range"], "expected": c["before"], "found": c["found"]} for c in stale[:20]],
            journal=str(journal_path),
        )
    formulas = [c for c in cells if str(observed.get(c["range"], "")).startswith("=")]
    if formulas:
        return _refused(
            "target_has_formula",
            "a machine-owned target now holds a formula; refusing to overwrite it",
            cells=[c["range"] for c in formulas],
        )

    _journal_append(
        journal,
        {
            "utc": stamp,
            "event": "apply_intended",
            "preview_hash": expected,
            "writes": len(cells),
            "cells": [
                {"range": c["range"], "header": c["header"], "before": c["before"], "after": c["after"]}
                for c in cells
            ],
        },
    )

    data = [{"range": c["range"], "values": [[c["after"]]]} for c in cells]
    try:
        response = sheets.batch_write_values_raw(spreadsheet_id, data)
    except Exception as exc:
        status_code = getattr(getattr(exc, "resp", None), "status", None) or getattr(
            getattr(exc, "response", None), "status_code", None
        )
        detail = f"{type(exc).__name__}: {exc}"
        if status_code:
            # A rejected batchUpdate request writes nothing.
            _journal_append(
                journal,
                {
                    "utc": stamp,
                    "event": "batch_rejected",
                    "preview_hash": expected,
                    "http_status": int(status_code),
                    "detail": detail[:400],
                },
            )
            return _refused("batch_rejected", detail[:400], http_status=int(status_code), journal=str(journal_path))
        _journal_append(
            journal,
            {
                "utc": stamp,
                "event": "apply_unknown",
                "preview_hash": expected,
                "detail": detail[:400],
            },
        )
        return {
            "applied": False,
            "status": "unknown",
            "detail": detail[:400],
            "writes": len(cells),
            "journal": str(journal_path),
            "note": "transport outcome unknown; re-read the target cells before any further attempt",
        }

    # Verify by reading the exact written ranges back.
    verify_values, verify_err = _read_current_rows(
        sheets,
        spreadsheet_id,
        sheet_title,
        sorted({c["row"] for c in cells}),
        min(c["col_index_0"] for c in cells),
        max(c["col_index_0"] for c in cells),
    )
    if verify_values is None:
        _journal_append(
            journal,
            {
                "utc": stamp,
                "event": "apply_verification_unavailable",
                "preview_hash": expected,
                "detail": verify_err,
            },
        )
        return {
            "applied": True,
            "status": "unknown",
            "detail": f"write sent but read-back failed: {verify_err}",
            "writes": len(cells),
            "journal": str(journal_path),
            "response": response,
        }
    min_col = min(c["col_index_0"] for c in cells)
    mismatched = []
    for cell in cells:
        row_values = verify_values.get(cell["row"]) or []
        offset = cell["col_index_0"] - min_col
        found = row_values[offset] if 0 <= offset < len(row_values) else ""
        if found != cell["after"]:
            mismatched.append({"range": cell["range"], "expected": cell["after"], "found": found})
    status = "applied_verified" if not mismatched else "applied_verification_mismatch"
    _journal_append(
        journal,
        {
            "utc": stamp,
            "event": "apply_observed",
            "preview_hash": expected,
            "status": status,
            "written": len(cells) - len(mismatched),
            "mismatched": mismatched[:20],
        },
    )
    return {
        "applied": True,
        "status": status,
        "verified": not mismatched,
        "writes": len(cells),
        "mismatched_cells": mismatched[:20],
        "rows_written": len(rows),
        "holds": preview.get("holds") or [],
        "journal": str(journal_path),
        "preview_hash": expected,
        "response": response,
        "idempotent_rerun": "a second preview of unchanged cells produces no changes",
    }
