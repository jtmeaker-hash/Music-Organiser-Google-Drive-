"""One canonical manual-authority snapshot for routing (v2.1.6 P0A).

Before this module the manual contract was split in two:

* ``manual-classify`` read the additive ``User Genre`` / ``User Subgenre`` cells and persisted
  approved intent as ``USER_LOCKED`` rows in ``field_decisions``;
* ``plan_validation`` reloaded those locks, but ``build_move_plan`` passed an empty manual map and
  ``build_parent_route_plan`` never read either source at all.

A locked parent could therefore be ignored by an executor, and an explicit Sheet selection that had
not been applied yet was invisible to every routing surface. This module makes the manual state
explicit and bindable:

``mode="locks_only"``
    Only the durable ``USER_LOCKED`` decisions are read. Used by offline surfaces (``validate``,
    ``routing-explain``, the normal ``move-plan``) so they honour a user lock without requiring a
    second Google API client.

``mode="sheet+locks"``
    The Tracks sheet is read through the supported read-only service and joined by *exact* Drive
    ID. Used by ``parent-route-plan`` / ``parent-route-execute``, where the brief requires the Sheet
    to be authoritative and unavailable state to fail closed.

Nothing here writes a Sheet cell, a database row, a folder or a file. A snapshot is a pure value
that can be hashed into a routing decision digest.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre

MANUAL_STATE_VERSION = "manual_state_v2.1.6"

USER_GENRE_HEADER = "User Genre"
USER_SUBGENRE_HEADER = "User Subgenre"

MODE_LOCKS_ONLY = "locks_only"
MODE_SHEET = "sheet+locks"

# Distinct, actionable reason codes. They are never collapsed into a generic "no genre".
REASON_SHEET_UNAVAILABLE = "manual_sheet_unavailable"
REASON_SHEET_SCHEMA = "manual_sheet_schema_invalid"
REASON_ROW_MISSING = "manual_row_missing"
REASON_ROW_DUPLICATE = "manual_row_duplicate"
REASON_ROW_BLANK_ID = "manual_row_blank_id"
REASON_PARENT_INVALID = "manual_parent_invalid"
REASON_SUBGENRE_INVALID = "manual_subgenre_invalid"
REASON_CONFLICT = "manual_conflict"
REASON_PAIR_CONFLICT = "manual_pair_conflict"
REASON_INTENT_NOT_APPLIED = "manual_intent_not_applied"

# A held manual state blocks approval. ``locks_only`` is allowed for read-only surfaces but is
# explicitly marked as not sheet-checked so it can never be presented as an approval digest.
ALLOWED_GATE_STATUSES = frozenset({"ok", "locks_only"})


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _cell(row: Sequence[Any], column: Optional[int]) -> str:
    if column is None or int(column) >= len(row):
        return ""
    return str(row[int(column)] or "").strip()


def _find_column(headers: Sequence[Any], name: str) -> Optional[int]:
    """Exact normalised header match; duplicates are reported by the sheet reader."""
    key = _norm(name)
    for index, label in enumerate(headers):
        if _norm(label) == key:
            return index
    return None


def load_locked_decisions(
    db: Any, file_ids: Optional[Sequence[str]] = None
) -> Dict[str, Dict[str, Any]]:
    """Read durable ``USER_LOCKED`` genre/subgenre decisions, read-only."""
    from contextlib import closing

    wanted = {str(f) for f in (file_ids or []) if str(f)}
    params: Tuple[Any, ...] = ()
    sql = (
        "SELECT file_id, field_name, value, reason, updated_utc FROM field_decisions "
        "WHERE state='USER_LOCKED' AND field_name IN ('genre','subgenre')"
    )
    if wanted:
        sql += f" AND file_id IN ({','.join('?' for _ in wanted)})"
        params = tuple(sorted(wanted))
    locked: Dict[str, Dict[str, Any]] = {}
    with closing(db._get_connection()) as conn:
        for row in conn.execute(sql, params).fetchall():
            value = str(row["value"] or "").strip()
            if not value:
                continue
            locked.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = {
                "value": value,
                "reason": str(row["reason"] or ""),
                "updated_utc": str(row["updated_utc"] or ""),
            }
    return locked


def locked_tuple_state(entry: Optional[Mapping[str, Any]]) -> Dict[str, Tuple[str, str]]:
    """Convert a snapshot record into the ``{field: (value, lock)}`` map coverage expects."""
    if not entry:
        return {}
    nested = entry.get("locked") or {}
    state: Dict[str, Tuple[str, str]] = {}
    for field in ("genre", "subgenre"):
        value = str(
            entry.get(f"locked_{field}") or (nested.get(field) if isinstance(nested, dict) else "") or ""
        ).strip()
        if value:
            state[field] = (value, "USER_LOCKED")
    return state


def read_sheet_manual(
    sheets: Any,
    spreadsheet_id: str,
    *,
    tab: str = "Tracks",
    requested_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Read the two user-owned columns through the read-only Sheets service.

    Any failure (missing service, transport error, malformed schema, duplicate owned header) is
    reported as an unavailable/ambiguous read. Callers must treat that as a hold; it is never
    interpreted as "no manual intent".
    """
    result: Dict[str, Any] = {
        "checked": False,
        "status": "unavailable",
        "reason": "",
        "detail": "",
        "sheet_title": tab,
        "rows_indexed": 0,
        "rows": {},
        "duplicate_ids": {},
        "missing_id_rows": [],
        "duplicate_headers": {},
        "headers_ok": False,
    }
    if sheets is None:
        result["reason"] = REASON_SHEET_UNAVAILABLE
        result["detail"] = "no read-only Sheets service was supplied"
        return result
    if not str(spreadsheet_id or "").strip():
        result["reason"] = REASON_SHEET_UNAVAILABLE
        result["detail"] = "no Sheet ID is configured"
        return result
    from ..services.sheets import _col_letter, validate_and_index_tracks_sheet

    try:
        header = list(sheets.fetch_header_row(spreadsheet_id, f"{tab}!1:1") or [])
        if header and isinstance(header[0], (list, tuple)):
            header = list(header[0])
        last_col = _col_letter(max(27, len(header)))
        raw_rows = list(sheets.fetch_master_rows(spreadsheet_id, f"{tab}!A2:{last_col}") or [])
    except Exception as exc:  # a failed read is a hold, never an empty manual state
        result["reason"] = REASON_SHEET_UNAVAILABLE
        result["detail"] = f"sheet read failed: {exc}"
        return result

    genre_col = _find_column(header, USER_GENRE_HEADER)
    sub_col = _find_column(header, USER_SUBGENRE_HEADER)
    for name, column in ((USER_GENRE_HEADER, genre_col), (USER_SUBGENRE_HEADER, sub_col)):
        positions = [i for i, label in enumerate(header) if _norm(label) == _norm(name)]
        if len(positions) > 1:
            result["duplicate_headers"][name] = positions
    if result["duplicate_headers"]:
        result["reason"] = REASON_SHEET_SCHEMA
        result["detail"] = (
            "an owned header appears more than once; a cell cannot be addressed safely: "
            + ", ".join(sorted(result["duplicate_headers"]))
        )
        return result

    try:
        index = validate_and_index_tracks_sheet(header, raw_rows)
    except Exception as exc:
        result["reason"] = REASON_SHEET_SCHEMA
        result["detail"] = f"tracks sheet index failed: {exc}"
        return result
    if not index.schema_valid:
        result["reason"] = REASON_SHEET_SCHEMA
        result["detail"] = f"Tracks schema is not classification-compatible: {index.schema_error}"
        return result

    rows: Dict[str, Dict[str, Any]] = {}
    for file_id, (row_num, _canonical_row) in index.unique_rows_by_id.items():
        # The canonical index row is truncated to the 27 legacy columns; the additive user columns
        # live after them, so read the raw row that produced this exact ID.
        raw = raw_rows[row_num - 2] if 0 <= row_num - 2 < len(raw_rows) else []
        rows[str(file_id)] = {
            "row": int(row_num),
            "user_genre": _cell(raw, genre_col),
            "user_subgenre": _cell(raw, sub_col),
        }
    result.update(
        {
            "checked": True,
            "status": "ok",
            "reason": "",
            "detail": "",
            "rows_indexed": len(rows),
            "rows": rows,
            "duplicate_ids": {str(k): list(v) for k, v in index.duplicate_ids.items()},
            "missing_id_rows": [int(r) for r in index.missing_id_rows],
            "user_genre_col": genre_col,
            "user_subgenre_col": sub_col,
        }
    )
    return result


