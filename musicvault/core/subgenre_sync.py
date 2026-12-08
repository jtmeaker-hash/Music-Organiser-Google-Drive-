"""Preview-first subgenre synchronisation between the Tracks sheet and stored decisions.

The module never performs a write while planning. A plan is a pure comparison of:

* the machine decision already accepted by the resolver (``fields.subgenre`` / parent genre),
* an explicit user selection in the additive ``User Subgenre`` column,
* the durable ``field_decisions`` row that records a confirmed selection.

Only a user cell is user intent. A pre-existing ``Subgenre`` tag, however old, is machine-written
legacy data and never becomes an override by being present. Confirmed selections are persisted as
``USER_LOCKED`` decisions with an explicit ``user_confirmed_sheet_subgenre`` reason, so they carry
manual provenance instead of pretending to be provider consensus and cannot be overwritten by a
later scan.

Apply is gated on the exact preview digest, an explicit write switch and a caller-provided journal
path. Tracks cells are written only when a sheet writer is supplied; otherwise the apply reports
that the sheet side was skipped, because a silent partial write would be misleading.
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .validation import plan_validation

SUBGENRE_SYNC_VERSION = "v2.1.4"
USER_SUBGENRE_HEADER = "User Subgenre"
SUGGESTED_SUBGENRE_HEADER = "Suggested Subgenre"
SUBGENRE_SOURCE_HEADER = "Subgenre Source"
SUBGENRE_STATE_HEADER = "Subgenre Sync State"
SUBGENRE_SYNC_APPLY_ENABLED = "SUBGENRE_SYNC_APPLY_ENABLED"
USER_CONFIRMED_REASON = "user_confirmed_sheet_subgenre"

# Additive only: existing columns, formulas and manual rows are never moved or rewritten.
PROPOSED_HEADERS: Tuple[str, ...] = (
    USER_SUBGENRE_HEADER,
    SUGGESTED_SUBGENRE_HEADER,
    SUBGENRE_SOURCE_HEADER,
    SUBGENRE_STATE_HEADER,
)

# Sheets data validation supports a flat list per cell. A parent-dependent dropdown needs an Apps
# Script or a separate validation range; the server-side parent check below is the authoritative
# gate either way, so an unsupported spreadsheet cell can never create an invalid combination.
VALIDATION_LIMITATION = (
    "Google Sheets has no native dependent-dropdown primitive. The generated validation rule is a "
    "flat configured-subgenre list; parent compatibility is enforced by this preview, not by the "
    "cell. Use an Apps Script or a per-parent validation range if the sheet must filter visually."
)


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def resolve_sync_columns(headers: Sequence[Any]) -> Dict[str, Any]:
    """Locate the additive columns by header, never by assuming a fixed position."""
    normalized = [_norm(h) for h in headers]
    by_header = {name: _norm(name) for name in PROPOSED_HEADERS}
    found: Dict[str, int] = {}
    for name, key in by_header.items():
        matches = [i for i, label in enumerate(normalized) if label == key]
        if matches:
            found[name] = matches[0]
    # A second Drive ID column is not required: the canonical Tracks index already locates it.
    missing = [name for name in PROPOSED_HEADERS if name not in found]
    return {
        "headers": list(headers),
        "columns": found,
        "missing_headers": missing,
        "user_subgenre_col": found.get(USER_SUBGENRE_HEADER),
    }


def _rec(record: Dict[str, Any], field: str) -> Dict[str, Any]:
    fields = record.get("fields") or {}
    value = fields.get(field)
    return value if isinstance(value, dict) else {}


def _existing_override(record: Dict[str, Any]) -> str:
    if "subgenre" not in (record.get("user_confirmed_fields") or []):
        return ""
    return str(_rec(record, "subgenre").get("value") or "")


def _suggested(record: Dict[str, Any]) -> Tuple[str, str]:
    policy = record.get("hdrr_subgenre_policy") or {}
    sub = str(policy.get("suggested_subgenre") or "").strip()
    if not sub:
        sub = str(_rec(record, "subgenre").get("hint") or "").strip()
    return sub, str(policy.get("suggested_parent") or "").strip()


def _structured_provenance(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the non-empty structured provenance behind an HDRR suggestion.

    The validation record carries the full list from ``evaluate_artist_rules`` when available. A
    legacy/stored policy only carries scalar labels, so it is converted into the same shape here
    rather than leaving an empty array beside an HDRR value. Artist-derived and recording-level
    evidence stay explicitly distinct.
    """
    rule_eval = record.get("artist_rule_eval") or {}
    for container in (rule_eval, record):
        for key in ("hdrr_provenance", "structured_provenance"):
            value = container.get(key) if isinstance(container, dict) else None
            if isinstance(value, list) and value:
                return [dict(item) for item in value if isinstance(item, dict)]
    policy = record.get("hdrr_subgenre_policy") or {}
    provenance = str(policy.get("provenance") or "").strip()
    raw_labels = [
        str(label).strip()
        for label in (policy.get("raw_labels") or policy.get("suggested_raw_labels") or [])
        if str(label).strip()
    ]
    suggested = str(policy.get("suggested_subgenre") or "").strip()
    if not provenance or not (raw_labels or suggested):
        return []
    evidence_kind = "recording" if provenance == "recording_specific" else "artist_derived"
    reason = str(policy.get("reason") or "").strip() or (
        "HDRR recording-level classification from an exact track page"
        if evidence_kind == "recording"
        else "HDRR artist-derived classification; suggestion only, not recording evidence"
    )
    identity = record.get("identity") or {}
    return [
        {
            "source": "HDRR",
            "provider": "HDRR",
            "evidence_kind": evidence_kind,
            "artist_match": str(identity.get("artist") or ""),
            "rule_id": "",
            "rule_name": "",
            "raw_label": " / ".join(raw_labels) or suggested,
            "normalized_parent": str(policy.get("parent") or ""),
            "normalized_subgenre": suggested,
            "match_confidence": str(policy.get("identity_provenance") or ""),
            "identity_verification": str(policy.get("identity_provenance") or ""),
            "genre_provenance_status": str(policy.get("genre_provenance_status") or ""),
            "source_url": str(policy.get("source_url") or ""),
            "lookup_provenance": str(policy.get("lookup_provenance") or "not_recorded"),
            "content_version": "",
            "reason": reason,
            "version": "v2.2.2",
        }
    ]


