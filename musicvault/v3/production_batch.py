"""Bounded production-batch workflow for MusicVault V3.0.3.3.

This module adds an explicit, bounded production path separate from the existing
3/5-ID canary.  It never implicitly selects items: a caller must supply the
exact ordered file IDs (1..50), review a read-only preview and pass its approval
digest to execution.  Source-only scope is explicit; existing Vault corrections
remain out of scope for this workflow.

V3.0.3.3 fixes the verified-move full-path invariant (organisation_state.observed_path
must be the full relative folder+filename path, never folder-only) and adds an exact
50-ID path-reconciliation preview/apply workflow for an already-moved 50-ID job.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .organise import DriveTransport, OrganisationHold, plan_organisation
from .schema import V3Database
from .taxonomy import classify
from .util import canonical_json, extract_version_tokens, norm, sha256_file, stable_fingerprint, utc_iso

PRODUCTION_BATCH_VERSION = "v3032_bounded_production_batch_1"
PRODUCTION_PREVIEW_VERSION = "v3032_bounded_production_preview_1"
PRODUCTION_BATCH_CONFIRM_PHRASE = "EXECUTE BOUNDED PRODUCTION BATCH"
PRODUCTION_SCOPE_SOURCE_ONLY = "source_only"
MAX_PRODUCTION_BATCH_IDS = 50
DEFAULT_TRANSPORT_CHUNK_SIZE = 10
MAX_TRANSPORT_CHUNK_SIZE = 50
SHEET_RECONCILIATION_PHASE = "bounded_exact_sheet_sync"
PRODUCTION_PATH_REPAIR_VERSION = "v3033_path_repair_1"
PATH_REPAIR_CONFIRM_PHRASE = "APPLY EXACT PATH RECONCILIATION REPAIR"
# No production job IDs, manifest IDs, approval/plan digests or receipts are embedded here.
# Callers must supply the reviewed exact identifiers explicitly.
BATCH01_REPAIR_EXPECTED_COUNT = 50


class ProductionBatchError(RuntimeError):
    pass


class ProductionBatchHold(ProductionBatchError):
    """Fail-closed production-batch gate or precondition refusal."""


def _digest(obj: Any) -> str:
    return stable_fingerprint(PRODUCTION_PREVIEW_VERSION, canonical_json(obj))


def _full_after_path(target_folder_path: str, file_name: str) -> str:
    """Return canonical folder/file relative path; never folder-only and never title-derived."""
    folder = "/".join(s for s in str(target_folder_path or "").strip("/").split("/") if s)
    name = str(file_name or "").strip()
    if not folder or not name:
        return ""
    return f"{folder}/{name}"


def _path_is_full_after_path(after_path: str, target_folder_path: str, file_name: str) -> bool:
    raw = str(after_path or "")
    name = str(file_name or "")
    folder = "/".join(s for s in str(target_folder_path or "").strip("/").split("/") if s)
    if not raw or not name or not folder:
        return False
    if "/" in name or "\\" in name or raw.startswith("/") or raw.endswith("/"):
        return False
    return raw == f"{folder}/{name}"


def _verify_move_readback(
    readback: Optional[Mapping[str, Any]],
    *,
    file_id: str,
    expected_parent_id: str,
    expected_file_name: str,
    expected_after_path: str,
) -> None:
    """Require live readback to prove ID, parent, actual filename and full relative path."""
    if not readback or str(readback.get("id") or "") != str(file_id):
        raise ProductionBatchHold("readback_file_missing_or_id_mismatch")
    if str(readback.get("parent_id") or "") != str(expected_parent_id):
        raise ProductionBatchHold("readback_parent_mismatch")
    actual_name = str(readback.get("name") or "")
    if not actual_name or actual_name != str(expected_file_name):
        raise ProductionBatchHold(f"readback_filename_mismatch:{actual_name}!={expected_file_name}")
    folder = expected_after_path.rsplit("/", 1)[0] if "/" in expected_after_path else ""
    if not _path_is_full_after_path(expected_after_path, folder, expected_file_name):
        raise ProductionBatchHold("missing_or_invalid_full_after_path")


def _normalise_ids(exact_file_ids: Sequence[str], *, max_ids: int = MAX_PRODUCTION_BATCH_IDS) -> List[str]:
    if exact_file_ids is None:
        raise ProductionBatchHold("exact_file_ids_required")
    ids = [str(x).strip() for x in exact_file_ids]
    if not ids or any(not x for x in ids):
        raise ProductionBatchHold("exact_file_ids_empty")
    if len(ids) != len(set(ids)):
        raise ProductionBatchHold("exact_file_ids_duplicate")
    cap = min(int(max_ids or MAX_PRODUCTION_BATCH_IDS), MAX_PRODUCTION_BATCH_IDS)
    if len(ids) > cap:
        raise ProductionBatchHold(f"production_batch_cap_exceeded:max_{cap}")
    return ids


def load_folder_index_from_capture(capture: Mapping[str, Any], vault_root_id: str) -> Dict[str, Any]:
    """Build a read-only canonical folder index from a captured Drive root inventory."""
    roots = capture.get("roots") if isinstance(capture, Mapping) else None
    vault = (roots or {}).get("vault") if isinstance(roots, Mapping) else None
    folders = list((vault or {}).get("folders") or [])
    by_parent: Dict[str, List[Dict[str, Any]]] = {}
    for f in folders:
        if not isinstance(f, Mapping):
            continue
        by_parent.setdefault(str(f.get("parent_id") or ""), []).append(dict(f))
    paths: Dict[str, Dict[str, Any]] = {}

    def walk(parent_id: str, prefix: str) -> None:
        children = by_parent.get(parent_id, [])
        names = [str(c.get("name") or "") for c in children]
        for child in children:
            name = str(child.get("name") or "")
            path = f"{prefix}/{name}" if prefix else name
            same = [c for c in children if str(c.get("name") or "") == name]
            aliases = sorted({
                str(c.get("name") or "") for c in children
                if norm(c.get("name")) == norm(name) and str(c.get("name") or "") != name
            })
            paths[path] = {
                "folder_ids": sorted(str(c.get("id") or "") for c in same if c.get("id")),
                "duplicate_count": len(same),
                "alias_names": aliases,
                "parent_id": parent_id,
            }
            walk(str(child.get("id") or ""), path)

    walk(vault_root_id, "")
    return {
        "source": "drive_capture",
        "captured_utc": str(capture.get("captured_utc") or ""),
        "complete": bool(capture.get("complete")),
        "vault_root_id": vault_root_id,
        "paths": paths,
    }


def _folder_plan(desired_path: str, folder_index: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    path = str(desired_path or "").strip("/")
    segments = [s for s in path.split("/") if s]
    base: Dict[str, Any] = {
        "path": path,
        "segments": segments,
        "action": "resolve_canonical_at_execution",
        "status": "unknown_until_live_read",
        "existing_folder_id": "",
        "missing_segments": [],
        "blockers": [],
    }
    if not segments:
        base["status"] = "missing_desired_path"
        base["blockers"] = ["missing_desired_path"]
        return base
    if folder_index is None:
        return base
    paths = folder_index.get("paths") or {}
    prefix_segments: List[str] = []
    for idx, segment in enumerate(segments):
        prefix_segments.append(segment)
        entry = paths.get("/".join(prefix_segments))
        if not entry:
            base.update({
                "action": "create_canonical_folders",
                "status": "missing_canonical_folder",
                "missing_segments": segments[idx:],
            })
            return base
        if int(entry.get("duplicate_count") or 0) > 1:
            base.update({
                "action": "conflict_duplicate_canonical_folder",
                "status": "duplicate_canonical_folder",
                "blockers": [f"duplicate_canonical_folder:{segment}"],
            })
            return base
        if entry.get("alias_names"):
            base.update({
                "action": "conflict_folder_alias",
                "status": "folder_alias_collision",
                "blockers": [f"folder_alias_collision:{segment}:{entry.get('alias_names')}"],
            })
            return base
    last = paths.get("/".join(segments)) or {}
    ids = list(last.get("folder_ids") or [])
    base.update({
        "action": "reuse_existing",
        "status": "existing_unique_canonical_folder",
        "existing_folder_id": ids[0] if ids else "",
    })
    return base


def _build_context(
    db: V3Database,
    *,
    vault_root_id: str,
    source_root_id: str,
    folder_index: Optional[Mapping[str, Any]],
    scope: str,
) -> Dict[str, Any]:
    if str(scope or PRODUCTION_SCOPE_SOURCE_ONLY) != PRODUCTION_SCOPE_SOURCE_ONLY:
        raise ProductionBatchHold("scope_out_of_scope_for_v3032:" + str(scope))
    plan = plan_organisation(
        db, vault_root_id=vault_root_id, source_root_id=source_root_id, include_verified=True,
    )
    items = list(plan.get("items") or [])
    by_id = {str(i["file_id"]): i for i in items}
    with db.reader() as conn:
        files = {str(r["file_id"]): dict(r) for r in conn.execute(
            "SELECT file_id, file_name, md5, size, embedded_artist, embedded_title, embedded_version, embedded_isrc "
            "FROM files"
        ).fetchall()}
        locations: Dict[str, List[Dict[str, Any]]] = {}
        for r in conn.execute("SELECT * FROM file_locations").fetchall():
            locations.setdefault(str(r["file_id"]), []).append(dict(r))
        decisions: Dict[str, List[Tuple[str, str, str]]] = {}
        for r in conn.execute("SELECT file_id, field_name, state, value FROM field_decisions").fetchall():
            decisions.setdefault(str(r["file_id"]), []).append(
                (str(r["field_name"]), str(r["state"]), str(r["value"] or ""))
            )
        locks: Dict[str, List[Dict[str, Any]]] = {}
        for r in conn.execute("SELECT file_id, field_name, value, source, note FROM manual_locks").fetchall():
            locks.setdefault(str(r["file_id"]), []).append(dict(r))
        conflicts: Dict[str, int] = {
            str(r["file_id"]): int(r["n"]) for r in conn.execute(
                "SELECT file_id, COUNT(*) n FROM metadata_conflicts WHERE resolved=0 GROUP BY file_id"
            ).fetchall()
        }
        org_state = {str(r["file_id"]): dict(r) for r in conn.execute("SELECT * FROM organisation_state").fetchall()}
        rec_rows = [dict(r) for r in conn.execute(
            "SELECT fr.file_id, fr.recording_id, r.isrc, r.artist, r.title, r.version "
            "FROM file_recordings fr JOIN recordings r USING(recording_id)"
        ).fetchall()]

    file_recordings: Dict[str, List[Dict[str, Any]]] = {}
    recording_ids: Dict[str, set] = {}
    isrc_ids: Dict[str, set] = {}
    for r in rec_rows:
        fid = str(r["file_id"])
        file_recordings.setdefault(fid, []).append(r)
        recording_ids.setdefault(str(r["recording_id"]), set()).add(fid)
        isrc = str(r.get("isrc") or "").strip()
        if isrc:
            isrc_ids.setdefault(isrc, set()).add(fid)
    md5_ids: Dict[Tuple[str, str], set] = {}
    for fid, fr in files.items():
        md5 = str(fr.get("md5") or "").strip()
        if md5:
            md5_ids.setdefault((md5, str(fr.get("size") or 0)), set()).add(fid)
    artist_title_ids: Dict[Tuple[str, str], set] = {}
    for fid, fr in files.items():
        a, t = norm(fr.get("embedded_artist")), norm(fr.get("embedded_title"))
        if a and t:
            artist_title_ids.setdefault((a, t), set()).add(fid)

    return {
        "plan": plan,
        "items": items,
        "by_id": by_id,
        "files": files,
        "locations": locations,
        "decisions": decisions,
        "locks": locks,
        "conflicts": conflicts,
        "org_state": org_state,
        "file_recordings": file_recordings,
        "recording_ids": recording_ids,
        "isrc_ids": isrc_ids,
        "md5_ids": md5_ids,
        "artist_title_ids": artist_title_ids,
        "folder_index": folder_index,
        "vault_root_id": vault_root_id,
        "source_root_id": source_root_id,
        "scope": PRODUCTION_SCOPE_SOURCE_ONLY,
    }


def _manual_lock_conflict(item: Mapping[str, Any], lock_rows: Sequence[Mapping[str, Any]]) -> Tuple[bool, List[Dict[str, Any]]]:
    desired_parent = str(item.get("desired_parent") or "")
    desired_sub = str(item.get("desired_subgenre") or "")
    lock_notes: List[Dict[str, Any]] = []
    conflict = False
    for row in lock_rows:
        field = str(row.get("field_name") or "")
        value = str(row.get("value") or "")
        entry = {"field": field, "value": value, "source": str(row.get("source") or "")}
        lock_notes.append(entry)
        if field == "genre" and desired_parent:
            resolved = str((classify(value, "") or {}).get("parent") or "")
            if norm(value) != norm(desired_parent) and norm(resolved) != norm(desired_parent):
                conflict = True
                entry["conflicts_with_route"] = desired_parent
        elif field == "subgenre" and desired_sub:
            if norm(value) != norm(desired_sub):
                conflict = True
                entry["conflicts_with_route"] = desired_sub
    return conflict, lock_notes


def _enrich_source_items(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    plan = ctx["plan"]
    items = ctx["items"]
    files = ctx["files"]
    locks = ctx["locks"]
    conflicts = ctx["conflicts"]
    decisions = ctx["decisions"]
    org_state = ctx["org_state"]
    folder_index = ctx["folder_index"]
    out: List[Dict[str, Any]] = []
    for item in items:
        if item.get("root_role") != "source" or item.get("status") != "planned" or item.get("blockers"):
            continue
        fid = str(item["file_id"])
        fr = files.get(fid, {})
        rec_rows = ctx["file_recordings"].get(fid, [])
        rec_shared: set = set()
        isrc_shared: set = set()
        trusted_isrcs: List[str] = []
        for rec in rec_rows:
            rid = str(rec.get("recording_id") or "")
            rec_shared |= (ctx["recording_ids"].get(rid, set()) - {fid})
            isrc = str(rec.get("isrc") or "").strip()
            if isrc:
                trusted_isrcs.append(isrc)
                isrc_shared |= (ctx["isrc_ids"].get(isrc, set()) - {fid})
        embedded_isrc = str(fr.get("embedded_isrc") or "").strip()
        md5 = str(fr.get("md5") or "").strip()
        md5_shared = set()
        if md5:
            md5_shared = ctx["md5_ids"].get((md5, str(fr.get("size") or 0)), set()) - {fid}
        key = (norm(fr.get("embedded_artist")), norm(fr.get("embedded_title")))
        at_shared = (ctx["artist_title_ids"].get(key, set()) - {fid}) if key[0] and key[1] else set()
        _, version_tokens, remixer = extract_version_tokens(fr.get("embedded_title") or item.get("title") or "")
        if md5_shared:
            dup_class = "confirmed_exact_md5_byte_duplicate"
        elif rec_shared:
            dup_class = "same_recording_identity_shared_unresolved"
        elif isrc_shared:
            dup_class = "shared_trusted_isrc_unresolved"
        elif at_shared:
            dup_class = "shared_normalized_artist_title_review_signal"
        else:
            dup_class = "none"
        dup_flag = dup_class != "none"
        duplicate_review = {
            "flagged": dup_flag,
            "classification": dup_class,
            "review_signal": dup_flag,
            "shared_normalized_artist_title": bool(at_shared),
            "shared_with_file_ids": sorted(at_shared),
            "shared_recording_file_ids": sorted(rec_shared),
            "shared_isrc_file_ids": sorted(isrc_shared),
            "same_md5_file_ids": sorted(md5_shared),
            "existing_trusted_isrcs": sorted(set(trusted_isrcs)),
            "embedded_isrc": embedded_isrc,
            "version_tokens": sorted(version_tokens),
            "remixer_token": remixer,
            "note": "Review signal only; no delete, merge or survivor selection is permitted.",
        }
        lock_conflict, lock_rows = _manual_lock_conflict(item, locks.get(fid, []))
        conflict_fields = sorted({f for f, s, _v in decisions.get(fid, []) if s == "conflict"})
        unresolved_conflicts = int(conflicts.get(fid, 0))
        folder = _folder_plan(str(item.get("desired_path") or ""), folder_index)
        exclusion: List[str] = []
        if dup_flag:
            exclusion.append(f"duplicate_review:{dup_class}")
        if lock_conflict:
            exclusion.append("manual_lock_conflict")
        if unresolved_conflicts:
            exclusion.append("unresolved_metadata_conflict")
        if conflict_fields:
            exclusion.append("field_decision_conflict")
        if folder.get("blockers"):
            exclusion.extend(folder["blockers"])
        desired_path = str(item.get("desired_path") or "")
        file_name = str(fr.get("file_name") or item.get("file_name") or "")
        enriched = {
            "file_id": fid,
            "file_name": file_name,
            "artist": str(item.get("artist") or fr.get("embedded_artist") or ""),
            "title": str(item.get("title") or fr.get("embedded_title") or ""),
            "version": str(fr.get("embedded_version") or ""),
            "status": str(item.get("status") or ""),
            "root_role": str(item.get("root_role") or ""),
            "desired_parent": str(item.get("desired_parent") or ""),
            "desired_subgenre": str(item.get("desired_subgenre") or ""),
            "desired_path": desired_path,
            "before_path": str(item.get("observed_path") or ""),
            "target_folder_path": desired_path,
            "after_path": _full_after_path(desired_path, file_name),
            "expected_observed_parent_id": str(item.get("observed_parent_id") or ""),
            "blockers": list(item.get("blockers") or []),
            "advisories": list(item.get("advisories") or []),
            "duplicate_review": duplicate_review,
            "manual_locks": lock_rows,
            "manual_lock_conflict": bool(lock_conflict),
            "unresolved_metadata_conflicts": unresolved_conflicts,
            "field_decision_conflict_fields": conflict_fields,
            "folder_plan": folder,
            "folder_creation_required": folder.get("action") == "create_canonical_folders",
            "existing_folder_id": str(folder.get("existing_folder_id") or ""),
            "org_physical_status": str((org_state.get(fid) or {}).get("physical_status") or ""),
            "plan_item_digest": str(item.get("plan_digest") or ""),
            "suggested_first_batch_eligible": not exclusion,
            "exclusion_reasons": sorted(set(exclusion)),
        }
        out.append(enriched)
    return out


def _review_item_preview(enriched: Mapping[str, Any], *, allow_folder_creation: bool, folder_index: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    folder = dict(enriched.get("folder_plan") or {})
    blockers = list(enriched.get("blockers") or [])
    advisories = list(enriched.get("advisories") or [])
    if enriched.get("duplicate_review", {}).get("flagged"):
        advisories.append("duplicate_review:" + str(enriched["duplicate_review"].get("classification")))
    if enriched.get("manual_lock_conflict"):
        blockers.append("manual_lock_conflict")
    if folder.get("blockers"):
        blockers.extend(folder["blockers"])
    if folder_index is not None and folder.get("action") == "create_canonical_folders" and not allow_folder_creation:
        blockers.append("folder_creation_not_authorized:" + str(folder.get("path") or ""))
    target_folder_path = str(enriched.get("target_folder_path") or "")
    file_name = str(enriched.get("file_name") or "")
    after_path = str(enriched.get("after_path") or "")
    if not _path_is_full_after_path(after_path, target_folder_path, file_name):
        blockers.append("missing_or_invalid_full_after_path")
        after_path = _full_after_path(target_folder_path, file_name)
    return {
        "file_id": str(enriched.get("file_id") or ""),
        "file_name": file_name,
        "artist": str(enriched.get("artist") or ""),
        "title": str(enriched.get("title") or ""),
        "version": str(enriched.get("version") or ""),
        "before_path": str(enriched.get("before_path") or ""),
        "after_path": after_path,
        "target_folder_path": target_folder_path,
        "expected_observed_parent_id": str(enriched.get("expected_observed_parent_id") or ""),
        "desired_parent": str(enriched.get("desired_parent") or ""),
        "desired_subgenre": str(enriched.get("desired_subgenre") or ""),
        "blockers": sorted(set(blockers)),
        "advisories": sorted(set(advisories)),
        "duplicate_review": dict(enriched.get("duplicate_review") or {}),
        "manual_locks": list(enriched.get("manual_locks") or []),
        "manual_lock_conflict": bool(enriched.get("manual_lock_conflict")),
        "unresolved_metadata_conflicts": int(enriched.get("unresolved_metadata_conflicts") or 0),
        "field_decision_conflict_fields": list(enriched.get("field_decision_conflict_fields") or []),
        "folder_creation_action": str(folder.get("action") or ""),
        "folder_status": str(folder.get("status") or ""),
        "existing_folder_id": str(folder.get("existing_folder_id") or ""),
        "missing_segments": list(folder.get("missing_segments") or []),
        "folder_creation_required": bool(folder.get("action") == "create_canonical_folders"),
        "folder_creation_authorized": bool(allow_folder_creation),
        "review_required": bool(enriched.get("duplicate_review", {}).get("flagged")),
    }


def _folder_creation_actions(items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    grouped: Dict[str, Dict[str, Any]] = {}
    for item in items:
        path = str(item.get("target_folder_path") or "")
        action = str(item.get("folder_creation_action") or "")
        if not path:
            continue
        entry = grouped.setdefault(path, {
            "path": path,
            "action": action,
            "status": str(item.get("folder_status") or ""),
            "existing_folder_id": str(item.get("existing_folder_id") or ""),
            "missing_segments": list(item.get("missing_segments") or []),
            "file_ids": [],
        })
        if action == "create_canonical_folders":
            entry["action"] = "create_canonical_folders"
        entry["file_ids"].append(str(item.get("file_id") or ""))
    return [grouped[k] for k in sorted(grouped)]


def preview_production_batch(
    db: V3Database,
    exact_file_ids: Sequence[str],
    *,
    vault_root_id: str,
    source_root_id: str = "",
    scope: str = PRODUCTION_SCOPE_SOURCE_ONLY,
    allow_folder_creation: bool = False,
    folder_index: Optional[Mapping[str, Any]] = None,
    max_ids: int = MAX_PRODUCTION_BATCH_IDS,
) -> Dict[str, Any]:
    """Read-only ordered exact-ID production preview with a subset-bound approval digest."""
    ids = _normalise_ids(exact_file_ids, max_ids=max_ids)
    ctx = _build_context(
        db, vault_root_id=vault_root_id, source_root_id=source_root_id,
        folder_index=folder_index, scope=scope,
    )
    enriched_by_id = {str(i["file_id"]): i for i in _enrich_source_items(ctx)}
    preview_items: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    for fid in ids:
        plan_item = ctx["by_id"].get(fid)
        if not plan_item:
            errors.append({"file_id": fid, "reason": "unknown_file_id"})
            continue
        root_role = str(plan_item.get("root_role") or "")
        status = str(plan_item.get("status") or "")
        org_phys = str((ctx["org_state"].get(fid) or {}).get("physical_status") or "")
        if status == "verified" or plan_item.get("already_at_target") or org_phys in ("moved", "verified"):
            errors.append({"file_id": fid, "reason": "already_moved_or_verified"})
            continue
        if root_role != "source":
            errors.append({"file_id": fid, "reason": "out_of_scope_vault_correction_or_non_source", "root_role": root_role})
            continue
        if status == "held" or plan_item.get("blockers"):
            errors.append({"file_id": fid, "reason": "held_or_blocked", "blockers": list(plan_item.get("blockers") or [])})
            continue
        enriched = enriched_by_id.get(fid)
        if not enriched:
            errors.append({"file_id": fid, "reason": "not_in_source_scope_or_not_runnable"})
            continue
        pitem = _review_item_preview(
            enriched, allow_folder_creation=allow_folder_creation, folder_index=folder_index,
        )
        pitem["position"] = len(preview_items)
        preview_items.append(pitem)
        if pitem.get("blockers"):
            # Keep the item visible, but flag the subset as blocked for execution.
            pass

    folder_actions = _folder_creation_actions(preview_items)
    item_blocked_reasons: List[str] = []
    for pitem in preview_items:
        if pitem.get("blockers"):
            item_blocked_reasons.append(
                f"{pitem['file_id']}:" + ",".join(pitem.get("blockers") or [])
            )
    for err in errors:
        item_blocked_reasons.append(f"{err['file_id']}:{err['reason']}")
    blocked = bool(errors) or any(p.get("blockers") for p in preview_items)
    digest_input = {
        "schema": PRODUCTION_PREVIEW_VERSION,
        "scope": PRODUCTION_SCOPE_SOURCE_ONLY,
        "plan_digest": str(ctx["plan"].get("plan_digest") or ""),
        "plan_identity": {
            "organiser_version": str(ctx["plan"].get("organiser_version") or ""),
            "plan_counts": dict(ctx["plan"].get("counts") or {}),
        },
        "vault_root_id": str(vault_root_id or ""),
        "source_root_id": str(source_root_id or ""),
        "ordered_file_ids": list(ids),
        "allow_folder_creation": bool(allow_folder_creation),
        "max_total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
        "items": [
            {
                "file_id": p["file_id"],
                "expected_observed_parent_id": p["expected_observed_parent_id"],
                "before_path": p["before_path"],
                "desired_parent": p["desired_parent"],
                "desired_subgenre": p["desired_subgenre"],
                "target_folder_path": p["target_folder_path"],
                "after_path": p["after_path"],
                "folder_creation_action": p["folder_creation_action"],
                "existing_folder_id": p["existing_folder_id"],
                "folder_creation_required": p["folder_creation_required"],
                "folder_creation_authorized": p["folder_creation_authorized"],
            }
            for p in preview_items
        ],
        "folder_creation_actions": folder_actions,
    }
    approval_digest = _digest(digest_input)
    counts = {
        "requested": len(ids),
        "valid": len(preview_items),
        "unknown_or_invalid": len(errors),
        "blocked_items": sum(1 for p in preview_items if p.get("blockers")),
        "duplicate_flagged": sum(1 for p in preview_items if (p.get("duplicate_review") or {}).get("flagged")),
        "folder_creation_required": sum(1 for p in preview_items if p.get("folder_creation_required")),
        "existing_target_folder_verified": sum(1 for p in preview_items if p.get("folder_status") == "existing_unique_canonical_folder"),
    }
    return {
        "schema": PRODUCTION_PREVIEW_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_preview_no_mutation",
        "auto_action": "none_no_drive_or_sheet_write",
        "scope": PRODUCTION_SCOPE_SOURCE_ONLY,
        "scope_note": "Source-only default. Existing Vault corrections remain out of scope for this workflow.",
        "vault_root_id": str(vault_root_id or ""),
        "source_root_id": str(source_root_id or ""),
        "plan_digest": str(ctx["plan"].get("plan_digest") or ""),
        "ordered_file_ids": list(ids),
        "exact_file_ids": list(ids),
        "approval_digest": approval_digest,
        "preview_digest": approval_digest,
        "allow_folder_creation": bool(allow_folder_creation),
        "total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
        "default_transport_chunk_size": DEFAULT_TRANSPORT_CHUNK_SIZE,
        "transport_chunk_size_note": "Transport chunk size controls journal/checkpoint grouping only; it never expands the selected ordered ID subset or the 50-ID cap.",
        "folder_index_source": str((folder_index or {}).get("source") or "none_unknown_until_live_read"),
        "folder_index_captured_utc": str((folder_index or {}).get("captured_utc") or ""),
        "items": preview_items,
        "folder_creation_actions": folder_actions,
        "errors": errors,
        "blocked": blocked,
        "blocked_reasons": sorted(set(item_blocked_reasons)),
        "valid_for_execution": not blocked,
        "counts": counts,
        "digest_input": digest_input,
    }


def _select_suggested_batch(
    items: Sequence[Mapping[str, Any]], suggested_count: int, *, allow_folder_creation: bool = False,
) -> List[str]:
    count = max(1, min(int(suggested_count or MAX_PRODUCTION_BATCH_IDS), MAX_PRODUCTION_BATCH_IDS))
    eligible = [i for i in items if i.get("suggested_first_batch_eligible")]
    def action_of(it: Mapping[str, Any]) -> str:
        return str((it.get("folder_plan") or {}).get("action") or it.get("folder_creation_action") or "")
    existing = [i for i in eligible if action_of(i) == "reuse_existing"]
    pool = eligible if allow_folder_creation or not existing else existing
    def key(it: Mapping[str, Any]):
        action = action_of(it)
        rank = 0 if action == "reuse_existing" else (1 if action == "resolve_canonical_at_execution" else 2)
        return (rank, str(it.get("desired_path") or ""), str(it.get("file_id") or ""))
    ordered = sorted(pool, key=key)
    return [str(i["file_id"]) for i in ordered[:count]]


def build_source_manifest(
    db: V3Database,
    *,
    vault_root_id: str,
    source_root_id: str = "",
    scope: str = PRODUCTION_SCOPE_SOURCE_ONLY,
    folder_index: Optional[Mapping[str, Any]] = None,
    suggested_count: int = MAX_PRODUCTION_BATCH_IDS,
    allow_folder_creation: bool = False,
) -> Dict[str, Any]:
    """Build the complete read-only source-only review manifest (never truncated)."""
    ctx = _build_context(
        db, vault_root_id=vault_root_id, source_root_id=source_root_id,
        folder_index=folder_index, scope=scope,
    )
    plan = ctx["plan"]
    items = ctx["items"]
    source_review_items = _enrich_source_items(ctx)
    for item in source_review_items:
        item_for_preview = _review_item_preview(
            item, allow_folder_creation=allow_folder_creation, folder_index=folder_index,
        )
        item["preview_blockers"] = item_for_preview["blockers"]
        item["preview_advisories"] = item_for_preview["advisories"]
        item["duplicate_review_flag"] = bool((item.get("duplicate_review") or {}).get("flagged"))
    counts_by_role_status = Counter((str(i.get("root_role") or ""), str(i.get("status") or "")) for i in items)
    exclusion_counts: Counter = Counter()
    for item in source_review_items:
        for reason in item.get("exclusion_reasons") or []:
            exclusion_counts[reason.split(":", 1)[0]] += 1
    eligible_count = sum(1 for i in source_review_items if i.get("suggested_first_batch_eligible"))
    suggested_ids = _select_suggested_batch(
        source_review_items, suggested_count, allow_folder_creation=allow_folder_creation,
    )
    suggested_preview = preview_production_batch(
        db, suggested_ids, vault_root_id=vault_root_id, source_root_id=source_root_id,
        scope=scope, allow_folder_creation=allow_folder_creation, folder_index=folder_index,
    ) if suggested_ids else None
    duplicate_counts = Counter(
        str((i.get("duplicate_review") or {}).get("classification") or "none")
        for i in source_review_items
    )
    folder_actions_all = _folder_creation_actions([
        _review_item_preview(i, allow_folder_creation=allow_folder_creation, folder_index=folder_index)
        for i in source_review_items
    ]) if folder_index is not None else _folder_creation_actions([
        _review_item_preview(i, allow_folder_creation=allow_folder_creation, folder_index=folder_index)
        for i in source_review_items
    ])
    counts = {
        "library_total": len(items),
        "plan_counts": dict(plan.get("counts") or {}),
        "source_planned_runnable": len(source_review_items),
        "source_held_out_of_scope": int(counts_by_role_status.get(("source", "held"), 0)),
        "source_verified_out_of_scope": int(counts_by_role_status.get(("source", "verified"), 0)),
        "vault_correction_planned_out_of_scope": int(counts_by_role_status.get(("vault", "planned"), 0)),
        "vault_verified_out_of_scope": int(counts_by_role_status.get(("vault", "verified"), 0)),
        "vault_held_out_of_scope": int(counts_by_role_status.get(("vault", "held"), 0)),
        "held_remain_held": int((plan.get("counts") or {}).get("held", 0)),
        "source_review_eligible_for_suggestion": eligible_count,
        "source_shared_normalized_artist_title": sum(
            1 for i in source_review_items if (i.get("duplicate_review") or {}).get("shared_normalized_artist_title")
        ),
        "source_duplicate_review_flagged": sum(
            1 for i in source_review_items if (i.get("duplicate_review") or {}).get("flagged")
        ),
        "source_duplicate_review_classifications": dict(sorted(duplicate_counts.items())),
        "source_manual_lock_conflicts": sum(1 for i in source_review_items if i.get("manual_lock_conflict")),
        "source_unresolved_metadata_conflicts": sum(1 for i in source_review_items if i.get("unresolved_metadata_conflicts")),
        "source_field_decision_conflicts": sum(1 for i in source_review_items if i.get("field_decision_conflict_fields")),
        "source_excluded_from_suggestion": len(source_review_items) - eligible_count,
        "source_exclusion_reason_counts": dict(sorted(exclusion_counts.items())),
        "source_existing_target_folder_verified": sum(
            1 for i in source_review_items if i.get("folder_plan", {}).get("action") == "reuse_existing"
        ),
        "source_folder_creation_required": sum(
            1 for i in source_review_items if i.get("folder_plan", {}).get("action") == "create_canonical_folders"
        ),
        "suggested_first_batch_count": len(suggested_ids),
    }
    return {
        "schema": PRODUCTION_BATCH_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_full_source_manifest_no_mutation",
        "auto_action": "none_no_drive_or_sheet_write",
        "scope": PRODUCTION_SCOPE_SOURCE_ONLY,
        "scope_note": "Source-only workflow. Existing Vault corrections (nested-to-parent) remain out of scope and require separate owner review.",
        "plan_digest": str(plan.get("plan_digest") or ""),
        "plan_identity": {
            "organiser_version": str(plan.get("organiser_version") or ""),
            "vault_root_id": str(vault_root_id or ""),
            "source_root_id": str(source_root_id or ""),
            "plan_counts": dict(plan.get("counts") or {}),
            "blocked_reasons": dict(plan.get("blocked_reasons") or {}),
        },
        "vault_root_id": str(vault_root_id or ""),
        "source_root_id": str(source_root_id or ""),
        "total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
        "default_transport_chunk_size": DEFAULT_TRANSPORT_CHUNK_SIZE,
        "folder_index_source": str((folder_index or {}).get("source") or "none_unknown_until_live_read"),
        "folder_index_captured_utc": str((folder_index or {}).get("captured_utc") or ""),
        "counts": counts,
        "exclusions": {
            "out_of_scope": {
                "source_held": counts["source_held_out_of_scope"],
                "source_verified": counts["source_verified_out_of_scope"],
                "vault_correction_planned": counts["vault_correction_planned_out_of_scope"],
                "vault_verified": counts["vault_verified_out_of_scope"],
                "vault_held": counts["vault_held_out_of_scope"],
                "note": "Existing Vault corrections remain out of scope for v3.0.3.2. 1,563 held tracks remain held.",
            },
            "source_review_exclusions": [
                {
                    "file_id": i["file_id"],
                    "file_name": i["file_name"],
                    "artist": i["artist"],
                    "title": i["title"],
                    "desired_path": i["desired_path"],
                    "reasons": list(i.get("exclusion_reasons") or []),
                    "duplicate_classification": (i.get("duplicate_review") or {}).get("classification"),
                    "shared_with_file_ids": (i.get("duplicate_review") or {}).get("shared_with_file_ids") or [],
                }
                for i in source_review_items if not i.get("suggested_first_batch_eligible")
            ],
        },
        "folder_creation_actions": folder_actions_all,
        "source_items": source_review_items,
        "items": source_review_items,
        "suggested_first_batch": {
            "max_ids": MAX_PRODUCTION_BATCH_IDS,
            "count": len(suggested_ids),
            "ordered_file_ids": suggested_ids,
            "approval_digest": (suggested_preview or {}).get("approval_digest", ""),
            "preview_blocked": bool((suggested_preview or {}).get("blocked")),
            "preview_blocked_reasons": list((suggested_preview or {}).get("blocked_reasons") or []),
            "allow_folder_creation": bool(allow_folder_creation),
            "selection_criteria": (
                "Source-only planned runnable entries with no duplicate review flag, no unresolved "
                "metadata/field conflict and no manual-lock route conflict; existing verified target "
                "folders preferred. Owner must still review the exact ordered IDs."
            ),
            "preview_counts": dict((suggested_preview or {}).get("counts") or {}),
        },
        "no_auto_action": True,
    }


def manifest_csv_rows(manifest: Mapping[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    suggested = set((manifest.get("suggested_first_batch") or {}).get("ordered_file_ids") or [])
    for item in manifest.get("source_items") or manifest.get("items") or []:
        dup = item.get("duplicate_review") or {}
        folder = item.get("folder_plan") or {}
        rows.append({
            "file_id": item.get("file_id", ""),
            "file_name": item.get("file_name", ""),
            "artist": item.get("artist", ""),
            "title": item.get("title", ""),
            "current_before_path": item.get("before_path", ""),
            "target_after_path": item.get("after_path", ""),
            "target_folder_path": item.get("desired_path", ""),
            "expected_observed_parent_id": item.get("expected_observed_parent_id", ""),
            "blockers": ";".join(item.get("preview_blockers") or item.get("blockers") or []),
            "advisories": ";".join(item.get("preview_advisories") or item.get("advisories") or []),
            "duplicate_review_flag": bool(dup.get("flagged")),
            "duplicate_classification": dup.get("classification", ""),
            "shared_with_file_ids": ";".join(dup.get("shared_with_file_ids") or []),
            "shared_recording_file_ids": ";".join(dup.get("shared_recording_file_ids") or []),
            "shared_isrc_file_ids": ";".join(dup.get("shared_isrc_file_ids") or []),
            "same_md5_file_ids": ";".join(dup.get("same_md5_file_ids") or []),
            "existing_trusted_isrcs": ";".join(dup.get("existing_trusted_isrcs") or []),
            "manual_lock_conflict": bool(item.get("manual_lock_conflict")),
            "unresolved_metadata_conflicts": item.get("unresolved_metadata_conflicts", 0),
            "field_decision_conflict_fields": ";".join(item.get("field_decision_conflict_fields") or []),
            "folder_action": folder.get("action", ""),
            "existing_folder_id": folder.get("existing_folder_id", ""),
            "folder_missing_segments": ";".join(folder.get("missing_segments") or []),
            "suggested_first_batch_eligible": bool(item.get("suggested_first_batch_eligible")),
            "in_suggested_first_batch": item.get("file_id") in suggested,
            "exclusion_reasons": ";".join(item.get("exclusion_reasons") or []),
        })
    return rows


def preview_csv_rows(preview: Mapping[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for item in preview.get("items") or []:
        dup = item.get("duplicate_review") or {}
        rows.append({
            "position": item.get("position", ""),
            "file_id": item.get("file_id", ""),
            "file_name": item.get("file_name", ""),
            "artist": item.get("artist", ""),
            "title": item.get("title", ""),
            "before_path": item.get("before_path", ""),
            "after_path": item.get("after_path", ""),
            "target_folder_path": item.get("target_folder_path", ""),
            "expected_observed_parent_id": item.get("expected_observed_parent_id", ""),
            "blockers": ";".join(item.get("blockers") or []),
            "advisories": ";".join(item.get("advisories") or []),
            "duplicate_review_flag": bool(dup.get("flagged")),
            "duplicate_classification": dup.get("classification", ""),
            "shared_with_file_ids": ";".join(dup.get("shared_with_file_ids") or []),
            "folder_creation_action": item.get("folder_creation_action", ""),
            "existing_folder_id": item.get("existing_folder_id", ""),
            "folder_creation_required": item.get("folder_creation_required"),
            "folder_creation_authorized": item.get("folder_creation_authorized"),
        })
    for err in preview.get("errors") or []:
        rows.append({
            "position": "",
            "file_id": err.get("file_id", ""),
            "rejected_reason": err.get("reason", ""),
            "blockers": err.get("reason", ""),
        })
    return rows


def _inspect_live_folder(
    transport: DriveTransport,
    vault_root_id: str,
    segments: Sequence[str],
) -> Dict[str, Any]:
    parent_id = vault_root_id
    for idx, segment in enumerate(segments):
        children = transport.list_children(parent_id)
        folders = [
            c for c in children
            if "folder" in str(c.get("mime_type") or c.get("mimeType") or "")
        ]
        exact = [f for f in folders if str(f.get("name") or "") == segment]
        aliases = [
            f for f in folders
            if norm(f.get("name")) == norm(segment) and str(f.get("name") or "") != segment
        ]
        if len(exact) > 1:
            return {"action": "conflict_duplicate_canonical_folder", "reason": f"duplicate_canonical_folder:{segment}",
                    "folder_id": "", "missing_segments": list(segments[idx:])}
        if not exact and aliases:
            return {"action": "conflict_folder_alias", "reason": f"folder_alias_collision:{segment}:{[a.get('name') for a in aliases]}",
                    "folder_id": "", "missing_segments": list(segments[idx:])}
        if not exact:
            return {"action": "create_canonical_folders", "reason": "", "folder_id": "",
                    "missing_segments": list(segments[idx:]), "parent_id": parent_id}
        parent_id = str(exact[0]["id"])
    return {"action": "reuse_existing", "reason": "", "folder_id": parent_id, "missing_segments": []}


def _create_missing_folders(
    db: V3Database,
    transport: DriveTransport,
    vault_root_id: str,
    path: str,
    *,
    job_id: str,
    plan_digest: str,
    created_actions: List[Dict[str, Any]],
) -> str:
    segments = [s for s in path.split("/") if s]
    parent_id = vault_root_id
    for idx, segment in enumerate(segments):
        children = transport.list_children(parent_id)
        folders = [c for c in children if "folder" in str(c.get("mime_type") or c.get("mimeType") or "")]
        exact = [f for f in folders if str(f.get("name") or "") == segment]
        aliases = [f for f in folders if norm(f.get("name")) == norm(segment) and str(f.get("name") or "") != segment]
        if len(exact) > 1:
            raise ProductionBatchHold(f"duplicate_canonical_folder:{segment}")
        if not exact and aliases:
            raise ProductionBatchHold(f"folder_alias_collision:{segment}")
        if exact:
            parent_id = str(exact[0]["id"])
            continue
        folder = transport.create_folder(parent_id, segment)
        fid = str(folder.get("id") or "")
        if not fid:
            raise ProductionBatchHold(f"folder_creation_returned_no_id:{segment}")
        now = utc_iso()
        action = {
            "folder_id": fid, "parent_id": parent_id, "name": segment,
            "path": "/".join(segments[: idx + 1]),
        }
        created_actions.append(action)
        with db.writer() as conn:
            conn.execute(
                """INSERT INTO folder_creations(folder_key, parent_id, folder_name, folder_id, status, plan_digest,
                   journal_json, created_utc, updated_utc)
                   VALUES (?,?,?,?,'created',?,?,?,?)
                   ON CONFLICT(folder_key) DO UPDATE SET folder_id=excluded.folder_id, status='created',
                     parent_id=excluded.parent_id, folder_name=excluded.folder_name, updated_utc=excluded.updated_utc""",
                (
                    stable_fingerprint("vault_folder", vault_root_id, *segments[: idx + 1])[:24],
                    parent_id, segment, fid, plan_digest,
                    canonical_json({"job_id": job_id, "created": action, "production_batch": True}),
                    now, now,
                ),
            )
            conn.execute(
                """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
                   before_path, after_path, status, detail_json, created_utc, updated_utc)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, "create_folder", "", "", parent_id, "", str(action["path"]), "created",
                    canonical_json({"folder_id": fid, "name": segment, "production_batch": True}),
                    now, now,
                ),
            )
        parent_id = fid
    return parent_id