def _file_record(
    file_id: str,
    *,
    sheet: Mapping[str, Any],
    locked: Mapping[str, Any],
    require_sheet: bool = True,
) -> Dict[str, Any]:
    """Classify one file's manual state. Every branch either authorises or holds explicitly."""
    row = (sheet.get("rows") or {}).get(file_id) if require_sheet else None
    dupes = (sheet.get("duplicate_ids") or {}) if require_sheet else {}
    locked_genre_raw = str((locked.get("genre") or {}).get("value") or "").strip()
    locked_sub_raw = str((locked.get("subgenre") or {}).get("value") or "").strip()
    locked_genre = canonical_genre(locked_genre_raw) if locked_genre_raw else ""
    locked_sub = canonical_subgenre(locked_sub_raw) if locked_sub_raw else ""

    record: Dict[str, Any] = {
        "file_id": file_id,
        "sheet_row": int((row or {}).get("row") or 0),
        "user_genre": str((row or {}).get("user_genre") or ""),
        "user_subgenre": str((row or {}).get("user_subgenre") or ""),
        "locked_genre": locked_genre,
        "locked_subgenre": locked_sub,
        "locked_fields": sorted(f for f, v in (("genre", locked_genre), ("subgenre", locked_sub)) if v),
        "status": "ok",
        "reason": "",
        "detail": "",
        "sheet_checked": bool(sheet.get("checked")),
    }

    def hold(reason: str, detail: str) -> Dict[str, Any]:
        record.update({"status": "held", "reason": reason, "detail": detail})
        return record

    if require_sheet and not sheet.get("checked"):
        record.update(
            {
                "status": "unavailable",
                "reason": str(sheet.get("reason") or REASON_SHEET_UNAVAILABLE),
                "detail": str(sheet.get("detail") or "the Tracks sheet could not be read"),
            }
        )
        return record
    if require_sheet and file_id in dupes:
        return hold(
            REASON_ROW_DUPLICATE,
            f"this Drive ID appears on rows {dupes[file_id]}; no row can be selected safely",
        )
    if require_sheet and row is None:
        return hold(
            REASON_ROW_MISSING,
            "no Tracks row carries this exact Drive ID; add the row before routing "
            "(missing rows are never treated as unlocked)",
        )

    raw_genre = record["user_genre"]
    raw_sub = record["user_subgenre"]
    new_genre = ""
    if raw_genre:
        new_genre = canonical_genre(raw_genre)
        if not new_genre:
            return hold(
                REASON_PARENT_INVALID,
                f"{raw_genre!r} is not a configured parent genre; correct the cell",
            )
    new_sub = ""
    if raw_sub:
        new_sub = canonical_subgenre(raw_sub)
        if not new_sub:
            return hold(
                REASON_SUBGENRE_INVALID,
                f"{raw_sub!r} is not a configured subgenre; correct the cell",
            )

    if new_genre and new_sub and SUBGENRE_PARENT.get(new_sub) != new_genre:
        return hold(
            REASON_PAIR_CONFLICT,
            f"{new_genre}/{new_sub} is not a configured compatible pair",
        )
    if locked_genre and locked_sub and SUBGENRE_PARENT.get(locked_sub) != locked_genre:
        return hold(
            REASON_PAIR_CONFLICT,
            f"locked parent {locked_genre} and locked subgenre {locked_sub} are incompatible",
        )

    # An explicit Sheet cell that disagrees with a durable lock is ambiguous, not a tie-break.
    if new_genre and locked_genre and new_genre != locked_genre:
        return hold(
            REASON_CONFLICT,
            f"Sheet says {new_genre} but the durable user lock says {locked_genre}; "
            "re-run manual-classify to reconcile the row",
        )
    if new_sub and locked_sub and new_sub != locked_sub:
        return hold(
            REASON_CONFLICT,
            f"Sheet says {new_sub} but the durable user lock says {locked_sub}; "
            "re-run manual-classify to reconcile the row",
        )

    # Unapplied intent is authoritative only through the existing manual-classify apply gate.
    pending_genre = bool(new_genre) and not locked_genre
    pending_sub = bool(new_sub) and not locked_sub
    if pending_genre or pending_sub:
        fields = "/".join(f for f, pending in (("genre", pending_genre), ("subgenre", pending_sub)) if pending)
        return hold(
            REASON_INTENT_NOT_APPLIED,
            f"the Sheet carries explicit {fields} intent that is not a durable lock yet; "
            "run `musicvault manual-classify` and apply the approved preview first",
        )

    record["snapshot"] = manual_record_digest(record)
    return record