def plan_subgenre_sync(
    db: Any,
    config: Any,
    *,
    headers: Sequence[Any],
    data_rows: Sequence[Sequence[Any]],
    unique_rows_by_id: Dict[str, Tuple[int, Sequence[Any]]],
    duplicate_ids: Optional[Dict[str, List[int]]] = None,
    missing_id_rows: Optional[Sequence[int]] = None,
    sheet_title: str = "Tracks",
    now: Optional[datetime] = None,
    max_rows: Optional[int] = None,
) -> Dict[str, Any]:
    """Build a read-only plan. No cell, database row or Drive object is touched."""
    columns = resolve_sync_columns(headers)
    user_col = columns["user_subgenre_col"]
    validation = plan_validation(db, config, scope="library", sample_limit=0)
    records = {str(r.get("file_id") or ""): r for r in validation.get("records") or []}
    policy = getattr(config, "hdrr_policy", None)
    if policy is None:
        from .rules import hdrr_policy_from_config

        policy = hdrr_policy_from_config(config)

    changes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    unchanged = 0
    rows_considered = 0
    rows_with_user_value = 0
    for file_id in sorted(unique_rows_by_id):
        if max_rows is not None and rows_considered >= max_rows:
            break
        row_num, canonical_row = unique_rows_by_id[file_id]
        # Appended columns land after column 27, which canonical rows truncate; read the raw row.
        raw = list(data_rows[row_num - 2]) if 0 <= row_num - 2 < len(data_rows) else list(canonical_row)
        if user_col is not None and len(raw) > user_col:
            user_value = str(raw[user_col] or "").strip()
        else:
            user_value = ""
        record = records.get(file_id)
        artist = str(((record or {}).get("identity") or {}).get("artist") or "")
        title = str(((record or {}).get("name") or ""))
        if record is None:
            holds.append(
                {
                    "file_id": file_id,
                    "row": row_num,
                    "artist": artist,
                    "title": title,
                    "action": "not_in_inventory",
                    "reason": "Drive ID has no reconciled track record; no decision can be validated",
                }
            )
            rows_considered += 1
            continue
        if user_col is None:
            unchanged += 1
            rows_considered += 1
            continue
        if not user_value:
            unchanged += 1
            rows_considered += 1
            continue
        rows_with_user_value += 1

        accepted_parent = canonical_genre(str(_rec(record, "genre").get("value") or ""))
        accepted_sub = str(_rec(record, "subgenre").get("value") or "")
        suggested_sub, suggested_parent = _suggested(record)
        existing = _existing_override(record)
        entry = {
            "file_id": file_id,
            "row": row_num,
            "artist": artist,
            "title": title,
            "accepted_parent": accepted_parent,
            "accepted_subgenre": accepted_sub,
            "suggested_subgenre": suggested_sub,
            "suggested_parent": suggested_parent,
            "user_subgenre": user_value,
            "source": "manual_sheet",
            "manual_authority": "user_confirmed" if existing else "user_selection",
            "provenance": _structured_provenance(record),
        }
        sub = canonical_subgenre(user_value)
        if not sub:
            holds.append(
                {
                    **entry,
                    "action": "unknown_value",
                    "reason": (
                        f"'{user_value}' is not a configured subgenre; map it explicitly in "
                        "Artist_Rules/taxonomy rather than silently accepting it"
                    ),
                }
            )
            rows_considered += 1
            continue
        implied_parent = SUBGENRE_PARENT.get(sub, "")
        if not accepted_parent:
            holds.append(
                {
                    **entry,
                    "new_subgenre": sub,
                    "implied_parent": implied_parent,
                    "action": "parent_missing",
                    "reason": "no accepted parent genre; a subgenre cannot be validated on its own",
                }
            )
            rows_considered += 1
            continue
        if implied_parent != accepted_parent:
            holds.append(
                {
                    **entry,
                    "new_subgenre": sub,
                    "implied_parent": implied_parent,
                    "action": "parent_mismatch",
                    "reason": (
                        f"{sub} belongs to {implied_parent}; the accepted parent is {accepted_parent}. "
                        "Change the parent through the artist-rule workflow first"
                    ),
                }
            )
            rows_considered += 1
            continue
        if sub == accepted_sub and existing == sub:
            unchanged += 1
            rows_considered += 1
            continue
        changes.append(
            {
                **entry,
                "new_subgenre": sub,
                "implied_parent": implied_parent,
                "action": "confirm_current" if sub == accepted_sub else "set_override",
                "reason": (
                    "user confirms the currently accepted subgenre"
                    if sub == accepted_sub
                    else "user selection supersedes the automatic suggestion"
                ),
            }
        )
        rows_considered += 1

    for file_id, rows in sorted((duplicate_ids or {}).items()):
        holds.append(
            {
                "file_id": file_id,
                "row": rows[0] if rows else 0,
                "rows": list(rows),
                "action": "duplicate_drive_id",
                "reason": "ambiguous Drive ID appears on multiple rows; no row can be selected safely",
            }
        )
    for row_num in missing_id_rows or []:
        holds.append(
            {
                "file_id": "",
                "row": int(row_num),
                "action": "missing_drive_id",
                "reason": "row has no Drive ID and cannot be joined to a decision",
            }
        )

    counts = {
        "rows_with_user_value": rows_with_user_value,
        "changes": len([c for c in changes if c["action"] == "set_override"]),
        "confirmations": len([c for c in changes if c["action"] == "confirm_current"]),
        "unchanged": unchanged,
        "holds": len(holds),
    }
    digest_payload = {
        "version": SUBGENRE_SYNC_VERSION,
        "sheet_title": sheet_title,
        "user_column": USER_SUBGENRE_HEADER,
        "rows": rows_considered,
        "changes": [
            {k: c.get(k) for k in ("file_id", "row", "new_subgenre", "action")} for c in changes
        ],
        "holds": [
            {k: h.get(k) for k in ("file_id", "row", "action")} for h in holds
        ],
        "taxonomy": sorted(SUBGENRE_PARENT.items()),
        "policy_mode": str((policy or {}).get("mode") or ""),
    }
    return {
        "version": SUBGENRE_SYNC_VERSION,
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "sheet_title": sheet_title,
        "columns": columns,
        "proposed_headers_missing": list(columns["missing_headers"]),
        "header_append_plan": (
            {"range": f"'{sheet_title}'!1:1", "values": list(columns["missing_headers"])}
            if columns["missing_headers"]
            else None
        ),
        "taxonomy": {
            "parents": sorted({p for p in SUBGENRE_PARENT.values() if p}),
            "subgenres": sorted(SUBGENRE_PARENT),
        },
        "validation": {
            "flat_allowed_values": sorted(SUBGENRE_PARENT),
            "dependent_on_parent": True,
            "limitation": VALIDATION_LIMITATION,
        },
        "changes": changes,
        "holds": holds,
        "counts": counts,
        "preview_hash": _digest(digest_payload),
        "apply_contract": {
            "requires": "matching preview_hash plus an explicit apply switch",
            "writes": "field_decisions USER_LOCKED rows; Tracks cells only when a sheet writer is supplied",
            "never": "deletes rows, moves files, rewrites unrelated columns or invents provider confidence",
        },
    }


