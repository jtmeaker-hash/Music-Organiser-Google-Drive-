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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .genre import (
    SUBGENRE_PARENT,
    canonical_genre,
    canonical_subgenre,
    subgenre_review_marker,
)
from .owner_taxonomy import (
    POLICY_DEFAULT,
    normalize_owner_taxonomy_policy,
    owner_taxonomy_policy_from_config,
    resolve_organisation_route,
)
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

MANUAL_CLASSIFY_VERSION = "v2.2.2"
MANUAL_SUBGENRE_MODE = "manual_subgenre_confirmation"
MANUAL_PARENT_MODE = "manual_parent_confirmation"
MANUAL_CLASSIFY_APPLY_ENABLED = "MANUAL_CLASSIFY_APPLY_ENABLED"
GENRE_CONFIRMED_REASON = "user_confirmed_sheet_genre"
PARENT_CONFIRMED_REASON = "user_confirmed_manual_parent"
SUBGENRE_CONFIRMED_REASON = "user_confirmed_manual_subgenre"

# A parent genre may come from an explicit user lock, a verified/high decision or a provisional
# medium decision. A provisional parent is usable as *context* for an explicit subgenre
# confirmation, but this workflow never promotes/relabels the parent itself.
_ACCEPTED_PARENT_STATES = (
    "USER_LOCKED",
    "HIGH_LOCKED",
    "ACCEPTED",
    "VERIFIED",
    "MEDIUM_PROVISIONAL",
)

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