def manual_record_digest(record: Mapping[str, Any]) -> str:
    """Stable per-file digest of exactly the manual facts routing depends on."""
    return _digest(
        {
            "version": MANUAL_STATE_VERSION,
            "file_id": str(record.get("file_id") or ""),
            "sheet_row": int(record.get("sheet_row") or 0),
            "user_genre": str(record.get("user_genre") or ""),
            "user_subgenre": str(record.get("user_subgenre") or ""),
            "locked_genre": str(record.get("locked_genre") or ""),
            "locked_subgenre": str(record.get("locked_subgenre") or ""),
            "status": str(record.get("status") or ""),
            "reason": str(record.get("reason") or ""),
        }
    )


def build_manual_snapshot(
    db: Any,
    *,
    sheets: Any = None,
    spreadsheet_id: str = "",
    file_ids: Optional[Sequence[str]] = None,
    tab: str = "Tracks",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Assemble the snapshot for the requested exact IDs.

    ``sheets=None`` produces a ``locks_only`` snapshot: durable locks are honoured and the Sheet is
    explicitly reported as not checked. Supplying a Sheets service produces ``sheet+locks``.
    """
    requested = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    locked_by_file = load_locked_decisions(db, requested or None)
    if sheets is None:
        sheet: Dict[str, Any] = {
            "checked": False,
            "status": "not_checked",
            "reason": "",
            "detail": "the Tracks sheet was not read (offline surface)",
            "rows": {},
            "duplicate_ids": {},
            "missing_id_rows": [],
            "duplicate_headers": {},
            "rows_indexed": 0,
        }
        mode = MODE_LOCKS_ONLY
    else:
        sheet = read_sheet_manual(sheets, spreadsheet_id, tab=tab, requested_ids=requested)
        mode = MODE_SHEET
        if not requested:
            requested = sorted(sheet.get("rows") or {})
    if mode == MODE_LOCKS_ONLY and not requested:
        # An offline planner does not need a record for every unlocked track: only the durable
        # locks can change its decision. This also avoids an unbounded SQL ``IN`` list.
        requested = sorted(locked_by_file)

    files: Dict[str, Dict[str, Any]] = {}
    for file_id in requested:
        record = _file_record(
            file_id,
            sheet=sheet,
            locked=locked_by_file.get(file_id) or {},
            require_sheet=mode == MODE_SHEET,
        )
        if mode == MODE_LOCKS_ONLY and record["status"] != "held":
            # Locks are complete for this surface; the Sheet is simply out of scope.
            record["status"] = "locks_only"
            record["reason"] = ""
            record["detail"] = "durable user locks only; the Tracks sheet was not read"
            record["snapshot"] = manual_record_digest(record)
        files[file_id] = record

    payload = {
        "version": MANUAL_STATE_VERSION,
        "mode": mode,
        "sheet_checked": bool(sheet.get("checked")),
        "sheet_status": str(sheet.get("status") or ""),
        "sheet_reason": str(sheet.get("reason") or ""),
        "sheet_detail": str(sheet.get("detail") or ""),
        "duplicate_ids": sorted(str(k) for k in (sheet.get("duplicate_ids") or {})),
        "missing_id_rows": list(sheet.get("missing_id_rows") or []),
        "files": {
            fid: {
                key: rec.get(key)
                for key in (
                    "file_id",
                    "sheet_row",
                    "user_genre",
                    "user_subgenre",
                    "locked_genre",
                    "locked_subgenre",
                    "locked_fields",
                    "status",
                    "reason",
                    "detail",
                    "sheet_checked",
                    "snapshot",
                )
            }
            for fid, rec in sorted(files.items())
        },
    }
    payload["digest"] = _digest(payload)
    payload["generated_utc"] = _utc_iso(now)
    return payload


def unavailable_snapshot(file_ids: Sequence[str], detail: str) -> Dict[str, Any]:
    """A fail-closed snapshot used when no manual read was possible at all."""
    files = {
        str(fid): {
            "file_id": str(fid),
            "sheet_row": 0,
            "user_genre": "",
            "user_subgenre": "",
            "locked_genre": "",
            "locked_subgenre": "",
            "locked_fields": [],
            "status": "unavailable",
            "reason": REASON_SHEET_UNAVAILABLE,
            "detail": detail,
            "sheet_checked": False,
            "snapshot": "",
        }
        for fid in file_ids
    }
    payload = {
        "version": MANUAL_STATE_VERSION,
        "mode": MODE_SHEET,
        "sheet_checked": False,
        "sheet_status": "unavailable",
        "sheet_reason": REASON_SHEET_UNAVAILABLE,
        "sheet_detail": detail,
        "duplicate_ids": [],
        "missing_id_rows": [],
        "files": files,
    }
    payload["digest"] = _digest(payload)
    payload["generated_utc"] = _utc_iso()
    return payload


def snapshot_record(snapshot: Optional[Mapping[str, Any]], file_id: str) -> Optional[Dict[str, Any]]:
    if not snapshot:
        return None
    record = (snapshot.get("files") or {}).get(str(file_id))
    return dict(record) if isinstance(record, Mapping) else None


def snapshot_gate(
    snapshot: Optional[Mapping[str, Any]], file_id: str
) -> Dict[str, Any]:
    """The manual layer one routing decision reports and binds into its digest."""
    if not snapshot:
        return {
            "checked": False,
            "status": "not_checked",
            "reason": "",
            "detail": "no manual snapshot was supplied",
            "sheet_checked": False,
            "snapshot": "",
            "mode": "",
            "record": None,
        }
    record = snapshot_record(snapshot, file_id)
    mode = str(snapshot.get("mode") or "")
    if record is None:
        return {
            "checked": True,
            "status": "unavailable",
            "reason": REASON_SHEET_UNAVAILABLE,
            "detail": "the manual snapshot has no record for this exact ID",
            "sheet_checked": bool(snapshot.get("sheet_checked")),
            "snapshot": str(snapshot.get("digest") or ""),
            "mode": mode,
            "record": None,
        }
    return {
        "checked": True,
        "status": str(record.get("status") or "unavailable"),
        "reason": str(record.get("reason") or ""),
        "detail": str(record.get("detail") or ""),
        "sheet_checked": bool(record.get("sheet_checked")),
        "snapshot": str(record.get("snapshot") or ""),
        "mode": mode,
        "record": record,
    }


def gate_allows_route(gate: Mapping[str, Any], *, require_sheet: bool) -> Tuple[bool, str]:
    """Whether the manual layer may authorise a parent route on this surface."""
    status = str(gate.get("status") or "not_checked")
    reason = str(gate.get("reason") or "")
    if status == "ok":
        return True, ""
    if status == "locks_only":
        if require_sheet:
            return False, REASON_SHEET_UNAVAILABLE
        return True, ""
    if status == "not_checked":
        # An offline surface may explain a route without a manual read, but only a surface that
        # requires the sheet is refused here (``require_sheet`` above).
        return (not require_sheet), REASON_SHEET_UNAVAILABLE
    if status == "held":
        return False, reason or REASON_CONFLICT
    if status == "unavailable":
        return False, reason or REASON_SHEET_UNAVAILABLE
    return False, REASON_SHEET_UNAVAILABLE