def a1_column_letter(index: int) -> str:
    """0-based column index to spreadsheet letters (0 -> A, 27 -> AB)."""
    if index < 0:
        raise ValueError("column index must be >= 0")
    letters = ""
    value = index + 1
    while value:
        value, rem = divmod(value - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def build_subgenre_validation_request(
    *,
    sheet_id: int,
    column_index: int,
    values: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Sheets API batchUpdate body for the flat User Subgenre dropdown (not executed here)."""
    allowed = list(values or sorted(SUBGENRE_PARENT))
    return {
        "requests": [
            {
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
        ],
        "limitation": VALIDATION_LIMITATION,
    }


def build_sheet_cell_updates(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A1 updates for confirmed selections only; formulas and other columns are untouched."""
    col = (plan.get("columns") or {}).get("user_subgenre_col")
    if col is None:
        return []
    title = str(plan.get("sheet_title") or "Tracks")
    letter = a1_column_letter(int(col))
    return [
        {
            "range": f"'{title}'!{letter}{int(change['row'])}",
            "value": str(change["new_subgenre"]),
            "file_id": str(change["file_id"]),
        }
        for change in plan.get("changes") or []
        if change.get("action") in ("set_override", "confirm_current")
    ]


def _gate(config: Any) -> bool:
    """Apply is off unless the deployment explicitly enables it and is not in dry-run."""
    enabled = False
    try:
        enabled = bool(config.get_bool(SUBGENRE_SYNC_APPLY_ENABLED, False))
    except Exception:
        enabled = bool(getattr(config, SUBGENRE_SYNC_APPLY_ENABLED.lower(), False))
    dry_run = bool(getattr(config, "dry_run", True))
    return enabled and not dry_run


def apply_subgenre_sync(
    db: Any,
    config: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[str] = None,
    sheet_writer: Optional[Callable[[List[Dict[str, Any]]], Any]] = None,
    allow_writes: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply a previewed plan after the exact digest is approved.

    ``allow_writes`` is a second, explicit switch for callers that have already resolved the
    deployment gate; tests use it. A missing journal path refuses the apply rather than creating an
    unauditable write.
    """
    expected = str(plan.get("preview_hash") or "")
    supplied = str(approval_hash or "").strip()
    if not expected or supplied != expected:
        return {
            "applied": False,
            "refused": "approval_hash_mismatch",
            "expected_preview_hash": expected,
            "supplied": supplied,
            "writes": 0,
        }
    if not allow_writes and not _gate(config):
        return {
            "applied": False,
            "refused": "apply_disabled",
            "detail": (
                f"Set {SUBGENRE_SYNC_APPLY_ENABLED}=true and DRY_RUN=false, and pass the explicit "
                "apply switch, before any confirmed selection is persisted"
            ),
            "writes": 0,
        }
    changes = [
        c
        for c in plan.get("changes") or []
        if c.get("action") in ("set_override", "confirm_current")
    ]
    # Only an explicit row selection may become a manual lock. An automatic HDRR/provider
    # suggestion is never an input to this apply, so it cannot overwrite a user-confirmed value.
    non_manual = [c for c in changes if str(c.get("source") or "") != "manual_sheet"]
    if non_manual:
        return {
            "applied": False,
            "refused": "non_manual_source",
            "detail": "only explicit User Subgenre sheet intent can be confirmed",
            "file_ids": [str(c.get("file_id") or "") for c in non_manual],
            "writes": 0,
        }
    stamp = _utc_iso(now)
    applied: List[Dict[str, Any]] = []
    if changes:
        if not journal_path:
            return {
                "applied": False,
                "refused": "journal_required",
                "detail": "refusing an unauditable write; supply a journal path",
                "writes": 0,
            }
        journal = Path(journal_path)
        journal.parent.mkdir(parents=True, exist_ok=True)
        with closing(db._get_connection()) as conn:
            for change in changes:
                file_id = str(change["file_id"])
                before_rows = conn.execute(
                    "SELECT value, level, state, reason FROM field_decisions WHERE file_id=? AND field_name='subgenre'",
                    (file_id,),
                ).fetchall()
                before = (
                    {k: str(before_rows[0][k] or "") for k in ("value", "level", "state", "reason")}
                    if before_rows
                    else None
                )
                conn.execute(
                    "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                    "VALUES (?, 'subgenre', ?, 'USER', 'USER_LOCKED', ?, ?) "
                    "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                    "value=excluded.value, level=excluded.level, state=excluded.state, "
                    "reason=excluded.reason, updated_utc=excluded.updated_utc",
                    (file_id, str(change["new_subgenre"]), USER_CONFIRMED_REASON, stamp),
                )
                entry = {
                    "utc": stamp,
                    "file_id": file_id,
                    "field": "subgenre",
                    "before": before,
                    "after": {
                        "value": str(change["new_subgenre"]),
                        "level": "USER",
                        "state": "USER_LOCKED",
                        "reason": USER_CONFIRMED_REASON,
                    },
                    "approval_hash": expected,
                    "outcome": "applied",
                }
                applied.append(entry)
                with journal.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, sort_keys=True) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            conn.commit()

    sheet_updates = build_sheet_cell_updates(plan)
    sheet_result: Any
    if sheet_writer is None:
        sheet_result = {
            "state": "skipped_no_writer",
            "updates": sheet_updates,
            "detail": "cell writes require an authenticated sheet writer; nothing was sent",
        }
    else:
        sheet_result = {"state": "sent", "result": sheet_writer(sheet_updates)}

    return {
        "applied": True,
        "preview_hash": expected,
        "applied_count": len(applied),
        "entries": applied,
        "sheet": sheet_result,
        "journal": str(journal_path) if journal_path else "",
        "idempotent_rerun": "a second plan with the same cells produces no changes",
    }
