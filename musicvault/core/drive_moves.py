"""
v2.0.7 approved Google Drive move workflow.

This is the smallest safe executor for already-resolved parent-genre routes. It is deliberately not
a general file mover:

- A plan is built from stable Drive file IDs, the current source parent, and an existing Vault
  folder whose name matches the resolved parent genre. Folders are never created and destinations
  are never guessed: a missing or duplicated folder is a HOLD.
- Only corroborated destination evidence is executable. A single-source MEDIUM classification
  (for example one exact track-level HDRR label, or an approved artist rule) is recorded as a hold
  with reason ``provisional_requires_track_review``; it can never become an item through a config
  flag.
- ``move_authorized`` and ``executable`` are always ``False`` in the plan. Execution requires the
  exact plan digest supplied out of band, plus a live re-validation of file identity and
  destination before each parent change. Sheets approval never authorises a move.
- Every attempt is journalled in ``rollback_manifests`` before mutation, so a crash resumes to a
  verified state instead of repeating work. Rollback is a separate, separately approved plan.
"""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from ..config import Config
from ..db import Database
from ..providers.base import canonical_provider_family
from .coverage import (
    _disabled_families,
    _identity_verification_status,
    decisions as coverage_decisions,
)
from .genre import canonical_genre, validate_effective_pair
from .manual_state import (
    build_manual_snapshot,
    locked_tuple_state,
    snapshot_record,
    unavailable_snapshot,
)
from .organizer import _vault_parent_folder_key, safe_segment
from .routing import CONTRACT_VERSION, assess_route
from .rules import independent_genre_family_count
from .vault_folders import build_nested_folder_map

PLAN_VERSION = 1
MAX_PLAN_ITEMS = 10
MOVE_MODE = "drive_move_plan"
ROLLBACK_MODE = "drive_move_rollback"

# v2.1.6 opt-in parent-only path. It is a distinct mode with its own digest so a normal move plan
# (which requires corroborated evidence) can never be confused with an explicitly approved
# parent-only pilot. The initial live pilot is capped at two exact IDs; a later batch still needs a
# separate plan and approval.
PARENT_ROUTE_MODE = "drive_parent_route_plan"
PARENT_ROUTE_PLAN_VERSION = 1
MAX_PARENT_ROUTE_ITEMS = 2
_PARENT_ROUTE_JOURNAL_KINDS = ("drive_parent_route_execution",)

# Provenance families that describe a preserved human value, a local tag or an artist preference
# rather than independent evidence about this recording.
_NON_EVIDENCE_FAMILIES = frozenset({"embedded", "manual", "artist_rule"})

_MOVED_STATES = frozenset({"moved", "already_correct"})


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_item(item: Dict[str, Any]) -> Dict[str, Any]:
    evidence = item.get("evidence") or {}
    return {
        "file_id": str(item.get("file_id") or ""),
        "name": str(item.get("name") or ""),
        "source_parent_id": str(item.get("source_parent_id") or ""),
        "destination_parent_id": str(item.get("destination_parent_id") or ""),
        "destination_name": str(item.get("destination_name") or ""),
        "reason": str(item.get("reason") or ""),
        "evidence": {
            "genre_confidence": str(evidence.get("genre_confidence") or ""),
            "genre_provenance": str(evidence.get("genre_provenance") or ""),
            "identity_verification": str(evidence.get("identity_verification") or ""),
            "genre_source_families": sorted(str(f) for f in (evidence.get("genre_source_families") or [])),
        },
    }