def destination_preview(
    parent: str,
    subgenre: str = "",
    *,
    owner_taxonomy_policy: Any = POLICY_DEFAULT,
) -> Dict[str, Any]:
    """Read-only destination preview. It never creates a folder or authorizes a move."""
    if not parent:
        return {
            "path": "",
            "status": "no_parent",
            "requires_move_execution": False,
            "authorizes_move": False,
            "note": "no accepted or explicit parent; nothing can be routed",
        }
    norm_policy = normalize_owner_taxonomy_policy(owner_taxonomy_policy)
    org = resolve_organisation_route(
        policy=norm_policy,
        parent_eligible=True,
        musical_parent=parent,
        musical_subgenre=subgenre,
        raw_genre_label=parent,
        manual_ok=True,
    )
    if org["override_applied"]:
        segments = ["Vault", str(org["org_parent"]), str(org["org_subgenre"])]
    else:
        segments = ["Vault", parent] + ([subgenre] if subgenre else [])
    preview: Dict[str, Any] = {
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
    if norm_policy != POLICY_DEFAULT:
        preview["organisation"] = org
    return preview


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
    file_ids: Optional[Sequence[str]] = None,
    owner_taxonomy_policy: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a pure read-only plan for explicit parent and/or subgenre intent.

    When ``file_ids`` is provided, only those exact Drive file IDs are eligible to be planned;
    pending manual selections on other rows in the Tracks sheet are explicitly left untouched.
    """
    columns = resolve_manual_columns(headers)
    validation = plan_validation(db, config, scope="library", sample_limit=0)
    records = {str(r.get("file_id") or ""): r for r in validation.get("records") or []}
    eff_org_policy = (
        normalize_owner_taxonomy_policy(owner_taxonomy_policy)
        if owner_taxonomy_policy is not None
        else owner_taxonomy_policy_from_config(config)
    )
    allowlist: Optional[List[str]] = None
    allowlist_set: Optional[set] = None
    if file_ids is not None:
        allowlist = sorted({str(f).strip() for f in file_ids if str(f).strip()})
        allowlist_set = set(allowlist)

    changes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    unchanged = 0
    rows_with_intent = 0
    rows_considered = 0
    skipped_unselected_intent_rows = 0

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
        if allowlist_set is not None and file_id not in allowlist_set:
            row_num_skip, canonical_row_skip = unique_rows_by_id[file_id]
            ug_skip = _raw_cell(data_rows, row_num_skip, columns["user_genre_col"], canonical_row_skip)
            us_skip = _raw_cell(data_rows, row_num_skip, columns["user_subgenre_col"], canonical_row_skip)
            if ug_skip or us_skip:
                skipped_unselected_intent_rows += 1
            continue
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
                "destination_preview": destination_preview(
                    target_parent, target_sub, owner_taxonomy_policy=eff_org_policy
                ),
            }
        )
        rows_considered += 1

    if allowlist is not None:
        dup_map = duplicate_ids or {}
        for req_fid in allowlist:
            if req_fid not in unique_rows_by_id and req_fid not in dup_map:
                holds.append(
                    {
                        "file_id": req_fid,
                        "row": 0,
                        "action": "not_in_tracks_sheet",
                        "reason": "allowlisted Drive ID is not present in the Tracks sheet",
                    }
                )

    for file_id, rows in sorted((duplicate_ids or {}).items()):
        if allowlist_set is not None and file_id not in allowlist_set:
            continue
        holds.append(
            {
                "file_id": file_id,
                "row": rows[0] if rows else 0,
                "rows": list(rows),
                "action": "duplicate_drive_id",
                "reason": "ambiguous Drive ID appears on multiple rows; no row can be selected safely",
            }
        )
    if allowlist_set is None:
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
    if allowlist is not None:
        counts["allowlist_requested"] = len(allowlist)
        counts["skipped_unselected_intent_rows"] = skipped_unselected_intent_rows
    payload: Dict[str, Any] = {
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
    if allowlist is not None:
        payload["allowlist_file_ids"] = allowlist
    result: Dict[str, Any] = {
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
            "owner_taxonomy_policy": eff_org_policy,
            "preview_only": True,
            "authorizes_move": False,
        },
        "apply_contract": {
            "requires": "matching preview_hash, SUBGENRE_SYNC_APPLY_ENABLED=true, DRY_RUN=false and a journal",
            "writes": "field_decisions USER_LOCKED genre/subgenre rows in one transaction",
            "never": "deletes rows, writes Sheet cells, creates folders or moves files",
        },
    }
    if allowlist is not None:
        result["allowlist_file_ids"] = allowlist
    return result


def _classification_state(db: Any, file_id: str) -> Dict[str, Dict[str, str]]:
    """Read the current genre/subgenre decision rows for one exact file ID (read-only)."""
    with closing(db._get_connection()) as conn:
        rows = conn.execute(
            "SELECT field_name, value, level, state, reason FROM field_decisions "
            "WHERE file_id=? AND field_name IN ('genre','subgenre')",
            (str(file_id),),
        ).fetchall()
    return {
        str(row["field_name"]): {
            "value": str(row["value"] or ""),
            "level": str(row["level"] or ""),
            "state": str(row["state"] or ""),
            "reason": str(row["reason"] or ""),
        }
        for row in rows
    }


def _accepted_parent(state: Mapping[str, Any]) -> str:
    row = state.get("genre") or {}
    if str(row.get("state") or "").upper() not in _ACCEPTED_PARENT_STATES:
        return ""
    return canonical_genre(str(row.get("value") or ""))


def _locked_subgenre(state: Mapping[str, Any]) -> str:
    row = state.get("subgenre") or {}
    if str(row.get("state") or "").upper() != "USER_LOCKED":
        return ""
    return canonical_subgenre(str(row.get("value") or ""))


def _confirmation_items(confirmations: Any) -> List[Dict[str, str]]:
    """Normalise ``[(file_id, subgenre)]`` or record mappings without inventing an ID/value."""
    items: List[Dict[str, str]] = []
    for raw in confirmations or []:
        if isinstance(raw, Mapping):
            file_id = str(raw.get("file_id") or raw.get("drive_id") or "").strip()
            subgenre = str(raw.get("subgenre") or raw.get("new_subgenre") or "").strip()
            accepted_parent = str(raw.get("accepted_parent") or "").strip()
        else:
            try:
                file_id, subgenre = raw[0], raw[1]
            except Exception:
                continue
            file_id, subgenre, accepted_parent = str(file_id).strip(), str(subgenre).strip(), ""
        items.append(
            {
                "file_id": file_id,
                "subgenre": subgenre,
                "accepted_parent": accepted_parent,
            }
        )
    return items


def plan_manual_subgenre_confirmation(
    db: Any,
    confirmations: Any,
    *,
    config: Any = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Preview a general subgenre-only manual confirmation (no hardcoded production IDs).

    Each confirmation is an exact ``(file_id, subgenre)`` pair. The taxonomy must recognise the
    value and the implied parent must agree with the track's current accepted/locked parent. A
    missing or incompatible parent is a hold, never an invented parent. A previously locked
    subgenre may be explicitly replaced; unrelated fields are never read as intent or written.

    The preview is pure and deterministic: it never writes a database row, Sheet cell or Drive
    object. Apply binds to :func:`apply_manual_subgenre_confirmation` through the returned hash.
    """
    items = _confirmation_items(confirmations)
    seen: Dict[str, int] = {}
    changes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []

    for item in items:
        file_id = item["file_id"]
        raw_sub = item["subgenre"]
        if not file_id:
            holds.append({"file_id": "", "reason": "missing_file_id", "detail": "an exact Drive ID is required"})
            continue
        if file_id in seen:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "duplicate_file_id",
                    "detail": f"the exact Drive ID appears more than once (positions {seen[file_id]}, {len(changes) + len(holds) + 1})",
                }
            )
            continue
        seen[file_id] = len(changes) + len(holds) + 1

        canonical = canonical_subgenre(raw_sub)
        if not canonical:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "unknown_subgenre",
                    "detail": (
                        f"{raw_sub!r} is not a configured subgenre; add it to the reviewed taxonomy "
                        "rather than inventing a folder"
                    ),
                }
            )
            continue
        implied_parent = SUBGENRE_PARENT.get(canonical, "")
        if not implied_parent:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "subgenre_parent_unconfigured",
                    "detail": f"{canonical} has no configured parent genre",
                }
            )
            continue

        state = _classification_state(db, file_id)
        parent = canonical_genre(item["accepted_parent"]) or _accepted_parent(state)
        if not parent:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "parent_missing",
                    "detail": (
                        "no accepted or user-locked parent genre exists; confirm the parent first. "
                        f"{canonical} implies {implied_parent}, which is not invented here"
                    ),
                    "implied_parent": implied_parent,
                }
            )
            continue
        if parent != implied_parent:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "parent_mismatch",
                    "detail": (
                        f"{canonical} belongs to {implied_parent}, not the current accepted parent "
                        f"{parent}; correct the parent explicitly before locking this subgenre"
                    ),
                    "accepted_parent": parent,
                    "implied_parent": implied_parent,
                }
            )
            continue

        existing = state.get("subgenre") or {}
        existing_value = str(existing.get("value") or "")
        existing_locked = _locked_subgenre(state)
        if existing_locked and existing_locked == canonical:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "already_confirmed",
                    "detail": f"the user-locked subgenre is already {canonical}",
                    "subgenre": canonical,
                }
            )
            continue
        changes.append(
            {
                "file_id": file_id,
                "action": "set_subgenre",
                "subgenre": canonical,
                "raw_subgenre": raw_sub,
                "review_marker": subgenre_review_marker(raw_sub),
                "implied_parent": implied_parent,
                "accepted_parent": parent,
                "previous_subgenre": existing_value,
                "previous_subgenre_state": str(existing.get("state") or ""),
                "previous_subgenre_locked": existing_locked,
                "reason": (
                    "explicit operator subgenre confirmation; only the subgenre decision is locked"
                ),
            }
        )

    counts = {
        "requested": len(items),
        "changes": len(changes),
        "held": len(holds),
        "already_confirmed": sum(1 for h in holds if h["reason"] == "already_confirmed"),
        "review_markers": sum(1 for c in changes if c.get("review_marker")),
    }
    payload = {
        "version": MANUAL_CLASSIFY_VERSION,
        "mode": MANUAL_SUBGENRE_MODE,
        "changes": [
            {
                key: change.get(key)
                for key in (
                    "file_id",
                    "action",
                    "subgenre",
                    "raw_subgenre",
                    "review_marker",
                    "implied_parent",
                    "accepted_parent",
                    "previous_subgenre",
                    "previous_subgenre_state",
                )
            }
            for change in changes
        ],
        "holds": holds,
        "counts": counts,
    }
    return {
        "version": MANUAL_CLASSIFY_VERSION,
        "mode": MANUAL_SUBGENRE_MODE,
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "changes": changes,
        "holds": holds,
        "counts": counts,
        "taxonomy": sorted(SUBGENRE_PARENT.items()),
        "preview_hash": _digest(payload),
        "apply_contract": {
            "requires": "matching preview_hash, an apply switch with DRY_RUN=false and a journal",
            "writes": "only field_decisions subgenre USER_LOCKED rows",
            "never": "writes genre, unrelated fields, Sheet cells, folders or Drive files",
            "idempotent": True,
        },
    }


