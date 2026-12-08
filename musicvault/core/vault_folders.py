"""Canonical Vault destination folder planning and approved creation (v2.2.0).

Routing was blocked whenever a canonical destination folder did not already exist. This module makes
that an explicit, previewable and journaled step instead:

* destinations are derived from an approved route plan or from stored classifications, covering
  **all** existing Vault tracks and unsorted source tracks;
* a canonical name is used (taxonomy aliases collapse to one folder, unsafe characters are rejected);
* duplicates are detected against the live folder map *and* the creation journal, so a rerun, a
  case-only difference or an alias spelling can never create a second folder;
* creation requires the exact plan digest, a journal, ``DRY_RUN=false`` and
  ``VAULT_FOLDER_APPLY_ENABLED=true``; it makes one attempt per folder, reads the parent back and
  records the result, and an unknown outcome is reconciled rather than retried.

No file is moved here. Moves remain the separate approved ``parent-route-batch-execute`` step.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .organizer import safe_segment

VAULT_FOLDER_VERSION = "v2.2.0"
VAULT_FOLDER_APPLY_ENABLED = "VAULT_FOLDER_APPLY_ENABLED"
FOLDER_MIME = "application/vnd.google-apps.folder"

STATUS_EXISTS = "exists"
STATUS_CREATE = "create_on_apply"
STATUS_DUPLICATE_CONFLICT = "duplicate_existing_conflict"
STATUS_INVALID = "invalid_destination"
STATUS_CREATED = "created"
STATUS_UNKNOWN = "unknown_needs_reconcile"

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _norm(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def canonical_folder_name(value: Any) -> str:
    """Return a safe canonical folder name, or ``""`` when the value cannot be used."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if _CONTROL_CHARS.search(raw) or raw in (".", ".."):
        return ""
    safe = safe_segment(raw) if safe_segment else raw
    safe = str(safe or "").strip().strip(".")
    if not safe or safe in (".", ".."):
        return ""
    return safe


def folder_key(parent_id: str, folder_name: str) -> str:
    """Stable key that ignores case and punctuation, so aliases cannot duplicate a folder."""
    return f"{str(parent_id or '').strip()}:{_norm(canonical_folder_name(folder_name) or folder_name)}"


def build_nested_folder_map(
    drive: Any, parent_folders: Mapping[str, Sequence[str]], *, limit: int = 40
) -> Dict[str, Dict[str, List[str]]]:
    """Read the direct children of the Vault's top-level folders (bounded, read-only).

    The router uses this to resolve an existing ``Vault/<Parent>/<Subgenre>`` folder. Failed reads
    are omitted rather than guessed; the parent folder remains a valid destination when a subgenre
    folder cannot be proven. At most ``limit`` top-level folders are read.
    """
    nested: Dict[str, Dict[str, List[str]]] = {}
    checked = 0
    for _name, ids in (parent_folders or {}).items():
        for folder_id in list(ids)[:limit]:
            if checked >= limit:
                return nested
            checked += 1
            try:
                children = drive.get_children_folders(str(folder_id)) or {}
            except Exception:
                continue
            nested[str(folder_id)] = {
                str(child_name): [str(i) for i in child_ids if str(i)]
                for child_name, child_ids in (children or {}).items()
            }
    return nested


def canonical_destination(parent: str, subgenre: str = "") -> Dict[str, Any]:
    """Canonicalise a parent/subgenre pair into Vault folder segments.

    A subgenre is only kept when it belongs to the canonical parent and is a configured value.
    Otherwise the parent-only destination is used: subgenre is complementary and optional, and a
    missing key/BPM/subgenre never blocks a verified parent route.
    """
    canonical_parent = canonical_genre(parent) or canonical_folder_name(parent)
    canonical_sub = canonical_subgenre(subgenre) if subgenre else ""
    notes: List[str] = []
    if canonical_sub and SUBGENRE_PARENT.get(canonical_sub) != canonical_parent:
        notes.append("subgenre does not belong to the parent; parent-only destination used")
        canonical_sub = ""
    parent_name = canonical_folder_name(canonical_parent)
    sub_name = canonical_folder_name(canonical_sub) if canonical_sub else ""
    if not parent_name:
        return {
            "segments": [],
            "parent": "",
            "subgenre": "",
            "valid": False,
            "reason": "parent genre is missing or cannot form a safe folder name",
            "notes": notes,
        }
    segments = [parent_name] + ([sub_name] if sub_name else [])
    return {
        "segments": segments,
        "parent": parent_name,
        "subgenre": sub_name,
        "valid": True,
        "reason": "",
        "notes": notes,
    }