def execute_production_batch(
    db: V3Database,
    approval_digest: str,
    exact_file_ids: Sequence[str],
    *,
    transport: DriveTransport,
    vault_root_id: str,
    source_root_id: str = "",
    confirm: bool = False,
    allow_folder_creation: bool = False,
    folder_index: Optional[Mapping[str, Any]] = None,
    transport_chunk_size: int = DEFAULT_TRANSPORT_CHUNK_SIZE,
    max_ids: int = MAX_PRODUCTION_BATCH_IDS,
    actor: str = "owner",
    job_id: Optional[str] = None,
    scope: str = PRODUCTION_SCOPE_SOURCE_ONLY,
) -> Dict[str, Any]:
    """Execute only the exact ordered 1..50-ID subset bound by the approval digest."""
    if not confirm:
        raise ProductionBatchHold("execution_requires_explicit_confirmation")
    digest = str(approval_digest or "").strip()
    if not digest:
        raise ProductionBatchHold("missing_approval_digest")
    ids = _normalise_ids(exact_file_ids, max_ids=max_ids)
    chunk_size = max(1, min(int(transport_chunk_size or DEFAULT_TRANSPORT_CHUNK_SIZE), MAX_TRANSPORT_CHUNK_SIZE))

    preview = preview_production_batch(
        db, ids, vault_root_id=vault_root_id, source_root_id=source_root_id,
        scope=scope, allow_folder_creation=allow_folder_creation, folder_index=folder_index,
        max_ids=max_ids,
    )
    if preview.get("approval_digest") != digest:
        raise ProductionBatchHold("approval_digest_mismatch_or_stale_preview_replan_required")
    if preview.get("blocked"):
        raise ProductionBatchHold("production_batch_blocked:" + ";".join(preview.get("blocked_reasons") or ["unknown"]))
    if not isinstance(transport, object) or not all(hasattr(transport, m) for m in ("get_file", "list_children", "create_folder", "move_file")):
        raise ProductionBatchHold("invalid_transport_contract")
    if hasattr(transport, "ancestry"):
        anc = transport.ancestry(vault_root_id)
        if not anc or vault_root_id not in anc:
            raise ProductionBatchHold("vault_root_unreachable")

    # Refuse blindly replaying an uncertain prior write for any selected ID.
    with db.reader() as conn:
        uncertain = [
            str(r["file_id"]) for r in conn.execute(
                "SELECT DISTINCT file_id FROM operation_journal WHERE operation='move_file' "
                "AND status='in_flight' AND file_id IN (%s)" % ",".join("?" for _ in ids),
                tuple(ids),
            ).fetchall()
        ]
    if uncertain:
        raise ProductionBatchHold("uncertain_prior_write_requires_reconcile:" + ",".join(sorted(uncertain)))

    # Live parent preconditions for every selected ID before any write.
    preflight_items: List[Dict[str, Any]] = []
    for pitem in preview["items"]:
        fid = str(pitem["file_id"])
        remote = transport.get_file(fid)
        if not remote or str(remote.get("id") or "") != fid:
            raise ProductionBatchHold(f"file_not_found_on_transport:{fid}")
        current_parent = str(remote.get("parent_id") or "")
        expected_parent = str(pitem.get("expected_observed_parent_id") or "")
        if current_parent != expected_parent:
            raise ProductionBatchHold(f"stale_parent_precondition:{fid}:{current_parent}!={expected_parent}")
        file_name = str(pitem.get("file_name") or "")
        if str(remote.get("name") or "") != file_name:
            raise ProductionBatchHold(f"stale_filename_precondition:{fid}")
        target_folder_path = str(pitem.get("target_folder_path") or "")
        if not _path_is_full_after_path(str(pitem.get("after_path") or ""), target_folder_path, file_name):
            raise ProductionBatchHold(f"missing_or_invalid_full_after_path:{fid}")
        preflight_items.append({**pitem, "live_parent_id": current_parent})

    # Live canonical destination folder validation (read-only); detect conflicts before any write.
    folder_by_path: Dict[str, Dict[str, Any]] = {}
    for path in sorted({str(p.get("target_folder_path") or "") for p in preflight_items}):
        segments = [s for s in path.split("/") if s]
        live = _inspect_live_folder(transport, vault_root_id, segments)
        if live.get("action", "").startswith("conflict_"):
            raise ProductionBatchHold(str(live.get("reason") or live.get("action")))
        preview_ids = {
            str(p.get("existing_folder_id") or "") for p in preflight_items
            if str(p.get("target_folder_path") or "") == path and p.get("existing_folder_id")
        }
        if preview_ids and live.get("folder_id") and str(live.get("folder_id")) not in preview_ids:
            raise ProductionBatchHold(f"target_folder_id_changed:{path}:{live.get('folder_id')}")
        if preview_ids and not live.get("folder_id"):
            raise ProductionBatchHold(f"target_folder_missing_after_preview:{path}")
        folder_by_path[path] = live
    missing_paths = sorted(p for p, v in folder_by_path.items() if v.get("missing_segments"))
    if missing_paths and not allow_folder_creation:
        raise ProductionBatchHold("folder_creation_not_authorized:" + ",".join(missing_paths))

    now = utc_iso()
    job_id = job_id or f"prod-{now.replace(':', '').replace('-', '')}-{stable_fingerprint(digest, ",".join(ids))[:8]}"
    with db.writer() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO jobs(job_id, job_type, status, stage, total, created_utc, updated_utc, last_heartbeat_utc)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, "bounded_production_batch", "running", "preflight", len(ids), now, now, now),
        )
        conn.execute(
            "UPDATE jobs SET status='running', stage='preflight', total=?, updated_utc=?, last_heartbeat_utc=? WHERE job_id=?",
            (len(ids), now, now, job_id),
        )
        for idx, fid in enumerate(ids):
            conn.execute(
                """INSERT OR REPLACE INTO job_items(job_id, file_id, item_index, status, stage, detail_json, updated_utc)
                   VALUES (?,?,?,?,?,?,?)""",
                (job_id, fid, idx, "pending", "preflight", canonical_json({"approval_digest": digest}), now),
            )

    def record_journal(conn: sqlite3.Connection, entry: Mapping[str, Any]) -> int:
        cur = conn.execute(
            """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
               before_path, after_path, status, detail_json, created_utc, updated_utc)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id, str(entry.get("operation") or ""), str(entry.get("file_id") or ""),
                str(entry.get("before_parent_id") or ""), str(entry.get("after_parent_id") or ""),
                str(entry.get("before_path") or ""), str(entry.get("after_path") or ""),
                str(entry.get("status") or "recorded"), canonical_json(entry.get("detail") or {}),
                utc_iso(), utc_iso(),
            ),
        )
        return int(cur.lastrowid or 0)

    created_folders: List[Dict[str, Any]] = []
    moved_items: List[Dict[str, Any]] = []
    failed_items: List[Dict[str, Any]] = []
    processed = 0
    try:
        # Create only missing canonical folders under the Vault root when explicitly authorized.
        for path in missing_paths:
            _create_missing_folders(
                db, transport, vault_root_id, path, job_id=job_id,
                plan_digest=str(preview.get("plan_digest") or ""), created_actions=created_folders,
            )
            resolved = _inspect_live_folder(transport, vault_root_id, [s for s in path.split("/") if s])
            if resolved.get("folder_id"):
                folder_by_path[path]["folder_id"] = resolved["folder_id"]
                folder_by_path[path]["missing_segments"] = []
            elif resolved.get("action", "").startswith("conflict_"):
                raise ProductionBatchHold(str(resolved.get("reason") or resolved.get("action")))

        for start in range(0, len(preflight_items), chunk_size):
            chunk = preflight_items[start:start + chunk_size]
            for pitem in chunk:
                fid = str(pitem["file_id"])
                processed += 1
                try:
                    remote = transport.get_file(fid)
                    if not remote or str(remote.get("id") or "") != fid:
                        raise ProductionBatchHold("file_not_found_on_transport")
                    current_parent = str(remote.get("parent_id") or "")
                    expected_parent = str(pitem.get("expected_observed_parent_id") or "")
                    if current_parent != expected_parent:
                        raise ProductionBatchHold(f"stale_parent_precondition:{current_parent}!={expected_parent}")
                    path = str(pitem.get("target_folder_path") or "")
                    file_name = str(pitem.get("file_name") or "")
                    after_path = _full_after_path(path, file_name)
                    if not _path_is_full_after_path(after_path, path, file_name):
                        raise ProductionBatchHold("missing_or_invalid_full_after_path")
                    target_folder_id = str((folder_by_path.get(path) or {}).get("folder_id") or "")
                    if not target_folder_id:
                        raise ProductionBatchHold(f"target_folder_unresolved:{path}")
                    with db.writer() as conn:
                        inflight_id = record_journal(conn, {
                            "operation": "move_file", "file_id": fid,
                            "before_parent_id": current_parent, "after_parent_id": target_folder_id,
                            "before_path": pitem.get("before_path") or "",
                            "after_path": after_path,
                            "status": "in_flight",
                            "detail": {
                                "plan_digest": preview.get("plan_digest"),
                                "approval_digest": digest,
                                "production_batch": True,
                                "total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
                                "selected_count": len(ids),
                                "transport_chunk_size": chunk_size,
                                "folder_creation_authorised": bool(allow_folder_creation),
                            },
                        })
                    transport.move_file(fid, target_folder_id)
                    readback = transport.get_file(fid)
                    _verify_move_readback(
                        readback,
                        file_id=fid, expected_parent_id=target_folder_id,
                        expected_file_name=file_name, expected_after_path=after_path,
                    )
                    moved = {
                        "file_id": fid, "file_name": file_name,
                        "before_parent_id": current_parent, "after_parent_id": target_folder_id,
                        "before_path": pitem.get("before_path") or "",
                        "after_path": after_path,
                        "desired_path": path,
                        "readback_parent_id": str(readback.get("parent_id") or ""),
                        "readback_file_name": str(readback.get("name") or ""),
                        "observed_path": after_path,
                        "readback_verified": True,
                    }
                    moved_items.append(moved)
                    with db.writer() as conn:
                        updated = conn.execute(
                            """UPDATE organisation_state SET observed_parent_id=?, observed_path=?, physical_status='verified',
                               revision=revision+1, updated_utc=? WHERE file_id=?""",
                            (target_folder_id, after_path, utc_iso(), fid),
                        )
                        if int(updated.rowcount or 0) != 1:
                            raise ProductionBatchHold("organisation_state_update_missing_row")
                        conn.execute(
                            "DELETE FROM file_locations WHERE file_id=? AND lower(role) IN ('vault','destination')",
                            (fid,),
                        )
                        conn.execute(
                            """INSERT OR REPLACE INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous, observed_utc)
                               VALUES ('vault',?,?,?,?,0,0,?)""",
                            (
                                vault_root_id, fid, target_folder_id,
                                canonical_json([s for s in after_path.split("/") if s]),
                                utc_iso(),
                            ),
                        )
                        conn.execute(
                            "UPDATE operation_journal SET status='verified', detail_json=?, updated_utc=? WHERE journal_id=?",
                            (
                                canonical_json({
                                    "plan_digest": preview.get("plan_digest"),
                                    "approval_digest": digest,
                                    "readback_verified": True,
                                    "target_folder_id": target_folder_id,
                                    "observed_path": after_path,
                                    "readback_filename_verified": True,
                                    "production_batch": True,
                                }),
                                utc_iso(), inflight_id,
                            ),
                        )
                        conn.execute(
                            "UPDATE job_items SET status='verified', stage='drive_moved', detail_json=?, updated_utc=? WHERE job_id=? AND file_id=?",
                            (canonical_json(moved), utc_iso(), job_id, fid),
                        )
                except Exception as exc:
                    failed_items.append({"file_id": fid, "reason": str(exc), "status": "held"})
                    with db.writer() as conn:
                        record_journal(conn, {
                            "operation": "move_file", "file_id": fid,
                            "before_parent_id": pitem.get("expected_observed_parent_id") or "",
                            "after_parent_id": "",
                            "before_path": pitem.get("before_path") or "",
                            "after_path": "",
                            "status": "held",
                            "detail": {
                                "reason": str(exc), "plan_digest": preview.get("plan_digest"),
                                "approval_digest": digest, "production_batch": True,
                            },
                        })
                        conn.execute(
                            "UPDATE job_items SET status='held', stage='drive_failed', detail_json=?, updated_utc=? WHERE job_id=? AND file_id=?",
                            (canonical_json({"reason": str(exc)}), utc_iso(), job_id, fid),
                        )
                    break
            with db.writer() as conn:
                conn.execute(
                    """UPDATE jobs SET processed=?, succeeded=?, failed=?, held=?, stage=?, updated_utc=?, last_heartbeat_utc=?,
                       progress_json=? WHERE job_id=?""",
                    (
                        processed, len(moved_items), len(failed_items), len(failed_items),
                        f"chunk_{start // chunk_size + 1}", utc_iso(), utc_iso(),
                        canonical_json({
                            "total": len(ids), "processed": processed,
                            "moved": len(moved_items), "held": len(failed_items),
                            "total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
                            "transport_chunk_size": chunk_size,
                        }),
                        job_id,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                    (
                        job_id, f"chunk_{start // chunk_size + 1}",
                        canonical_json({"processed": processed, "moved": len(moved_items), "held": len(failed_items)}),
                        utc_iso(),
                    ),
                )
            if failed_items:
                break

        manifest_id = "rb-" + stable_fingerprint("production_batch_rollback", job_id, digest)[:24]
        manifest = {
            "manifest_id": manifest_id,
            "job_id": job_id,
            "batch_kind": "bounded_production_batch",
            "organiser_version": PRODUCTION_BATCH_VERSION,
            "plan_digest": preview.get("plan_digest"),
            "approval_digest": digest,
            "ordered_file_ids": list(ids),
            "total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
            "transport_chunk_size": chunk_size,
            "scope": PRODUCTION_SCOPE_SOURCE_ONLY,
            "vault_root_id": vault_root_id,
            "source_root_id": source_root_id,
            "actor": actor,
            "created_utc": utc_iso(),
            "moved_files": moved_items,
            "folder_creations": created_folders,
            "allow_folder_creation": bool(allow_folder_creation),
            "note": "Rollback moves files back by exact ID; folders are never deleted. Drive+DB verified does not close the batch until the bounded exact Sheet phase also verifies.",
        }
        with db.writer() as conn:
            conn.execute(
                """INSERT INTO rollback_manifests(manifest_id, job_id, status, created_utc, manifest_json)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(manifest_id) DO UPDATE SET status=excluded.status, manifest_json=excluded.manifest_json""",
                (manifest_id, job_id, "applied", manifest["created_utc"], canonical_json(manifest)),
            )
            conn.execute(
                "UPDATE jobs SET status=?, stage=?, updated_utc=?, last_heartbeat_utc=?, progress_json=? WHERE job_id=?",
                (
                    "completed" if not failed_items else "failed",
                    "drive_verified_sheet_pending" if not failed_items else "failed_partial",
                    utc_iso(), utc_iso(),
                    canonical_json({
                        "total": len(ids), "processed": processed,
                        "moved": len(moved_items), "held": len(failed_items),
                        "drive_phase_ok": not failed_items, "sheet_phase": "pending",
                    }),
                    job_id,
                ),
            )
        moved_ids = [m["file_id"] for m in moved_items]
        attempted_failed = [f["file_id"] for f in failed_items]
        remaining = [fid for fid in ids if fid not in moved_ids] if failed_items else []
        phase_receipts = {
            "preflight": {
                "status": "verified_before_write",
                "checked_file_ids": ids,
                "total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
                "selected_count": len(ids),
                "transport_chunk_size": chunk_size,
                "approval_digest": digest,
                "plan_digest": preview.get("plan_digest"),
                "live_parents_revalidated": len(preflight_items),
                "live_folder_conflicts": 0,
            },
            "drive_moves": {
                "status": "verified" if not failed_items else "partial_hold",
                "moved_count": len(moved_items),
                "moved_items": moved_items,
                "failed_items": failed_items,
                "folder_creations": created_folders,
                "readback_verified": not failed_items,
            },
            "db": {
                "status": "verified" if not failed_items else "partial",
                "job_id": job_id,
                "rollback_manifest_id": manifest_id,
                "verified_file_ids": moved_ids,
            },
            "sheet": {"status": "pending", "required_next_phase": SHEET_RECONCILIATION_PHASE},
        }
        return {
            "schema": PRODUCTION_BATCH_VERSION,
            "status": "drive_verified_sheet_pending" if not failed_items else "partial_hold",
            "ok": not failed_items,
            "batch_closed": False,
            "drive_verified": not failed_items,
            "sheet_verified": False,
            "job_id": job_id,
            "plan_digest": preview.get("plan_digest"),
            "approval_digest": digest,
            "scope": PRODUCTION_SCOPE_SOURCE_ONLY,
            "vault_root_id": vault_root_id,
            "source_root_id": source_root_id,
            "ordered_file_ids": list(ids),
            "total_execution_cap": MAX_PRODUCTION_BATCH_IDS,
            "selected_count": len(ids),
            "transport_chunk_size": chunk_size,
            "moved": len(moved_items),
            "moved_items": moved_items,
            "moved_file_ids": moved_ids,
            "already_verified": 0,
            "held": len(failed_items),
            "held_items": failed_items,
            "failed_file_ids": attempted_failed,
            "not_attempted_file_ids": [fid for fid in ids if fid not in moved_ids and fid not in attempted_failed],
            "remaining_reconciliation_ids": remaining,
            "sheet_reconciliation_pending_ids": moved_ids,
            "required_next_phase": SHEET_RECONCILIATION_PHASE,
            "folder_creations": created_folders,
            "rollback_manifest_id": manifest_id,
            "allow_folder_creation": bool(allow_folder_creation),
            "phase_receipts": phase_receipts,
            "auto_action": "none_no_sheet_write",
            "note": "Batch is not closed until DB/Drive and bounded exact Sheet sync both verify.",
        }
    except Exception as exc:
        with db.writer() as conn:
            conn.execute(
                "UPDATE jobs SET status='failed', error_text=?, updated_utc=? WHERE job_id=?",
                (str(exc)[:500], utc_iso(), job_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                (
                    job_id, "interrupted",
                    canonical_json({
                        "processed": processed, "moved": len(moved_items),
                        "folder_creations": created_folders, "error": str(exc),
                    }),
                    utc_iso(),
                ),
            )
        raise ProductionBatchHold(f"production_batch_stopped:{exc}") from exc


def reconcile_production_batch(
    db: V3Database,
    *,
    transport: DriveTransport,
    job_id: str = "",
    manifest_id: str = "",
    confirm: bool = False,
) -> Dict[str, Any]:
    """Read back exact in-flight/manifest IDs; never replays uncertain writes."""
    if not confirm:
        raise ProductionBatchHold("reconcile_requires_explicit_confirmation")
    if not job_id and not manifest_id:
        raise ProductionBatchHold("job_id_or_manifest_id_required")
    manifest: Dict[str, Any] = {}
    if manifest_id:
        with db.reader() as conn:
            row = conn.execute("SELECT * FROM rollback_manifests WHERE manifest_id=?", (manifest_id,)).fetchone()
        if not row:
            raise ProductionBatchHold("rollback_manifest_not_found")
        manifest = json.loads(str(row["manifest_json"] or "{}"))
        job_id = job_id or str(row["job_id"] or manifest.get("job_id") or "")
    if not job_id:
        raise ProductionBatchHold("job_id_missing")
    with db.reader() as conn:
        journal_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM operation_journal WHERE job_id=? AND operation='move_file' "
            "AND status IN ('in_flight','held') ORDER BY journal_id", (job_id,)
        ).fetchall()]
    vault_root_id = str(manifest.get("vault_root_id") or "")
    targets: Dict[str, Dict[str, Any]] = {}
    for entry in manifest.get("moved_files") or []:
        fid = str(entry.get("file_id") or "")
        if fid:
            after_path = str(entry.get("after_path") or "")
            file_name = str(entry.get("file_name") or (after_path.rsplit("/", 1)[-1] if after_path else ""))
            desired_path = str(entry.get("desired_path") or (after_path.rsplit("/", 1)[0] if "/" in after_path else ""))
            targets[fid] = {
                "file_id": fid,
                "file_name": file_name,
                "desired_path": desired_path,
                "before_parent_id": str(entry.get("before_parent_id") or ""),
                "after_parent_id": str(entry.get("after_parent_id") or ""),
                "before_path": str(entry.get("before_path") or ""),
                "after_path": after_path,
            }
    for row in journal_rows:
        fid = str(row.get("file_id") or "")
        detail = {}
        try:
            detail = json.loads(str(row.get("detail_json") or "{}"))
        except Exception:
            detail = {}
        if not fid or (row.get("status") == "held" and not row.get("after_parent_id")):
            continue
        after_path = str(row.get("after_path") or "")
        file_name = after_path.rsplit("/", 1)[-1] if "/" in after_path else ""
        desired_path = after_path.rsplit("/", 1)[0] if "/" in after_path else ""
        targets.setdefault(fid, {
            "file_id": fid,
            "file_name": file_name,
            "desired_path": desired_path,
            "before_parent_id": str(row.get("before_parent_id") or ""),
            "after_parent_id": str(row.get("after_parent_id") or detail.get("target_folder_id") or ""),
            "before_path": str(row.get("before_path") or ""),
            "after_path": after_path,
        })
    reconciled: List[str] = []
    not_moved: List[str] = []
    unresolved: List[Dict[str, Any]] = []
    for fid, target in sorted(targets.items()):
        after_parent = str(target.get("after_parent_id") or "")
        if not after_parent:
            unresolved.append({"file_id": fid, "reason": "no_target_parent_in_journal_or_manifest"})
            continue
        after_path = str(target.get("after_path") or "")
        file_name = str(target.get("file_name") or "")
        desired_path = str(target.get("desired_path") or "")
        if not _path_is_full_after_path(after_path, desired_path, file_name):
            unresolved.append({"file_id": fid, "reason": "missing_or_invalid_full_after_path"})
            continue
        remote = transport.get_file(fid)
        if not remote:
            unresolved.append({"file_id": fid, "reason": "file_not_found_on_transport"})
            continue
        parent = str(remote.get("parent_id") or "")
        if parent == after_parent:
            actual_name = str(remote.get("name") or "")
            if not actual_name or actual_name != file_name:
                unresolved.append({"file_id": fid, "reason": f"live_filename_mismatch:{actual_name}!={file_name}"})
                continue
            now = utc_iso()
            with db.writer() as conn:
                conn.execute(
                    "UPDATE operation_journal SET status='verified', detail_json=?, updated_utc=? "
                    "WHERE job_id=? AND file_id=? AND operation='move_file' AND status='in_flight'",
                    (canonical_json({
                        "reconciled_readback": True, "target_folder_id": after_parent,
                        "observed_path": after_path, "readback_filename_verified": True,
                    }), now, job_id, fid),
                )
                conn.execute(
                    "UPDATE organisation_state SET observed_parent_id=?, observed_path=?, physical_status='verified', "
                    "revision=revision+1, updated_utc=? WHERE file_id=?",
                    (after_parent, after_path, now, fid),
                )
                if vault_root_id:
                    conn.execute(
                        "DELETE FROM file_locations WHERE file_id=? AND lower(role) IN ('vault','destination')",
                        (fid,),
                    )
                    conn.execute(
                        """INSERT OR REPLACE INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous, observed_utc)
                           VALUES ('vault',?,?,?,?,0,0,?)""",
                        (vault_root_id, fid, after_parent, canonical_json([s for s in after_path.split("/") if s]), now),
                    )
            reconciled.append(fid)
        elif target.get("before_parent_id") and parent == target.get("before_parent_id"):
            not_moved.append(fid)
        else:
            unresolved.append({"file_id": fid, "reason": f"unexpected_current_parent:{parent}"})
    return {
        "status": "reconciled_readback_only" if not unresolved else "reconcile_hold",
        "job_id": job_id,
        "manifest_id": manifest_id,
        "reconciled_verified_file_ids": reconciled,
        "not_moved_requires_new_approval_file_ids": not_moved,
        "unresolved_file_ids": unresolved,
        "auto_action": "none_no_move_replay",
        "note": "Only exact IDs verified at their recorded target parent and filename were reconciled; no move was replayed.",
    }


def _repair_db_identity(db_identity: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    ident = dict(db_identity or {})
    out: Dict[str, Any] = {}
    for key in ("db_path", "schema_id", "schema_version", "db_uuid"):
        value = ident.get(key)
        if value not in (None, ""):
            out[key] = str(value)
    return out


def _create_online_repair_backup(db_path: Path | str, backup_path: Path | str) -> Dict[str, Any]:
    src_path = Path(db_path).expanduser().resolve()
    dst = Path(backup_path).expanduser()
    if dst.exists():
        raise ProductionBatchHold(f"backup_path_exists:{dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(src_path), timeout=30.0)
    dst_conn = sqlite3.connect(str(dst), timeout=30.0)
    try:
        src.backup(dst_conn)
        dst_conn.commit()
        integrity = [str(r[0]) for r in dst_conn.execute("PRAGMA integrity_check").fetchall()]
        fk = dst_conn.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != ["ok"] or fk:
            raise ProductionBatchHold(f"backup_integrity_failed:integrity={integrity}:fk={len(fk)}")
    except BaseException:
        for conn in (dst_conn, src):
            try:
                conn.close()
            except Exception:
                pass
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        raise
    finally:
        for conn in (dst_conn, src):
            try:
                conn.close()
            except Exception:
                pass
    manifest = {
        "backup_path": str(dst),
        "db_path": str(src_path),
        "size": dst.stat().st_size,
        "sha256": sha256_file(dst),
        "integrity_check": "ok",
        "foreign_key_check": "ok",
        "method": "sqlite3_online_backup",
        "created_utc": utc_iso(),
    }
    try:
        Path(str(dst) + ".manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )
    except OSError:
        pass
    return manifest


def preview_production_path_repair(
    db: V3Database,
    *,
    job_id: str = "",
    manifest_id: str = "",
    approval_digest: str = "",
    plan_digest: str = "",
    transport: Optional[DriveTransport] = None,
    db_identity: Optional[Mapping[str, Any]] = None,
    expected_job_id: Optional[str] = None,
    expected_manifest_id: Optional[str] = None,
    expected_approval_digest: Optional[str] = None,
    expected_plan_digest: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only exact 50-ID path-reconciliation preview for a supplied reviewed job."""
    blockers: List[str] = []
    job_text = str(job_id or "").strip()
    manifest_text = str(manifest_id or "").strip()
    approval_text = str(approval_digest or "").strip()
    plan_text = str(plan_digest or "").strip()
    expected_job = job_text if expected_job_id is None else str(expected_job_id or "").strip()
    expected_manifest = manifest_text if expected_manifest_id is None else str(expected_manifest_id or "").strip()
    expected_approval = approval_text if expected_approval_digest is None else str(expected_approval_digest or "").strip()
    expected_plan = plan_text if expected_plan_digest is None else str(expected_plan_digest or "").strip()
    if not job_text:
        blockers.append("job_id_missing")
    if not manifest_text:
        blockers.append("manifest_id_missing")
    if not approval_text:
        blockers.append("approval_digest_missing")
    if not plan_text:
        blockers.append("plan_digest_missing")
    if job_text != expected_job:
        blockers.append(f"wrong_job_id:{job_text}!={expected_job}")
    if manifest_text != expected_manifest:
        blockers.append(f"wrong_manifest_id:{manifest_text}!={expected_manifest}")
    if approval_text != expected_approval:
        blockers.append("wrong_approval_digest")
    if plan_text != expected_plan:
        blockers.append("wrong_plan_digest")
    job_id = job_text
    manifest_id = manifest_text
    approval_digest = approval_text
    plan_digest = plan_text

    with db.reader() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        rm = conn.execute("SELECT * FROM rollback_manifests WHERE manifest_id=?", (manifest_id,)).fetchone()
        job_items = [dict(r) for r in conn.execute(
            "SELECT * FROM job_items WHERE job_id=? ORDER BY item_index", (job_id,)
        ).fetchall()]
        journal_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM operation_journal WHERE job_id=? AND operation='move_file' ORDER BY journal_id", (job_id,)
        ).fetchall()]
        files_rows: Dict[str, Dict[str, Any]] = {}
        org_rows: Dict[str, Dict[str, Any]] = {}
        loc_rows: Dict[str, List[Dict[str, Any]]] = {}
        ordered_ids: List[str] = []
        manifest_doc: Dict[str, Any] = {}
        if rm is not None:
            try:
                manifest_doc = json.loads(str(rm["manifest_json"] or "{}"))
            except Exception:
                manifest_doc = {}
                blockers.append("rollback_manifest_invalid_json")
            ordered_ids = [str(x) for x in (manifest_doc.get("ordered_file_ids") or [])]
        for fid in ordered_ids:
            fr = conn.execute(
                "SELECT file_id, file_name, observed_parent_id, observed_path, observed_root_role, membership_status "
                "FROM files WHERE file_id=?", (fid,)
            ).fetchone()
            if fr is not None:
                files_rows[fid] = dict(fr)
            org = conn.execute(
                "SELECT file_id, desired_parent, desired_path, observed_parent_id, observed_path, physical_status, "
                "revision, updated_utc FROM organisation_state WHERE file_id=?", (fid,)
            ).fetchone()
            if org is not None:
                org_rows[fid] = dict(org)
            loc_rows[fid] = [dict(r) for r in conn.execute(
                "SELECT * FROM file_locations WHERE file_id=?", (fid,)
            ).fetchall()]
        other_move_rows: List[Dict[str, Any]] = []
        if ordered_ids:
            marks = ",".join("?" for _ in ordered_ids)
            other_move_rows = [dict(r) for r in conn.execute(
                f"SELECT journal_id, job_id, file_id, status FROM operation_journal WHERE operation='move_file' "
                f"AND job_id<>? AND file_id IN ({marks})", (job_id, *ordered_ids),
            ).fetchall()]

    if job is None:
        blockers.append(f"job_not_found:{job_id}")
    else:
        if str(job["job_type"] or "") != "bounded_production_batch":
            blockers.append(f"job_type_mismatch:{job['job_type']}")
        if str(job["status"] or "") != "completed":
            blockers.append(f"job_status_mismatch:{job['status']}")
        if str(job["stage"] or "") != "drive_verified_sheet_pending":
            blockers.append(f"job_stage_mismatch:{job['stage']}")
        if (int(job["total"] or 0), int(job["processed"] or 0), int(job["succeeded"] or 0),
                int(job["failed"] or 0), int(job["held"] or 0)) != (BATCH01_REPAIR_EXPECTED_COUNT, BATCH01_REPAIR_EXPECTED_COUNT,
                                                                       BATCH01_REPAIR_EXPECTED_COUNT, 0, 0):
            blockers.append("job_counters_mismatch")

    if rm is None:
        blockers.append(f"rollback_manifest_not_found:{manifest_id}")
    else:
        if str(rm["job_id"] or "") != str(job_id):
            blockers.append(f"manifest_job_mismatch:{rm['job_id']}!={job_id}")
        if str(rm["status"] or "") != "applied":
            blockers.append(f"manifest_status_mismatch:{rm['status']}")
    if manifest_doc:
        if str(manifest_doc.get("manifest_id") or "") not in ("", str(manifest_id)):
            blockers.append("manifest_id_embedded_mismatch")
        if str(manifest_doc.get("job_id") or "") != str(job_id):
            blockers.append("manifest_embedded_job_mismatch")
        if str(manifest_doc.get("batch_kind") or "") != "bounded_production_batch":
            blockers.append("manifest_batch_kind_mismatch")
        if str(manifest_doc.get("approval_digest") or "") != str(approval_digest):
            blockers.append("manifest_approval_digest_mismatch")
        if str(manifest_doc.get("plan_digest") or "") != str(plan_digest):
            blockers.append("manifest_plan_digest_mismatch")
    elif rm is not None:
        blockers.append("manifest_missing_content")

    if len(ordered_ids) != BATCH01_REPAIR_EXPECTED_COUNT:
        blockers.append(f"manifest_id_count_mismatch:{len(ordered_ids)}")
    if len(set(ordered_ids)) != len(ordered_ids):
        blockers.append("manifest_duplicate_ids")
    if any(not x for x in ordered_ids):
        blockers.append("manifest_empty_id")

    moved_by_id: Dict[str, Dict[str, Any]] = {}
    moved_files = list(manifest_doc.get("moved_files") or [])
    if len(moved_files) != len(ordered_ids):
        blockers.append(f"manifest_moved_count_mismatch:{len(moved_files)}!={len(ordered_ids)}")
    for entry in moved_files:
        if not isinstance(entry, Mapping):
            blockers.append("manifest_invalid_moved_entry")
            continue
        fid = str(entry.get("file_id") or "")
        if not fid:
            blockers.append("manifest_moved_missing_file_id")
            continue
        if fid in moved_by_id:
            blockers.append(f"manifest_duplicate_moved_file_id:{fid}")
            continue
        moved_by_id[fid] = dict(entry)
    if ordered_ids and set(moved_by_id) != set(ordered_ids):
        blockers.append("manifest_moved_ids_mismatch")

    if len(job_items) != len(ordered_ids):
        blockers.append(f"job_items_count_mismatch:{len(job_items)}!={len(ordered_ids)}")
    if [str(r["file_id"] or "") for r in job_items] != ordered_ids:
        blockers.append("job_items_order_mismatch")
    for r in job_items:
        if str(r.get("status") or "") != "verified" or str(r.get("stage") or "") != "drive_moved":
            blockers.append(f"job_item_not_verified:{r.get('file_id')}")

    journal_by_id: Dict[str, Dict[str, Any]] = {}
    for row in journal_rows:
        fid = str(row.get("file_id") or "")
        if fid in journal_by_id:
            blockers.append(f"journal_duplicate_verified_move:{fid}")
            continue
        journal_by_id[fid] = row
        if str(row.get("status") or "") != "verified":
            blockers.append(f"journal_not_verified:{fid}:{row.get('status')}")
    if len(journal_rows) != len(ordered_ids):
        blockers.append(f"journal_count_mismatch:{len(journal_rows)}!={len(ordered_ids)}")
    if ordered_ids and set(journal_by_id) != set(ordered_ids):
        blockers.append("journal_ids_mismatch")
    for row in other_move_rows:
        blockers.append(f"conflicting_other_move_journal:{row.get('file_id')}:{row.get('job_id')}")

    vault_root_id = str(manifest_doc.get("vault_root_id") or "")
    source_root_id = str(manifest_doc.get("source_root_id") or "")
    if not vault_root_id:
        blockers.append("manifest_missing_vault_root_id")
    for fid, moved in moved_by_id.items():
        jrow = journal_by_id.get(fid)
        if not jrow:
            blockers.append(f"journal_missing_verified_move:{fid}")
            continue
        after_parent = str(moved.get("after_parent_id") or "")
        after_path = str(moved.get("after_path") or "")
        file_name = str(moved.get("file_name") or "")
        desired_path = str(moved.get("desired_path") or "")
        if not after_parent:
            blockers.append(f"receipt_missing_after_parent:{fid}")
        if not _path_is_full_after_path(after_path, desired_path, file_name):
            blockers.append(f"receipt_invalid_full_after_path:{fid}")
        if str(moved.get("readback_verified") or "").lower() not in ("true", "1"):
            blockers.append(f"receipt_not_readback_verified:{fid}")
        if str(jrow.get("after_parent_id") or "") != after_parent:
            blockers.append(f"journal_after_parent_mismatch:{fid}")
        if str(jrow.get("after_path") or "") != after_path:
            blockers.append(f"journal_after_path_mismatch:{fid}")
        if str(jrow.get("before_path") or "") != str(moved.get("before_path") or ""):
            blockers.append(f"journal_before_path_mismatch:{fid}")
        try:
            jdetail = json.loads(str(jrow.get("detail_json") or "{}"))
        except Exception:
            jdetail = {}
            blockers.append(f"journal_detail_invalid_json:{fid}")
        if not jdetail.get("readback_verified"):
            blockers.append(f"journal_readback_not_verified:{fid}")
        if str(jdetail.get("approval_digest") or "") != str(approval_digest):
            blockers.append(f"journal_approval_digest_mismatch:{fid}")

    items: List[Dict[str, Any]] = []
    stale_source_items: List[Dict[str, Any]] = []
    for pos, fid in enumerate(ordered_ids):
        moved = moved_by_id.get(fid) or {}
        fr = files_rows.get(fid) or {}
        org = org_rows.get(fid) or {}
        locs = loc_rows.get(fid) or []
        jrow = journal_by_id.get(fid) or {}
        item_blockers: List[str] = []
        expected_file_name = str(moved.get("file_name") or "")
        desired_path = str(moved.get("desired_path") or "")
        expected_after_path = str(moved.get("after_path") or "")
        expected_parent = str(moved.get("after_parent_id") or "")
        db_file_name = str(fr.get("file_name") or "")
        filename_matches = bool(expected_file_name and db_file_name == expected_file_name)
        if not fr:
            item_blockers.append("file_row_missing")
        elif not filename_matches:
            item_blockers.append(f"filename_mismatch:db={db_file_name}:receipt={expected_file_name}")
        if not _path_is_full_after_path(expected_after_path, desired_path, expected_file_name):
            item_blockers.append("missing_or_invalid_full_after_path")
        if not org:
            item_blockers.append("organisation_state_missing")
            current_path = ""
            current_parent = ""
            physical_status = ""
            old_rev = 1
        else:
            current_path = str(org.get("observed_path") or "")
            current_parent = str(org.get("observed_parent_id") or "")
            physical_status = str(org.get("physical_status") or "")
            old_rev = int(org.get("revision") or 1)
            if current_parent != expected_parent:
                item_blockers.append(f"observed_parent_mismatch:{current_parent}!={expected_parent}")
            if physical_status != "verified":
                item_blockers.append(f"physical_status_not_verified:{physical_status}")
        old_buggy_path = desired_path
        status = "blocked"
        change_required = False
        if not item_blockers:
            if expected_after_path and current_path == expected_after_path:
                status = "no_op"
                change_required = False
            elif old_buggy_path and current_path == old_buggy_path:
                status = "repair_required"
                change_required = True
            else:
                item_blockers.append(f"unexpected_observed_path:{current_path}")
        vault_locs = [l for l in locs if str(l.get("role") or "").lower() in ("vault", "destination")]
        source_locs = [l for l in locs if str(l.get("role") or "").lower() == "source"]
        vault_info: Dict[str, Any] = {}
        vault_match = False
        if len(vault_locs) == 1:
            vl = vault_locs[0]
            try:
                pj = json.loads(str(vl.get("path_json") or "[]"))
            except Exception:
                pj = []
            full = "/".join(str(s) for s in pj) if isinstance(pj, list) else ""
            vault_match = (
                str(vl.get("root_id") or "") == vault_root_id
                and str(vl.get("parent_id") or "") == expected_parent
                and full == expected_after_path
            )
            vault_info = {
                "root_id": str(vl.get("root_id") or ""),
                "parent_id": str(vl.get("parent_id") or ""),
                "path": full,
                "path_json": str(vl.get("path_json") or ""),
                "matches_expected": vault_match,
            }
        if not vault_match:
            item_blockers.append(f"file_locations_vault_mismatch:count={len(vault_locs)}")
        stale_source = bool(
            source_locs
            or (fr and (
                str(fr.get("observed_parent_id") or "") != expected_parent
                or str(fr.get("observed_root_role") or "") != "vault"
                or str(fr.get("observed_path") or "") != expected_after_path
            ))
        )
        if stale_source:
            stale_source_items.append({
                "file_id": fid,
                "file_name": db_file_name,
                "files_observed_parent_id": str(fr.get("observed_parent_id") or ""),
                "files_observed_path": str(fr.get("observed_path") or ""),
                "files_observed_root_role": str(fr.get("observed_root_role") or ""),
                "files_membership_status": str(fr.get("membership_status") or ""),
                "source_file_location_rows": len(source_locs),
                "expected_parent_id": expected_parent,
                "expected_path": expected_after_path,
            })
        if transport is not None:
            try:
                remote = transport.get_file(fid)
            except Exception as exc:
                live = {"performed": True, "verified": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
                item_blockers.append(f"live_lookup_error:{type(exc).__name__}")
            else:
                if not remote:
                    live = {"performed": True, "verified": False, "reason": "file_not_found_on_transport"}
                    item_blockers.append("live_file_not_found")
                else:
                    r_id = str(remote.get("id") or "")
                    r_parent = str(remote.get("parent_id") or "")
                    r_name = str(remote.get("name") or "")
                    parent_ok = r_id == fid and r_parent == expected_parent
                    name_ok = bool(r_name) and r_name == expected_file_name
                    live = {
                        "performed": True,
                        "verified": bool(parent_ok and name_ok),
                        "id": r_id,
                        "parent_id": r_parent,
                        "name": r_name,
                        "parent_matches": bool(r_parent == expected_parent),
                        "filename_matches": bool(name_ok),
                    }
                    if not parent_ok:
                        item_blockers.append(f"live_parent_mismatch:{r_parent}!={expected_parent}")
                    if not name_ok:
                        item_blockers.append(f"live_filename_mismatch:{r_name}!={expected_file_name}")
        else:
            live = {"performed": False, "verified": False, "reason": "live_drive_lookup_not_performed"}
        if item_blockers:
            status = "blocked"
            change_required = False
            blockers.extend(f"{fid}:{b}" for b in item_blockers)
        new_rev = old_rev + 1 if change_required else old_rev
        try:
            jdetail = json.loads(str(jrow.get("detail_json") or "{}")) if jrow else {}
        except Exception:
            jdetail = {}
        items.append({
            "position": pos,
            "file_id": fid,
            "file_name": expected_file_name,
            "actual_db_file_name": db_file_name,
            "filename_matches": filename_matches,
            "desired_parent": desired_path,
            "before_move_path": str(moved.get("before_path") or ""),
            "receipt_after_path": expected_after_path,
            "old_observed_path": current_path,
            "old_buggy_folder_path": old_buggy_path,
            "new_observed_path": expected_after_path,
            "expected_after_path": expected_after_path,
            "current_observed_parent_id": current_parent,
            "expected_parent_id": expected_parent,
            "physical_status": physical_status,
            "status": status,
            "change_required": change_required,
            "current_revision": old_rev,
            "revision": old_rev,
            "new_revision": new_rev,
            "journal": {
                "job_id": str(jrow.get("job_id") or ""),
                "journal_id": jrow.get("journal_id"),
                "operation": str(jrow.get("operation") or ""),
                "status": str(jrow.get("status") or ""),
                "before_path": str(jrow.get("before_path") or ""),
                "after_path": str(jrow.get("after_path") or ""),
                "approval_digest": str(jdetail.get("approval_digest") or ""),
            },
            "rollback_manifest_id": str(manifest_id),
            "file_locations": {
                "vault": vault_info,
                "vault_matches_expected": bool(vault_match),
                "source_membership_rows": len(source_locs),
                "source_stale_diagnostic": bool(stale_source),
            },
            "live": live,
            "blockers": item_blockers,
        })

    repair_identity = _repair_db_identity(db_identity)
    digest_input = {
        "schema": PRODUCTION_PATH_REPAIR_VERSION,
        "job_id": str(job_id),
        "manifest_id": str(manifest_id),
        "rollback_manifest_id": str(manifest_id),
        "approval_digest": str(approval_digest),
        "plan_digest": str(plan_digest),
        "vault_root_id": vault_root_id,
        "source_root_id": source_root_id,
        "db_identity": repair_identity,
        "ordered_file_ids": list(ordered_ids),
        "items": [
            {
                "position": item["position"],
                "file_id": item["file_id"],
                "file_name": item["file_name"],
                "old_buggy_folder_path": item["old_buggy_folder_path"],
                "new_observed_path": item["new_observed_path"],
                "expected_parent_id": item["expected_parent_id"],
            }
            for item in items
        ],
    }
    repair_digest = stable_fingerprint(PRODUCTION_PATH_REPAIR_VERSION, canonical_json(digest_input))
    repair_required_ids = [i["file_id"] for i in items if i["status"] == "repair_required"]
    no_op_ids = [i["file_id"] for i in items if i["status"] == "no_op"]
    blocked_flag = bool(blockers)
    live_verified = bool(
        transport is not None
        and not blocked_flag
        and len(items) == BATCH01_REPAIR_EXPECTED_COUNT
        and items
        and all(i["live"].get("verified") for i in items)
    )
    revision_effects = {
        "rows_to_increment": repair_required_ids,
        "rows_already_matching_no_op": no_op_ids,
        "current_revisions": dict(sorted(Counter(str(i["current_revision"]) for i in items).items())),
        "resulting_revisions": dict(sorted(Counter(str(i["new_revision"]) for i in items).items())),
    }
    metadata_effects = {
        "organisation_state_rows_updated": len(repair_required_ids),
        "organisation_state_fields_changed": ["observed_path", "revision", "updated_utc"],
        "organisation_state_revision_increment_per_changed_row": 1,
        "operation_journal_rows_inserted": len(repair_required_ids),
        "operation_journal_insert_operation": "path_repair",
        "drive_changes": 0,
        "drive_moves_replayed": 0,
        "sheet_changes": 0,
        "sheet_preview_required_after_repair": True,
        "field_decisions_changed": 0,
        "manual_locks_changed": 0,
        "files_table_changed": 0,
        "file_locations_changed": 0,
        "historical_journal_rows_modified": 0,
        "job_rows_changed": 0,
        "rollback_manifest_changed": 0,
    }
    return {
        "schema": PRODUCTION_PATH_REPAIR_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_repair_preview_no_mutation",
        "auto_action": "none_no_db_drive_or_sheet_write",
        "job_id": str(job_id),
        "manifest_id": str(manifest_id),
        "rollback_manifest_id": str(manifest_id),
        "approval_digest": str(approval_digest),
        "plan_digest": str(plan_digest),
        "vault_root_id": vault_root_id,
        "source_root_id": source_root_id,
        "db_identity": repair_identity,
        "ordered_file_ids": list(ordered_ids),
        "exact_file_ids": list(ordered_ids),
        "required_exact_file_ids": list(ordered_ids),
        "item_count": len(items),
        "change_count": len(repair_required_ids),
        "no_op_count": len(no_op_ids),
        "no_op": bool(not blocked_flag and len(items) == BATCH01_REPAIR_EXPECTED_COUNT and not repair_required_ids),
        "live_verified": live_verified,
        "live_verification": {
            "performed": transport is not None,
            "verified": live_verified,
            "required_before_apply": True,
            "note": (
                "Live read-only Drive parent/filename state verified for all 50 IDs."
                if live_verified else (
                    "LIVE DRIVE STATE HAS NOT BEEN VERIFIED in this preview. Apply requires a separate "
                    "authorised live read-only lookup that confirms each exact ID, parent_id and filename."
                )
            ),
        },
        "apply_ready": bool(not blocked_flag and live_verified),
        "blocked": blocked_flag,
        "blockers": sorted(set(blockers)),
        "blocked_reasons": sorted(set(blockers)),
        "items": items,
        "repair_digest": repair_digest,
        "digest_input": digest_input,
        "revision_effects": revision_effects,
        "metadata_effects": metadata_effects,
        "stale_source_membership_diagnostics": {
            "count": len(stale_source_items),
            "note": (
                "files.observed_parent_id/observed_path/observed_root_role and source file_locations rows "
                "still describe pre-move source membership. Reported separately only; not changed by this repair."
            ),
            "items": stale_source_items,
        },
        "untouched_guarantees": [
            "no Drive move or rename", "no Sheet read or write", "no provider or acoustic call",
            "no field_decisions change", "no manual_locks change", "no metadata_conflicts change",
            "no files row change", "no file_locations change", "no historical operation_journal row change",
            "no jobs/job_items/rollback_manifests change", "no unrelated row change",
        ],
        "backup_required_before_apply": True,
        "apply_confirm_phrase": PATH_REPAIR_CONFIRM_PHRASE,
        "note": (
            "Read-only preview. No DB, Drive or Sheet write occurred. Apply only after separate owner approval "
            "of repair_digest, with verified live file/parent state and a verified SQLite online backup."
        ),
    }


def apply_production_path_repair(
    db: V3Database,
    repair_digest: str,
    exact_file_ids: Sequence[str],
    *,
    transport: DriveTransport,
    backup_path: Path | str,
    confirm: bool = False,
    owner_confirm: str = "",
    actor: str = "owner",
    job_id: str = "",
    manifest_id: str = "",
    approval_digest: str = "",
    plan_digest: str = "",
    db_identity: Optional[Mapping[str, Any]] = None,
    expected_job_id: Optional[str] = None,
    expected_manifest_id: Optional[str] = None,
    expected_approval_digest: Optional[str] = None,
    expected_plan_digest: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply the exact 50-ID observed_path repair atomically after approval, live readback and backup."""
    if not confirm or str(owner_confirm or "") != PATH_REPAIR_CONFIRM_PHRASE:
        raise ProductionBatchHold("repair_requires_explicit_confirmation")
    digest = str(repair_digest or "").strip()
    if not digest:
        raise ProductionBatchHold("missing_repair_digest")
    if transport is None or not hasattr(transport, "get_file"):
        raise ProductionBatchHold("live_drive_transport_required")
    ids = [str(x).strip() for x in (exact_file_ids or [])]
    if not ids or any(not x for x in ids):
        raise ProductionBatchHold("exact_file_ids_required")
    if len(ids) != len(set(ids)):
        raise ProductionBatchHold("exact_file_ids_duplicate")
    if len(ids) != BATCH01_REPAIR_EXPECTED_COUNT:
        raise ProductionBatchHold(f"repair_exact_50_ids_required:{len(ids)}")

    preview = preview_production_path_repair(
        db, job_id=job_id, manifest_id=manifest_id, approval_digest=approval_digest,
        plan_digest=plan_digest, transport=transport, db_identity=db_identity,
        expected_job_id=expected_job_id, expected_manifest_id=expected_manifest_id,
        expected_approval_digest=expected_approval_digest, expected_plan_digest=expected_plan_digest,
    )
    if preview.get("blocked"):
        raise ProductionBatchHold("repair_blocked:" + ";".join(preview.get("blockers") or ["unknown"])[:500])
    if not preview.get("live_verified"):
        raise ProductionBatchHold("live_drive_verification_incomplete")
    if list(ids) != list(preview.get("ordered_file_ids") or []):
        raise ProductionBatchHold("exact_file_ids_mismatch_manifest_order")
    if str(preview.get("repair_digest") or "") != digest:
        raise ProductionBatchHold("repair_digest_mismatch_or_stale_preview")

    repair_identity = _repair_db_identity(db_identity)
    if not preview.get("change_count"):
        return {
            "schema": PRODUCTION_PATH_REPAIR_VERSION,
            "generated_utc": utc_iso(),
            "status": "no_op_already_repaired",
            "ok": True,
            "no_op": True,
            "changed": 0,
            "job_id": str(job_id),
            "manifest_id": str(manifest_id),
            "rollback_manifest_id": str(manifest_id),
            "approval_digest": str(approval_digest),
            "plan_digest": str(plan_digest),
            "repair_digest": digest,
            "ordered_file_ids": list(ids),
            "exact_file_ids": list(ids),
            "db_identity": repair_identity,
            "live_verified": True,
            "backup": {"required": False, "created": False, "reason": "no_op_already_repaired"},
            "journal_rows_inserted": 0,
            "verified_after": {"checked": len(ids), "observed_path_matches": len(ids)},
            "db_integrity": {"integrity_check": "ok", "foreign_key_check": "ok"},
            "metadata_effects": {"organisation_state_rows_updated": 0, "drive_changes": 0, "sheet_changes": 0},
            "stale_source_membership_diagnostics": preview.get("stale_source_membership_diagnostics") or {},
            "auto_action": "none_no_drive_or_sheet_write",
            "note": "All 50 observed_path values already equal the verified receipt after_path; nothing was written.",
        }

    raw_backup = str(backup_path or "").strip()
    if not raw_backup:
        raise ProductionBatchHold("backup_path_required")
    backup = _create_online_repair_backup(db.db_path, raw_backup)
    now = utc_iso()
    inserted = 0
    revision_changes: List[Dict[str, Any]] = []
    with db.writer() as conn:
        for item in preview["items"]:
            fid = item["file_id"]
            cur = conn.execute(
                "SELECT observed_parent_id, observed_path, physical_status, revision FROM organisation_state WHERE file_id=?",
                (fid,),
            ).fetchone()
            if cur is None:
                raise ProductionBatchHold(f"stale_state_inside_transaction:{fid}:missing_organisation_state")
            cur_rev = int(cur["revision"] or 1)
            if (cur_rev != int(item["current_revision"])
                    or str(cur["observed_parent_id"] or "") != item["expected_parent_id"]
                    or str(cur["physical_status"] or "") != "verified"):
                raise ProductionBatchHold(f"stale_state_inside_transaction:{fid}")
            if item["status"] == "no_op":
                if str(cur["observed_path"] or "") != item["new_observed_path"]:
                    raise ProductionBatchHold(f"stale_state_inside_transaction:{fid}:observed_path")
                continue
            if str(cur["observed_path"] or "") != item["old_buggy_folder_path"]:
                raise ProductionBatchHold(f"stale_state_inside_transaction:{fid}:observed_path")
            updated = conn.execute(
                "UPDATE organisation_state SET observed_path=?, revision=revision+1, updated_utc=? "
                "WHERE file_id=? AND observed_parent_id=? AND observed_path=? "
                "AND physical_status='verified' AND revision=?",
                (
                    item["new_observed_path"], now, fid, item["expected_parent_id"],
                    item["old_buggy_folder_path"], cur_rev,
                ),
            )
            if int(updated.rowcount or 0) != 1:
                raise ProductionBatchHold(f"guarded_update_mismatch:{fid}")
            conn.execute(
                """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
                   before_path, after_path, status, detail_json, created_utc, updated_utc)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(job_id), "path_repair", fid, item["expected_parent_id"], item["expected_parent_id"],
                    item["old_buggy_folder_path"], item["new_observed_path"], "verified",
                    canonical_json({
                        "repair_version": PRODUCTION_PATH_REPAIR_VERSION,
                        "repair_digest": digest,
                        "approval_digest": str(approval_digest),
                        "plan_digest": str(plan_digest),
                        "original_job_id": str(job_id),
                        "rollback_manifest_id": str(manifest_id),
                        "backup_path": backup["backup_path"],
                        "backup_sha256": backup["sha256"],
                        "old_observed_path": item["old_buggy_folder_path"],
                        "new_observed_path": item["new_observed_path"],
                        "old_revision": int(item["current_revision"]),
                        "new_revision": int(item["new_revision"]),
                        "live_readback_verified": True,
                        "production_batch_path_repair": True,
                        "actor": str(actor),
                    }),
                    now, now,
                ),
            )
            inserted += 1
            revision_changes.append({
                "file_id": fid,
                "old_observed_path": item["old_buggy_folder_path"],
                "new_observed_path": item["new_observed_path"],
                "old_revision": int(item["current_revision"]),
                "new_revision": int(item["new_revision"]),
            })
        for item in preview["items"]:
            row = conn.execute(
                "SELECT observed_parent_id, observed_path, physical_status, revision FROM organisation_state WHERE file_id=?",
                (item["file_id"],),
            ).fetchone()
            if (row is None
                    or str(row["observed_path"] or "") != item["new_observed_path"]
                    or str(row["observed_parent_id"] or "") != item["expected_parent_id"]
                    or str(row["physical_status"] or "") != "verified"
                    or int(row["revision"] or 1) != int(item["new_revision"])):
                raise ProductionBatchHold(f"post_repair_readback_mismatch:{item['file_id']}")
        integrity = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
        fk = [dict(r) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]
        if integrity != ["ok"] or fk:
            raise ProductionBatchHold("post_repair_integrity_or_fk_failed")

    with db.reader() as conn:
        matched = 0
        for item in preview["items"]:
            row = conn.execute(
                "SELECT observed_path, observed_parent_id, physical_status, revision FROM organisation_state WHERE file_id=?",
                (item["file_id"],),
            ).fetchone()
            if (row is not None
                    and str(row["observed_path"] or "") == item["new_observed_path"]
                    and str(row["observed_parent_id"] or "") == item["expected_parent_id"]
                    and str(row["physical_status"] or "") == "verified"
                    and int(row["revision"] or 1) == int(item["new_revision"])):
                matched += 1
        post_journal_count = int(conn.execute(
            "SELECT COUNT(*) FROM operation_journal WHERE job_id=? AND operation='path_repair' AND status='verified'",
            (str(job_id),),
        ).fetchone()[0])
        post_integrity = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
        post_fk = [dict(r) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]
        if matched != len(preview["items"]) or post_integrity != ["ok"] or post_fk:
            raise ProductionBatchHold("post_commit_readback_or_integrity_failed")
    return {
        "schema": PRODUCTION_PATH_REPAIR_VERSION,
        "generated_utc": utc_iso(),
        "status": "completed_path_repair",
        "ok": True,
        "no_op": False,
        "changed": inserted,
        "job_id": str(job_id),
        "manifest_id": str(manifest_id),
        "rollback_manifest_id": str(manifest_id),
        "approval_digest": str(approval_digest),
        "plan_digest": str(plan_digest),
        "repair_digest": digest,
        "ordered_file_ids": list(ids),
        "exact_file_ids": list(ids),
        "db_identity": repair_identity,
        "live_verified": True,
        "backup": backup,
        "journal_rows_inserted": inserted,
        "journal_operation": "path_repair",
        "revision_changes": revision_changes,
        "verified_after": {
            "checked": len(ids),
            "observed_path_matches": matched,
            "path_repair_journal_rows": post_journal_count,
        },
        "db_integrity": {"integrity_check": "ok", "foreign_key_check": "ok"},
        "metadata_effects": {
            "organisation_state_rows_updated": inserted,
            "organisation_state_fields_changed": ["observed_path", "revision", "updated_utc"],
            "operation_journal_rows_inserted": inserted,
            "operation_journal_insert_operation": "path_repair",
            "drive_changes": 0,
            "sheet_changes": 0,
            "field_decisions_changed": 0,
            "manual_locks_changed": 0,
            "files_table_changed": 0,
            "file_locations_changed": 0,
            "historical_journal_rows_modified": 0,
            "job_rows_changed": 0,
            "rollback_manifest_changed": 0,
        },
        "stale_source_membership_diagnostics": preview.get("stale_source_membership_diagnostics") or {},
        "untouched_guarantees": [
            "no Drive move or rename", "no Sheet read or write", "no provider or acoustic call",
            "no field_decisions change", "no manual_locks change", "no files row change",
            "no file_locations change", "no historical operation_journal row change",
            "no jobs/job_items/rollback_manifests change", "no unrelated row change",
        ],
        "auto_action": "db_observed_path_only_no_drive_or_sheet_write",
        "note": (
            "Exact 50 IDs repaired in one atomic guarded transaction from the recorded folder-only bug value "
            "to the verified receipt full after_path; Drive was read only and Sheet was not touched. "
            "Regenerate a fresh bounded Sheet preview only after this repair and owner approval."
        ),
    }
