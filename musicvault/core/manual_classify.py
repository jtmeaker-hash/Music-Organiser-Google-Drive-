"""Unified manual parent-genre + subgenre classification from the Tracks sheet.

This extends the v2.1.4 subgenre sync rather than creating a second pipeline. One row can carry an
explicit ``User Genre`` and/or ``User Subgenre``; the preview validates them atomically, explains
what will be locked, and refuses to silently drop a component of an existing pair.

Guarantees:

* a blank cell means "no intent change" — it never unlocks a stored decision;
* the legacy machine ``Genre``/``Subgenre`` cells are never read as user intent;
* a parent change that would contradict an existing user-locked subgenre is a hold unless the same
  row supplies a compatible subgenre (an explicit coordinated correction);
* duplicate, missing, stale, out-of-scope and unknown-taxonomy rows are holds;
* apply persists only ``USER_LOCKED`` field decisions, in one transaction, with a JSONL journal;
* no Sheet cell, Drive object or file is written or moved here. Routing is a *preview* only and
  requires the existing fresh validation and separately approved move execution.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .sheet_setup import (
    MANUAL_HEADERS,
    USER_GENRE_HEADER,
    USER_OWNED_HEADERS,
)
from .subgenre_sync import (
    SUBGENRE_SYNC_APPLY_ENABLED,
    USER_SUBGENRE_HEADER,
    USER_CONFIRMED_REASON,
)
from .validation import plan_validation

MANUAL_CLASSIFY_VERSION = "v2.1.5"
MANUAL_CLASSIFY_APPLY_ENABLED = "MANUAL_CLASSIFY_APPLY_ENABLED"
GENRE_CONFIRMED_REASON = "user_confirmed_sheet_genre"

_ACCEPTED_CONFIDENCE = ("HIGH", "MEDIUM")


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_manual_columns(headers: Sequence[Any]) -> Dict[str, Any]:
    """Locate every owned column by exact normalized header text."""
    normalized = [_norm(h) for h in headers]
    found: Dict[str, int] = {}
    duplicates: Dict[str, List[int]] = {}
    for name in MANUAL_HEADERS:
        key = _norm(name)
        matches = [i for i, label in enumerate(normalized) if label == key]
        if len(matches) > 1:
            duplicates[name] = matches
        elif matches:
            found[name] = matches[0]
    return {
        "headers": list(headers),
        "columns": found,
        "duplicates": duplicates,
        "user_genre_col": found.get(USER_GENRE_HEADER),
        "user_subgenre_col": found.get(USER_SUBGENRE_HEADER),
        "missing_headers": [name for name in MANUAL_HEADERS if name not in found],
        "has_any_user_column": USER_GENRE_HEADER in found or USER_SUBGENRE_HEADER in found,
    }


def _raw_cell(
    data_rows: Sequence[Sequence[Any]],
    row_num: int,
    column: Optional[int],
    fallback_row: Sequence[Any] = (),
) -> str:
    if column is None:
        return ""
    raw = list(data_rows[row_num - 2]) if 0 <= row_num - 2 < len(data_rows) else list(fallback_row)
    return str(raw[column] or "").strip() if int(column) < len(raw) else ""


def _field(record: Dict[str, Any], name: str) -> Dict[str, Any]:
    value = (record.get("fields") or {}).get(name)
    return value if isinstance(value, dict) else {}


def _accepted(record: Dict[str, Any], name: str) -> str:
    item = _field(record, name)
    confidence = str(item.get("confidence") or "").upper()
    if confidence not in _ACCEPTED_CONFIDENCE:
        return ""
    return str(item.get("value") or "").strip()


def _locked_value(record: Dict[str, Any], name: str) -> str:
    if name not in (record.get("user_confirmed_fields") or []):
        return ""
    return str(_field(record, name).get("value") or "").strip()


def destination_preview(parent: str, subgenre: str = "") -> Dict[str, Any]:
    """Read-only destination preview. It never creates a folder or authorizes a move."""
    if not parent:
        return {
            "path": "",
            "status": "no_parent",
            "requires_move_execution": False,
            "authorizes_move": False,
            "note": "no accepted or explicit parent; nothing can be routed",
        }
    segments = ["Vault", parent] + ([subgenre] if subgenre else [])
    return {
        "path": "/".join(segments) + "/",
        "segments": segments,
        "status": "preview_only",
        "requires_fresh_validation": True,
        "requires_move_approval": True,
        "authorizes_move": False,
        "note": (
            "parent-only routing is allowed without a subgenre; the existing fresh validation, "
            "identity/version/root/collision checks and a separately approved move execution still apply"
        ),
    }


def plan_manual_classification(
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
    """Build a pure read-only plan for explicit parent and/or subgenre intent."""
    columns = resolve_manual_columns(headers)
    validation = plan_validation(db, config, scope="library", sample_limit=0)
    records = {str(r.get("file_id") or ""): r for r in validation.get("records") or []}

    changes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    unchanged = 0
    rows_with_intent = 0
    rows_considered = 0

    for name, positions in sorted(columns["duplicates"].items()):
        holds.append(
            {
                "file_id": "",
                "row": 1,
                "action": "duplicate_owned_header",
                "header": name,
                "positions": positions,
                "reason": "the owned header appears more than once; a cell cannot be addressed safely",
            }
        )

    for file_id in sorted(unique_rows_by_id):
        if max_rows is not None and rows_considered >= max_rows:
            break
        row_num, canonical_row = unique_rows_by_id[file_id]
        user_genre_raw = _raw_cell(data_rows, row_num, columns["user_genre_col"], canonical_row)
        user_sub_raw = _raw_cell(data_rows, row_num, columns["user_subgenre_col"], canonical_row)
        if not user_genre_raw and not user_sub_raw:
            unchanged += 1
            rows_considered += 1
            continue
        rows_with_intent += 1
        record = records.get(file_id)
        if record is None:
            holds.append(
                {
                    "file_id": file_id,
                    "row": row_num,
                    "action": "not_in_inventory",
                    "reason": "Drive ID has no reconciled track record; no decision can be validated",
                }
            )
            rows_considered += 1
            continue

        accepted_parent = canonical_genre(_accepted(record, "genre"))
        accepted_sub = canonical_subgenre(_accepted(record, "subgenre"))
        locked_parent = canonical_genre(_locked_value(record, "genre"))
        locked_sub = canonical_subgenre(_locked_value(record, "subgenre"))
        identity = record.get("identity") or {}
        entry = {
            "file_id": file_id,
            "row": row_num,
            "artist": str(identity.get("artist") or ""),
            "title": str(record.get("name") or ""),
            "accepted_parent": accepted_parent,
            "accepted_subgenre": accepted_sub,
            "locked_parent": locked_parent,
            "locked_subgenre": locked_sub,
            "user_genre": user_genre_raw,
            "user_subgenre": user_sub_raw,
            "scope_state": str(record.get("scope_state") or ""),
            "content_version": str(record.get("version") or ""),
        }
        if str(record.get("scope_state") or "") != "included":
            holds.append(
                {
                    **entry,
                    "action": "out_of_scope",
                    "reason": f"scope state is {entry['scope_state'] or 'unknown'}; explicit intent cannot override it",
                }
            )
            rows_considered += 1
            continue

        new_parent = ""
        if user_genre_raw:
            new_parent = canonical_genre(user_genre_raw)
            if not new_parent:
                holds.append(
                    {
                        **entry,
                        "action": "unknown_parent_genre",
                        "reason": (
                            f"'{user_genre_raw}' is not a configured parent genre; extend the reviewed "
                            "taxonomy explicitly rather than inventing a folder"
                        ),
                    }
                )
                rows_considered += 1
                continue
        new_sub = ""
        if user_sub_raw:
            new_sub = canonical_subgenre(user_sub_raw)
            if not new_sub:
                holds.append(
                    {
                        **entry,
                        "action": "unknown_subgenre",
                        "reason": (
                            f"'{user_sub_raw}' is not a configured subgenre; map it explicitly in the "
                            "reviewed taxonomy"
                        ),
                    }
                )
                rows_considered += 1
                continue

        if new_parent and new_sub and SUBGENRE_PARENT.get(new_sub) != new_parent:
            holds.append(
                {
                    **entry,
                    "action": "incompatible_pair",
                    "new_parent": new_parent,
                    "new_subgenre": new_sub,
                    "implied_parent": SUBGENRE_PARENT.get(new_sub, ""),
                    "reason": "the explicit parent and subgenre do not form a configured compatible pair",
                }
            )
            rows_considered += 1
            continue

        # Resolve the effective subgenre when only the parent is supplied. It must not contradict
        # the new parent, and an existing lock must never be silently dropped.
        effective_sub = new_sub or accepted_sub or locked_sub
        if new_parent and not new_sub and effective_sub and SUBGENRE_PARENT.get(effective_sub) != new_parent:
            holds.append(
                {
                    **entry,
                    "action": (
                        "locked_subgenre_conflicts_with_parent"
                        if locked_sub
                        else "parent_change_conflicts_with_subgenre"
                    ),
                    "new_parent": new_parent,
                    "existing_subgenre": effective_sub,
                    "implied_parent": SUBGENRE_PARENT.get(effective_sub, ""),
                    "reason": (
                        "changing the parent would contradict an existing locked subgenre; supply a "
                        "compatible subgenre in the same row as an explicit coordinated correction"
                    ),
                }
            )
            rows_considered += 1
            continue

        if new_sub and not new_parent:
            implied_parent = SUBGENRE_PARENT.get(new_sub, "")
            if not accepted_parent:
                holds.append(
                    {
                        **entry,
                        "action": "parent_missing",
                        "new_subgenre": new_sub,
                        "implied_parent": implied_parent,
                        "reason": "no accepted parent genre; set User Genre in the same row to classify atomically",
                    }
                )
                rows_considered += 1
                continue
            if implied_parent != accepted_parent:
                holds.append(
                    {
                        **entry,
                        "action": "parent_mismatch",
                        "new_subgenre": new_sub,
                        "implied_parent": implied_parent,
                        "reason": (
                            f"{new_sub} belongs to {implied_parent}, not the accepted parent "
                            f"{accepted_parent}; change both cells in the same row if the parent is wrong"
                        ),
                    }
                )
                rows_considered += 1
                continue
            new_parent = accepted_parent

        target_parent = new_parent or locked_parent or accepted_parent
        target_sub = new_sub or (accepted_sub if target_parent == accepted_parent else "")
        parent_changed = bool(new_parent and new_parent != (locked_parent or accepted_parent))
        sub_changed = bool(new_sub and new_sub != (locked_sub or accepted_sub))

        if not parent_changed and not sub_changed:
            unchanged += 1
            rows_considered += 1
            continue
        action = "set_pair" if parent_changed and sub_changed else (
            "set_parent" if parent_changed else "set_subgenre"
        )
        changes.append(
            {
                **entry,
                "action": action,
                "new_parent": target_parent,
                "new_subgenre": target_sub,
                "changed_fields": [f for f, changed in (("genre", parent_changed), ("subgenre", sub_changed)) if changed],
                "reason": (
                    "explicit user classification; the pair is validated before either half is locked"
                ),
                "destination_preview": destination_preview(target_parent, target_sub),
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
        "rows_with_intent": rows_with_intent,
        "changes": len([c for c in changes if c["action"] == "set_subgenre"]),
        "parent_changes": len([c for c in changes if "genre" in c["changed_fields"]]),
        "pair_changes": len([c for c in changes if c["action"] == "set_pair"]),
        "unchanged": unchanged,
        "holds": len(holds),
    }
    payload = {
        "version": MANUAL_CLASSIFY_VERSION,
        "sheet_title": sheet_title,
        "rows": rows_considered,
        "columns": columns,
        "changes": [
            {
                "file_id": c["file_id"],
                "row": c["row"],
                "new_parent": c.get("new_parent"),
                "new_subgenre": c.get("new_subgenre"),
                "changed_fields": c.get("changed_fields"),
                "action": c["action"],
            }
            for c in changes
        ],
        "holds": [{k: h.get(k) for k in ("file_id", "row", "action")} for h in holds],
        "taxonomy": sorted(SUBGENRE_PARENT.items()),
    }
    return {
        "version": MANUAL_CLASSIFY_VERSION,
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "sheet_title": sheet_title,
        "columns": columns,
        "user_columns_present": list(USER_OWNED_HEADERS),
        "missing_headers": list(columns["missing_headers"]),
        "changes": changes,
        "holds": holds,
        "counts": counts,
        "preview_hash": _digest(payload),
        "routing_policy": {
            "accepted_parent_without_subgenre": "Vault/<Parent>/",
            "accepted_parent_with_compatible_subgenre": "Vault/<Parent>/<Subgenre>/",
            "missing_key_does_not_block_parent_only": True,
            "preview_only": True,
            "authorizes_move": False,
        },
        "apply_contract": {
            "requires": "matching preview_hash, SUBGENRE_SYNC_APPLY_ENABLED=true, DRY_RUN=false and a journal",
            "writes": "field_decisions USER_LOCKED genre/subgenre rows in one transaction",
            "never": "deletes rows, writes Sheet cells, creates folders or moves files",
        },
    }


def _gate(config: Any, allow_writes: bool) -> bool:
    if allow_writes:
        return True
    dry_run = bool(getattr(config, "dry_run", True))
    if dry_run:
        return False
    for key in (MANUAL_CLASSIFY_APPLY_ENABLED, SUBGENRE_SYNC_APPLY_ENABLED):
        try:
            if bool(config.get_bool(key, False)):
                return True
        except Exception:
            if bool(getattr(config, key.lower(), False)):
                return True
    return False


def apply_manual_classification(
    db: Any,
    config: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[str] = None,
    allow_writes: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Persist the previewed explicit classifications as USER_LOCKED decisions."""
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
    if not _gate(config, allow_writes):
        return {
            "applied": False,
            "refused": "apply_disabled",
            "detail": (
                f"Set {SUBGENRE_SYNC_APPLY_ENABLED}=true (or {MANUAL_CLASSIFY_APPLY_ENABLED}=true) "
                "and DRY_RUN=false, and pass the explicit apply switch"
            ),
            "writes": 0,
        }
    changes = [c for c in plan.get("changes") or [] if c.get("changed_fields")]
    if changes and not journal_path:
        return {
            "applied": False,
            "refused": "journal_required",
            "detail": "refusing an unauditable write; supply a journal path",
            "writes": 0,
        }

    stamp = _utc_iso(now)
    journal = Path(journal_path) if journal_path else None
    if journal is not None:
        journal.parent.mkdir(parents=True, exist_ok=True)
    applied: List[Dict[str, Any]] = []
    with closing(db._get_connection()) as conn:
        # Validate every pair before the first write. A conflicting lock aborts the whole apply,
        # never one half of a pair.
        for change in changes:
            file_id = str(change["file_id"])
            rows = conn.execute(
                "SELECT field_name, value, level, state, reason FROM field_decisions WHERE file_id=? "
                "AND field_name IN ('genre','subgenre')",
                (file_id,),
            ).fetchall()
            existing = {
                str(r["field_name"]): {
                    "value": str(r["value"] or ""),
                    "level": str(r["level"] or ""),
                    "state": str(r["state"] or ""),
                    "reason": str(r["reason"] or ""),
                }
                for r in rows
            }
            new_parent = canonical_genre(str(change.get("new_parent") or ""))
            new_sub = canonical_subgenre(str(change.get("new_subgenre") or ""))
            locked_sub = ""
            if str(existing.get("subgenre", {}).get("state") or "") == "USER_LOCKED":
                locked_sub = canonical_subgenre(str(existing.get("subgenre", {}).get("value") or ""))
            if "genre" in change["changed_fields"] and locked_sub:
                if not new_sub or SUBGENRE_PARENT.get(new_sub) != new_parent:
                    return {
                        "applied": False,
                        "refused": "user_override_conflicts",
                        "file_id": file_id,
                        "detail": (
                            "changing the parent would orphan an existing USER_LOCKED subgenre; supply "
                            "a compatible subgenre in the same row"
                        ),
                        "writes": 0,
                    }
            if new_parent and new_sub and SUBGENRE_PARENT.get(new_sub) != new_parent:
                return {
                    "applied": False,
                    "refused": "incompatible_pair",
                    "file_id": file_id,
                    "writes": 0,
                }

        for change in changes:
            file_id = str(change["file_id"])
            for field in change["changed_fields"]:
                value = str(change.get("new_parent") if field == "genre" else change.get("new_subgenre") or "")
                if not value:
                    continue
                before_rows = conn.execute(
                    "SELECT value, level, state, reason FROM field_decisions WHERE file_id=? AND field_name=?",
                    (file_id, field),
                ).fetchall()
                before = (
                    {k: str(before_rows[0][k] or "") for k in ("value", "level", "state", "reason")}
                    if before_rows
                    else None
                )
                reason = GENRE_CONFIRMED_REASON if field == "genre" else USER_CONFIRMED_REASON
                conn.execute(
                    "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                    "VALUES (?, ?, ?, 'USER', 'USER_LOCKED', ?, ?) "
                    "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                    "value=excluded.value, level=excluded.level, state=excluded.state, "
                    "reason=excluded.reason, updated_utc=excluded.updated_utc",
                    (file_id, field, value, reason, stamp),
                )
                entry = {
                    "utc": stamp,
                    "file_id": file_id,
                    "field": field,
                    "before": before,
                    "after": {
                        "value": value,
                        "level": "USER",
                        "state": "USER_LOCKED",
                        "reason": reason,
                    },
                    "identity_artist": str(change.get("artist") or ""),
                    "identity_title": str(change.get("title") or ""),
                    "content_version": str(change.get("content_version") or ""),
                    "approval_hash": expected,
                    "outcome": "applied",
                }
                applied.append(entry)
                if journal is not None:
                    with closing(journal.open("a", encoding="utf-8")) as handle:
                        handle.write(json.dumps(entry, sort_keys=True) + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
        conn.commit()

    return {
        "applied": True,
        "preview_hash": expected,
        "applied_count": len(applied),
        "entries": applied,
        "sheet": {
            "state": "skipped_no_writer",
            "detail": "explicit intent is read from the Sheet; this command never writes a Tracks cell",
        },
        "routing": {
            "preview_only": True,
            "note": "re-run validate/move-plan after this lock; a separate move approval is still required",
        },
        "journal": str(journal_path) if journal_path else "",
    }