def normalize_folder_mapping(raw: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, str]]:
    """Validate an operator-supplied alias -> destination mapping.

    Accepted shapes::

        {"aliases": {"Hardstyle X": {"parent": "Hardstyle", "subgenre": "Rawstyle"}}}
        {"Hardstyle X": "Hardstyle/Rawstyle"}
        {"Hardstyle X": "Hardstyle"}

    Keys are matched case/punctuation-insensitively against the raw parent, the raw
    ``parent/subgenre`` pair or the raw genre label. A mapped destination must canonicalise to a
    real parent genre and either no subgenre or a subgenre that belongs to that parent; anything
    else is rejected with a reason instead of silently producing a wrong folder.
    """
    entries = (raw or {}).get("aliases") if isinstance(raw, Mapping) and "aliases" in raw else raw
    out: Dict[str, Dict[str, str]] = {}
    for alias, target in (entries or {}).items():
        parent = ""
        subgenre = ""
        if isinstance(target, Mapping):
            parent = str(target.get("parent") or "")
            subgenre = str(target.get("subgenre") or "")
        elif isinstance(target, str):
            parts = [p.strip() for p in target.split("/") if p.strip()]
            if len(parts) > 2:
                continue
            parent = parts[0] if parts else ""
            subgenre = parts[1] if len(parts) > 1 else ""
        destination = canonical_destination(parent, subgenre)
        if not destination["valid"]:
            continue
        out[_norm(alias)] = {
            "alias": str(alias),
            "parent": destination["parent"],
            "subgenre": destination["subgenre"],
            "segments": list(destination["segments"]),
            "notes": list(destination.get("notes") or []),
        }
    return out


def _mapped_destination(
    record: Mapping[str, Any], mapping: Mapping[str, Dict[str, str]]
) -> Optional[Dict[str, str]]:
    if not mapping:
        return None
    raw_parent = str(record.get("parent") or record.get("accepted_parent") or record.get("genre") or "")
    raw_sub = str(record.get("subgenre") or "")
    raw_segments = record.get("destination_segments") or record.get("segments") or []
    keys = [raw_parent, f"{raw_parent}/{raw_sub}", " ".join(x for x in (raw_parent, raw_sub) if x)]
    if isinstance(raw_segments, (list, tuple)) and raw_segments:
        cleaned = [str(s) for s in raw_segments if str(s).strip() and _norm(str(s)) != _norm("Vault")]
        if cleaned:
            keys.append("/".join(cleaned))
            keys.append(cleaned[0])
    for key in keys:
        match = mapping.get(_norm(key))
        if match:
            return match
    return None


def _record_destination(
    record: Mapping[str, Any], mapping: Optional[Mapping[str, Dict[str, str]]] = None
) -> Dict[str, Any]:
    mapped = _mapped_destination(record, mapping or {})
    if mapped:
        return {
            "segments": list(mapped["segments"]),
            "parent": mapped["parent"],
            "subgenre": mapped["subgenre"],
            "valid": True,
            "reason": "",
            "notes": list(mapped.get("notes") or []),
            "mapped_from": mapped["alias"],
        }
    segments = record.get("destination_segments") or record.get("segments")
    if isinstance(segments, (list, tuple)) and segments:
        cleaned = [canonical_folder_name(s) for s in segments if canonical_folder_name(s)]
        # A route plan commonly includes the Vault root as the first segment; it is not a child.
        cleaned = [s for s in cleaned if _norm(s) != _norm("Vault")]
        if cleaned:
            parent = cleaned[0]
            sub = cleaned[1] if len(cleaned) > 1 else ""
            return {
                "segments": cleaned,
                "parent": parent,
                "subgenre": sub,
                "valid": True,
                "reason": "",
                "notes": [],
                "mapped_from": "",
            }
    destination = canonical_destination(
        str(record.get("parent") or record.get("accepted_parent") or record.get("genre") or ""),
        str(record.get("subgenre") or ""),
    )
    destination["mapped_from"] = ""
    return destination