def apply_manual_subgenre_confirmation(
    db: Any,
    config: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[str] = None,
    allow_writes: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Lock only the previewed subgenre rows, after an exact approval.

    Re-validates the parent and taxonomy inside the write transaction. Re-applying the same plan is
    idempotent: an already-identical USER_LOCKED subgenre is skipped, not rewritten, and no other
    field is touched.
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
    if str(plan.get("mode") or "") != MANUAL_SUBGENRE_MODE:
        return {"applied": False, "refused": "wrong_plan_mode", "writes": 0}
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
    changes = list(plan.get("changes") or [])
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
    skipped: List[Dict[str, Any]] = []

    with closing(db._get_connection()) as conn:
        # Validate every change before the first write. A stale or incompatible item aborts the
        # whole apply, never a partially updated set.
        for change in changes:
            file_id = str(change.get("file_id") or "")
            target = canonical_subgenre(str(change.get("subgenre") or ""))
            implied = SUBGENRE_PARENT.get(target, "")
            if not file_id or not target or not implied:
                return {
                    "applied": False,
                    "refused": "invalid_plan_change",
                    "file_id": file_id,
                    "writes": 0,
                }
            state = _classification_state(db, file_id)
            parent = _accepted_parent(state)
            if not parent:
                return {
                    "applied": False,
                    "refused": "parent_missing",
                    "file_id": file_id,
                    "writes": 0,
                }
            if parent != implied:
                return {
                    "applied": False,
                    "refused": "parent_mismatch",
                    "file_id": file_id,
                    "implied_parent": implied,
                    "accepted_parent": parent,
                    "writes": 0,
                }

        for change in changes:
            file_id = str(change["file_id"])
            target = canonical_subgenre(str(change.get("subgenre") or ""))
            state = _classification_state(db, file_id)
            if _locked_subgenre(state) == target:
                skipped.append(
                    {
                        "file_id": file_id,
                        "field": "subgenre",
                        "value": target,
                        "reason": "already_confirmed",
                    }
                )
                continue
            before_row = state.get("subgenre") or {}
            before = (
                {
                    "value": str(before_row.get("value") or ""),
                    "level": str(before_row.get("level") or ""),
                    "state": str(before_row.get("state") or ""),
                    "reason": str(before_row.get("reason") or ""),
                }
                if before_row
                else None
            )
            conn.execute(
                "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                "VALUES (?, 'subgenre', ?, 'USER', 'USER_LOCKED', ?, ?) "
                "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                "value=excluded.value, level=excluded.level, state=excluded.state, "
                "reason=excluded.reason, updated_utc=excluded.updated_utc",
                (file_id, target, SUBGENRE_CONFIRMED_REASON, stamp),
            )
            entry = {
                "utc": stamp,
                "file_id": file_id,
                "field": "subgenre",
                "before": before,
                "after": {
                    "value": target,
                    "level": "USER",
                    "state": "USER_LOCKED",
                    "reason": SUBGENRE_CONFIRMED_REASON,
                },
                "accepted_parent": str(change.get("accepted_parent") or ""),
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
        "skipped_count": len(skipped),
        "noop": not applied,
        "entries": applied,
        "skipped": skipped,
        "sheet": {
            "state": "skipped_no_writer",
            "detail": "the existing Sheet subgenre cell is retained; only the durable subgenre lock changed",
        },
        "journal": str(journal_path) if journal_path else "",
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
    plan_allowlist = plan.get("allowlist_file_ids")
    if plan_allowlist is not None:
        allowed_set = {str(f).strip() for f in plan_allowlist if str(f).strip()}
        for change in changes:
            fid = str(change.get("file_id") or "").strip()
            if fid not in allowed_set:
                return {
                    "applied": False,
                    "refused": "unallowlisted_file_id",
                    "file_id": fid,
                    "detail": "file_id is not in the plan's exact allowlist",
                    "writes": 0,
                }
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


def _parent_confirmation_items(confirmations: Any) -> List[Dict[str, Any]]:
    """Normalise ``[(file_id, genre)]`` or record mappings without inventing an ID/value."""
    items: List[Dict[str, Any]] = []
    for raw in confirmations or []:
        if isinstance(raw, Mapping):
            file_id = str(raw.get("file_id") or raw.get("drive_id") or "").strip()
            genre = str(raw.get("genre") or raw.get("new_parent") or raw.get("parent") or "").strip()
            expected_before = str(raw.get("expected_before_genre") or "").strip()
            expected_row = int(raw.get("expected_sheet_row") or 0)
        else:
            try:
                file_id, genre = raw[0], raw[1]
            except Exception:
                continue
            file_id, genre, expected_before, expected_row = str(file_id).strip(), str(genre).strip(), "", 0
        items.append(
            {
                "file_id": file_id,
                "genre": genre,
                "expected_before_genre": expected_before,
                "expected_sheet_row": expected_row,
            }
        )
    return items


def _resolve_genre_header_col(headers: Sequence[Any]) -> Optional[int]:
    for i, h in enumerate(headers or []):
        if _norm(h) == "genre":
            return i
    return None


def plan_manual_parent_confirmation(
    db: Any,
    confirmations: Any,
    *,
    config: Any = None,
    headers: Optional[Sequence[Any]] = None,
    data_rows: Optional[Sequence[Sequence[Any]]] = None,
    unique_rows_by_id: Optional[Mapping[str, Tuple[int, Sequence[Any]]]] = None,
    allowlist_file_ids: Optional[Sequence[str]] = None,
    owner_taxonomy_policy: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Preview a narrow, exact-ID parent genre confirmation without touching unrelated tracks.

    Validates the exact Drive ID allowlist, configured parent taxonomy, optional Tracks sheet row
    and before-value check, and existing ``USER_LOCKED`` subgenre compatibility. Never modifies
    provider evidence, never writes unrelated fields, never writes Sheet cells, and never moves
    files.
    """
    items = _parent_confirmation_items(confirmations)
    eff_org_policy = (
        normalize_owner_taxonomy_policy(owner_taxonomy_policy)
        if owner_taxonomy_policy is not None
        else owner_taxonomy_policy_from_config(config)
    )
    allowlist = (
        sorted({str(f).strip() for f in allowlist_file_ids if str(f).strip()})
        if allowlist_file_ids is not None
        else sorted({i["file_id"] for i in items if i["file_id"]})
    )
    allowlist_set = set(allowlist)

    sheet_checked = headers is not None and unique_rows_by_id is not None
    sheet_cols = resolve_manual_columns(headers or []) if sheet_checked else {}
    sheet_genre_col = _resolve_genre_header_col(headers or []) if sheet_checked else None

    seen: Dict[str, int] = {}
    changes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []

    for item in items:
        file_id = item["file_id"]
        raw_genre = item["genre"]
        expected_before = item["expected_before_genre"]
        expected_row = item["expected_sheet_row"]
        if not file_id:
            holds.append({"file_id": "", "reason": "missing_file_id", "detail": "an exact Drive ID is required"})
            continue
        if file_id in seen:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "duplicate_file_id",
                    "detail": f"the exact Drive ID appears more than once (positions {seen[file_id]}, {len(changes) + len(holds) + 1})",
                }
            )
            continue
        seen[file_id] = len(changes) + len(holds) + 1

        if file_id not in allowlist_set:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "unallowlisted_file_id",
                    "detail": "file_id is outside the explicit exact-ID allowlist",
                }
            )
            continue

        canonical = canonical_genre(raw_genre)
        if not canonical:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "unknown_parent_genre",
                    "detail": (
                        f"{raw_genre!r} is not a configured parent genre; extend the reviewed "
                        "taxonomy explicitly rather than inventing a folder"
                    ),
                }
            )
            continue

        track = db.get_track(file_id) if hasattr(db, "get_track") else None
        if track is None:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "not_in_inventory",
                    "detail": "Drive ID has no stored track record in the database",
                }
            )
            continue
        if getattr(track, "quarantined", False) or getattr(track, "content_stale", False):
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "stale_or_quarantined",
                    "detail": "track is quarantined or content_stale; refresh before locking",
                }
            )
            continue

        sheet_row = 0
        sheet_genre_before = ""
        sheet_user_genre_before = ""
        if sheet_checked:
            row_entry = (unique_rows_by_id or {}).get(file_id)
            if row_entry is None:
                holds.append(
                    {
                        "file_id": file_id,
                        "reason": "not_in_tracks_sheet",
                        "detail": "Drive ID was not uniquely found in the Tracks sheet",
                    }
                )
                continue
            sheet_row, canonical_row = int(row_entry[0]), row_entry[1]
            if expected_row and sheet_row != expected_row:
                holds.append(
                    {
                        "file_id": file_id,
                        "reason": "sheet_row_mismatch",
                        "detail": f"expected Tracks row {expected_row}, found row {sheet_row}",
                        "sheet_row": sheet_row,
                    }
                )
                continue
            sheet_genre_before = _raw_cell(data_rows or [], sheet_row, sheet_genre_col, canonical_row)
            sheet_user_genre_before = _raw_cell(
                data_rows or [], sheet_row, sheet_cols.get("user_genre_col"), canonical_row
            )

        state = _classification_state(db, file_id)
        existing_genre = state.get("genre") or {}
        existing_value = str(existing_genre.get("value") or "")
        existing_state = str(existing_genre.get("state") or "")
        existing_locked_genre = canonical_genre(existing_value) if existing_state.upper() == "USER_LOCKED" else ""
        locked_sub = _locked_subgenre(state)

        if expected_before:
            norm_exp = canonical_genre(expected_before) or expected_before
            observed = {
                v
                for v in (
                    canonical_genre(existing_value) or existing_value,
                    canonical_genre(sheet_genre_before) or sheet_genre_before,
                    canonical_genre(sheet_user_genre_before) or sheet_user_genre_before,
                )
                if v
            }
            if observed and norm_exp not in observed:
                holds.append(
                    {
                        "file_id": file_id,
                        "reason": "before_value_mismatch",
                        "detail": (
                            f"expected before-genre {expected_before!r}, observed {sorted(observed)}"
                        ),
                        "sheet_row": sheet_row,
                        "sheet_genre_before": sheet_genre_before,
                        "previous_genre": existing_value,
                    }
                )
                continue

        if locked_sub and SUBGENRE_PARENT.get(locked_sub) != canonical:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "locked_subgenre_conflicts_with_parent",
                    "detail": (
                        f"existing USER_LOCKED subgenre {locked_sub!r} belongs to "
                        f"{SUBGENRE_PARENT.get(locked_sub, '')!r}, not {canonical!r}; coordinate "
                        "both fields via manual-classify instead"
                    ),
                    "locked_subgenre": locked_sub,
                    "new_parent": canonical,
                }
            )
            continue

        if existing_locked_genre and existing_locked_genre == canonical:
            holds.append(
                {
                    "file_id": file_id,
                    "reason": "already_confirmed",
                    "detail": f"the USER_LOCKED parent genre is already {canonical}",
                    "genre": canonical,
                    "sheet_row": sheet_row,
                }
            )
            continue

        meta = getattr(track, "metadata", None)
        changes.append(
            {
                "file_id": file_id,
                "name": str(getattr(track, "name", "") or ""),
                "artist": str(getattr(meta, "artist", "") or ""),
                "title": str(getattr(meta, "title", "") or ""),
                "action": "set_parent",
                "new_parent": canonical,
                "raw_genre": raw_genre,
                "previous_genre": existing_value,
                "previous_genre_state": existing_state,
                "locked_subgenre": locked_sub,
                "sheet_checked": sheet_checked,
                "sheet_row": sheet_row,
                "sheet_genre_before": sheet_genre_before,
                "sheet_user_genre_before": sheet_user_genre_before,
                "destination_preview": destination_preview(
                    canonical, locked_sub, owner_taxonomy_policy=eff_org_policy
                ),
                "reason": (
                    "explicit exact-ID operator parent genre confirmation; only the durable "
                    "USER_LOCKED genre decision is written, provider evidence stays intact"
                ),
            }
        )

    counts = {
        "requested": len(items),
        "changes": len(changes),
        "held": len(holds),
        "already_confirmed": sum(1 for h in holds if h["reason"] == "already_confirmed"),
    }
    payload = {
        "version": MANUAL_CLASSIFY_VERSION,
        "mode": MANUAL_PARENT_MODE,
        "allowlist_file_ids": allowlist,
        "sheet_checked": sheet_checked,
        "changes": [
            {
                key: change.get(key)
                for key in (
                    "file_id",
                    "action",
                    "new_parent",
                    "raw_genre",
                    "previous_genre",
                    "previous_genre_state",
                    "sheet_row",
                    "sheet_genre_before",
                    "sheet_user_genre_before",
                )
            }
            for change in changes
        ],
        "holds": holds,
        "counts": counts,
    }
    return {
        "version": MANUAL_CLASSIFY_VERSION,
        "mode": MANUAL_PARENT_MODE,
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "allowlist_file_ids": allowlist,
        "sheet_checked": sheet_checked,
        "changes": changes,
        "holds": holds,
        "counts": counts,
        "preview_hash": _digest(payload),
        "apply_contract": {
            "requires": (
                "matching preview_hash, exact allowlist, DRY_RUN=false, "
                "MANUAL_CLASSIFY_APPLY_ENABLED=true (or SUBGENRE_SYNC_APPLY_ENABLED=true), and a journal"
            ),
            "writes": "only field_decisions genre USER_LOCKED rows for allowlisted file IDs",
            "never": "modifies provider candidates, touches unrelated IDs/fields, writes Sheet cells or moves files",
            "idempotent": True,
        },
    }


def apply_manual_parent_confirmation(
    db: Any,
    config: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[str] = None,
    allow_writes: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Lock only the previewed exact-ID parent genre decisions after exact approval."""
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
    if str(plan.get("mode") or "") != MANUAL_PARENT_MODE:
        return {"applied": False, "refused": "wrong_plan_mode", "writes": 0}
    if not _gate(config, allow_writes):
        return {
            "applied": False,
            "refused": "apply_disabled",
            "detail": (
                f"Set {MANUAL_CLASSIFY_APPLY_ENABLED}=true (or {SUBGENRE_SYNC_APPLY_ENABLED}=true) "
                "and DRY_RUN=false, and pass the explicit apply switch"
            ),
            "writes": 0,
        }
    changes = list(plan.get("changes") or [])
    allowlist_set = {str(f).strip() for f in (plan.get("allowlist_file_ids") or []) if str(f).strip()}
    if changes and not allowlist_set:
        return {
            "applied": False,
            "refused": "allowlist_required",
            "detail": "exact-ID parent confirmation requires an explicit allowlist_file_ids",
            "writes": 0,
        }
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
    skipped: List[Dict[str, Any]] = []

    with closing(db._get_connection()) as conn:
        for change in changes:
            file_id = str(change.get("file_id") or "").strip()
            target = canonical_genre(str(change.get("new_parent") or ""))
            if not file_id or not target:
                return {
                    "applied": False,
                    "refused": "invalid_plan_change",
                    "file_id": file_id,
                    "writes": 0,
                }
            if file_id not in allowlist_set:
                return {
                    "applied": False,
                    "refused": "unallowlisted_file_id",
                    "file_id": file_id,
                    "writes": 0,
                }
            state = _classification_state(db, file_id)
            locked_sub = _locked_subgenre(state)
            if locked_sub and SUBGENRE_PARENT.get(locked_sub) != target:
                return {
                    "applied": False,
                    "refused": "locked_subgenre_conflicts_with_parent",
                    "file_id": file_id,
                    "locked_subgenre": locked_sub,
                    "new_parent": target,
                    "writes": 0,
                }

        for change in changes:
            file_id = str(change["file_id"]).strip()
            target = canonical_genre(str(change.get("new_parent") or ""))
            state = _classification_state(db, file_id)
            before_row = state.get("genre") or {}
            if (
                str(before_row.get("state") or "").upper() == "USER_LOCKED"
                and canonical_genre(str(before_row.get("value") or "")) == target
            ):
                skipped.append(
                    {
                        "file_id": file_id,
                        "field": "genre",
                        "value": target,
                        "reason": "already_confirmed",
                    }
                )
                continue
            before = (
                {
                    "value": str(before_row.get("value") or ""),
                    "level": str(before_row.get("level") or ""),
                    "state": str(before_row.get("state") or ""),
                    "reason": str(before_row.get("reason") or ""),
                }
                if before_row
                else None
            )
            conn.execute(
                "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                "VALUES (?, 'genre', ?, 'USER', 'USER_LOCKED', ?, ?) "
                "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                "value=excluded.value, level=excluded.level, state=excluded.state, "
                "reason=excluded.reason, updated_utc=excluded.updated_utc",
                (file_id, target, PARENT_CONFIRMED_REASON, stamp),
            )
            entry = {
                "utc": stamp,
                "file_id": file_id,
                "field": "genre",
                "before": before,
                "after": {
                    "value": target,
                    "level": "USER",
                    "state": "USER_LOCKED",
                    "reason": PARENT_CONFIRMED_REASON,
                },
                "sheet_row": int(change.get("sheet_row") or 0),
                "sheet_genre_before": str(change.get("sheet_genre_before") or ""),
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
        "skipped_count": len(skipped),
        "noop": not applied,
        "entries": applied,
        "skipped": skipped,
        "sheet": {
            "state": "skipped_no_writer",
            "detail": "provider evidence and Sheet cells are untouched; only the durable USER_LOCKED genre changed",
        },
        "routing": {
            "preview_only": True,
            "note": "re-run master-parent-plan / parent-route-batch-plan for this ID; separate move approval required",
        },
        "journal": str(journal_path) if journal_path else "",
    }
