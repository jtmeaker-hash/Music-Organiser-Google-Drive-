"""v2.2.3 operator subgenre placement workflow (manual Sheet selection → approved Vault moves).

The existing :mod:`musicvault.core.subgenre_sync` module turns an editable ``User Subgenre`` cell
into a durable ``USER_LOCKED`` field decision. That proves *what* the operator chose; it never moved
a file. This module completes the loop:

1. the operator selects or types a subgenre in the Tracks sheet's editable dropdown;
2. one read-only plan resolves every user selection to an exact Vault destination folder, including
   the folder that must be created, the live parent chain, and the manual-authority digest;
3. one explicit digest-bound approval (plus exact per-file IDs, and the exact folder keys) authorises
   execution;
4. execution creates only the approved missing subgenre folders (through the existing, journaled
   ``vault_folders`` creation contract), re-reads each file, its parent chain, the Sheet selection and
   the destination folder immediately before a single ``files.update`` PATCH, verifies the result by
   read-back, and only then commits local membership;
5. execution is resumable, refuses duplicate or concurrent runs, and never retries an unknown
   transport outcome.

Hard rules enforced here:

* **Only ``User Subgenre`` drives movement.** A machine suggestion (HDRR, catalogue, resolver) is
  displayed beside the user's choice and never creates work; a changed suggestion alone cannot move
  a track.
* **The parent genre is never changed.** A file outside ``Vault/<Parent>`` is held; moving it between
  parents is the separate parent-route workflow. A subgenre whose configured parent disagrees with
  the track's parent is held as an incompatible pair.
* **A correct nested placement is preserved.** A file already inside the destination folder or one
  of its descendants is an ``already_correct`` no-op, never flattened.
* **No folder is invented.** Folder names come from the canonical taxonomy (or an explicitly
  operator-defined subgenre that is already a valid canonical name); duplicates and malformed paths
  are held, not guessed.

The caller must not already hold :func:`musicvault.db_lock.database_lock` for the same database when
``use_database_lock=True`` (the default); pass ``use_database_lock=False`` if the CLI wrapper has
already acquired it.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..db_lock import database_lock
from .drive_moves import _readback_state, _write_journal, compute_rollback_sha256
from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre, validate_effective_pair
from .manual_state import build_manual_snapshot, snapshot_record, unavailable_snapshot
from .vault_folders import (
    STATUS_CREATE,
    STATUS_DUPLICATE_CONFLICT,
    STATUS_EXISTS,
    STATUS_UNKNOWN,
    build_nested_folder_map,
    canonical_destination,
    canonical_folder_name,
    execute_folder_creation,
    folder_key,
    plan_folder_creation,
)

SUBGENRE_WORKFLOW_VERSION = "v2.2.3"
SUBGENRE_PLAN_VERSION = 1
SUBGENRE_PLAN_MODE = "subgenre_move_plan"
SUBGENRE_ROLLBACK_MODE = "subgenre_move_rollback"
SUBGENRE_JOURNAL_KIND = "subgenre_move_execution"
SUBGENRE_ROLLBACK_JOURNAL_KIND = "subgenre_move_rollback"

SUBGENRE_BATCH_DEFAULT = 25
SUBGENRE_BATCH_HARD_CAP = 25
MAX_ANCESTRY_DEPTH = 32
SHEETS_DROPDOWN_LIMIT = 500

ACTION_MOVE = "move"
ACTION_CREATE_THEN_MOVE = "create_folder_then_move"
ACTION_ALREADY_CORRECT = "already_correct"
ACTION_HELD = "held"

_ACTIONABLE = (ACTION_MOVE, ACTION_CREATE_THEN_MOVE)
_VALID_SCOPES = ("all", "vault", "source")
_TERMINAL_ITEM_STATES = frozenset(
    {
        "moved",
        "already_correct",
        "failed",
        "conflict",
        "stale_plan",
        "held_recheck",
        "unknown_needs_reconcile",
        "skipped",
    }
)


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _hold(file_id: str, name: str, reason: str, detail: str = "") -> Dict[str, Any]:
    return {
        "file_id": str(file_id),
        "name": str(name or ""),
        "action": ACTION_HELD,
        "reason": str(reason),
        "detail": str(detail),
    }


# ---------------------------------------------------------------------------
# Editable Sheet dropdown
# ---------------------------------------------------------------------------


def build_editable_subgenre_dropdown(
    subgenres: Optional[Sequence[str]] = None,
    *,
    existing: Optional[Sequence[str]] = None,
    sheet_id: int = 0,
    column_index: int = 28,
    start_row_index: int = 1,
) -> Dict[str, Any]:
    """Sheets ``setDataValidation`` body for an *editable* User Subgenre dropdown.

    ``strict`` is deliberately ``False``: the operator may type a new subgenre (a valid user-defined
    value) instead of being trapped by a stale list. ``showCustomUi`` keeps the arrow visible. The
    server-side compatibility check in :func:`build_subgenre_move_plan` remains authoritative, so a
    typed value can never create a contradictory parent/subgenre pair or an unsafe folder name.

    Values are de-duplicated case-insensitively, canonicalised where the taxonomy knows them, and
    validated as single safe folder segments. A list longer than Sheets' 500-item validation limit is
    refused rather than silently truncated.
    """
    raw: List[str] = [str(v) for v in sorted(SUBGENRE_PARENT) if str(v).strip()]
    raw.extend(str(v) for v in (existing or []) if str(v).strip())
    raw.extend(str(v) for v in (subgenres or []) if str(v).strip())

    allowed: List[str] = []
    seen: set = set()
    rejected: List[Dict[str, str]] = []
    for value in raw:
        label = value.strip()
        canonical = canonical_subgenre(label)
        if canonical:
            label = canonical
        elif not canonical_folder_name(label):
            rejected.append({"value": value, "reason": "not a safe single folder segment"})
            continue
        elif any(ch in label for ch in ("/", "\\", "\x00")):
            rejected.append(
                {
                    "value": value,
                    "reason": "an unknown value cannot contain a path separator",
                }
            )
            continue
        key = _norm(label)
        if not key or key in seen:
            continue
        seen.add(key)
        allowed.append(label)
    if len(allowed) > SHEETS_DROPDOWN_LIMIT:
        raise ValueError(
            f"{len(allowed)} subgenre values exceed the Sheets validation limit of "
            f"{SHEETS_DROPDOWN_LIMIT}; resolve the taxonomy instead of truncating it"
        )
    return {
        "version": SUBGENRE_WORKFLOW_VERSION,
        "allowed_values": allowed,
        "rejected_values": rejected,
        "editable": True,
        "limit": SHEETS_DROPDOWN_LIMIT,
        "requests": [
            {
                "setDataValidation": {
                    "range": {
                        "sheetId": int(sheet_id),
                        "startRowIndex": int(start_row_index),
                        "startColumnIndex": int(column_index),
                        "endColumnIndex": int(column_index) + 1,
                    },
                    "rule": {
                        "condition": {
                            "type": "ONE_OF_LIST",
                            "values": [{"userEnteredValue": value} for value in allowed],
                        },
                        "showCustomUi": True,
                        # Editable by design: a new valid subgenre must not require a code change.
                        "strict": False,
                        "inputMessage": (
                            "Choose a subgenre, or type a configured one. The sync validates the "
                            "parent genre pair and never changes the parent genre."
                        ),
                    },
                }
            }
        ],
        "limitation": (
            "Google Sheets has no dependent dropdown primitive, so the flat list cannot filter by "
            "parent. The engine validates the parent/subgenre pair server-side before any move."
        ),
    }


# ---------------------------------------------------------------------------
# Evidence helpers
# ---------------------------------------------------------------------------


def _field_decision(db: Any, file_id: str, field_name: str) -> Dict[str, str]:
    try:
        with closing(db._get_connection()) as conn:
            row = conn.execute(
                "SELECT value, level, state, reason FROM field_decisions "
                "WHERE file_id=? AND field_name=?",
                (str(file_id), str(field_name)),
            ).fetchone()
    except Exception:
        return {}
    if row is None:
        return {}
    try:
        return {key: str(row[key] or "") for key in ("value", "level", "state", "reason")}
    except Exception:
        return {}


def _accepted_genre(db: Any, track: Any) -> Tuple[str, str]:
    """Return ``(canonical_parent, provenance)`` from persisted decisions only.

    A stored decision is authoritative. When the database has none (for example an upgraded library
    whose decisions were never materialised), a *unique* recording-specific parent is accepted, and
    anything ambiguous or absent stays empty so the plan holds instead of guessing.
    """
    decision = _field_decision(db, str(getattr(track, "file_id", "")), "genre")
    if decision.get("value"):
        canonical = canonical_genre(decision["value"])
        if canonical:
            return canonical, "field_decisions"
    try:
        from .rules import recording_specific_parents

        version = str(getattr(getattr(track, "metadata", None), "version", "") or "")
        parents = recording_specific_parents(
            list(db.get_candidates(str(getattr(track, "file_id", "")))), {"version": version}
        )
    except Exception:
        return "", ""
    if len(parents) == 1:
        return next(iter(parents)), "recording_specific"
    return "", ""


def _machine_suggestion(db: Any, file_id: str) -> Dict[str, str]:
    """The machine subgenre kept strictly separate from the operator's selection."""
    decision = _field_decision(db, file_id, "subgenre")
    if not decision.get("value"):
        return {"value": "", "state": "", "source": "", "reason": ""}
    user_owned = decision.get("state") == "USER_LOCKED"
    return {
        "value": canonical_subgenre(decision["value"]) or decision["value"],
        "state": decision.get("state", ""),
        "source": "user_locked" if user_owned else "field_decisions",
        "reason": decision.get("reason", ""),
    }