def plan_folder_creation(
    *,
    vault_folder_id: str,
    records: Sequence[Mapping[str, Any]],
    existing_folders: Optional[Mapping[str, Sequence[str]]] = None,
    recorded: Optional[Sequence[Mapping[str, Any]]] = None,
    folder_mapping: Optional[Mapping[str, Any]] = None,
    now_utc: Optional[datetime] = None,
    scope: str = "all",
) -> Dict[str, Any]:
    """Build the deduplicated folder plan, including nested parent/subgenre destinations.

    ``existing_folders`` maps a folder name to its existing id(s). A key containing ``/`` is a path
    relative to the Vault root (``Hardstyle/Rawstyle``); a bare key is a direct child of the root.
    Parent items are created first; a subgenre item records its parent folder key so execution can
    resolve the real parent id instead of nesting everything under the root.

    ``folder_mapping`` is the operator-approved alias map for destinations the taxonomy cannot
    resolve unambiguously. It is echoed into the plan (and its preview hash) for review.
    """
    existing = existing_folders or {}
    mapping = normalize_folder_mapping(folder_mapping)
    root = str(vault_folder_id)
    existing_by_parent: Dict[str, Dict[str, List[str]]] = {}
    for name, ids in existing.items():
        text = str(name)
        if "/" in text:
            parent_part, child_part = text.split("/", 1)
        else:
            parent_part, child_part = "", text
        parent_norm = _norm(parent_part) if parent_part.strip() else ""
        existing_by_parent.setdefault(parent_norm, {}).setdefault(_norm(child_part), []).extend(
            str(i) for i in (ids or [])
        )
    recorded_by_key = {str(row.get("folder_key") or ""): row for row in (recorded or [])}

    candidates: Dict[str, Dict[str, Any]] = {}
    invalid: List[Dict[str, Any]] = []
    mapped_records: List[Dict[str, Any]] = []
    for record in records:
        destination = _record_destination(record, mapping)
        if not destination["valid"]:
            invalid.append(
                {
                    "file_id": str(record.get("file_id") or ""),
                    "reason": destination["reason"],
                }
            )
            continue
        if destination.get("mapped_from"):
            mapped_records.append(
                {
                    "file_id": str(record.get("file_id") or ""),
                    "alias": destination["mapped_from"],
                    "destination": "/".join(destination["segments"]),
                }
            )
        parent_name = destination["segments"][0]
        parent_key = folder_key(root, parent_name)
        full_path = "/".join(["Vault"] + destination["segments"])
        parent = candidates.setdefault(
            parent_key,
            {
                "folder_key": parent_key,
                "parent_id": root,
                "parent_folder_key": "",
                "folder_name": parent_name,
                "depth": 1,
                "path": parent_name,
                "file_ids": [],
                "requested_paths": set(),
            },
        )
        parent["file_ids"].append(str(record.get("file_id") or ""))
        parent["requested_paths"].add(full_path + "/")
        if len(destination["segments"]) > 1:
            sub_name = destination["segments"][1]
            sub_key = folder_key(parent_key, sub_name)
            sub = candidates.setdefault(
                sub_key,
                {
                    "folder_key": sub_key,
                    "parent_id": "",
                    "parent_folder_key": parent_key,
                    "folder_name": sub_name,
                    "depth": 2,
                    "path": f"{parent_name}/{sub_name}",
                    "file_ids": [],
                    "requested_paths": set(),
                },
            )
            sub["file_ids"].append(str(record.get("file_id") or ""))
            sub["requested_paths"].add(full_path + "/")

    items: List[Dict[str, Any]] = []
    for key, entry in sorted(
        candidates.items(), key=lambda kv: (kv[1]["depth"], kv[1]["path"].casefold())
    ):
        name = entry["folder_name"]
        parent_folder_key = entry["parent_folder_key"]
        parent_name_norm = (
            _norm(candidates[parent_folder_key]["folder_name"]) if parent_folder_key else ""
        )
        existing_ids = sorted(
            set(existing_by_parent.get(parent_name_norm, {}).get(_norm(name), []))
        )
        journal_row = recorded_by_key.get(key) or {}
        journal_id = str(journal_row.get("folder_id") or "")
        if len(existing_ids) > 1:
            status = STATUS_DUPLICATE_CONFLICT
            reason = f"{len(existing_ids)} existing folders share this canonical name"
            folder_id = ""
        elif len(existing_ids) == 1:
            status = STATUS_EXISTS
            reason = "canonical folder already exists"
            folder_id = existing_ids[0]
        elif journal_id:
            status = STATUS_EXISTS
            reason = "folder was created by an earlier approved run"
            folder_id = journal_id
        elif journal_row.get("status") == STATUS_UNKNOWN:
            status = STATUS_UNKNOWN
            reason = "an earlier attempt reported an unknown outcome; reconcile before creating again"
            folder_id = ""
        else:
            status = STATUS_CREATE
            reason = "missing canonical destination folder; created only by an approved execute"
            folder_id = ""
        items.append(
            {
                "folder_key": key,
                "parent_id": entry["parent_id"],
                "parent_folder_key": parent_folder_key,
                "folder_name": name,
                "folder_id": folder_id,
                "depth": entry["depth"],
                "path": entry["path"],
                "status": status,
                "reason": reason,
                "file_count": len(set(entry["file_ids"])),
                "file_ids": sorted(set(entry["file_ids"]))[:25],
                "requested_paths": sorted(entry["requested_paths"]),
            }
        )

    counts = {
        "destinations": len(candidates),
        "exists": sum(1 for i in items if i["status"] == STATUS_EXISTS),
        "create": sum(1 for i in items if i["status"] == STATUS_CREATE),
        "nested": sum(1 for i in items if i["depth"] > 1),
        "duplicate_conflicts": sum(1 for i in items if i["status"] == STATUS_DUPLICATE_CONFLICT),
        "unknown": sum(1 for i in items if i["status"] == STATUS_UNKNOWN),
        "invalid_records": len(invalid),
        "records": len(records),
        "mapped_records": len(mapped_records),
    }
    payload = {
        "version": VAULT_FOLDER_VERSION,
        "scope": scope,
        "vault_folder_id": root,
        "generated_utc": _utc_iso(now_utc),
        "items": items,
        "invalid_records": invalid,
        "counts": counts,
        "mapping": {
            "applied": mapped_records,
            "entries": sorted(mapping.values(), key=lambda m: m["alias"].casefold()),
        },
        "policy": {
            "subgenre_optional": True,
            "nested_destinations": True,
            "creates_duplicates": False,
            "creates_inside_vault_root_only": True,
            "moves_files": False,
        },
    }
    payload["preview_hash"] = _digest(payload)
    return payload


