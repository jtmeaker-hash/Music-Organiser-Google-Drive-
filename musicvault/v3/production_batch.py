"""Bounded production-batch workflow for MusicVault V3.0.3.2.

This module adds an explicit, bounded production path separate from the existing
3/5-ID canary.  It never implicitly selects items: a caller must supply the
exact ordered file IDs (1..50), review a read-only preview and pass its approval
digest to execution.  Source-only scope is explicit; existing Vault corrections
remain out of scope for this workflow.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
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


class ProductionBatchError(RuntimeError):
    pass


class ProductionBatchHold(ProductionBatchError):
    """Fail-closed production-batch gate or precondition refusal."""


def _digest(obj: Any) -> str:
    return stable_fingerprint(PRODUCTION_PREVIEW_VERSION, canonical_json(obj))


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
        file_name = str(item.get("file_name") or fr.get("file_name") or "")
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
            "after_path": f"{desired_path}/{file_name}" if desired_path and file_name else desired_path,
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
    return {
        "file_id": str(enriched.get("file_id") or ""),
        "file_name": str(enriched.get("file_name") or ""),
        "artist": str(enriched.get("artist") or ""),
        "title": str(enriched.get("title") or ""),
        "version": str(enriched.get("version") or ""),
        "before_path": str(enriched.get("before_path") or ""),
        "after_path": str(enriched.get("after_path") or ""),
        "target_folder_path": str(enriched.get("target_folder_path") or ""),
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
                    target_folder_id = str((folder_by_path.get(path) or {}).get("folder_id") or "")
                    if not target_folder_id:
                        raise ProductionBatchHold(f"target_folder_unresolved:{path}")
                    with db.writer() as conn:
                        inflight_id = record_journal(conn, {
                            "operation": "move_file", "file_id": fid,
                            "before_parent_id": current_parent, "after_parent_id": target_folder_id,
                            "before_path": pitem.get("before_path") or "",
                            "after_path": pitem.get("after_path") or pitem.get("target_folder_path") or "",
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
                    if not readback or str(readback.get("parent_id") or "") != target_folder_id:
                        raise ProductionBatchHold("readback_parent_mismatch")
                    moved = {
                        "file_id": fid, "file_name": pitem.get("file_name") or "",
                        "before_parent_id": current_parent, "after_parent_id": target_folder_id,
                        "before_path": pitem.get("before_path") or "",
                        "after_path": pitem.get("after_path") or pitem.get("target_folder_path") or "",
                        "desired_path": pitem.get("target_folder_path") or "",
                        "readback_parent_id": str(readback.get("parent_id") or ""),
                        "readback_verified": True,
                    }
                    moved_items.append(moved)
                    with db.writer() as conn:
                        conn.execute(
                            """UPDATE organisation_state SET observed_parent_id=?, observed_path=?, physical_status='verified',
                               revision=revision+1, updated_utc=? WHERE file_id=?""",
                            (target_folder_id, pitem.get("target_folder_path") or "", utc_iso(), fid),
                        )
                        conn.execute(
                            "DELETE FROM file_locations WHERE file_id=? AND lower(role) IN ('vault','destination')",
                            (fid,),
                        )
                        conn.execute(
                            """INSERT OR REPLACE INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous, observed_utc)
                               VALUES ('vault',?,?,?,?,0,0,?)""",
                            (
                                vault_root_id, fid, target_folder_id,
                                canonical_json(
                                    [s for s in str(pitem.get("target_folder_path") or "").split("/") if s]
                                    + [str(pitem.get("file_name") or fid)]
                                ),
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
    targets: Dict[str, Dict[str, Any]] = {}
    for entry in manifest.get("moved_files") or []:
        fid = str(entry.get("file_id") or "")
        if fid:
            targets[fid] = {
                "file_id": fid,
                "before_parent_id": str(entry.get("before_parent_id") or ""),
                "after_parent_id": str(entry.get("after_parent_id") or ""),
                "before_path": str(entry.get("before_path") or ""),
                "after_path": str(entry.get("after_path") or ""),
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
        targets.setdefault(fid, {
            "file_id": fid,
            "before_parent_id": str(row.get("before_parent_id") or ""),
            "after_parent_id": str(row.get("after_parent_id") or detail.get("target_folder_id") or ""),
            "before_path": str(row.get("before_path") or ""),
            "after_path": str(row.get("after_path") or ""),
        })
    reconciled: List[str] = []
    not_moved: List[str] = []
    unresolved: List[Dict[str, Any]] = []
    for fid, target in sorted(targets.items()):
        after_parent = str(target.get("after_parent_id") or "")
        if not after_parent:
            unresolved.append({"file_id": fid, "reason": "no_target_parent_in_journal_or_manifest"})
            continue
        remote = transport.get_file(fid)
        if not remote:
            unresolved.append({"file_id": fid, "reason": "file_not_found_on_transport"})
            continue
        parent = str(remote.get("parent_id") or "")
        if parent == after_parent:
            now = utc_iso()
            with db.writer() as conn:
                conn.execute(
                    "UPDATE operation_journal SET status='verified', detail_json=?, updated_utc=? "
                    "WHERE job_id=? AND file_id=? AND operation='move_file' AND status='in_flight'",
                    (canonical_json({"reconciled_readback": True, "target_folder_id": after_parent}), now, job_id, fid),
                )
                conn.execute(
                    "UPDATE organisation_state SET observed_parent_id=?, observed_path=?, physical_status='verified', "
                    "revision=revision+1, updated_utc=? WHERE file_id=?",
                    (after_parent, str(target.get("after_path") or ""), now, fid),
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
        "note": "Only exact IDs verified at their recorded target parent were reconciled; no move was replayed.",
    }