def _single_folder(children: Mapping[str, Sequence[str]], name: str) -> Tuple[str, str]:
    """Resolve one canonical folder name to exactly one id, or report why it cannot be."""
    wanted = _norm(canonical_folder_name(name) or name)
    matches: List[str] = []
    for label, ids in (children or {}).items():
        if _norm(label) == wanted:
            matches.extend(str(i) for i in (ids or []) if str(i))
    matches = sorted(set(matches))
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        return "", "duplicate_folders_share_name"
    return "", "missing"


def _vault_ancestry(
    drive: Any,
    parents: Sequence[str],
    *,
    vault_folder_id: str,
    cache: Dict[str, List[str]],
    max_depth: int = MAX_ANCESTRY_DEPTH,
) -> Dict[str, Any]:
    """Walk the live chain to prove the file is inside the Vault, returning ``chain`` below the root."""
    current = [str(p) for p in (parents or []) if str(p)]
    if not current:
        return {"chain": [], "inside": False, "reason": "no_parent"}
    if len(current) != 1:
        return {"chain": [], "inside": False, "reason": "multiple_parents"}
    node = current[0]
    chain: List[str] = []
    seen: set = set()
    while node:
        if node == vault_folder_id:
            return {"chain": chain, "inside": True, "reason": ""}
        if node in seen:
            return {"chain": chain, "inside": False, "reason": "ancestry_cycle"}
        seen.add(node)
        chain.append(node)
        if len(chain) > max_depth:
            return {"chain": chain, "inside": False, "reason": "ancestry_depth_exceeded"}
        if node not in cache:
            try:
                info = drive.inspect_file(node)
            except Exception:
                return {"chain": chain, "inside": False, "reason": "ancestry_read_failed"}
            if info.get("trashed"):
                return {"chain": chain, "inside": False, "reason": "ancestry_parent_trashed"}
            cache[node] = [str(p) for p in (info.get("parents") or []) if str(p)]
        next_parents = cache[node]
        if not next_parents:
            return {"chain": chain, "inside": False, "reason": "outside_vault"}
        if len(next_parents) > 1:
            return {"chain": chain, "inside": False, "reason": "ancestry_multiple_parents"}
        node = next_parents[0]
    return {"chain": chain, "inside": False, "reason": "outside_vault"}


def _existing_folder_mapping(
    children: Mapping[str, Sequence[str]],
    nested: Mapping[str, Mapping[str, Sequence[str]]],
) -> Dict[str, List[str]]:
    """Existing folders in the shape ``plan_folder_creation`` expects (``Parent/Sub`` keys too)."""
    mapping: Dict[str, List[str]] = {}
    for name, ids in (children or {}).items():
        mapping.setdefault(str(name), []).extend(str(i) for i in (ids or []) if str(i))
    for parent_id, grandchildren in (nested or {}).items():
        parent_name = ""
        for name, ids in (children or {}).items():
            if str(parent_id) in [str(i) for i in (ids or [])]:
                parent_name = str(name)
                break
        if not parent_name:
            continue
        for name, ids in (grandchildren or {}).items():
            key = f"{parent_name}/{name}"
            mapping.setdefault(key, []).extend(str(i) for i in (ids or []) if str(i))
    return mapping


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


def _item_canonical(item: Mapping[str, Any]) -> Dict[str, Any]:
    """Exactly the subgenre action a human approves; suggestions and timestamps are excluded."""
    return {
        "file_id": str(item.get("file_id") or ""),
        "name": str(item.get("name") or ""),
        "version": str(item.get("version") or ""),
        "genre": str(item.get("genre") or ""),
        "user_subgenre": str(item.get("user_subgenre") or ""),
        "current_parent_id": str(item.get("current_parent_id") or ""),
        "parent_folder_id": str(item.get("parent_folder_id") or ""),
        "destination_folder_key": str(item.get("destination_folder_key") or ""),
        "destination_name": str(item.get("destination_name") or ""),
        "destination_path": str(item.get("destination_path") or ""),
        "destination_parent_id": str(item.get("destination_parent_id") or ""),
        "action": str(item.get("action") or ""),
        "manual": str(item.get("manual") or ""),
    }


def compute_subgenre_plan_sha256(plan: Mapping[str, Any]) -> str:
    """Digest over the approved destinations, actions, manual snapshots and folder keys."""
    payload = {
        "plan_version": int(plan.get("plan_version") or 0),
        "mode": str(plan.get("mode") or ""),
        "vault_folder_id": str(plan.get("vault_folder_id") or ""),
        "source_folder_id": str(plan.get("source_folder_id") or ""),
        "items": [_item_canonical(item) for item in (plan.get("items") or [])],
        "already_correct": [
            {
                "file_id": str(i.get("file_id") or ""),
                "destination_parent_id": str(i.get("destination_parent_id") or ""),
            }
            for i in (plan.get("already_correct") or [])
        ],
        "proposed_folders": [
            {
                "folder_key": str(f.get("folder_key") or ""),
                "parent_folder_key": str(f.get("parent_folder_key") or ""),
                "folder_name": str(f.get("folder_name") or ""),
                "path": str(f.get("path") or ""),
            }
            for f in (plan.get("proposed_folders") or [])
        ],
    }
    return _digest(payload)


def _item_decision_digest(item: Mapping[str, Any]) -> str:
    return _digest(_item_canonical(item))