def plan_from_route_plan(
    plan: Mapping[str, Any],
    *,
    vault_folder_id: str,
    existing_folders: Optional[Mapping[str, Sequence[str]]] = None,
    recorded: Optional[Sequence[Mapping[str, Any]]] = None,
    folder_mapping: Optional[Mapping[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a folder plan from a route/move plan JSON payload."""
    records: List[Mapping[str, Any]] = []
    for key in ("items", "plan", "records", "destinations", "work"):
        value = plan.get(key)
        if isinstance(value, list):
            records.extend(item for item in value if isinstance(item, Mapping))
    return plan_folder_creation(
        vault_folder_id=vault_folder_id,
        records=records,
        existing_folders=existing_folders,
        recorded=recorded,
        folder_mapping=folder_mapping,
        now_utc=now_utc,
    )


def plan_from_database(
    db: Any,
    *,
    vault_folder_id: str,
    existing_folders: Optional[Mapping[str, Sequence[str]]] = None,
    folder_mapping: Optional[Mapping[str, Any]] = None,
    scope: str = "all",
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Derive destinations from stored USER/LOCKED/HIGH classifications across both roots."""
    from .library_scope import SCOPE_ALL, normalize_scope

    canonical_scope = normalize_scope(scope, default=SCOPE_ALL)
    if canonical_scope == "source":
        scope_sql = "(t.is_live_source = 1 OR EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.role = 'source'))"
    elif canonical_scope == "vault":
        scope_sql = "EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.role = 'vault')"
    else:
        scope_sql = "EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.role IN ('source','vault'))"
    sql = f"""
        SELECT t.file_id,
               MAX(CASE WHEN fd.field_name = 'genre' AND UPPER(fd.state) IN ('USER_LOCKED','HIGH_LOCKED','VERIFIED') THEN fd.value END) AS genre,
               MAX(CASE WHEN fd.field_name = 'subgenre' AND UPPER(fd.state) IN ('USER_LOCKED','HIGH_LOCKED','VERIFIED') THEN fd.value END) AS subgenre
        FROM tracks t
        JOIN field_decisions fd ON fd.file_id = t.file_id
        WHERE COALESCE(t.quarantined, 0) = 0 AND {scope_sql}
        GROUP BY t.file_id
        HAVING genre IS NOT NULL AND TRIM(genre) != ''
        ORDER BY t.file_id
    """
    with db._get_connection() as conn:
        rows = [dict(r) for r in conn.execute(sql).fetchall()]
    return plan_folder_creation(
        vault_folder_id=vault_folder_id,
        records=rows,
        existing_folders=existing_folders,
        recorded=db.get_vault_folder_creations(vault_folder_id),
        folder_mapping=folder_mapping,
        now_utc=now_utc,
        scope=canonical_scope,
    )


def _gate(config: Any) -> bool:
    if bool(getattr(config, "dry_run", True)):
        return False
    if bool(getattr(config, "vault_folder_apply_enabled", False)):
        return True
    try:
        return bool(config.get_bool(VAULT_FOLDER_APPLY_ENABLED, False))
    except Exception:
        return False


def execute_folder_creation(
    config: Any,
    db: Any,
    plan: Mapping[str, Any],
    drive: Any,
    *,
    approval_hash: str,
    journal_path: Optional[Path] = None,
    approve_folder_keys: Optional[Sequence[str]] = None,
    now_utc: Optional[datetime] = None,
    max_folders: int = 25,
) -> Dict[str, Any]:
    """Create the planned folders exactly once, after an exact approval.

    ``approve_folder_keys`` must equal the planned create set: an approval can never widen scope.
    Each folder is one attempt; a successful parent read-back commits it to the journal, and an
    ambiguous outcome is recorded as ``unknown_needs_reconcile`` rather than retried.
    """
    if str(approval_hash or "").strip() != str(plan.get("preview_hash") or ""):
        return {"version": VAULT_FOLDER_VERSION, "status": "refused", "applied": False, "reason": "approval hash does not match this plan"}
    if journal_path is None:
        return {"version": VAULT_FOLDER_VERSION, "status": "refused", "applied": False, "reason": "a journal path is required"}
    if not _gate(config):
        return {
            "version": VAULT_FOLDER_VERSION,
            "status": "refused",
            "applied": False,
            "reason": "DRY_RUN must be false and VAULT_FOLDER_APPLY_ENABLED=true",
        }
    create_items = [item for item in plan.get("items", []) if item.get("status") == STATUS_CREATE]
    if not create_items:
        return {
            "version": VAULT_FOLDER_VERSION,
            "status": "noop",
            "applied": False,
            "created": [],
            "reason": "no folder is missing; nothing to create",
        }
    planned_keys = {str(item["folder_key"]) for item in create_items}
    approved = {str(k) for k in (approve_folder_keys or [])}
    if approved != planned_keys:
        return {
            "version": VAULT_FOLDER_VERSION,
            "status": "refused",
            "applied": False,
            "reason": "approved folder keys must exactly equal the planned create set",
            "planned": sorted(planned_keys),
            "approved": sorted(approved),
        }
    if len(create_items) > int(max_folders):
        return {
            "version": VAULT_FOLDER_VERSION,
            "status": "refused",
            "applied": False,
            "reason": f"plan creates {len(create_items)} folders; the per-run cap is {max_folders}",
        }
    if drive is None or not hasattr(drive, "create_folder_once"):
        return {
            "version": VAULT_FOLDER_VERSION,
            "status": "refused",
            "applied": False,
            "reason": "no write-capable Drive client is available",
        }

    now = _utc_iso(now_utc)
    journal = Path(journal_path)
    journal.parent.mkdir(parents=True, exist_ok=True)
    created: List[Dict[str, Any]] = []
    unknown: List[Dict[str, Any]] = []
    # Existing plan items already carry a verified id; they can satisfy a nested child's parent.
    resolved_ids: Dict[str, str] = {
        str(item.get("folder_key")): str(item.get("folder_id"))
        for item in plan.get("items", [])
        if item.get("folder_key") and item.get("folder_id")
    }
    create_items = sorted(create_items, key=lambda i: (int(i.get("depth") or 1), str(i.get("path") or "")))
    for item in create_items:
        key = str(item["folder_key"])
        name = str(item["folder_name"])
        parent_key = str(item.get("parent_folder_key") or "")
        parent_id = str(item.get("parent_id") or "") or resolved_ids.get(parent_key, "")
        if not parent_id:
            reason = "parent folder was not created or resolved in this run"
            unknown.append({"folder_key": key, "path": item.get("path", ""), "reason": reason})
            db.record_vault_folder_creation(
                key,
                parent_id,
                name,
                status=STATUS_UNKNOWN,
                plan_digest=str(plan.get("preview_hash")),
                journal={"stage": "parent_unresolved", "parent_folder_key": parent_key, "utc": now},
                now_utc=now_utc,
            )
            continue
        existing_id = ""
        try:
            listing = drive.get_children_folders(parent_id)
            matches = listing.get(name) or []
            if len(matches) == 1:
                existing_id = str(matches[0])
        except Exception as exc:
            unknown.append({"folder_key": key, "reason": f"pre-create listing failed: {type(exc).__name__}"})
            db.record_vault_folder_creation(
                key, parent_id, name, status=STATUS_UNKNOWN, plan_digest=str(plan.get("preview_hash")),
                journal={"stage": "pre_create_listing", "error": type(exc).__name__, "utc": now}, now_utc=now_utc,
            )
            continue
        if existing_id:
            db.record_vault_folder_creation(
                key, parent_id, name, folder_id=existing_id, status=STATUS_EXISTS,
                plan_digest=str(plan.get("preview_hash")), journal={"stage": "already_exists", "utc": now}, now_utc=now_utc,
            )
            resolved_ids[key] = existing_id
            created.append(
                {
                    "folder_key": key,
                    "folder_name": name,
                    "folder_id": existing_id,
                    "path": item.get("path", ""),
                    "outcome": "already_existed",
                }
            )
            continue
        try:
            folder_id = drive.create_folder_once(parent_id, name, allow_live_writes=True)
        except Exception as exc:
            # A transport failure is genuinely ambiguous: the folder may exist remotely.
            db.record_vault_folder_creation(
                key, parent_id, name, status=STATUS_UNKNOWN, plan_digest=str(plan.get("preview_hash")),
                journal={"stage": "create", "error": type(exc).__name__, "utc": now}, now_utc=now_utc,
            )
            unknown.append({"folder_key": key, "reason": f"create outcome unknown: {type(exc).__name__}"})
            with journal.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"event": "folder_create_unknown", "folder": name, "utc": now}, sort_keys=True) + "\n")
            continue
        # Verify the exact parent/name on read-back before claiming success.
        verified = False
        try:
            listing = drive.get_children_folders(parent_id)
            verified = str(folder_id) in [str(i) for i in (listing.get(name) or [])]
        except Exception:
            verified = False
        if not verified:
            db.record_vault_folder_creation(
                key, parent_id, name, folder_id=str(folder_id), status=STATUS_UNKNOWN,
                plan_digest=str(plan.get("preview_hash")),
                journal={"stage": "read_back", "verified": False, "utc": now}, now_utc=now_utc,
            )
            unknown.append({"folder_key": key, "reason": "created folder was not found on read-back"})
            continue
        db.record_vault_folder_creation(
            key, parent_id, name, folder_id=str(folder_id), status=STATUS_CREATED,
            plan_digest=str(plan.get("preview_hash")),
            journal={"stage": "verified", "utc": now, "approved_by": "operator"}, now_utc=now_utc,
        )
        resolved_ids[key] = str(folder_id)
        record = {
            "folder_key": key,
            "folder_name": name,
            "folder_id": str(folder_id),
            "path": item.get("path", ""),
            "outcome": "created",
        }
        created.append(record)
        with journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "create_folder", "utc": now, **record}, sort_keys=True) + "\n")

    summary = {
        "version": VAULT_FOLDER_VERSION,
        "status": "completed" if not unknown else "partial",
        "applied": bool(created),
        "created": created,
        "unknown": unknown,
        "approved_keys": sorted(approved),
        "plan_digest": str(plan.get("preview_hash")),
        "journal": str(journal),
        "moves_files": False,
        "nested_created": [c for c in created if "/" in str(c.get("path") or "")],
    }
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "create_folder_summary", "utc": now, **summary}, sort_keys=True) + "\n")
    return summary