def compute_plan_sha256(plan: Dict[str, Any]) -> str:
    """
    Digest over exactly what a human approves: the scope and the executable items.

    Cosmetic or generated fields (timestamps, counts, holds) are excluded so regenerating a report
    cannot silently change the approved action, and so tampering with an item invalidates the digest.
    """
    payload = {
        "plan_version": int(plan.get("plan_version") or 0),
        "source_folder_id": str(plan.get("source_folder_id") or ""),
        "vault_folder_id": str(plan.get("vault_folder_id") or ""),
        "max_items": int(plan.get("max_items") or 0),
        "items": [_canonical_item(item) for item in (plan.get("items") or [])],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def compute_rollback_sha256(plan: Dict[str, Any]) -> str:
    payload = {
        "plan_version": int(plan.get("plan_version") or 0),
        "mode": str(plan.get("mode") or ""),
        "items": [
            {
                "file_id": str(item.get("file_id") or ""),
                "current_parent_id": str(item.get("current_parent_id") or ""),
                "original_parent_id": str(item.get("original_parent_id") or ""),
            }
            for item in (plan.get("items") or [])
        ],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _genre_evidence(field_item: Dict[str, Any]) -> Dict[str, Any]:
    families = sorted(
        {str(f) for f in (field_item.get("provenance") or []) if f} - _NON_EVIDENCE_FAMILIES
    )
    independent = independent_genre_family_count(set(families))
    confidence = str(field_item.get("confidence") or "LOW")
    corroborated = confidence == "HIGH" or independent >= 2
    if field_item.get("genre_evidence_kind") == "recording_specific" and "hdrr" in families:
        provenance = "track_level_catalogue"
    elif field_item.get("genre_evidence_kind") == "recording_specific":
        provenance = "recording_verified"
    elif field_item.get("genre_evidence_kind") == "artist_derived":
        provenance = "artist_derived"
    else:
        provenance = "unknown_provenance"
    return {
        "genre_confidence": confidence,
        "genre_provenance": provenance,
        "genre_source_families": families,
        "genre_corroborated": corroborated,
    }


def _hold(file_id: str, name: str, reason: str, detail: str = "") -> Dict[str, Any]:
    return {"file_id": file_id, "name": name, "reason": reason, "detail": detail}


def build_move_plan(
    db: Database,
    config: Config,
    drive: Any,
    *,
    source_folder_id: str,
    vault_folder_id: str,
    max_items: int = MAX_PLAN_ITEMS,
    allowlist_folder_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Build a read-only, digest-bound move plan from stored evidence and the live folder listing.

    Never mutates Drive, Sheets or the database. Every file that cannot be moved on corroborated,
    current evidence is reported in ``holds`` with a specific reason.
    """
    if not isinstance(max_items, int) or not (1 <= max_items <= MAX_PLAN_ITEMS):
        raise ValueError(f"max_items must be an integer between 1 and {MAX_PLAN_ITEMS}")
    source_folder_id = str(source_folder_id or "").strip()
    vault_folder_id = str(vault_folder_id or "").strip()
    if not source_folder_id or not vault_folder_id:
        raise ValueError("source_folder_id and vault_folder_id are required")
    if source_folder_id == vault_folder_id:
        raise ValueError("Source and Vault folders must be different Drive folders")

    allowlist = {str(f).strip() for f in (allowlist_folder_ids or []) if str(f).strip()} or None
    children = list(drive.list_audio_children(source_folder_id) or [])
    vault_folders = drive.get_children_folders(vault_folder_id) or {}
    nested_folders = build_nested_folder_map(drive, vault_folders)
    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    disabled = _disabled_families(config)
    from .rules import hdrr_policy_from_config

    hdrr_policy = hdrr_policy_from_config(config)
    # P0A: a durable USER_LOCKED parent/subgenre is authoritative here too. Before v2.1.6 this
    # surface passed an empty manual map, so a locked parent could be silently ignored.
    manual_snapshot = build_manual_snapshot(db)

    items: List[Dict[str, Any]] = []
    already_correct: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    parent_route_proposals: List[Dict[str, Any]] = []
    seen: set = set()

    for child in sorted(children, key=lambda c: (str(c.get("name") or "").casefold(), str(c.get("id") or ""))):
        fid = str(child.get("id") or "").strip()
        name = str(child.get("name") or "")
        if not fid or fid in seen:
            continue
        seen.add(fid)

        track = tracks.get(fid)
        if track is None:
            holds.append(_hold(fid, name, "not_in_inventory", "file is not present in the stored inventory"))
            continue
        if track.quarantined or track.content_stale:
            holds.append(_hold(fid, name, "stale_or_quarantined", "evidence is stale or the track is quarantined"))
            continue

        parents = [str(p) for p in (child.get("parents") or [])]
        manual_record = snapshot_record(manual_snapshot, fid)
        if manual_record and manual_record.get("status") == "held":
            # A conflicting or ambiguous manual classification is a hold, never a fallback to the
            # machine suggestion.
            holds.append(
                _hold(fid, name, str(manual_record.get("reason")), str(manual_record.get("detail") or ""))
            )
            continue
        candidates = [
            c
            for c in db.get_candidates(fid)
            if not c.is_stale
            and c.content_version in ("", track.metadata.version)
            and canonical_provider_family(c.source_family or c.provider) not in disabled
        ]
        field_data, _tempo_hint = coverage_decisions(
            track, candidates, locked_tuple_state(manual_record), hdrr_policy=hdrr_policy
        )
        genre = field_data["genre"]

        if genre.get("state") == "conflicting" or genre.get("conflict") or genre.get("artist_rule_conflicts"):
            holds.append(_hold(fid, name, "conflicting_evidence", str(genre.get("reason") or "genre evidence conflicts")))
            continue

        canon_g = canonical_genre(str(genre.get("value") or ""))
        subgenre_item = field_data.get("subgenre") or {}
        effective_subgenre = str(subgenre_item.get("value") or "").strip()
        if canon_g and effective_subgenre:
            pair_ok, pair_reason = validate_effective_pair(canon_g, effective_subgenre)
            if not pair_ok:
                holds.append(
                    _hold(
                        fid,
                        name,
                        "incompatible_genre_subgenre_pair",
                        f"{canon_g!r}/{effective_subgenre!r}: {pair_reason}",
                    )
                )
                continue
        folder_key = _vault_parent_folder_key(canon_g) if canon_g else ""
        folder_ids = list(vault_folders.get(folder_key, [])) if folder_key else []
        # get_children_folders is keyed by folder *name*; resolve the same way provenance does.
        if folder_key and not folder_ids:
            for folder_name, ids in vault_folders.items():
                if _vault_parent_folder_key(folder_name) == folder_key:
                    folder_ids.extend(ids)

        genre_confidence = str(genre.get("confidence") or "").upper()
        identity_status = _identity_verification_status(track, candidates)
        candidate_parents = {
            canonical_genre(str(raw))
            for candidate in candidates
            for raw in (getattr(candidate, "genre", None) or [])[:1]
            if canonical_genre(str(raw))
        }
        disputed_parent = bool(genre.get("conflict")) or len(candidate_parents) > 1
        subgenre_ready = bool(effective_subgenre) and subgenre_item.get("state") not in (
            "missing",
            "provisional",
            "retained",
            "conflicting",
        ) and str(subgenre_item.get("confidence") or "").upper() in ("HIGH", "MEDIUM")
        if (
            canon_g
            and safe_segment(canon_g)
            and not disputed_parent
            and genre_confidence in ("HIGH", "MEDIUM")
            and identity_status in ("isrc_supported", "duration_supported")
        ):
            destination_candidate = str(folder_ids[0]) if len(folder_ids) == 1 else ""
            if len(folder_ids) > 1:
                destination_status = "held_ambiguous_destination"
            elif not folder_ids:
                destination_status = "held_missing_destination"
            elif destination_candidate in parents:
                destination_status = "already_in_destination"
            elif source_folder_id not in parents:
                destination_status = "held_unexpected_parent"
            elif destination_candidate == source_folder_id:
                destination_status = "held_destination_equals_source"
            elif allowlist is not None and destination_candidate not in allowlist:
                destination_status = "held_not_allowlisted"
            else:
                destination_status = "resolved_existing_vault_folder"
            parent_route_proposals.append(
                {
                    "file_id": fid,
                    "name": name,
                    "route_kind": "parent_only",
                    "parent_genre": canon_g,
                    "subgenre": effective_subgenre or "needs_review",
                    "subgenre_review_outstanding": not subgenre_ready,
                    "identity_verification": identity_status,
                    "genre_confidence": genre_confidence,
                    "destination_parent_id": destination_candidate or None,
                    "destination_name": canon_g if len(folder_ids) == 1 else "",
                    "destination_status": destination_status,
                    "fully_verified": False,
                    "move_authorized": False,
                    "executable": False,
                }
            )

        if not canon_g or not safe_segment(canon_g):
            holds.append(_hold(fid, name, "missing_genre_evidence", "no resolvable parent genre"))
            continue
        if len(folder_ids) > 1:
            holds.append(_hold(fid, name, "ambiguous_destination_folder", f"{len(folder_ids)} Vault folders match {canon_g!r}"))
            continue
        if not folder_ids:
            holds.append(_hold(fid, name, "missing_destination_folder", f"no existing Vault folder for {canon_g!r}"))
            continue
        destination_id = str(folder_ids[0])
        if destination_id == source_folder_id:
            holds.append(_hold(fid, name, "destination_equals_source", "resolved destination is the source folder"))
            continue
        if allowlist is not None and destination_id not in allowlist:
            holds.append(_hold(fid, name, "destination_not_allowlisted", destination_id))
            continue

        evidence = _genre_evidence(genre)
        evidence["identity_verification"] = _identity_verification_status(track, candidates)

        if destination_id in parents:
            already_correct.append(
                {
                    "file_id": fid,
                    "name": name,
                    "destination_parent_id": destination_id,
                    "destination_name": canon_g,
                    "evidence": evidence,
                }
            )
            continue
        if source_folder_id not in parents:
            holds.append(_hold(fid, name, "unexpected_parent", f"current parents {parents} do not include the source folder"))
            continue
        if not evidence["genre_corroborated"]:
            holds.append(
                _hold(
                    fid,
                    name,
                    "provisional_requires_track_review",
                    f"single-source genre evidence ({evidence['genre_provenance']}, {evidence['genre_confidence']})",
                )
            )
            continue
        if evidence["identity_verification"] not in ("isrc_supported", "duration_supported"):
            holds.append(_hold(fid, name, "text_only_identity", "recording identity is not ISRC- or duration-verified"))
            continue

        items.append(
            {
                "file_id": fid,
                "name": name,
                "source_parent_id": source_folder_id,
                "destination_parent_id": destination_id,
                "destination_name": canon_g,
                "reason": "corroborated_parent_genre",
                "route_kind": "parent_only",
                "subgenre_review_outstanding": not subgenre_ready,
                "fully_verified": False,
                "evidence": evidence,
            }
        )

    inventory_source_ids = {
        t.file_id
        for t in tracks.values()
        if t.is_live_source and str(t.configured_source_id or "") == source_folder_id
    }
    inventory_not_listed = sorted(inventory_source_ids - seen)
    listed_not_in_inventory = sorted(seen - set(tracks))

    truncated = max(0, len(items) - max_items)
    if truncated:
        items = items[:max_items]

    plan: Dict[str, Any] = {
        "plan_version": PLAN_VERSION,
        "mode": MOVE_MODE,
        "created_utc": _utc_iso(),
        "source_folder_id": source_folder_id,
        "vault_folder_id": vault_folder_id,
        "max_items": int(max_items),
        "move_authorized": False,
        "executable": False,
        "items": items,
        "already_correct": already_correct,
        "holds": holds,
        "parent_route_preview": {
            "mode": "read_only_parent_only",
            "move_authorized": False,
            "executable": False,
            "note": (
                "Parent-only proposals are reported separately from full verification. They never "
                "authorize or execute a move; an existing Vault folder is required and subgenre review "
                "may remain outstanding."
            ),
            "proposals": parent_route_proposals,
            "counts": {
                "eligible": len(parent_route_proposals),
                "subgenre_review_outstanding": sum(
                    1 for p in parent_route_proposals if p["subgenre_review_outstanding"]
                ),
                "resolved_destination": sum(
                    1 for p in parent_route_proposals if p["destination_status"] == "resolved_existing_vault_folder"
                ),
                "held_destination": sum(
                    1 for p in parent_route_proposals if p["destination_status"].startswith("held_")
                ),
            },
        },
        "manual_state": {
            "mode": manual_snapshot.get("mode"),
            "sheet_checked": bool(manual_snapshot.get("sheet_checked")),
            "snapshot": manual_snapshot.get("digest"),
            "note": (
                "Durable USER_LOCKED decisions are authoritative. The Tracks sheet is not read by "
                "this offline planner; an unapplied Sheet selection is reported by "
                "routing-explain/parent-route-plan, not inferred here."
            ),
        },
        "counts": {
            "scoped_audio_items": len(seen),
            "executable_items": len(items),
            "already_correct": len(already_correct),
            "holds": len(holds),
            "holds_by_reason": {r: sum(1 for h in holds if h["reason"] == r) for r in sorted({h["reason"] for h in holds})},
            "parent_route_eligible": len(parent_route_proposals),
            "items_truncated_by_limit": truncated,
        },
        "scope_diagnostics": {
            "inventory_source_tracks": len(inventory_source_ids),
            "drive_scoped_audio_items": len(seen),
            "inventory_not_listed_in_source_count": len(inventory_not_listed),
            "inventory_not_listed_in_source_sample": inventory_not_listed[:50],
            "listed_not_in_inventory_count": len(listed_not_in_inventory),
            "listed_not_in_inventory_sample": listed_not_in_inventory[:50],
            "note": (
                "A plan only evaluates audio children the live Drive listing returns. Inventory rows "
                "that the listing did not return are reported here rather than silently inferred."
            ),
        },
    }
    plan["plan_sha256"] = compute_plan_sha256(plan)
    return plan


def _is_systemic_error(exc: BaseException) -> bool:
    if isinstance(exc, (PermissionError, SystemExit)):
        return True
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None) or getattr(response, "status", None)
    return code in (401, 403)


def _readback_state(drive: Any, item: Dict[str, Any]) -> Optional[str]:
    """Reconcile the actual server state for one item without moving anything."""
    try:
        info = drive.inspect_file(item["file_id"])
    except Exception:
        return None
    if info.get("trashed"):
        return "failed"
    parents = [str(p) for p in (info.get("parents") or [])]
    if item["destination_parent_id"] in parents:
        return "already_correct"
    if item["source_parent_id"] not in parents:
        return "conflict"
    return "pending"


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


def build_rollback_plan(db: Database, journal_manifest_id: str) -> Dict[str, Any]:
    """
    Build a reviewed rollback plan from a move journal.

    Only files that were actually moved are included. A file that started with several parents is
    refused rather than guessed at, because restoring it would mean deciding which parent to keep.
    """
    journal = db.get_rollback_manifest(str(journal_manifest_id or "")) or {}
    if not journal or journal.get("kind") != "drive_move_execution":
        raise RuntimeError(f"No Drive move journal named '{journal_manifest_id}'.")
    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for fid, record in (journal.get("items") or {}).items():
        if record.get("state") != "moved":
            continue
        originals = list(record.get("original_parents") or [])
        if len(originals) != 1:
            skipped.append({"file_id": fid, "reason": "original_parents_not_unique", "original_parents": originals})
            continue
        items.append(
            {
                "file_id": str(fid),
                "current_parent_id": str(record.get("destination_parent_id") or ""),
                "original_parent_id": str(originals[0]),
            }
        )
    plan: Dict[str, Any] = {
        "plan_version": PLAN_VERSION,
        "mode": ROLLBACK_MODE,
        "created_utc": _utc_iso(),
        "source_journal": str(journal_manifest_id),
        "move_plan_sha256": str(journal.get("plan_sha256") or ""),
        "items": items,
        "skipped": skipped,
    }
    plan["plan_sha256"] = compute_rollback_sha256(plan)
    return plan


def _finalize_local_membership(
    db: Database,
    config: Config,
    journal: Dict[str, Any],
    manifest_id: str,
    journal_path: Optional[Path],
    record: Dict[str, Any],
    item: Dict[str, Any],
    *,
    reverse: bool = False,
    name: str = "",
) -> None:
    """
    Apply a *verified* remote parent to local membership with durable recovery state.

    The journal records ``pending`` before the local commit, so a crash or database error after the
    remote move leaves a repairable marker instead of triggering a second move. The local update only
    touches membership/location by stable file ID and is idempotent.
    """
    fid = str(item.get("file_id") or record.get("file_id") or "")
    record["local_membership"] = "pending"
    record["local_membership_updated_utc"] = _utc_iso()
    _write_journal(db, manifest_id, journal, journal_path)
    try:
        if reverse:
            result = db.mark_track_restored(
                fid,
                source_root_id=config.source_folder_id,
                vault_root_id=config.vault_folder_id,
                original_parent_id=str(item.get("original_parent_id") or ""),
                name=name,
            )
        else:
            result = db.mark_track_moved(
                fid,
                source_root_id=config.source_folder_id,
                vault_root_id=config.vault_folder_id,
                destination_parent_id=str(item.get("destination_parent_id") or ""),
                name=name,
            )
        record["local_membership"] = "updated"
        record["local_membership_detail"] = result
    except Exception as exc:  # local commit failure must not be mistaken for a remote failure
        record["local_membership"] = "failed"
        record["local_membership_error"] = config.redact(exc)
    record["local_membership_updated_utc"] = _utc_iso()


def execute_move_plan(
    config: Config,
    db: Database,
    drive: Any,
    plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    max_items: int = MAX_PLAN_ITEMS,
    journal_path: Optional[Path] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Dict[str, Any]:
    """
    Execute exactly the approved items, revalidating identity and destination immediately before
    each parent change. Idempotent: already-moved or already-correct items are never attempted again.
    """
    if not isinstance(plan, dict):
        raise RuntimeError("Refusing Drive move: plan must be a parsed JSON object.")
    if plan.get("mode") != MOVE_MODE:
        raise RuntimeError("Refusing Drive move: plan mode is not a drive_move_plan.")
    if int(plan.get("plan_version") or 0) != PLAN_VERSION:
        raise RuntimeError("Refusing Drive move: unsupported plan_version.")
    if plan.get("move_authorized") is not False or plan.get("executable") is not False:
        raise RuntimeError("Refusing Drive move: a plan must carry move_authorized=False and executable=False.")
    if str(plan.get("source_folder_id") or "") != config.source_folder_id:
        raise RuntimeError("Refusing Drive move: plan source folder does not match configuration.")
    if str(plan.get("vault_folder_id") or "") != config.vault_folder_id:
        raise RuntimeError("Refusing Drive move: plan Vault folder does not match configuration.")
    if str(plan.get("source_folder_id")) == str(plan.get("vault_folder_id")):
        raise RuntimeError("Refusing Drive move: source and Vault folders are identical.")

    if not isinstance(max_items, int) or max_items < 1:
        raise RuntimeError("Refusing Drive move: invalid max_items.")
    items = list(plan.get("items") or [])
    limit = min(max_items, MAX_PLAN_ITEMS)
    if len(items) > limit:
        raise RuntimeError(f"Refusing Drive move: plan has {len(items)} items, limit is {limit}.")
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing Drive move: plan contains duplicate file IDs.")

    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    recomputed = compute_plan_sha256(plan)
    if not expected or given != expected or recomputed != expected:
        raise RuntimeError("Refusing Drive move: --confirm-sha256 does not match the approved plan digest.")

    # A destination that vanished, was duplicated or moved outside the Vault invalidates the plan
    # before any mutation happens.
    vault_folders = drive.get_children_folders(plan["vault_folder_id"]) or {}
    nested_folders = build_nested_folder_map(drive, vault_folders)
    live_folder_ids = {str(fid) for ids in vault_folders.values() for fid in ids}
    for children in nested_folders.values():
        for ids in children.values():
            live_folder_ids.update(str(fid) for fid in ids)
    for item in items:
        if str(item.get("destination_parent_id")) not in live_folder_ids:
            raise RuntimeError(
                f"Refusing Drive move: destination {item.get('destination_parent_id')} for {item.get('file_id')} "
                "no longer exists in the Vault (stale plan)."
            )

    manifest_id = f"drive_move_{expected[:12]}"
    existing = db.get_rollback_manifest(manifest_id) or {}
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": "drive_move_execution",
        "mode": MOVE_MODE,
        "plan_sha256": expected,
        "source_folder_id": plan["source_folder_id"],
        "vault_folder_id": plan["vault_folder_id"],
        "created_utc": existing.get("created_utc") or _utc_iso(),
        "updated_utc": _utc_iso(),
        "status": "in_progress",
        "items": dict(existing.get("items") or {}),
    }
    _write_journal(db, manifest_id, journal, journal_path)

    systemic = False
    for item in items:
        fid = str(item["file_id"])
        prior = journal["items"].get(fid) or {}
        if prior.get("state") in _MOVED_STATES:
            continue
        record: Dict[str, Any] = {
            "file_id": fid,
            "name": str(item.get("name") or ""),
            "state": "planned",
            "attempts": 0,
            "original_parents": list(prior.get("original_parents") or []),
            "source_parent_id": str(item.get("source_parent_id") or ""),
            "destination_parent_id": str(item.get("destination_parent_id") or ""),
            "detail": "",
        }
        journal["items"][fid] = record

        if systemic:
            record["state"] = "held_systemic_error"
            record["detail"] = "skipped after a systemic authorization error"
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        try:
            info = drive.inspect_file(fid)
        except Exception as exc:  # pragma: no cover - defensive transport path
            record.update(state="failed", detail=f"pre-flight inspect failed: {exc}")
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        if info.get("trashed"):
            record.update(state="failed", detail="file is trashed")
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        parents = [str(p) for p in (info.get("parents") or [])]
        if str(item["destination_parent_id"]) in parents:
            record.update(state="already_correct", detail="file is already at the destination")
            _finalize_local_membership(
                db, config, journal, manifest_id, journal_path, record, item, name=str(item.get("name") or "")
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if str(item["source_parent_id"]) not in parents:
            record.update(state="conflict", detail=f"current parents {parents} do not include the expected source")
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        record["original_parents"] = parents
        record["state"] = "in_progress"
        record["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

        moved = False
        ambiguous = False
        for attempt in (1, 2):
            record["attempts"] = attempt
            try:
                drive.move_file(
                    fid,
                    str(item["destination_parent_id"]),
                    str(item["source_parent_id"]),
                    allow_live_writes=True,
                )
            except Exception as exc:
                if _is_systemic_error(exc):
                    record.update(state="failed", detail=f"systemic error: {exc}")
                    systemic = True
                    break
                reconciled = _readback_state(drive, item)
                if reconciled == "already_correct":
                    record.update(state="moved", detail=f"reconciled after transport error: {exc}")
                    moved = True
                    break
                if reconciled == "conflict":
                    record.update(state="conflict", detail=f"file no longer under expected source: {exc}")
                    break
                if reconciled == "failed":
                    record.update(state="failed", detail=f"file is no longer usable: {exc}")
                    break
                if attempt == 2:
                    record.update(state="unknown_needs_reconcile", detail=f"transport error: {exc}")
                    ambiguous = True
                    break
                if sleep_fn is not None:
                    sleep_fn(0.05 * attempt)
                continue

            try:
                after = drive.inspect_file(fid)
            except Exception as exc:  # pragma: no cover - defensive transport path
                record.update(state="unknown_needs_reconcile", detail=f"readback failed: {exc}")
                ambiguous = True
                break
            after_parents = [str(p) for p in (after.get("parents") or [])]
            if (
                str(item["destination_parent_id"]) in after_parents
                and str(after.get("id") or fid) == fid
                and str(after.get("name") or "") == str(item.get("name") or "")
                and not after.get("trashed")
            ):
                record.update(state="moved", detail="verified by readback")
                moved = True
            else:
                record.update(state="unknown_needs_reconcile", detail="readback did not confirm the destination")
                ambiguous = True
            break

        if record.get("state") in _MOVED_STATES and record.get("local_membership") != "updated":
            _finalize_local_membership(
                db, config, journal, manifest_id, journal_path, record, item, name=str(item.get("name") or "")
            )
        record["updated_utc"] = _utc_iso()
        if not moved and not ambiguous and record.get("state") not in ("failed", "conflict", "already_correct"):
            record["state"] = "failed"
        _write_journal(db, manifest_id, journal, journal_path)

    counts = {"moved": 0, "already_correct": 0, "conflict": 0, "failed": 0, "unknown_needs_reconcile": 0, "held_systemic_error": 0}
    for rec in journal["items"].values():
        state = str(rec.get("state") or "")
        if state in counts:
            counts[state] += 1
    if counts["moved"] and (counts["conflict"] or counts["failed"] or counts["unknown_needs_reconcile"]):
        status = "partial"
    elif counts["moved"]:
        status = "applied"
    elif counts["failed"] or counts["conflict"] or counts["unknown_needs_reconcile"] or counts["held_systemic_error"]:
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
        "items": [journal["items"][str(i["file_id"])] for i in items if str(i["file_id"]) in journal["items"]],
    }


def rollback_move_plan(
    config: Config,
    db: Database,
    drive: Any,
    rollback_plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    journal_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Move approved files back to their recorded original parents.

    A separate plan with its own digest: it never reverses unrelated user changes and never deletes
    anything. An item whose current state no longer matches the plan is skipped, not forced.
    """
    if not isinstance(rollback_plan, dict) or rollback_plan.get("mode") != ROLLBACK_MODE:
        raise RuntimeError("Refusing Drive rollback: plan mode is not a drive_move_rollback.")
    items = list(rollback_plan.get("items") or [])
    if not items:
        raise RuntimeError("Refusing Drive rollback: plan has no items.")
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing Drive rollback: plan contains duplicate file IDs.")

    expected = str(rollback_plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    recomputed = compute_rollback_sha256(rollback_plan)
    if not expected or given != expected or recomputed != expected:
        raise RuntimeError("Refusing Drive rollback: --confirm-sha256 does not match the approved rollback digest.")

    manifest_id = f"drive_move_rollback_{expected[:12]}"
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": "drive_move_rollback",
        "mode": ROLLBACK_MODE,
        "plan_sha256": expected,
        "created_utc": _utc_iso(),
        "updated_utc": _utc_iso(),
        "status": "in_progress",
        "items": {},
    }
    _write_journal(db, manifest_id, journal, journal_path)

    for item in items:
        fid = str(item["file_id"])
        current_parent = str(item.get("current_parent_id") or "")
        original_parent = str(item.get("original_parent_id") or "")
        record = {
            "file_id": fid,
            "state": "planned",
            "detail": "",
            "original_parent_id": original_parent,
            "destination_parent_id": current_parent,
        }
        journal["items"][fid] = record
        try:
            info = drive.inspect_file(fid)
        except Exception as exc:  # pragma: no cover - defensive transport path
            record.update(state="failed", detail=f"inspect failed: {exc}")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        parents = [str(p) for p in (info.get("parents") or [])]
        if original_parent in parents:
            record.update(state="already_correct", detail="file is already back at the original parent")
            _finalize_local_membership(
                db, config, journal, manifest_id, journal_path, record, item, reverse=True
            )
        elif current_parent not in parents:
            record.update(state="skipped_current_state_changed", detail=f"current parents {parents}")
        else:
            try:
                drive.move_file(fid, original_parent, current_parent, allow_live_writes=True)
                after = drive.inspect_file(fid)
            except Exception as exc:
                record.update(state="failed", detail=str(exc))
                _write_journal(db, manifest_id, journal, journal_path)
                continue
            after_parents = [str(p) for p in (after.get("parents") or [])]
            if original_parent in after_parents and current_parent not in after_parents:
                record.update(state="restored", detail="verified by readback")
            else:
                record.update(state="unknown_needs_reconcile", detail="readback did not confirm the original parent")
        if record.get("state") in ("restored", "already_correct") and record.get("local_membership") != "updated":
            _finalize_local_membership(
                db, config, journal, manifest_id, journal_path, record, item, reverse=True
            )
        record["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

    counts = {"restored": 0, "already_correct": 0, "skipped_current_state_changed": 0, "failed": 0, "unknown_needs_reconcile": 0}
    for rec in journal["items"].values():
        state = str(rec.get("state") or "")
        if state in counts:
            counts[state] += 1
    status = "applied" if counts["restored"] else ("failed" if (counts["failed"] or counts["unknown_needs_reconcile"]) else "noop")
    journal["status"] = status
    journal["counts"] = counts
    journal["updated_utc"] = _utc_iso()
    _write_journal(db, manifest_id, journal, journal_path)
    return {"manifest_id": manifest_id, "status": status, "plan_sha256": expected, "counts": counts, "items": list(journal["items"].values())}


def _stored_membership(db: Any, file_id: str) -> Optional[List[Dict[str, str]]]:
    """Read-only view of the stored ``root_membership`` rows for one exact ID.

    Returns ``None`` when the membership table cannot be read, so a caller never treats an
    unreadable local state as "already consistent". An empty list means the table exists but holds
    no row for this ID (for example a legacy record), which is reported as such.
    """
    getter = getattr(db, "_get_connection", None)
    if getter is None:
        return None
    try:
        with getter() as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            if not has_table:
                return []
            rows = conn.execute(
                "SELECT role, root_id, parent_id FROM root_membership WHERE file_id = ?",
                (file_id,),
            ).fetchall()
    except Exception:
        return None
    return [
        {
            "role": str(row[0] or ""),
            "root_id": str(row[1] or ""),
            "parent_id": str(row[2] or ""),
        }
        for row in rows
    ]


def _local_membership_alignment(
    db: Any,
    config: Config,
    file_id: str,
    target_parent: str,
    *,
    reverse: bool,
) -> Dict[str, Any]:
    """Compare stored membership/location with the journal's verified remote parent.

    The v2.1.6 pilot showed the defect this replaces: after a committed move the read-only repair
    reported ``would_update`` for every live target match, because it never looked at local state.
    ``consistent`` now means the stored role, parent and (when present) ``root_membership`` row all
    already record the verified parent, so nothing needs repairing.
    """
    track = db.get_track(file_id)
    if track is None:
        return {"state": "unknown", "detail": "the track is not in the local inventory"}
    membership = _stored_membership(db, file_id)
    if membership is None:
        return {"state": "unknown", "detail": "stored root membership could not be read"}
    roles = sorted({row["role"] for row in membership if row["role"]})
    stored = {
        "is_live_source": bool(getattr(track, "is_live_source", False)),
        "configured_source_id": str(getattr(track, "configured_source_id", "") or ""),
        "parent_id": str(getattr(track, "parent_id", "") or ""),
        "observed_parent_id": str(getattr(track, "observed_parent_id", "") or ""),
        "membership_roles": roles,
        "membership_parents": sorted({row["parent_id"] for row in membership if row["parent_id"]}),
    }
    if bool(getattr(track, "location_ambiguous", False)) or len(roles) > 1:
        return {
            "state": "conflict",
            "detail": "stored membership is ambiguous (more than one root role)",
            "stored": stored,
        }
    # A row for the pre-move role is a repair still to do, not ambiguity: only conflicting roles
    # (handled above) or an unreadable table make local state a conflict.
    if reverse:
        destination_rows = [row for row in membership if row["role"] == "destination"]
        source_rows = [row for row in membership if row["role"] == "source"]
        role_ok = bool(getattr(track, "is_live_source", False)) and stored["configured_source_id"] in (
            "",
            str(config.source_folder_id),
        )
        membership_ok = not destination_rows and (
            not source_rows or any(row["parent_id"] == target_parent for row in source_rows)
        )
    else:
        source_rows = [row for row in membership if row["role"] == "source"]
        destination_rows = [row for row in membership if row["role"] == "destination"]
        role_ok = not bool(getattr(track, "is_live_source", False)) and not stored["configured_source_id"]
        membership_ok = not source_rows and (
            not destination_rows or any(row["parent_id"] == target_parent for row in destination_rows)
        )
    stored_parent = stored["observed_parent_id"] or stored["parent_id"]
    parent_ok = stored_parent == target_parent
    if role_ok and parent_ok and membership_ok:
        return {"state": "consistent", "detail": "stored membership matches", "stored": stored}
    reasons: List[str] = []
    if not role_ok:
        reasons.append("stored root role does not match the verified move")
    if not parent_ok:
        reasons.append(f"stored parent {stored_parent or '(none)'} differs from {target_parent}")
    if not membership_ok:
        reasons.append("stored root_membership parent differs from the verified move")
    return {"state": "needs_repair", "detail": "; ".join(reasons), "stored": stored}


def repair_local_membership(
    config: Config,
    db: Database,
    drive: Any,
    journal_id: str,
    *,
    apply: bool = False,
    journal_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Idempotent local repair for a journal whose remote outcome is already decided.

    Reads live parents and only updates local membership when the server state matches the journal's
    verified destination/original parent. It never calls ``move_file``: a repair cannot repeat, reverse
    or widen a move. Without ``apply`` it reports what it would do and writes nothing.

    v2.1.7: a live target match is not by itself a repair. The stored root role, stored parent and
    the ``root_membership`` row are compared with the verified remote parent, so a journal whose
    local commit already happened (the v2.1.6 pilot case) now reports ``already_consistent``
    instead of a misleading ``would_update``. ``would_update``/``updated`` mean a local repair is
    genuinely needed; ``conflict``/``unknown_state`` mean local state is ambiguous or unreadable.
    """
    journal_id = str(journal_id or "").strip()
    journal = db.get_rollback_manifest(journal_id) or {}
    kind = str(journal.get("kind") or "")
    if kind not in ("drive_move_execution", "drive_move_rollback") + _PARENT_ROUTE_JOURNAL_KINDS:
        raise RuntimeError(f"No Drive move journal named '{journal_id}'.")
    reverse = kind == "drive_move_rollback"
    rows: List[Dict[str, Any]] = []
    counts = {
        "would_update": 0,
        "updated": 0,
        "already_consistent": 0,
        "pending_remote": 0,
        "conflict": 0,
        "read_failed": 0,
        "unknown_state": 0,
    }
    for fid, record in (journal.get("items") or {}).items():
        rec = record or {}
        state = str(rec.get("state") or "")
        item = {**rec, "file_id": fid}
        row: Dict[str, Any] = {
            "file_id": fid,
            "name": str(rec.get("name") or ""),
            "journal_state": state,
            "action": "",
            "status": "",
            "detail": "",
        }
        if reverse:
            if state not in ("restored", "already_correct"):
                row.update(status="unknown_state", detail="journal did not verify a rollback")
                counts["unknown_state"] += 1
                rows.append(row)
                continue
        elif state not in _MOVED_STATES:
            row.update(status="unknown_state", detail="journal did not verify a move")
            counts["unknown_state"] += 1
            rows.append(row)
            continue

        try:
            info = drive.inspect_file(fid)
        except Exception as exc:
            row.update(status="read_failed", detail=config.redact(exc))
            counts["read_failed"] += 1
            rows.append(row)
            continue
        parents = [str(p) for p in (info.get("parents") or [])]
        if reverse:
            target_parent = str(rec.get("original_parent_id") or "")
            other_parent = str(rec.get("destination_parent_id") or rec.get("current_parent_id") or "")
            action = "restore"
        else:
            target_parent = str(rec.get("destination_parent_id") or "")
            other_parent = str(rec.get("source_parent_id") or "")
            action = "move"

        if target_parent and target_parent in parents:
            row["action"] = action
            alignment = _local_membership_alignment(
                db, config, fid, target_parent, reverse=reverse
            )
            row["local_state"] = alignment["state"]
            row["stored"] = alignment.get("stored") or {}
            if alignment["state"] == "conflict":
                row.update(status="conflict", detail=alignment["detail"])
                counts["conflict"] += 1
            elif alignment["state"] == "unknown":
                row.update(status="unknown_state", detail=alignment["detail"])
                counts["unknown_state"] += 1
            elif alignment["state"] == "consistent":
                # Both the live parent and the stored local state already agree: no repair needed.
                row.update(
                    status="already_consistent",
                    detail="live parent and stored local membership already match",
                )
                counts["already_consistent"] += 1
                if apply and rec.get("local_membership") != "updated":
                    # Only the journal marker is converged; no local row and no remote file changes.
                    rec["local_membership"] = "updated"
                    rec["local_membership_repaired_utc"] = _utc_iso()
                    row["detail"] = (
                        "already consistent; journal local_membership marker converged to the "
                        "stored membership"
                    )
            elif apply:
                try:
                    if reverse:
                        db.mark_track_restored(
                            fid,
                            source_root_id=config.source_folder_id,
                            vault_root_id=config.vault_folder_id,
                            original_parent_id=target_parent,
                            name=row["name"],
                        )
                    else:
                        db.mark_track_moved(
                            fid,
                            source_root_id=config.source_folder_id,
                            vault_root_id=config.vault_folder_id,
                            destination_parent_id=target_parent,
                            name=row["name"],
                        )
                    rec["local_membership"] = "updated"
                    rec["local_membership_repaired_utc"] = _utc_iso()
                    row.update(status="updated", detail="live parent matched; local membership converged")
                    counts["updated"] += 1
                except Exception as exc:
                    row.update(status="conflict", detail=f"local commit failed: {config.redact(exc)}")
                    counts["conflict"] += 1
            else:
                row.update(
                    status="would_update",
                    detail=f"live parent matches the journal and a local repair is needed: {alignment['detail']}",
                )
                counts["would_update"] += 1
        elif other_parent and other_parent in parents:
            row.update(status="pending_remote", detail="live parent still shows the pre-move location")
            counts["pending_remote"] += 1
        else:
            row.update(status="conflict", detail=f"live parents {parents} match neither journal parent")
            counts["conflict"] += 1
        rows.append(row)

    if apply:
        journal["membership_repaired_utc"] = _utc_iso()
        _write_journal(db, journal_id, journal, journal_path)
    return {
        "journal_id": journal_id,
        "kind": kind,
        "read_only": not apply,
        "mutations_performed": bool(apply),
        "counts": counts,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# v2.1.6 opt-in parent-only route plan / execute
# ---------------------------------------------------------------------------


def _parent_route_canonical_item(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "file_id": str(item.get("file_id") or ""),
        "route_kind": str(item.get("route_kind") or ""),
        "version": str(item.get("version") or ""),
        "parent_genre": str(item.get("parent_genre") or ""),
        "source_parent_id": str(item.get("source_parent_id") or ""),
        "destination_parent_id": str(item.get("destination_parent_id") or ""),
        "decision_digest": str(item.get("decision_digest") or ""),
    }


def compute_parent_route_sha256(plan: Dict[str, Any]) -> str:
    """Digest of exactly the parent-only action a human approves (no timestamps/holds)."""
    payload = {
        "plan_version": int(plan.get("plan_version") or 0),
        "mode": str(plan.get("mode") or ""),
        "contract_version": str(plan.get("contract_version") or ""),
        "source_folder_id": str(plan.get("source_folder_id") or ""),
        "vault_folder_id": str(plan.get("vault_folder_id") or ""),
        "max_items": int(plan.get("max_items") or 0),
        "allowlist_folder_ids": sorted(str(a) for a in (plan.get("allowlist_folder_ids") or [])),
        "items": [_parent_route_canonical_item(item) for item in (plan.get("items") or [])],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _research_state(track: Any) -> str:
    from .validation import DEFAULT_MAX_ATTEMPTS, research_state

    state, _reason = research_state(track, now_iso=_utc_iso(), max_attempts=DEFAULT_MAX_ATTEMPTS)
    return str(state or "")


def build_parent_route_plan(
    db: Database,
    config: Config,
    drive: Any,
    *,
    source_folder_id: str,
    vault_folder_id: str,
    file_ids: Sequence[str],
    allowlist_folder_ids: Optional[Sequence[str]] = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    max_items: int = MAX_PARENT_ROUTE_ITEMS,
) -> Dict[str, Any]:
    """Build a read-only, per-ID, digest-bound parent-only route plan.

    This is the explicit opt-in path for a trusted single-source parent (for example one exact
    track-level catalogue genre) whose subgenre is still under review. It never widens scope: every
    file must be named by exact Drive ID, the live source listing must contain it, and the resolved
    destination must be exactly one existing Vault folder. Nothing is moved here.

    ``manual_snapshot`` must come from :func:`musicvault.core.manual_state.build_manual_snapshot`
    with the Tracks sheet supplied. Without it every requested ID is held: an unread Sheet is never
    treated as "no manual intent".
    """
    if not isinstance(max_items, int) or not (1 <= max_items <= MAX_PARENT_ROUTE_ITEMS):
        raise ValueError(
            f"parent-route max_items must be between 1 and {MAX_PARENT_ROUTE_ITEMS} "
            "(the initial pilot is capped at two exact IDs)"
        )
    source_folder_id = str(source_folder_id or "").strip()
    vault_folder_id = str(vault_folder_id or "").strip()
    if not source_folder_id or not vault_folder_id:
        raise ValueError("source_folder_id and vault_folder_id are required")
    if source_folder_id == vault_folder_id:
        raise ValueError("Source and Vault folders must be different Drive folders")
    requested = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if not requested:
        raise ValueError("parent-route plan requires at least one exact --file-id")
    if len(set(requested)) != len(requested):
        raise ValueError("parent-route plan received duplicate file IDs")
    if len(requested) > max_items:
        raise ValueError(f"parent-route plan received {len(requested)} IDs; the cap is {max_items}")
    if not manual_snapshot:
        manual_snapshot = unavailable_snapshot(
            requested,
            "the Tracks sheet was not read for this plan; manual authority cannot be assumed",
        )

    from .artist_rules import load_artist_rules
    from .rules import hdrr_policy_from_config

    allowlist = {str(a).strip() for a in (allowlist_folder_ids or []) if str(a).strip()} or None
    artist_rules = load_artist_rules(db=db, config=config, active_only=True)
    hdrr_policy = hdrr_policy_from_config(config)
    disabled = _disabled_families(config)
    children = {
        str(c.get("id") or ""): c for c in (drive.list_audio_children(source_folder_id) or [])
    }
    vault_folders = drive.get_children_folders(vault_folder_id) or {}
    nested_folders = build_nested_folder_map(drive, vault_folders)
    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}

    items: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    already_correct: List[Dict[str, Any]] = []
    for fid in requested:
        child = children.get(fid)
        name = str((child or {}).get("name") or "")
        track = tracks.get(fid)
        if track is None:
            holds.append(_hold(fid, name, "not_in_inventory", "file is not present in the stored inventory"))
            continue
        if track.quarantined or track.content_stale:
            holds.append(_hold(fid, name, "stale_or_quarantined", "evidence is stale or the track is quarantined"))
            continue
        if child is None:
            holds.append(
                _hold(
                    fid,
                    name,
                    "not_in_live_source",
                    "the live source listing did not return this exact ID; reconcile scope first",
                )
            )
            continue
        manual_record = snapshot_record(manual_snapshot, fid)
        if not manual_record or str(manual_record.get("status") or "") != "ok":
            holds.append(
                _hold(
                    fid,
                    name,
                    str((manual_record or {}).get("reason") or "manual_sheet_unavailable"),
                    str((manual_record or {}).get("detail") or "no usable manual state for this ID"),
                )
            )
            continue
        parents = [str(p) for p in (child.get("parents") or [])]
        routing = assess_route(
            track,
            db.get_candidates(fid),
            disabled_families=disabled,
            artist_rules=artist_rules,
            hdrr_policy=hdrr_policy,
            manual_state=manual_record,
            manual_require_sheet=True,
            research_state=_research_state(track),
            source_folder_id=source_folder_id,
            parents=parents,
            vault_folders=vault_folders,
            allowlist_folder_ids=sorted(allowlist) if allowlist else None,
            nested_folders=nested_folders,
        )
        excluded = (routing.get("evidence") or {}).get("excluded") or {}
        detail = (
            f"parent_route={routing['parent_route']['reason']}; "
            f"excluded_candidates={excluded.get('total', 0)}"
        )
        if not routing["parent_route"]["eligible"]:
            holds.append(
                _hold(
                    fid,
                    name,
                    str(routing["parent_route"]["reason"] or "parent_route_ineligible"),
                    detail,
                )
            )
            continue
        if routing["destination"]["status"] == "already_in_destination":
            already_correct.append(
                {
                    "file_id": fid,
                    "name": name,
                    "parent_genre": routing["parent_route"]["parent"],
                    "destination_parent_id": routing["destination"]["destination_id"],
                }
            )
            continue
        if not routing["approval"]["eligible"]:
            holds.append(_hold(fid, name, str(routing["approval"]["reason"]), detail))
            continue
        if not routing["execution"]["eligible"]:
            holds.append(_hold(fid, name, str(routing["execution"]["reason"]), detail))
            continue

        metadata = routing["metadata"]
        items.append(
            {
                "file_id": fid,
                "name": name,
                "route_kind": "parent_only",
                "version": routing["version"],
                "parent_genre": routing["parent_route"]["parent"],
                "subgenre": metadata.get("subgenre") or "needs_review",
                "subgenre_review_outstanding": bool(routing["parent_route"]["subgenre_review_outstanding"]),
                "source_parent_id": source_folder_id,
                "destination_parent_id": routing["destination"]["destination_id"],
                "destination_name": routing["destination"]["parent_folder_key"],
                "destination_status": routing["destination"]["status"],
                "genre_confidence": metadata.get("genre_confidence"),
                "genre_source_families": metadata.get("genre_families") or [],
                "identity_verification": routing["identity"]["status"],
                "explicit_review_required": bool(routing["approval"]["explicit_review_required"]),
                "eligibility": {
                    "parent_route": routing["parent_route"]["reason"],
                    "approval": routing["approval"]["reason"],
                    "execution": routing["execution"]["reason"],
                },
                "excluded_candidates": (routing.get("evidence") or {}).get("excluded") or {},
                "manual": {
                    "status": routing["manual"]["status"],
                    "sheet_row": routing["manual"]["sheet_row"],
                    "user_genre": routing["manual"]["user_genre"],
                    "user_subgenre": routing["manual"]["user_subgenre"],
                    "locked_genre": routing["manual"]["locked_genre"],
                    "locked_subgenre": routing["manual"]["locked_subgenre"],
                    "snapshot": routing["manual"]["snapshot"],
                },
                "decision_digest": routing["decision_digest"],
                "subgenre_relocation": "separate_follow_up_plan",
                "move_authorized": False,
                "executable": False,
            }
        )

    plan: Dict[str, Any] = {
        "plan_version": PARENT_ROUTE_PLAN_VERSION,
        "mode": PARENT_ROUTE_MODE,
        "contract_version": CONTRACT_VERSION,
        "created_utc": _utc_iso(),
        "source_folder_id": source_folder_id,
        "vault_folder_id": vault_folder_id,
        "max_items": int(max_items),
        "allowlist_folder_ids": sorted(allowlist) if allowlist else [],
        "requested_file_ids": requested,
        "manual_snapshot": {
            "mode": str(manual_snapshot.get("mode") or ""),
            "digest": str(manual_snapshot.get("digest") or ""),
            "sheet_checked": bool(manual_snapshot.get("sheet_checked")),
        },
        "move_authorized": False,
        "executable": False,
        "items": items,
        "holds": holds,
        "already_correct": already_correct,
        "counts": {
            "requested": len(requested),
            "items": len(items),
            "already_correct": len(already_correct),
            "holds": len(holds),
            "holds_by_reason": {
                r: sum(1 for h in holds if h["reason"] == r)
                for r in sorted({h["reason"] for h in holds})
            },
            "explicit_review_required": sum(1 for i in items if i["explicit_review_required"]),
        },
        "safety": {
            "exact_ids_only": True,
            "scope_expansion": False,
            "folders_created": False,
            "deletes_or_renames": False,
            "requires": (
                "a fresh read-only plan, the exact plan digest, an explicit --approve-file-id for "
                "each item, and a journal path"
            ),
            "subgenre_route": (
                "parent-only in this plan; relocating into an existing compatible subfolder is a "
                "separate follow-up plan with the same guards"
            ),
        },
        "limitations": [
            "The plan is not an authorization: move_authorized and executable are always false.",
            "A single-source MEDIUM parent is executable only through this explicit per-ID path.",
            "No concurrent-edit lock: execution re-reads the Sheet, the locks and the routing decision before each move.",
            "Cross-service operations are not transactional: a Sheet edit after the final read cannot roll back a Drive mutation.",
            "No automatic retry of an unknown transport outcome; reconcile from the journal first.",
        ],
        "notes": (
            "Every item is bound to the contract version, content version, canonical parent, exact "
            "destination folder and a decision digest computed from its current evidence."
        ),
    }
    plan["plan_sha256"] = compute_parent_route_sha256(plan)
    return plan


def execute_parent_route_plan(
    config: Config,
    db: Database,
    drive: Any,
    plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    approve_file_ids: Sequence[str],
    max_items: int = MAX_PARENT_ROUTE_ITEMS,
    journal_path: Optional[Path] = None,
    sheets: Any = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute exactly the approved parent-only items, re-assessing each one immediately before use.

    The executor is deliberately narrower than ``execute_move_plan``: one attempt per file (an
    unknown transport outcome is reconciled from the read-back, never retried), no scope expansion,
    and a per-ID approval set that must match the plan's items exactly. Manual authority is
    re-read through ``sheets`` (or a supplied ``manual_snapshot``) immediately before each move, so
    a held, edited or unreadable Sheet fails closed as ``held_recheck``/``stale_plan``.
    """
    if not isinstance(plan, dict):
        raise RuntimeError("Refusing parent route: plan must be a parsed JSON object.")
    if plan.get("mode") != PARENT_ROUTE_MODE:
        raise RuntimeError("Refusing parent route: plan mode is not a drive_parent_route_plan.")
    if int(plan.get("plan_version") or 0) != PARENT_ROUTE_PLAN_VERSION:
        raise RuntimeError("Refusing parent route: unsupported plan_version.")
    if str(plan.get("contract_version") or "") != CONTRACT_VERSION:
        raise RuntimeError("Refusing parent route: plan was built under a different routing contract.")
    if plan.get("move_authorized") is not False or plan.get("executable") is not False:
        raise RuntimeError("Refusing parent route: a plan must carry move_authorized=False and executable=False.")
    if str(plan.get("source_folder_id") or "") != config.source_folder_id:
        raise RuntimeError("Refusing parent route: plan source folder does not match configuration.")
    if str(plan.get("vault_folder_id") or "") != config.vault_folder_id:
        raise RuntimeError("Refusing parent route: plan Vault folder does not match configuration.")
    items = list(plan.get("items") or [])
    if not items:
        raise RuntimeError("Refusing parent route: plan has no executable items.")
    limit = min(max_items, MAX_PARENT_ROUTE_ITEMS)
    if len(items) > limit:
        raise RuntimeError(f"Refusing parent route: plan has {len(items)} items, limit is {limit}.")
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing parent route: plan contains duplicate file IDs.")
    approved = {str(f).strip() for f in (approve_file_ids or []) if str(f).strip()}
    item_ids = {str(i.get("file_id")) for i in items}
    if approved != item_ids:
        missing = sorted(item_ids - approved)
        unknown = sorted(approved - item_ids)
        raise RuntimeError(
            "Refusing parent route: approvals must name exactly the planned items "
            f"(missing={missing}, unknown={unknown})."
        )
    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_parent_route_sha256(plan) != expected:
        raise RuntimeError("Refusing parent route: --confirm-sha256 does not match the approved plan digest.")

    from .artist_rules import load_artist_rules
    from .rules import hdrr_policy_from_config

    artist_rules = load_artist_rules(db=db, config=config, active_only=True)
    hdrr_policy = hdrr_policy_from_config(config)
    disabled = _disabled_families(config)
    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    vault_folders = drive.get_children_folders(plan["vault_folder_id"]) or {}
    nested_folders = build_nested_folder_map(drive, vault_folders)
    live_folder_ids = {str(fid) for ids in vault_folders.values() for fid in ids}
    for children in nested_folders.values():
        for ids in children.values():
            live_folder_ids.update(str(fid) for fid in ids)
    plan_allowlist = [str(a) for a in (plan.get("allowlist_folder_ids") or []) if str(a)] or None
    if manual_snapshot is None:
        manual_snapshot = build_manual_snapshot(
            db,
            sheets=sheets,
            spreadsheet_id=str(getattr(config, "sheet_id", "") or ""),
            file_ids=[str(i.get("file_id")) for i in items],
        )
    for item in items:
        if str(item.get("destination_parent_id")) not in live_folder_ids:
            raise RuntimeError(
                f"Refusing parent route: destination {item.get('destination_parent_id')} for "
                f"{item.get('file_id')} no longer exists in the Vault (stale plan)."
            )

    manifest_id = f"drive_parent_route_{expected[:12]}"
    existing = db.get_rollback_manifest(manifest_id) or {}
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": "drive_parent_route_execution",
        "mode": PARENT_ROUTE_MODE,
        "contract_version": CONTRACT_VERSION,
        "plan_sha256": expected,
        "source_folder_id": plan["source_folder_id"],
        "vault_folder_id": plan["vault_folder_id"],
        "created_utc": existing.get("created_utc") or _utc_iso(),
        "updated_utc": _utc_iso(),
        "status": "in_progress",
        "items": dict(existing.get("items") or {}),
    }
    _write_journal(db, manifest_id, journal, journal_path)

    for item in items:
        fid = str(item["file_id"])
        prior = journal["items"].get(fid) or {}
        if prior.get("state") in _MOVED_STATES:
            continue
        record: Dict[str, Any] = {
            "file_id": fid,
            "name": str(item.get("name") or ""),
            "state": "planned",
            "attempts": 0,
            "original_parents": list(prior.get("original_parents") or []),
            "source_parent_id": str(item.get("source_parent_id") or ""),
            "destination_parent_id": str(item.get("destination_parent_id") or ""),
            "decision_digest": str(item.get("decision_digest") or ""),
            "detail": "",
        }
        journal["items"][fid] = record

        try:
            info = drive.inspect_file(fid)
        except Exception as exc:
            record.update(state="failed", detail=f"pre-flight inspect failed: {exc}")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if info.get("trashed"):
            record.update(state="failed", detail="file is trashed")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        parents = [str(p) for p in (info.get("parents") or [])]
        if str(item["destination_parent_id"]) in parents:
            record.update(state="already_correct", detail="file is already at the destination")
            _finalize_local_membership(
                db, config, journal, manifest_id, journal_path, record, item, name=str(item.get("name") or "")
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if str(item["source_parent_id"]) not in parents:
            record.update(state="conflict", detail=f"current parents {parents} do not include the expected source")
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        # Fail closed on changed evidence, membership or destination: the approval bound a digest.
        track = tracks.get(fid)
        if track is None:
            record.update(state="stale_plan", detail="track is no longer in the inventory")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        manual_record = snapshot_record(manual_snapshot, fid)
        if not manual_record or str(manual_record.get("status") or "") != "ok":
            record.update(
                state="held_recheck",
                detail=(
                    "manual authority re-read failed: "
                    f"{str((manual_record or {}).get('reason') or 'manual_sheet_unavailable')} "
                    f"{str((manual_record or {}).get('detail') or '')}".strip()
                ),
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        approved_manual = str((item.get("manual") or {}).get("snapshot") or "")
        if approved_manual and approved_manual != str(manual_record.get("snapshot") or ""):
            record.update(
                state="stale_plan",
                detail="the Sheet classification changed since the plan was approved; re-preview and re-approve",
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        routing = assess_route(
            track,
            db.get_candidates(fid),
            disabled_families=disabled,
            artist_rules=artist_rules,
            hdrr_policy=hdrr_policy,
            manual_state=manual_record,
            manual_require_sheet=True,
            research_state=_research_state(track),
            source_folder_id=str(plan["source_folder_id"]),
            parents=parents,
            vault_folders=vault_folders,
            allowlist_folder_ids=plan_allowlist,
            nested_folders=nested_folders,
        )
        if routing["decision_digest"] != str(item.get("decision_digest") or ""):
            record.update(
                state="stale_plan",
                detail="the routing decision changed since the plan was approved; re-preview and re-approve",
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if not routing["execution"]["eligible"]:
            record.update(
                state="held_recheck",
                detail=f"execution re-check failed: {routing['execution']['reason']}",
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        record["original_parents"] = parents
        record["state"] = "in_progress"
        record["attempts"] = 1
        record["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

        try:
            drive.move_file(
                fid,
                str(item["destination_parent_id"]),
                str(item["source_parent_id"]),
                allow_live_writes=True,
            )
        except Exception as exc:
            # One attempt only: reconcile the observed state instead of repeating the mutation.
            reconciled = _readback_state(drive, item)
            if reconciled == "already_correct":
                record.update(state="moved", detail=f"reconciled after transport error: {exc}")
            elif reconciled == "failed":
                record.update(state="failed", detail=f"file is no longer usable: {exc}")
            elif reconciled == "conflict":
                record.update(state="conflict", detail=f"file no longer under expected source: {exc}")
            else:
                record.update(state="unknown_needs_reconcile", detail=f"transport error, not retried: {exc}")
            if record["state"] in _MOVED_STATES and record.get("local_membership") != "updated":
                _finalize_local_membership(
                    db, config, journal, manifest_id, journal_path, record, item, name=str(item.get("name") or "")
                )
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        try:
            after = drive.inspect_file(fid)
        except Exception as exc:
            record.update(state="unknown_needs_reconcile", detail=f"readback failed: {exc}")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        after_parents = [str(p) for p in (after.get("parents") or [])]
        if (
            str(item["destination_parent_id"]) in after_parents
            and str(item["source_parent_id"]) not in after_parents
            and str(after.get("id") or fid) == fid
            and str(after.get("name") or "") == str(item.get("name") or "")
            and not after.get("trashed")
        ):
            record.update(state="moved", detail="verified by readback")
            if record.get("local_membership") != "updated":
                _finalize_local_membership(
                    db, config, journal, manifest_id, journal_path, record, item, name=str(item.get("name") or "")
                )
        else:
            record.update(state="unknown_needs_reconcile", detail="readback did not confirm the destination")
        record["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

    counts = {
        "moved": 0,
        "already_correct": 0,
        "conflict": 0,
        "failed": 0,
        "stale_plan": 0,
        "held_recheck": 0,
        "unknown_needs_reconcile": 0,
    }
    for rec in journal["items"].values():
        state = str(rec.get("state") or "")
        if state in counts:
            counts[state] += 1
    if counts["moved"] and (counts["conflict"] or counts["failed"] or counts["stale_plan"] or counts["held_recheck"] or counts["unknown_needs_reconcile"]):
        status = "partial"
    elif counts["moved"]:
        status = "applied"
    elif counts["already_correct"] and not (counts["failed"] or counts["conflict"] or counts["stale_plan"]):
        status = "noop"
    elif counts["conflict"] or counts["failed"] or counts["stale_plan"] or counts["held_recheck"] or counts["unknown_needs_reconcile"]:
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
        "items": [journal["items"][str(i["file_id"])] for i in items if str(i["file_id"]) in journal["items"]],
    }