def build_subgenre_move_plan(
    config: Any,
    db: Any,
    drive: Any,
    *,
    sheet_index: Any = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    file_ids: Optional[Sequence[str]] = None,
    scope: str = "all",
    max_items: Optional[int] = None,
    sheets: Any = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a read-only plan for every operator subgenre selection. Nothing is written or moved."""
    if scope not in _VALID_SCOPES:
        raise ValueError(f"scope must be one of {', '.join(_VALID_SCOPES)}")
    if max_items is not None:
        if not isinstance(max_items, int) or isinstance(max_items, bool) or max_items < 1:
            raise ValueError("max_items must be a positive integer or None (all eligible tracks)")
    vault_folder_id = str(config.vault_folder_id or "").strip()
    source_folder_id = str(config.source_folder_id or "").strip()
    if not vault_folder_id:
        raise ValueError("the Vault folder must be configured before planning subgenre moves")

    requested: List[str] = []
    if file_ids is not None:
        requested = [str(f).strip() for f in file_ids if str(f).strip()]
        if not requested:
            raise ValueError("a --file-id selection must contain at least one exact Drive file ID")
        if len(set(requested)) != len(requested):
            raise ValueError("subgenre move plan received duplicate file IDs")
        if max_items is not None and len(requested) > max_items:
            raise ValueError(
                f"subgenre move plan received {len(requested)} IDs; max_items is {max_items}"
            )

    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    pool = requested or sorted(tracks, key=lambda fid: (str(tracks[fid].name).casefold(), fid))

    if manual_snapshot is None:
        if sheets is None:
            manual_snapshot = unavailable_snapshot(
                pool,
                "the Tracks sheet was not read for this plan; User Subgenre authority cannot be assumed",
            )
        else:
            manual_snapshot = build_manual_snapshot(
                db,
                sheets=sheets,
                spreadsheet_id=str(getattr(config, "sheet_id", "") or ""),
                file_ids=pool,
            )

    duplicate_rows: Dict[str, List[int]] = {}
    if sheet_index is not None:
        try:
            duplicate_rows = {
                str(k): [int(r) for r in v]
                for k, v in (getattr(sheet_index, "duplicate_ids", {}) or {}).items()
            }
        except Exception:
            duplicate_rows = {}

    children: Dict[str, List[str]] = {}
    nested: Dict[str, Dict[str, List[str]]] = {}
    folder_index_ok = True
    folder_index_error = ""
    try:
        children = drive.get_children_folders(vault_folder_id) or {}
        nested = build_nested_folder_map(drive, children)
    except Exception as exc:
        folder_index_ok = False
        folder_index_error = str(getattr(config, "redact", str)(exc))

    ancestry_cache: Dict[str, List[str]] = {}
    items: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    already_correct: List[Dict[str, Any]] = []
    skipped_no_selection: List[str] = []
    skipped_outside_vault = 0
    skipped_scope = 0
    destination_records: List[Dict[str, Any]] = []

    for fid in pool:
        track = tracks.get(fid)
        if track is None:
            holds.append(
                _hold(fid, "", "not_in_inventory", "file is not present in the stored inventory")
            )
            continue
        name = str(getattr(track, "name", "") or "")
        if getattr(track, "quarantined", False) or getattr(track, "content_stale", False):
            holds.append(
                _hold(fid, name, "stale_or_quarantined", "evidence is stale or the track is quarantined")
            )
            continue
        if fid in duplicate_rows:
            holds.append(
                _hold(
                    fid,
                    name,
                    "duplicate_sheet_row",
                    f"Drive ID appears on Tracks rows {duplicate_rows[fid]}; no row can be selected safely",
                )
            )
            continue

        record = snapshot_record(manual_snapshot, fid)
        if not record or str(record.get("status") or "") != "ok":
            holds.append(
                _hold(
                    fid,
                    name,
                    str((record or {}).get("reason") or "manual_sheet_unavailable"),
                    str((record or {}).get("detail") or "no usable manual state for this ID"),
                )
            )
            continue

        raw_user_sub = str(record.get("user_subgenre") or "").strip()
        if not raw_user_sub:
            if requested:
                holds.append(
                    _hold(
                        fid,
                        name,
                        "missing_subgenre",
                        "no User Subgenre value is set for this exact ID; select one in the Tracks sheet",
                    )
                )
            else:
                skipped_no_selection.append(fid)
            continue

        user_sub = canonical_subgenre(raw_user_sub)
        if not user_sub:
            holds.append(
                _hold(
                    fid,
                    name,
                    "unknown_subgenre",
                    f"'{raw_user_sub}' is not a configured subgenre; add it to the taxonomy "
                    "explicitly rather than silently inventing a folder",
                )
            )
            continue
        if not folder_index_ok:
            holds.append(_hold(fid, name, "vault_folder_read_failed", folder_index_error))
            continue

        accepted, accepted_source = _accepted_genre(db, track)
        raw_user_genre = str(record.get("user_genre") or "").strip()
        user_genre = canonical_genre(raw_user_genre) if raw_user_genre else ""
        if raw_user_genre and not user_genre:
            holds.append(
                _hold(
                    fid,
                    name,
                    "user_genre_unrecognised",
                    f"'{raw_user_genre}' is not a configured parent genre; fix the User Genre cell",
                )
            )
            continue
        genre = user_genre or accepted
        if not genre:
            holds.append(
                _hold(
                    fid,
                    name,
                    "parent_missing",
                    "no accepted parent genre; a subgenre cannot be placed without its parent",
                )
            )
            continue
        implied_parent = SUBGENRE_PARENT.get(user_sub, "")
        if implied_parent != genre:
            holds.append(
                _hold(
                    fid,
                    name,
                    "genre_subgenre_incompatible",
                    f"{user_sub} belongs to {implied_parent or 'an unmapped parent'}; "
                    f"the parent is {genre}. Change the parent through the parent-route workflow",
                )
            )
            continue

        try:
            info = drive.inspect_file(fid)
        except Exception as exc:
            holds.append(_hold(fid, name, "inspect_failed", str(getattr(config, "redact", str)(exc))))
            continue
        if info.get("trashed"):
            holds.append(_hold(fid, name, "trashed", "the file is in the Drive trash"))
            continue
        name = str(info.get("name") or name)
        parents = [str(p) for p in (info.get("parents") or []) if str(p)]
        if len(parents) != 1:
            holds.append(
                _hold(fid, name, "multiple_parents", f"live parents {parents} are not a single folder")
            )
            continue
        lineage = _vault_ancestry(
            drive, parents, vault_folder_id=vault_folder_id, cache=ancestry_cache
        )
        if not lineage.get("inside"):
            if requested:
                holds.append(
                    _hold(
                        fid,
                        name,
                        "not_in_vault",
                        f"the file is not inside the Vault ({lineage.get('reason')}); "
                        "route it into the Vault first",
                    )
                )
            else:
                skipped_outside_vault += 1
            continue
        if scope != "all" and scope != "vault":
            skipped_scope += 1
            continue

        parent_name = canonical_folder_name(genre)
        parent_folder_id, parent_problem = _single_folder(children, parent_name)
        if not parent_problem and not parent_folder_id:
            parent_problem = "missing"
        if parent_problem == "missing":
            holds.append(
                _hold(
                    fid,
                    name,
                    "parent_folder_missing",
                    f"Vault/{parent_name} does not exist; create the parent destination first",
                )
            )
            continue
        if parent_problem:
            holds.append(
                _hold(
                    fid,
                    name,
                    "parent_folder_ambiguous",
                    f"Vault/{parent_name} is ambiguous: {parent_problem}",
                )
            )
            continue

        chain = [str(p) for p in (lineage.get("chain") or [])]
        if parent_folder_id not in chain and parents[0] != parent_folder_id:
            holds.append(
                _hold(
                    fid,
                    name,
                    "outside_parent_folder",
                    f"the file is not inside Vault/{parent_name}; changing the parent genre is a "
                    "parent-route action, not a subgenre sync",
                )
            )
            continue
        sub_name = canonical_folder_name(user_sub)
        destination = canonical_destination(genre, user_sub)
        if not destination.get("valid") or list(destination.get("segments") or []) != [
            parent_name,
            sub_name,
        ]:
            holds.append(
                _hold(
                    fid,
                    name,
                    "destination_invalid",
                    str(destination.get("reason") or "the canonical destination could not be formed"),
                )
            )
            continue

        parent_key = folder_key(vault_folder_id, parent_name)
        dest_key = folder_key(parent_key, sub_name)
        item = {
            "file_id": fid,
            "name": name,
            "version": str(getattr(getattr(track, "metadata", None), "version", "") or ""),
            "genre": genre,
            "accepted_genre": accepted,
            "genre_source": "user_genre" if user_genre else accepted_source,
            "user_genre": raw_user_genre,
            "user_subgenre": user_sub,
            "user_subgenre_raw": raw_user_sub,
            "machine_suggestion": _machine_suggestion(db, fid),
            "current_parent_id": parents[0],
            "current_chain": list(chain),
            "parent_folder_id": parent_folder_id,
            "destination_folder_key": dest_key,
            "destination_name": sub_name,
            "destination_path": f"{parent_name}/{sub_name}",
            "destination_parent_id": "",
            "action": ACTION_MOVE,
            "manual": str(record.get("snapshot") or ""),
            "suggestion_only_change": False,
        }
        suggestion = str(item["machine_suggestion"].get("value") or "")
        item["suggestion_only_change"] = bool(suggestion and suggestion != user_sub)
        items.append(item)
        destination_records.append(
            {
                "file_id": fid,
                "parent": genre,
                "subgenre": user_sub,
                "classification_source": "user_subgenre_sheet",
            }
        )

    folder_plan: Dict[str, Any] = {}
    proposed_folders: List[Dict[str, Any]] = []
    if destination_records:
        try:
            folder_plan = plan_folder_creation(
                vault_folder_id=vault_folder_id,
                records=destination_records,
                existing_folders=_existing_folder_mapping(children, nested),
                scope="subgenre",
                now_utc=now,
            )
        except Exception as exc:
            folder_plan = {
                "error": str(getattr(config, "redact", str)(exc)),
                "items": [],
                "preview_hash": "",
            }
        folder_items = {
            str(i.get("folder_key") or ""): i for i in (folder_plan.get("items") or [])
        }
        resolved_items: List[Dict[str, Any]] = []
        for item in items:
            folder = folder_items.get(str(item["destination_folder_key"])) or {}
            status = str(folder.get("status") or "")
            if status == STATUS_EXISTS:
                folder_id = str(folder.get("folder_id") or "")
                if not folder_id:
                    holds.append(
                        _hold(
                            item["file_id"],
                            item["name"],
                            "destination_unresolved",
                            "the folder planner reported exists without a folder ID",
                        )
                    )
                    continue
                item["destination_parent_id"] = folder_id
                if folder_id == item["current_parent_id"] or folder_id in (
                    item.get("current_chain") or []
                ):
                    item["action"] = ACTION_ALREADY_CORRECT
                else:
                    item["action"] = ACTION_MOVE
            elif status == STATUS_CREATE:
                item["action"] = ACTION_CREATE_THEN_MOVE
                proposed_folders.append(
                    {
                        "folder_key": str(folder.get("folder_key") or ""),
                        "parent_folder_key": str(folder.get("parent_folder_key") or ""),
                        "parent_id": str(folder.get("parent_id") or ""),
                        "folder_name": str(folder.get("folder_name") or item["destination_name"]),
                        "path": str(folder.get("path") or item["destination_path"]),
                        "depth": int(folder.get("depth") or 2),
                        "reason": str(folder.get("reason") or "missing canonical subgenre folder"),
                    }
                )
            elif status == STATUS_DUPLICATE_CONFLICT:
                holds.append(
                    _hold(
                        item["file_id"],
                        item["name"],
                        "destination_ambiguous",
                        str(folder.get("reason") or "several folders share the canonical name"),
                    )
                )
                continue
            elif status == STATUS_UNKNOWN:
                holds.append(
                    _hold(
                        item["file_id"],
                        item["name"],
                        "destination_unknown_needs_reconcile",
                        str(folder.get("reason") or "an earlier creation has an unknown outcome"),
                    )
                )
                continue
            else:
                holds.append(
                    _hold(
                        item["file_id"],
                        item["name"],
                        "destination_unresolved",
                        str(folder_plan.get("error") or "no canonical folder could be resolved"),
                    )
                )
                continue
            item["decision_digest"] = _item_decision_digest(item)
            resolved_items.append(item)

        # ``already_correct`` is a no-op, not work: keep it visible but outside the approved items.
        actionable: List[Dict[str, Any]] = []
        for item in resolved_items:
            if item["action"] == ACTION_ALREADY_CORRECT:
                already_correct.append(
                    {
                        "file_id": item["file_id"],
                        "name": item["name"],
                        "genre": item["genre"],
                        "user_subgenre": item["user_subgenre"],
                        "destination_parent_id": item["destination_parent_id"],
                        "destination_path": item["destination_path"],
                        "current_parent_id": item["current_parent_id"],
                        "action": ACTION_ALREADY_CORRECT,
                    }
                )
            else:
                actionable.append(item)
        items = actionable

    deferred: List[Dict[str, Any]] = []
    if max_items is not None and len(items) > int(max_items):
        deferred = [
            {
                "file_id": str(i.get("file_id") or ""),
                "name": str(i.get("name") or ""),
                "reason": "plan_cap_reached",
                "detail": f"the plan is capped at {max_items} moves; re-plan for the remainder",
            }
            for i in items[int(max_items) :]
        ]
        items = items[: int(max_items)]

    counts = {
        "candidates": len(pool),
        "requested": len(requested),
        "moves": sum(1 for i in items if i["action"] == ACTION_MOVE),
        "create_folder_then_move": sum(
            1 for i in items if i["action"] == ACTION_CREATE_THEN_MOVE
        ),
        "items": len(items),
        "already_correct": len(already_correct),
        "suggestion_only_changes": sum(1 for i in items if i.get("suggestion_only_change")),
        "proposed_folders": len(proposed_folders),
        "holds": len(holds),
        "holds_by_reason": {
            reason: sum(1 for h in holds if h["reason"] == reason)
            for reason in sorted({h["reason"] for h in holds})
        },
        "skipped_no_user_selection": len(skipped_no_selection),
        "skipped_outside_vault": skipped_outside_vault,
        "skipped_scope": skipped_scope,
        "deferred": len(deferred),
    }

    plan: Dict[str, Any] = {
        "version": SUBGENRE_WORKFLOW_VERSION,
        "plan_version": SUBGENRE_PLAN_VERSION,
        "mode": SUBGENRE_PLAN_MODE,
        "created_utc": _utc_iso(now),
        "source_folder_id": source_folder_id,
        "vault_folder_id": vault_folder_id,
        "scope": scope,
        "sheet_title": "Tracks",
        "taxonomy": {
            "parents": sorted({p for p in SUBGENRE_PARENT.values() if p}),
            "subgenres": sorted(SUBGENRE_PARENT),
        },
        "manual_snapshot": {
            "mode": str(manual_snapshot.get("mode") or ""),
            "digest": str(manual_snapshot.get("digest") or ""),
            "sheet_checked": bool(manual_snapshot.get("sheet_checked")),
        },
        "folder_plan": {
            "preview_hash": str(folder_plan.get("preview_hash") or ""),
            "counts": folder_plan.get("counts") or {},
            "items": folder_plan.get("items") or [],
        },
        "proposed_folders": proposed_folders,
        "items": items,
        "holds": holds,
        "already_correct": already_correct,
        "deferred": deferred,
        "counts": counts,
        "move_authorized": False,
        "executable": False,
        "safety": {
            "preview_only": True,
            "user_selection_only": True,
            "machine_suggestions_move_nothing": True,
            "changes_parent_genre": False,
            "writes_sheet_cells": False,
            "creates_folders_during_plan": False,
            "folders_created_on_approved_execute": True,
            "preserves_nested_correct_placement": True,
            "requires": (
                "a fresh read-only plan, the exact plan digest, the exact approved file IDs and "
                "folder keys, a journal path, and a write-capable Drive client"
            ),
        },
        "limitations": [
            "The plan is not an authorization: move_authorized and executable are always false.",
            "Only the Vault is reorganised; a Source file must be routed into the Vault first.",
            "The parent genre is never changed. A cross-parent correction is a parent-route action.",
            "A machine suggestion is informational only and never becomes a move.",
            "No lock spans Google Sheets and Drive: execution re-reads both before each move, and a "
            "Sheet edit after that read cannot roll back a Drive mutation.",
        ],
    }
    plan["plan_sha256"] = compute_subgenre_plan_sha256(plan)
    return plan


def summarize_subgenre_plan(plan: Mapping[str, Any]) -> Dict[str, Any]:
    """Compact, CLI-friendly view of a plan (no secrets, no raw sheet rows)."""
    counts = dict(plan.get("counts") or {})
    return {
        "mode": str(plan.get("mode") or ""),
        "plan_sha256": str(plan.get("plan_sha256") or ""),
        "counts": counts,
        "holds_by_reason": dict(counts.get("holds_by_reason") or {}),
        "proposed_folders": [
            {
                "path": str(f.get("path") or ""),
                "folder_key": str(f.get("folder_key") or ""),
            }
            for f in (plan.get("proposed_folders") or [])
        ],
        "items": [
            {
                "file_id": str(i.get("file_id") or ""),
                "name": str(i.get("name") or ""),
                "genre": str(i.get("genre") or ""),
                "user_subgenre": str(i.get("user_subgenre") or ""),
                "destination_path": str(i.get("destination_path") or ""),
                "action": str(i.get("action") or ""),
            }
            for i in (plan.get("items") or [])
        ],
        "holds": [
            {
                "file_id": str(h.get("file_id") or ""),
                "name": str(h.get("name") or ""),
                "reason": str(h.get("reason") or ""),
                "detail": str(h.get("detail") or ""),
            }
            for h in (plan.get("holds") or [])
        ],
    }


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

_ACTIVE_RUNS: Dict[str, str] = {}


@contextmanager
def _execution_guard(db: Any, digest: str, use_database_lock: bool):
    """Block an in-process duplicate and, when asked, a cross-process run via the database lock."""
    key = str(getattr(db, "db_path", "") or "musicvault.db")
    if key in _ACTIVE_RUNS:
        raise RuntimeError(
            "another subgenre execution is already running for this database "
            f"(digest {_ACTIVE_RUNS[key][:12]}); refusing a concurrent run"
        )
    _ACTIVE_RUNS[key] = str(digest)
    try:
        if use_database_lock:
            with database_lock(Path(getattr(db, "db_path"))):
                yield
        else:
            yield
    finally:
        _ACTIVE_RUNS.pop(key, None)


def _approved_ids(approve_file_ids: Optional[Sequence[str]], actionable_ids: Sequence[str]) -> set:
    approved = {str(f).strip() for f in (approve_file_ids or []) if str(f).strip()}
    if not approved:
        return set(actionable_ids)
    return approved


def _plan_create_folders(plan: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        str(item.get("folder_key") or ""): item
        for item in (plan.get("folder_plan") or {}).get("items") or []
        if str(item.get("status") or "") == STATUS_CREATE
    }


def _resolve_live_destination(
    drive: Any,
    *,
    parent_folder_id: str,
    folder_name: str,
) -> Tuple[str, str]:
    """Resolve the exact subgenre folder by re-reading its parent's folder listing."""
    try:
        listing = drive.get_children_folders(str(parent_folder_id)) or {}
    except Exception as exc:
        return "", f"destination_listing_failed:{type(exc).__name__}"
    folder_id, problem = _single_folder(listing, folder_name)
    if problem == "missing":
        return "", "destination_folder_missing"
    if problem:
        return "", f"destination_ambiguous:{problem}"
    return folder_id, ""


def _revalidate_item(
    config: Any,
    db: Any,
    drive: Any,
    item: Mapping[str, Any],
    *,
    manual_snapshot: Optional[Mapping[str, Any]],
    ancestry_cache: Dict[str, List[str]],
    resolved_folder_ids: Mapping[str, str],
) -> Dict[str, Any]:
    """Read every live authority for one item immediately before its mutation."""
    fid = str(item.get("file_id") or "")
    try:
        info = drive.inspect_file(fid)
    except Exception as exc:
        return {"state": "held_recheck", "detail": f"inspect failed: {str(getattr(config, 'redact', str)(exc))}"}
    if info.get("trashed"):
        return {"state": "failed", "detail": "the file is in the Drive trash"}
    if str(info.get("id") or fid) != fid:
        return {"state": "failed", "detail": "the read-back returned a different file ID"}
    if str(info.get("name") or "") != str(item.get("name") or ""):
        return {
            "state": "stale_plan",
            "detail": "the file name changed since the plan was approved; re-preview and re-approve",
        }
    parents = [str(p) for p in (info.get("parents") or []) if str(p)]
    if len(parents) != 1:
        return {"state": "conflict", "detail": f"current parents {parents} are not a single parent"}
    current_parent = parents[0]
    lineage = _vault_ancestry(
        drive, parents, vault_folder_id=str(config.vault_folder_id), cache=ancestry_cache
    )
    if not lineage.get("inside"):
        return {
            "state": "stale_plan",
            "detail": f"the file is no longer inside the Vault ({lineage.get('reason')})",
        }
    chain = [str(p) for p in (lineage.get("chain") or [])]
    if str(item.get("parent_folder_id")) not in chain and current_parent != str(
        item.get("parent_folder_id")
    ):
        return {
            "state": "stale_plan",
            "detail": "the file is no longer inside the approved parent folder",
        }

    if manual_snapshot is None:
        return {
            "state": "held_recheck",
            "detail": "the Tracks sheet could not be re-read; refusing to move without manual authority",
        }
    record = snapshot_record(manual_snapshot, fid)
    if not record or str(record.get("status") or "") != "ok":
        return {
            "state": "held_recheck",
            "detail": (
                "manual authority re-read failed: "
                f"{str((record or {}).get('reason') or 'manual_sheet_unavailable')}"
            ),
        }
    approved_manual = str(item.get("manual") or "")
    if approved_manual and approved_manual != str(record.get("snapshot") or ""):
        return {
            "state": "stale_plan",
            "detail": "the Sheet classification changed since the plan was approved",
        }
    live_sub = canonical_subgenre(str(record.get("user_subgenre") or ""))
    if live_sub != str(item.get("user_subgenre") or ""):
        return {
            "state": "stale_plan",
            "detail": "the User Subgenre cell changed since the plan was approved",
        }
    live_user_genre = str(record.get("user_genre") or "").strip()
    if live_user_genre:
        canonical_user_genre = canonical_genre(live_user_genre)
        if canonical_user_genre != str(item.get("genre") or ""):
            return {
                "state": "stale_plan",
                "detail": "the User Genre cell changed since the plan was approved",
            }
    track = db.get_track(fid)
    if track is not None and str(item.get("version") or ""):
        live_version = str(getattr(getattr(track, "metadata", None), "version", "") or "")
        if live_version and live_version != str(item.get("version")):
            return {
                "state": "stale_plan",
                "detail": "the content version changed since the plan was approved; re-preview",
            }
    accepted, _source = _accepted_genre(db, track) if track is not None else ("", "")
    if accepted and accepted != str(item.get("genre") or ""):
        return {
            "state": "stale_plan",
            "detail": "the accepted parent genre changed since the plan was approved",
        }
    pair_ok, pair_reason = validate_effective_pair(
        str(item.get("genre") or ""), str(item.get("user_subgenre") or "")
    )
    if not pair_ok:
        return {"state": "held_recheck", "detail": f"incompatible genre/subgenre pair: {pair_reason}"}

    folder_key_value = str(item.get("destination_folder_key") or "")
    destination_id = str(item.get("destination_parent_id") or "")
    if item.get("action") == ACTION_CREATE_THEN_MOVE:
        destination_id = str(resolved_folder_ids.get(folder_key_value) or "")
        if not destination_id:
            return {
                "state": "held_recheck",
                "detail": "the approved subgenre folder was not created and verified",
            }
    if not destination_id:
        return {"state": "held_recheck", "detail": "the destination folder is unresolved"}
    live_destination, problem = _resolve_live_destination(
        drive,
        parent_folder_id=str(item.get("parent_folder_id") or ""),
        folder_name=str(item.get("destination_name") or ""),
    )
    if problem:
        return {"state": "held_recheck", "detail": problem}
    if live_destination != destination_id:
        return {
            "state": "stale_plan",
            "detail": "the destination folder identity changed since the plan was approved",
        }
    if destination_id in parents:
        return {
            "state": "already_correct",
            "detail": "the file is already at the approved destination",
            "current_parent": current_parent,
            "destination_parent_id": destination_id,
        }
    if destination_id in chain:
        return {
            "state": "already_correct",
            "detail": "the file is already inside the approved destination tree",
            "current_parent": current_parent,
            "destination_parent_id": destination_id,
        }
    return {
        "state": "ready",
        "detail": "",
        "current_parent": current_parent,
        "destination_parent_id": destination_id,
    }


def execute_subgenre_move_plan(
    config: Any,
    db: Any,
    drive: Any,
    plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    approve_file_ids: Optional[Sequence[str]] = None,
    approve_folder_keys: Optional[Sequence[str]] = None,
    journal_path: Optional[Path] = None,
    batch_size: int = SUBGENRE_BATCH_DEFAULT,
    sheets: Any = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    use_database_lock: bool = True,
) -> Dict[str, Any]:
    """Execute exactly the approved subgenre moves, resumably, in bounded internal batches."""
    if not isinstance(plan, dict):
        raise RuntimeError("Refusing subgenre execution: plan must be a parsed JSON object.")
    if plan.get("mode") != SUBGENRE_PLAN_MODE:
        raise RuntimeError("Refusing subgenre execution: plan mode is not a subgenre_move_plan.")
    if int(plan.get("plan_version") or 0) != SUBGENRE_PLAN_VERSION:
        raise RuntimeError("Refusing subgenre execution: unsupported plan_version.")
    if plan.get("move_authorized") is not False or plan.get("executable") is not False:
        raise RuntimeError(
            "Refusing subgenre execution: a plan must carry move_authorized=False and executable=False."
        )
    if str(plan.get("vault_folder_id") or "") != str(config.vault_folder_id):
        raise RuntimeError("Refusing subgenre execution: plan Vault folder does not match configuration.")
    if str(plan.get("source_folder_id") or "") != str(config.source_folder_id):
        raise RuntimeError("Refusing subgenre execution: plan Source folder does not match configuration.")
    if manual_snapshot is None and sheets is None:
        raise RuntimeError(
            "Refusing subgenre execution: the Tracks sheet must be re-read (or a manual_snapshot "
            "supplied) so the User Subgenre authority is verified immediately before each move."
        )
    if not isinstance(batch_size, int) or isinstance(batch_size, bool):
        raise ValueError("batch_size must be an integer")
    if not (1 <= batch_size <= SUBGENRE_BATCH_HARD_CAP):
        raise ValueError(f"batch_size must be between 1 and {SUBGENRE_BATCH_HARD_CAP}")

    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_subgenre_plan_sha256(plan) != expected:
        raise RuntimeError(
            "Refusing subgenre execution: --confirm-sha256 does not match the approved plan digest."
        )
    if drive is None:
        raise RuntimeError("Refusing subgenre execution: no write-capable Drive client is available.")
    if journal_path is None:
        raise RuntimeError(
            "Refusing subgenre execution: a journal path is required for an auditable, resumable run."
        )

    items = [dict(i) for i in (plan.get("items") or [])]
    if any(str(i.get("action") or "") not in _ACTIONABLE for i in items):
        raise RuntimeError(
            "Refusing subgenre execution: the plan contains a non-actionable item."
        )
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing subgenre execution: plan contains duplicate file IDs.")
    item_ids = [str(i.get("file_id")) for i in items]
    approved = _approved_ids(approve_file_ids, item_ids)
    if approved != set(item_ids):
        missing = sorted(set(item_ids) - approved)
        unknown = sorted(approved - set(item_ids))
        raise RuntimeError(
            "Refusing subgenre execution: approvals must name exactly the planned items "
            f"(missing={missing}, unknown={unknown})."
        )

    planned_folders = _plan_create_folders(plan)
    proposed_folders = {
        str(f.get("folder_key") or ""): f for f in (plan.get("proposed_folders") or [])
    }
    if set(planned_folders) != set(proposed_folders):
        raise RuntimeError(
            "Refusing subgenre execution: the folder plan and the approved folder list disagree."
        )
    for key, entry in planned_folders.items():
        approved_entry = proposed_folders.get(key) or {}
        if str(entry.get("folder_name") or "") != str(approved_entry.get("folder_name") or ""):
            raise RuntimeError(
                "Refusing subgenre execution: an approved folder name was altered after approval."
            )
        if str(entry.get("path") or "") != str(approved_entry.get("path") or ""):
            raise RuntimeError(
                "Refusing subgenre execution: an approved folder path was altered after approval."
            )
    approved_folders = (
        {str(k) for k in (approve_folder_keys or []) if str(k)}
        if approve_folder_keys is not None
        else set(planned_folders)
    )
    if approved_folders != set(planned_folders):
        raise RuntimeError(
            "Refusing subgenre execution: approved folder keys must exactly equal the planned "
            f"create set (planned={sorted(planned_folders)}, approved={sorted(approved_folders)})."
        )

    manifest_id = f"{SUBGENRE_JOURNAL_KIND}_{expected[:12]}"
    with _execution_guard(db, expected, use_database_lock):
        existing = db.get_rollback_manifest(manifest_id) or {}
        prior_items = dict(existing.get("items") or {})
        prior_folders = dict(existing.get("folders") or {})
        pending = [
            i
            for i in items
            if str((prior_items.get(i["file_id"]) or {}).get("state") or "") not in _TERMINAL_ITEM_STATES
        ]
        folders_pending = bool(planned_folders) and any(
            not str((prior_folders.get(key) or {}).get("folder_id") or "")
            for key in planned_folders
        )
        if existing and not pending and not folders_pending:
            counts = {
                state: sum(
                    1
                    for rec in prior_items.values()
                    if str((rec or {}).get("state") or "") == state
                )
                for state in (
                    "moved",
                    "already_correct",
                    "failed",
                    "conflict",
                    "stale_plan",
                    "held_recheck",
                    "unknown_needs_reconcile",
                )
            }
            return {
                "manifest_id": manifest_id,
                "status": "duplicate_execution",
                "plan_sha256": expected,
                "counts": counts,
                "folders": prior_folders,
                "detail": "every planned item already reached a terminal state; nothing was moved again",
                "items": [prior_items.get(fid) or {"file_id": fid} for fid in item_ids],
            }

        journal: Dict[str, Any] = {
            "manifest_id": manifest_id,
            "kind": SUBGENRE_JOURNAL_KIND,
            "mode": SUBGENRE_PLAN_MODE,
            "version": SUBGENRE_WORKFLOW_VERSION,
            "plan_sha256": expected,
            "source_folder_id": str(plan.get("source_folder_id") or ""),
            "vault_folder_id": str(plan.get("vault_folder_id") or ""),
            "batch_size": int(batch_size),
            "created_utc": existing.get("created_utc") or _utc_iso(),
            "updated_utc": _utc_iso(),
            "status": "in_progress",
            "items": prior_items,
            "folders": prior_folders,
            "batches": list(existing.get("batches") or []),
        }
        _write_journal(db, manifest_id, journal, journal_path)

        resolved_folder_ids: Dict[str, str] = {
            str(key): str((record or {}).get("folder_id") or "")
            for key, record in journal["folders"].items()
            if str((record or {}).get("folder_id") or "")
        }
        folder_result: Dict[str, Any] = {}
        unknown_folder_keys = {
            key
            for key in planned_folders
            if str((journal["folders"].get(key) or {}).get("outcome") or "") == STATUS_UNKNOWN
        }
        unresolved_planned = {
            key
            for key in planned_folders
            if key not in resolved_folder_ids and key not in unknown_folder_keys
        }
        if unresolved_planned:
            folder_plan = dict(plan.get("folder_plan") or {})
            folder_plan["items"] = list(folder_plan.get("items") or [])
            folder_result = execute_folder_creation(
                config,
                db,
                folder_plan,
                drive,
                approval_hash=str(folder_plan.get("preview_hash") or ""),
                journal_path=Path(journal_path).with_suffix(".folders.jsonl"),
                approve_folder_keys=sorted(planned_folders),
                # The master plan already enumerated and the operator approved exactly these keys;
                # the per-run 25-folder UI bound must not truncate an approved whole-library plan.
                max_folders=max(1, len(planned_folders)),
            )
            journal["folder_result"] = {
                "status": str(folder_result.get("status") or ""),
                "created": folder_result.get("created") or [],
                "unknown": folder_result.get("unknown") or [],
                "reason": str(folder_result.get("reason") or ""),
            }
            for entry in folder_result.get("created") or []:
                key = str((entry or {}).get("folder_key") or "")
                folder_id = str((entry or {}).get("folder_id") or "")
                if key and folder_id:
                    resolved_folder_ids[key] = folder_id
                    journal["folders"][key] = {
                        "folder_id": folder_id,
                        "outcome": str((entry or {}).get("outcome") or ""),
                        "path": str((entry or {}).get("path") or ""),
                    }
            for entry in folder_result.get("unknown") or []:
                key = str((entry or {}).get("folder_key") or "")
                if key:
                    journal["folders"][key] = {
                        "folder_id": "",
                        "outcome": STATUS_UNKNOWN,
                        "reason": str((entry or {}).get("reason") or ""),
                    }
            _write_journal(db, manifest_id, journal, journal_path)
            if str(folder_result.get("status") or "") in ("refused",):
                journal["status"] = "refused"
                journal["refusal"] = str(folder_result.get("reason") or "")
                journal["updated_utc"] = _utc_iso()
                _write_journal(db, manifest_id, journal, journal_path)
                return {
                    "manifest_id": manifest_id,
                    "status": "refused",
                    "plan_sha256": expected,
                    "reason": str(folder_result.get("reason") or ""),
                    "folders": journal["folders"],
                    "counts": {"moved": 0},
                    "items": [],
                }

        # A folder whose creation outcome is unknown is never reused and never retried here.
        unresolved_folder_keys = {
            key for key in planned_folders if not resolved_folder_ids.get(key)
        }

        if manual_snapshot is None:
            if sheets is not None:
                manual_snapshot = build_manual_snapshot(
                    db,
                    sheets=sheets,
                    spreadsheet_id=str(getattr(config, "sheet_id", "") or ""),
                    file_ids=item_ids,
                )
            else:
                manual_snapshot = None

        ancestry_cache: Dict[str, List[str]] = {}
        batches: List[Dict[str, Any]] = []
        for start in range(0, len(items), int(batch_size)):
            batch = items[start : start + int(batch_size)]
            batch_record: Dict[str, Any] = {
                "index": len(batches) + 1,
                "batch_size": len(batch),
                "started_utc": _utc_iso(),
                "counts": {},
            }
            for item in batch:
                fid = str(item["file_id"])
                prior = journal["items"].get(fid) or {}
                if str(prior.get("state") or "") in _TERMINAL_ITEM_STATES:
                    continue
                record: Dict[str, Any] = {
                    "file_id": fid,
                    "name": str(item.get("name") or ""),
                    "state": "planned",
                    "attempts": 0,
                    "genre": str(item.get("genre") or ""),
                    "user_subgenre": str(item.get("user_subgenre") or ""),
                    "action": str(item.get("action") or ""),
                    "destination_folder_key": str(item.get("destination_folder_key") or ""),
                    "destination_parent_id": str(item.get("destination_parent_id") or ""),
                    "source_parent_id": str(item.get("current_parent_id") or ""),
                    "original_parents": list(prior.get("original_parents") or []),
                    "decision_digest": str(item.get("decision_digest") or ""),
                    "detail": "",
                }
                journal["items"][fid] = record

                if str(item.get("destination_folder_key") or "") in unresolved_folder_keys:
                    record.update(
                        state="held_recheck",
                        detail="the approved subgenre folder has an unresolved or unknown identity",
                    )
                    _write_journal(db, manifest_id, journal, journal_path)
                    continue

                check = _revalidate_item(
                    config,
                    db,
                    drive,
                    item,
                    manual_snapshot=manual_snapshot,
                    ancestry_cache=ancestry_cache,
                    resolved_folder_ids=resolved_folder_ids,
                )
                state = str(check.get("state") or "")
                if state == "already_correct":
                    record.update(
                        state="already_correct",
                        detail=str(check.get("detail") or ""),
                        local_membership="not_required",
                        original_parents=[str(check.get("current_parent") or "")],
                    )
                    _write_journal(db, manifest_id, journal, journal_path)
                    continue
                if state != "ready":
                    record.update(state=state or "held_recheck", detail=str(check.get("detail") or ""))
                    _write_journal(db, manifest_id, journal, journal_path)
                    continue

                current_parent = str(check.get("current_parent") or "")
                destination_id = str(check.get("destination_parent_id") or "")
                record.update(
                    source_parent_id=current_parent,
                    destination_parent_id=destination_id,
                    original_parents=[current_parent],
                    state="in_progress",
                    attempts=1,
                    updated_utc=_utc_iso(),
                )
                _write_journal(db, manifest_id, journal, journal_path)

                try:
                    drive.move_file(
                        fid, destination_id, current_parent, allow_live_writes=True
                    )
                except Exception as exc:
                    reconciled = _readback_state(drive, record)
                    if reconciled == "already_correct":
                        record.update(state="moved", detail=f"reconciled after transport error: {exc}")
                    elif reconciled == "failed":
                        record.update(state="failed", detail=f"file is no longer usable: {exc}")
                    elif reconciled == "conflict":
                        record.update(
                            state="conflict",
                            detail=f"file no longer under the planned origin parent: {exc}",
                        )
                    else:
                        record.update(
                            state="unknown_needs_reconcile",
                            detail=(
                                "transport error, not retried: "
                                f"{str(getattr(config, 'redact', str)(exc))}"
                            ),
                        )
                    if record["state"] == "moved":
                        _commit_local_membership(config, db, record, journal, manifest_id, journal_path)
                    _write_journal(db, manifest_id, journal, journal_path)
                    continue

                try:
                    after = drive.inspect_file(fid)
                except Exception as exc:
                    record.update(
                        state="unknown_needs_reconcile",
                        detail=f"read-back failed: {str(getattr(config, 'redact', str)(exc))}",
                    )
                    _write_journal(db, manifest_id, journal, journal_path)
                    continue
                after_parents = [str(p) for p in (after.get("parents") or []) if str(p)]
                if (
                    destination_id in after_parents
                    and current_parent not in after_parents
                    and str(after.get("id") or fid) == fid
                    and str(after.get("name") or "") == str(item.get("name") or "")
                    and not after.get("trashed")
                ):
                    record.update(state="moved", detail="verified by read-back")
                    _commit_local_membership(config, db, record, journal, manifest_id, journal_path)
                else:
                    record.update(
                        state="unknown_needs_reconcile",
                        detail="read-back did not confirm the exact destination parent",
                    )
                record["updated_utc"] = _utc_iso()
                _write_journal(db, manifest_id, journal, journal_path)

            batch_record["finished_utc"] = _utc_iso()
            batch_record["counts"] = {
                state: sum(
                    1
                    for item in batch
                    if str((journal["items"].get(str(item["file_id"])) or {}).get("state") or "")
                    == state
                )
                for state in (
                    "moved",
                    "already_correct",
                    "failed",
                    "conflict",
                    "stale_plan",
                    "held_recheck",
                    "unknown_needs_reconcile",
                )
            }
            batches.append(batch_record)
            journal["batches"] = list(journal["batches"]) + [batch_record]
            journal["updated_utc"] = _utc_iso()
            _write_journal(db, manifest_id, journal, journal_path)

        counts = {
            state: sum(
                1
                for rec in journal["items"].values()
                if str((rec or {}).get("state") or "") == state
            )
            for state in (
                "moved",
                "already_correct",
                "failed",
                "conflict",
                "stale_plan",
                "held_recheck",
                "unknown_needs_reconcile",
            )
        }
        unresolved = (
            counts["failed"]
            + counts["conflict"]
            + counts["stale_plan"]
            + counts["held_recheck"]
            + counts["unknown_needs_reconcile"]
        )
        if counts["moved"] and unresolved:
            status = "partial"
        elif counts["moved"]:
            status = "applied"
        elif unresolved:
            status = "failed"
        else:
            status = "noop"
        journal["status"] = status
        journal["counts"] = counts
        journal["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

        return {
            "manifest_id": manifest_id,
            "status": status,
            "plan_sha256": expected,
            "counts": counts,
            "batches": batches,
            "folders": journal["folders"],
            "folder_result": {
                "status": str(folder_result.get("status") or ""),
                "created": len(folder_result.get("created") or []),
                "unknown": len(folder_result.get("unknown") or []),
            },
            "items": [
                journal["items"][fid]
                for fid in item_ids
                if fid in journal["items"]
            ],
        }


def _commit_local_membership(
    config: Any,
    db: Any,
    record: Dict[str, Any],
    journal: Dict[str, Any],
    manifest_id: str,
    journal_path: Optional[Path],
) -> None:
    """Commit a verified move locally; a local failure is repairable, never a second remote move."""
    fid = str(record.get("file_id") or "")
    record["local_membership"] = "pending"
    record["local_membership_updated_utc"] = _utc_iso()
    _write_journal(db, manifest_id, journal, journal_path)
    try:
        result = db.mark_track_moved(
            fid,
            source_root_id=str(config.source_folder_id),
            vault_root_id=str(config.vault_folder_id),
            destination_parent_id=str(record.get("destination_parent_id") or ""),
            name=str(record.get("name") or ""),
        )
        record["local_membership"] = "updated"
        record["local_membership_detail"] = result
    except Exception as exc:
        record["local_membership"] = "failed"
        record["local_membership_error"] = str(getattr(config, "redact", str)(exc))
        record["needs_local_repair"] = True
    record["local_membership_updated_utc"] = _utc_iso()


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


def build_subgenre_rollback_plan(db: Any, manifest_id: str) -> Dict[str, Any]:
    """Reviewed rollback plan from a subgenre journal (verified moves only)."""
    journal = db.get_rollback_manifest(str(manifest_id or "")) or {}
    if not journal or journal.get("kind") != SUBGENRE_JOURNAL_KIND:
        raise RuntimeError(f"No subgenre move journal named '{manifest_id}'.")
    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for fid, record in (journal.get("items") or {}).items():
        state = str((record or {}).get("state") or "")
        if state != "moved":
            skipped.append({"file_id": str(fid), "reason": f"journal_state_{state or 'unknown'}"})
            continue
        originals = list((record or {}).get("original_parents") or [])
        if len(originals) != 1:
            skipped.append(
                {
                    "file_id": str(fid),
                    "reason": "original_parents_not_unique",
                    "original_parents": originals,
                }
            )
            continue
        items.append(
            {
                "file_id": str(fid),
                "name": str((record or {}).get("name") or ""),
                "current_parent_id": str((record or {}).get("destination_parent_id") or ""),
                "original_parent_id": str(originals[0]),
            }
        )
    plan: Dict[str, Any] = {
        "version": SUBGENRE_WORKFLOW_VERSION,
        "plan_version": SUBGENRE_PLAN_VERSION,
        "mode": SUBGENRE_ROLLBACK_MODE,
        "created_utc": _utc_iso(),
        "source_journal": str(manifest_id),
        "source_folder_id": str(journal.get("source_folder_id") or ""),
        "vault_folder_id": str(journal.get("vault_folder_id") or ""),
        "move_plan_sha256": str(journal.get("plan_sha256") or ""),
        "items": items,
        "skipped": skipped,
    }
    plan["plan_sha256"] = compute_rollback_sha256(plan)
    return plan


def execute_subgenre_rollback_plan(
    config: Any,
    db: Any,
    drive: Any,
    plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    journal_path: Optional[Path] = None,
    use_database_lock: bool = True,
) -> Dict[str, Any]:
    """Move journal-verified files back to their recorded original parents. One attempt each."""
    if not isinstance(plan, dict):
        raise RuntimeError("Refusing subgenre rollback: plan must be a parsed JSON object.")
    if plan.get("mode") != SUBGENRE_ROLLBACK_MODE:
        raise RuntimeError("Refusing subgenre rollback: plan mode is not a subgenre_move_rollback.")
    if str(plan.get("vault_folder_id") or config.vault_folder_id) != str(config.vault_folder_id):
        raise RuntimeError("Refusing subgenre rollback: plan Vault folder does not match configuration.")
    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_rollback_sha256(plan) != expected:
        raise RuntimeError(
            "Refusing subgenre rollback: --confirm-sha256 does not match the rollback plan digest."
        )
    if journal_path is None:
        raise RuntimeError("Refusing subgenre rollback: a journal path is required.")
    items = [dict(i) for i in (plan.get("items") or [])]
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing subgenre rollback: plan contains duplicate file IDs.")

    manifest_id = f"{SUBGENRE_ROLLBACK_JOURNAL_KIND}_{expected[:12]}"
    with _execution_guard(db, expected, use_database_lock):
        existing = db.get_rollback_manifest(manifest_id) or {}
        journal: Dict[str, Any] = {
            "manifest_id": manifest_id,
            "kind": SUBGENRE_ROLLBACK_JOURNAL_KIND,
            "mode": SUBGENRE_ROLLBACK_MODE,
            "version": SUBGENRE_WORKFLOW_VERSION,
            "plan_sha256": expected,
            "source_journal": str(plan.get("source_journal") or ""),
            "created_utc": existing.get("created_utc") or _utc_iso(),
            "updated_utc": _utc_iso(),
            "status": "in_progress",
            "items": dict(existing.get("items") or {}),
        }
        _write_journal(db, manifest_id, journal, journal_path)

        for item in items:
            fid = str(item["file_id"])
            record = journal["items"].get(fid) or {
                "file_id": fid,
                "name": str(item.get("name") or ""),
                "original_parent_id": str(item.get("original_parent_id") or ""),
                "restored_to": str(item.get("current_parent_id") or ""),
                "state": "planned",
                "attempts": 0,
            }
            journal["items"][fid] = record
            if str(record.get("state") or "") in _TERMINAL_ITEM_STATES:
                continue
            try:
                info = drive.inspect_file(fid)
            except Exception as exc:
                record.update(state="held_recheck", detail=f"inspect failed: {exc}")
                _write_journal(db, manifest_id, journal, journal_path)
                continue
            if info.get("trashed"):
                record.update(state="failed", detail="the file is in the Drive trash")
                _write_journal(db, manifest_id, journal, journal_path)
                continue
            parents = [str(p) for p in (info.get("parents") or []) if str(p)]
            original = str(item.get("original_parent_id") or "")
            if original in parents:
                record.update(state="already_correct", detail="already back at the original parent")
                _write_journal(db, manifest_id, journal, journal_path)
                continue
            if len(parents) != 1 or parents[0] != str(item.get("current_parent_id") or ""):
                record.update(
                    state="skipped",
                    detail=f"live parents {parents} no longer match the journal; not forced",
                )
                _write_journal(db, manifest_id, journal, journal_path)
                continue
            record.update(state="in_progress", attempts=1)
            _write_journal(db, manifest_id, journal, journal_path)
            try:
                drive.move_file(fid, original, parents[0], allow_live_writes=True)
            except Exception as exc:
                reconciled = _readback_state(
                    drive,
                    {"file_id": fid, "destination_parent_id": original, "source_parent_id": parents[0]},
                )
                if reconciled == "already_correct":
                    record.update(state="moved", detail=f"reconciled after transport error: {exc}")
                elif reconciled == "conflict":
                    record.update(state="conflict", detail=f"file left the rollback origin: {exc}")
                elif reconciled == "failed":
                    record.update(state="failed", detail=f"file is no longer usable: {exc}")
                else:
                    record.update(
                        state="unknown_needs_reconcile",
                        detail=f"transport error, not retried: {exc}",
                    )
                if record["state"] == "moved":
                    _restore_local(config, db, record, fid, original)
                _write_journal(db, manifest_id, journal, journal_path)
                continue
            try:
                after = drive.inspect_file(fid)
            except Exception as exc:
                record.update(state="unknown_needs_reconcile", detail=f"read-back failed: {exc}")
                _write_journal(db, manifest_id, journal, journal_path)
                continue
            after_parents = [str(p) for p in (after.get("parents") or []) if str(p)]
            if original in after_parents and not after.get("trashed"):
                record.update(state="moved", detail="verified by read-back")
                _restore_local(config, db, record, fid, original)
            else:
                record.update(
                    state="unknown_needs_reconcile",
                    detail="read-back did not confirm the original parent",
                )
            _write_journal(db, manifest_id, journal, journal_path)

        counts = {
            state: sum(
                1
                for rec in journal["items"].values()
                if str((rec or {}).get("state") or "") == state
            )
            for state in (
                "moved",
                "already_correct",
                "failed",
                "conflict",
                "skipped",
                "held_recheck",
                "unknown_needs_reconcile",
            )
        }
        unresolved = (
            counts["failed"]
            + counts["conflict"]
            + counts["skipped"]
            + counts["held_recheck"]
            + counts["unknown_needs_reconcile"]
        )
        journal["status"] = (
            "partial" if counts["moved"] and unresolved else "applied" if counts["moved"] else "failed"
        )
        journal["counts"] = counts
        journal["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)
        return {
            "manifest_id": manifest_id,
            "status": journal["status"],
            "plan_sha256": expected,
            "counts": counts,
            "items": [journal["items"][str(i["file_id"])] for i in items],
        }


def _restore_local(config: Any, db: Any, record: Dict[str, Any], fid: str, original: str) -> None:
    """Restore local membership to the original Vault parent (never relabels a Vault file as source)."""
    try:
        result = db.mark_track_moved(
            fid,
            source_root_id=str(config.source_folder_id),
            vault_root_id=str(config.vault_folder_id),
            destination_parent_id=original,
            name=str(record.get("name") or ""),
        )
        record["local_membership"] = "updated"
        record["local_membership_detail"] = result
    except Exception as exc:
        record["local_membership"] = "failed"
        record["local_membership_error"] = str(getattr(config, "redact", str)(exc))
        record["needs_local_repair"] = True
