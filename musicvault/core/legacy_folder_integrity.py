"""Read-only live Drive folder integrity auditor for legacy reconciliation (Section 6).

Compares actual Drive ancestry against canonical resolved parent genre, verified Vault
root ID, and optional chosen subgenre — covering ALL Vault tracks as well as Source
tracks, strictly read-only (zero Drive moves, zero folder creations, zero DB mutations).

Key invariants:
- Checks exact parent IDs and complete ancestry chains, never stale ``Source Folder``
  text or historical ``Status="MOVED"`` cells.
- Wrong root with the same folder name (e.g. ``Hardstyle`` outside ``vault_root_id``)
  is classified ``membership_unknown`` / ``outside_verified_roots``, never valid Vault.
- Correctly placed Vault tracks (including nested matching subgenre folders) are
  classified ``vault_correct_parent`` / ``vault_correct_nested`` and are strict no-ops.
- Missing destination folders are separated into ``verified_missing`` (ONLY when the
  verified Vault root listing is complete and confirms 0 matches) vs ``unknown``
  (when listing is absent, incomplete, or errored).
- Parent-only routing eligibility is assessed independently of subgenre, BPM, key,
  acoustic, or AI status.
- Unapproved corrected parent proposals NEVER authorize a move before decision
  acceptance and fresh live preflight.
- Observed placements and executable move candidates are reported strictly separately.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .folder_inventory import (
    STATE_AMBIGUOUS,
    STATE_ERROR,
    STATE_EXISTS,
    STATE_MISSING,
    STATE_UNKNOWN,
)
from .genre import canonical_genre, canonical_subgenre, validate_effective_pair
from .legacy_reconciliation import (
    DISP_HOLD_INTEGRITY,
    DISP_MISSING,
    DISP_PRESERVE_MANUAL,
    DISP_PROPOSE_CORRECTION,
    DISP_RETAIN_PROVISIONAL,
    DISP_RETAIN_SUPPORTED,
)
from .library_scope import (
    MEMBERSHIP_CONFLICT,
    MEMBERSHIP_SOURCE,
    MEMBERSHIP_UNKNOWN,
    MEMBERSHIP_VAULT,
)
from .matcher import norm
from .organizer import _vault_parent_folder_key
from .vault_placement import (
    READY_ALREADY_IN_DESTINATION,
    READY_HELD,
    READY_METADATA_ONLY,
    READY_MOVE_REQUIRED,
    READY_REVIEW,
    build_vault_integrity_report,
    classify_vault_track,
)

LEGACY_FOLDER_INTEGRITY_VERSION = "v2.2.10_legacy_folder_integrity"

# Mutually exclusive primary placement classifications
PLACE_SOURCE_PENDING = "source_still_pending"
PLACE_VAULT_CORRECT_PARENT = "vault_correct_parent"
PLACE_VAULT_CORRECT_NESTED = "vault_correct_nested"
PLACE_VAULT_WRONG_PARENT = "vault_wrong_parent"
PLACE_VAULT_WRONG_SUBFOLDER = "vault_wrong_subfolder"
PLACE_MISSING_VERIFIED_DEST = "vault_missing_verified_destination"
PLACE_MEMBERSHIP_CONFLICT = "membership_conflict"
PLACE_MEMBERSHIP_UNKNOWN = "membership_unknown"

ALL_PLACEMENTS: Tuple[str, ...] = (
    PLACE_SOURCE_PENDING,
    PLACE_VAULT_CORRECT_PARENT,
    PLACE_VAULT_CORRECT_NESTED,
    PLACE_VAULT_WRONG_PARENT,
    PLACE_VAULT_WRONG_SUBFOLDER,
    PLACE_MISSING_VERIFIED_DEST,
    PLACE_MEMBERSHIP_CONFLICT,
    PLACE_MEMBERSHIP_UNKNOWN,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _build_vault_folder_lookup(
    live_drive_inventory: Optional[Mapping[str, Any]],
    vault_root_id: str,
) -> Dict[str, Any]:
    """Build exact Vault root direct-child folder lookup strictly from complete live listing."""
    if not live_drive_inventory or not live_drive_inventory.get("measured"):
        return {
            "measured": False,
            "root_listing_complete": False,
            "by_parent_key": {},
            "subfolders_by_parent_id": {},
        }
    v_folders = (live_drive_inventory.get("folders_by_root") or {}).get(MEMBERSHIP_VAULT) or {}
    root_entry = v_folders.get(str(vault_root_id))
    if not root_entry or not root_entry.get("listing_complete"):
        return {
            "measured": True,
            "root_listing_complete": False,
            "by_parent_key": {},
            "subfolders_by_parent_id": {},
        }

    by_parent_key: Dict[str, List[Dict[str, str]]] = {}
    for child in root_entry.get("children") or []:
        cname = _text(child.get("name")).strip()
        cid = _text(child.get("id")).strip()
        if not cname or not cid:
            continue
        key = _vault_parent_folder_key(cname)
        by_parent_key.setdefault(key, []).append({"id": cid, "name": cname})

    subfolders_by_parent_id: Dict[str, Dict[str, List[Dict[str, str]]]] = {}
    for fid, fentry in v_folders.items():
        if fid == str(vault_root_id) or not fentry.get("listing_complete"):
            continue
        sub_map: Dict[str, List[Dict[str, str]]] = {}
        for ch in fentry.get("children") or []:
            cname = _text(ch.get("name")).strip()
            cid = _text(ch.get("id")).strip()
            if cname and cid:
                sub_map.setdefault(norm(cname), []).append({"id": cid, "name": cname})
        subfolders_by_parent_id[fid] = sub_map

    return {
        "measured": True,
        "root_listing_complete": bool(live_drive_inventory.get("listing_complete")),
        "by_parent_key": by_parent_key,
        "subfolders_by_parent_id": subfolders_by_parent_id,
    }


def _resolve_destination_folder_state(
    parent_genre: str,
    vault_lookup: Mapping[str, Any],
    *,
    parent_folder_id_map: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Resolve destination Vault parent folder state: exists | verified_missing | ambiguous | unknown.

    Only direct children of the verified Vault root are eligible parent destinations.
    If multiple direct-child folders match, NEVER arbitrarily tie-break; stay ``ambiguous`` unless
    an explicit user-approved ``parent_folder_id_map`` maps the parent to one verified direct child ID.
    """
    if not parent_genre:
        return {"state": STATE_UNKNOWN, "folder_id": "", "folder_name": "", "reason": "no_canonical_parent_genre"}
    if not vault_lookup.get("measured") or not vault_lookup.get("root_listing_complete"):
        return {"state": STATE_UNKNOWN, "folder_id": "", "folder_name": "", "reason": "vault_root_listing_incomplete_or_unmeasured"}

    target_key = _vault_parent_folder_key(parent_genre)
    matches = list((vault_lookup.get("by_parent_key") or {}).get(target_key) or [])
    if len(matches) == 1:
        return {
            "state": STATE_EXISTS,
            "folder_id": matches[0]["id"],
            "folder_name": matches[0]["name"],
            "reason": "verified_existing_vault_parent",
        }
    if len(matches) > 1:
        # Check explicit user-approved folder ID map (must match one of the verified direct children!)
        if parent_folder_id_map:
            mapped_id = ""
            for k, v in parent_folder_id_map.items():
                if _vault_parent_folder_key(str(k)) == target_key:
                    mapped_id = str(v or "").strip()
                    break
            if mapped_id:
                chosen = next((m for m in matches if m["id"] == mapped_id), None)
                if chosen is not None:
                    return {
                        "state": STATE_EXISTS,
                        "folder_id": chosen["id"],
                        "folder_name": chosen["name"],
                        "resolved_via_user_map": True,
                        "ambiguous_ids_all": [m["id"] for m in matches],
                        "reason": "resolved_by_explicit_user_approved_folder_id_map",
                    }
        return {
            "state": STATE_AMBIGUOUS,
            "folder_id": "",
            "folder_name": "",
            "ambiguous_ids": [m["id"] for m in matches],
            "ambiguous_names": [m["name"] for m in matches],
            "reason": "multiple_matching_vault_parent_folders",
        }
    return {
        "state": STATE_MISSING,
        "folder_id": "",
        "folder_name": parent_genre,
        "reason": "verified_missing_inside_complete_vault_root_listing",
    }


def audit_folder_integrity(
    *,
    union_inventory: Mapping[str, Any],
    reconciliation: Mapping[str, Any],
    db_inventory: Mapping[str, Any],
    sheet_inventory: Optional[Mapping[str, Any]] = None,
    live_drive_inventory: Optional[Mapping[str, Any]] = None,
    source_root_id: str = "",
    vault_root_id: str = "",
    parent_folder_id_map: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Audit Drive folder placement integrity for all scoped tracks (Source + Vault).

    Strictly read-only. Separates observed placements from executable parent-route candidates
    and safe create-on-execute missing-folder proposals.
    """
    track_summaries = dict(reconciliation.get("track_summaries") or {})
    field_records_by_id: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for rec in reconciliation.get("field_records") or []:
        field_records_by_id.setdefault(str(rec["file_id"]), {})[str(rec["field"])] = rec

    sheet_rows = dict((sheet_inventory or {}).get("rows_by_id") or {})
    db_memberships = dict(db_inventory.get("membership_contracts") or {})
    drive_measured = bool(live_drive_inventory and live_drive_inventory.get("measured"))
    drive_complete = bool(live_drive_inventory and live_drive_inventory.get("listing_complete"))
    drive_files = dict((live_drive_inventory or {}).get("files_by_id") or {}) if drive_measured else {}

    # Duplicate recording candidate IDs for flagging (never auto-deleted)
    dup_rec_ids: Set[str] = set()
    for grp in union_inventory.get("duplicate_recording_candidates") or []:
        for fid in grp.get("file_ids") or []:
            dup_rec_ids.add(str(fid))

    vault_lookup = _build_vault_folder_lookup(live_drive_inventory, vault_root_id)

    placement_counts: Counter = Counter()
    placement_by_role: Dict[str, Counter] = {}
    records: List[Dict[str, Any]] = []
    modern_records: List[Dict[str, Any]] = []
    executable_move_candidates: List[Dict[str, Any]] = []
    create_on_execute_proposals: List[Dict[str, Any]] = []
    stale_recorded_path_ids: List[str] = []

    for fid, tsum in sorted(track_summaries.items()):
        fmap = field_records_by_id.get(fid) or {}
        g_rec = fmap.get("genre") or {}
        s_rec = fmap.get("subgenre") or {}
        s_row = sheet_rows.get(fid) or {}
        s_fields = s_row.get("fields") or {}

        # Determine effective accepted/current parent genre vs unapproved correction proposal
        g_disp = _text(g_rec.get("disposition"))
        s_disp = _text(s_rec.get("disposition"))
        parent_correction_pending = g_disp == DISP_PROPOSE_CORRECTION

        if g_disp in (DISP_PRESERVE_MANUAL, DISP_RETAIN_SUPPORTED):
            canonical_parent = canonical_genre(g_rec.get("canonical_prior_value") or "")
        elif g_disp == DISP_MISSING and g_rec.get("resolved_evidence_value") and g_rec.get("resolved_evidence_confidence") in ("HIGH", "MEDIUM"):
            canonical_parent = canonical_genre(g_rec.get("resolved_evidence_value") or "")
        else:
            canonical_parent = canonical_genre(g_rec.get("canonical_prior_value") or "")

        # Optional chosen subgenre (only checked if explicitly chosen/supported/locked and valid under parent)
        chosen_subgenre = ""
        if s_disp in (DISP_PRESERVE_MANUAL, DISP_RETAIN_SUPPORTED):
            cand_sub = canonical_subgenre(s_rec.get("canonical_prior_value") or "")
            if cand_sub and canonical_parent and validate_effective_pair(canonical_parent, cand_sub)[0]:
                chosen_subgenre = cand_sub

        # Resolve actual ancestry from live Drive (authoritative) or DB snapshot (explicitly labeled)
        ancestry_source = "unmeasured"
        ancestry_ids: List[str] = []
        ancestry_names: List[str] = []
        actual_role = MEMBERSHIP_UNKNOWN
        multi_parent = False
        root_verified = False

        if drive_measured:
            drec = drive_files.get(fid)
            if drec is not None:
                ancestry_source = "live_drive"
                ancestry_ids = list(drec.get("ancestry_ids") or [])
                ancestry_names = list(drec.get("ancestry_names") or [])
                actual_role = str(drec.get("role") or MEMBERSHIP_UNKNOWN)
                multi_parent = bool(drec.get("multi_parent"))
                # Verify ancestry root matches exact configured root ID (never trust folder name alone!)
                if actual_role == MEMBERSHIP_VAULT and vault_root_id:
                    root_verified = bool(ancestry_ids and ancestry_ids[0] == str(vault_root_id))
                elif actual_role == MEMBERSHIP_SOURCE and source_root_id:
                    root_verified = bool(ancestry_ids and ancestry_ids[0] == str(source_root_id))
            else:
                ancestry_source = "live_drive_complete_absent" if drive_complete else "live_drive_incomplete"
                actual_role = MEMBERSHIP_UNKNOWN
        else:
            dbm = db_memberships.get(fid)
            if dbm is not None:
                ancestry_source = "db_membership_snapshot"
                actual_role = str(dbm.get("role") or MEMBERSHIP_UNKNOWN)
                rows = list(dbm.get("rows") or [])
                if rows:
                    ancestry_names = list(rows[0].get("path") or [])
                    root_id_seen = _text(rows[0].get("root_id")).strip()
                    if actual_role == MEMBERSHIP_VAULT and vault_root_id:
                        root_verified = root_id_seen == str(vault_root_id)
                    elif actual_role == MEMBERSHIP_SOURCE and source_root_id:
                        root_verified = root_id_seen == str(source_root_id)
                    elif root_id_seen:
                        root_verified = True
                    ancestry_ids = [root_id_seen] + ([_text(rows[0].get("parent_id"))] if rows[0].get("parent_id") else [])

        flags: List[str] = []
        hold_reasons: List[str] = []

        if fid in dup_rec_ids:
            flags.append("duplicate_candidate")
        if parent_correction_pending:
            flags.append("proposed_parent_correction_pending_approval")
            hold_reasons.append("parent_correction_not_yet_accepted")

        # Stale recorded path/status checks (Sheet text is never proof of live location!)
        sheet_status = _text(s_fields.get("status")).strip()
        sheet_source_folder = _text(s_fields.get("source_folder")).strip()
        stale_recorded_path = False
        if sheet_status.upper() == "MOVED" and actual_role != MEMBERSHIP_VAULT:
            stale_recorded_path = True
            flags.append("stale_recorded_status_moved")
        if actual_role == MEMBERSHIP_VAULT and sheet_source_folder and "unsorted" in sheet_source_folder.lower():
            stale_recorded_path = True
            flags.append("stale_recorded_path")
        if stale_recorded_path:
            stale_recorded_path_ids.append(fid)

        # Destination folder verification inside verified Vault root
        dest_info = _resolve_destination_folder_state(
            canonical_parent,
            vault_lookup,
            parent_folder_id_map=parent_folder_id_map,
        )
        parent_route_ready = bool(tsum.get("parent_only_routing_ready"))

        # Classify observed placement strictly from verified root ID + ancestry
        placement = PLACE_MEMBERSHIP_UNKNOWN
        needs_move = False

        if actual_role == MEMBERSHIP_CONFLICT or multi_parent:
            placement = PLACE_MEMBERSHIP_CONFLICT
            hold_reasons.append("membership_conflict_or_multiple_parents")
        elif actual_role == MEMBERSHIP_UNKNOWN or (drive_measured and not root_verified and actual_role in (MEMBERSHIP_VAULT, MEMBERSHIP_SOURCE)):
            placement = PLACE_MEMBERSHIP_UNKNOWN
            if drive_measured and not root_verified and actual_role in (MEMBERSHIP_VAULT, MEMBERSHIP_SOURCE):
                hold_reasons.append("outside_verified_root_id_same_name_rejected")
            elif not drive_complete and drive_measured:
                hold_reasons.append("incomplete_drive_listing")
            else:
                hold_reasons.append("membership_unverified_or_absent")
        elif actual_role == MEMBERSHIP_SOURCE:
            if dest_info["state"] == STATE_MISSING:
                placement = PLACE_MISSING_VERIFIED_DEST
                needs_move = True
            else:
                placement = PLACE_SOURCE_PENDING
                needs_move = True
        elif actual_role == MEMBERSHIP_VAULT:
            if not root_verified:
                placement = PLACE_MEMBERSHIP_UNKNOWN
                hold_reasons.append("vault_root_id_not_verified")
            else:
                # Extract actual Vault parent folder name (segment 0 under Vault root) and optional subfolder (segment 1)
                actual_parent_folder = ancestry_names[0] if len(ancestry_names) >= 1 else ""
                actual_sub_folder = ancestry_names[1] if len(ancestry_names) >= 2 else ""
                if not canonical_parent:
                    placement = PLACE_MEMBERSHIP_UNKNOWN
                    hold_reasons.append("no_canonical_parent_genre_for_vault_audit")
                elif not actual_parent_folder:
                    placement = PLACE_VAULT_WRONG_PARENT
                    hold_reasons.append("file_sitting_directly_in_vault_root")
                    needs_move = True
                elif _vault_parent_folder_key(actual_parent_folder) == _vault_parent_folder_key(canonical_parent):
                    if actual_sub_folder:
                        if chosen_subgenre and norm(actual_sub_folder) != norm(chosen_subgenre):
                            placement = PLACE_VAULT_WRONG_SUBFOLDER
                            hold_reasons.append(
                                f"vault_subfolder_mismatch:{actual_sub_folder}!={chosen_subgenre}"
                            )
                        else:
                            placement = PLACE_VAULT_CORRECT_NESTED
                    else:
                        placement = PLACE_VAULT_CORRECT_PARENT
                else:
                    if dest_info["state"] == STATE_MISSING:
                        placement = PLACE_MISSING_VERIFIED_DEST
                        needs_move = True
                    else:
                        placement = PLACE_VAULT_WRONG_PARENT
                        needs_move = True

        # v2.2.10 canonical Vault classification: folder agreement is never verification.
        def _prov_for(rec: Mapping[str, Any]) -> List[Any]:
            prov = list(rec.get("independent_provenance") or [])
            if rec.get("retired_evidence"):
                prov.append("retired_acoustic")
            return prov

        def _durable_for(rec: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
            val = _text(rec.get("durable_decision_value")).strip()
            if not val:
                return None
            return {"value": val, "state": _text(rec.get("durable_decision_state")).strip()}

        def _lock_for(rec: Mapping[str, Any], value: Any) -> Optional[Dict[str, Any]]:
            if rec.get("manual_locked"):
                return {"value": _text(value).strip() or _text(rec.get("canonical_prior_value")).strip(), "source": "manual"}
            return None

        parent_authority_value = canonical_parent or _text(g_rec.get("resolved_evidence_value")).strip()
        sub_authority_value = (
            chosen_subgenre
            or _text(s_rec.get("resolved_evidence_value")).strip()
            or _text(s_rec.get("canonical_prior_value")).strip()
        )
        modern = classify_vault_track(
            file_id=fid,
            name=tsum.get("name") or "",
            current_role=actual_role,
            live_ancestry_verified=bool(drive_measured and root_verified and actual_role in (MEMBERSHIP_VAULT, MEMBERSHIP_SOURCE)),
            root_verified=root_verified,
            ancestry_ids=ancestry_ids,
            ancestry_names=ancestry_names,
            current_parent=ancestry_names[0] if len(ancestry_names) >= 1 else "",
            current_subfolder=ancestry_names[1] if len(ancestry_names) >= 2 else "",
            legacy_status=placement,
            legacy_parent=_text(g_rec.get("canonical_prior_value")).strip(),
            legacy_subgenre=_text(s_rec.get("canonical_prior_value")).strip(),
            parent_value=parent_authority_value,
            parent_confidence=g_rec.get("resolved_evidence_confidence") or (
                "MEDIUM" if g_disp in (DISP_RETAIN_PROVISIONAL,) else ""
            ),
            parent_provenance=_prov_for(g_rec),
            parent_durable=_durable_for(g_rec),
            parent_manual_lock=_lock_for(g_rec, parent_authority_value),
            parent_conflicts=list(g_rec.get("conflicts") or []),
            parent_sheet_value=_text(g_rec.get("canonical_prior_value")).strip(),
            subgenre_value=sub_authority_value,
            subgenre_confidence=s_rec.get("resolved_evidence_confidence") or (
                "MEDIUM" if s_disp in (DISP_RETAIN_PROVISIONAL,) else ""
            ),
            subgenre_provenance=_prov_for(s_rec),
            subgenre_durable=_durable_for(s_rec),
            subgenre_manual_lock=_lock_for(s_rec, sub_authority_value),
            subgenre_conflicts=list(s_rec.get("conflicts") or []),
            subgenre_sheet_value=_text(s_rec.get("canonical_prior_value")).strip(),
            destination_folder_id=_text(dest_info.get("folder_id")),
            destination_state=_text(dest_info.get("state")),
            destination_ambiguous=dest_info.get("state") == STATE_AMBIGUOUS,
            destination_missing=dest_info.get("state") == STATE_MISSING,
            destination_parent_folder_id=_text(parent_folder_id_map.get(canonical_parent) if parent_folder_id_map else ""),
            unresolved_parent_reason="" if parent_route_ready else _text(tsum.get("parent_only_routing_hold")),
        )
        if modern["readiness"] == READY_REVIEW and "vault_integrity_review_required" not in hold_reasons:
            hold_reasons.append("vault_integrity_review_required")
        if modern["readiness"] == READY_HELD and "vault_integrity_held" not in hold_reasons:
            hold_reasons.append("vault_integrity_held")

        placement_counts[placement] += 1
        placement_by_role.setdefault(actual_role, Counter())[placement] += 1

        # Assess executable move candidacy strictly separately from observed placement!
        # Never authorizes a move on:
        # - already-correct Vault placement (no-op!)
        # - unapproved parent correction proposal
        # - non-live / incomplete Drive listing
        # - membership conflict/unknown or unverified root
        # - parent_only_routing_ready == False
        # - ambiguous or unknown destination folder
        move_candidate_eligible = False
        move_block_reasons: List[str] = list(hold_reasons)
        if modern["readiness"] in (READY_REVIEW, READY_HELD):
            move_block_reasons.append(
                f"vault_integrity_{modern['readiness']}:{modern['classification']}"
            )
        if not needs_move:
            move_block_reasons.append("already_in_correct_vault_location_or_no_move_needed")
        else:
            if modern["readiness"] not in (READY_MOVE_REQUIRED, READY_METADATA_ONLY):
                move_block_reasons.append("canonical_placement_readiness_blocks_move")
            if not drive_measured or not drive_complete:
                move_block_reasons.append("live_drive_preflight_required")
            if not parent_route_ready:
                move_block_reasons.append(
                    f"parent_routing_not_ready:{tsum.get('parent_only_routing_hold') or 'ineligible'}"
                )
            if parent_correction_pending:
                move_block_reasons.append("parent_correction_requires_acceptance_before_move")
            if g_disp == DISP_HOLD_INTEGRITY:
                move_block_reasons.append("genre_integrity_hold")
            if dest_info["state"] == STATE_AMBIGUOUS:
                move_block_reasons.append("ambiguous_vault_destination_folder")
            elif dest_info["state"] == STATE_UNKNOWN:
                move_block_reasons.append("destination_folder_state_unknown")
            elif dest_info["state"] == STATE_MISSING:
                move_block_reasons.append("destination_folder_verified_missing_requires_create_on_execute")
                if drive_measured and drive_complete and parent_route_ready and not parent_correction_pending and not hold_reasons:
                    create_on_execute_proposals.append(
                        {
                            "file_id": fid,
                            "name": tsum.get("name") or "",
                            "vault_root_id": str(vault_root_id),
                            "parent_id": str(vault_root_id),
                            "exact_path": f"Vault/{canonical_parent}",
                            "missing_folder_name": canonical_parent,
                            "folder_state": STATE_MISSING,
                            "collision_checked": True,
                            "collision_status": "verified_no_direct_child_collision",
                            "create_authorized": False,
                            "live_creation_executed": False,
                            "policy": "safe_create_on_execute_within_verified_vault_root",
                        }
                    )
            elif dest_info["state"] == STATE_EXISTS and not move_block_reasons:
                move_candidate_eligible = True
                executable_move_candidates.append(
                    {
                        "file_id": fid,
                        "row_num": tsum.get("row_num") or 0,
                        "name": tsum.get("name") or "",
                        "observed_placement": placement,
                        "current_role": actual_role,
                        "current_ancestry_names": ancestry_names,
                        "target_parent_genre": canonical_parent,
                        "target_folder_id": dest_info["folder_id"],
                        "target_folder_name": dest_info["folder_name"],
                        "move_authorized": False,
                        "executable": False,
                        "requires_fresh_preflight_and_approval": True,
                    }
                )

        records.append(
            {
                "file_id": fid,
                "row_num": tsum.get("row_num") or 0,
                "name": tsum.get("name") or "",
                "ancestry_source": ancestry_source,
                "actual_role": actual_role,
                "root_verified": root_verified,
                "ancestry_ids": ancestry_ids,
                "ancestry_names": ancestry_names,
                "canonical_parent_genre": canonical_parent,
                "chosen_subgenre": chosen_subgenre,
                "observed_placement": placement,
                "destination_folder_state": dest_info["state"],
                "destination_folder_id": dest_info.get("folder_id") or "",
                "parent_only_routing_ready": parent_route_ready,
                "move_candidate_eligible": move_candidate_eligible,
                "move_authorized": False,
                "stale_recorded_path": stale_recorded_path,
                "flags": sorted(set(flags)),
                "hold_reasons": sorted(set(hold_reasons)),
                "move_block_reasons": sorted(set(move_block_reasons)),
                "classification": modern["classification"],
                "status": modern["classification"],
                "readiness": modern["readiness"],
                "actionable_group": modern["actionable_group"],
                "review_required": modern["review_required"],
                "verified_correct": modern["verified_correct"],
                "already_correctly_placed": modern["already_correctly_placed"],
                "live_ancestry_verified": modern["live_ancestry_verified"],
                "parent_trust": modern["parent_trust"],
                "subgenre_trust": modern["subgenre_trust"],
                "flags": sorted(set(flags + modern["flags"])),
                "reasons": modern["reasons"],
                "owner_controls": modern["owner_controls"],
                "vault_classification": modern,
            }
        )
        modern_records.append(modern)

    correct_vault = int(
        placement_counts[PLACE_VAULT_CORRECT_PARENT]
        + placement_counts[PLACE_VAULT_CORRECT_NESTED]
    )
    incorrect_vault = int(
        placement_counts[PLACE_VAULT_WRONG_PARENT]
        + placement_counts[PLACE_VAULT_WRONG_SUBFOLDER]
    )

    canonical_report = build_vault_integrity_report(modern_records)
    # Separate apparent alias-only subfolder differences from pending/unsupported subgenre cases.
    subfolder_breakdown: Dict[str, int] = {}
    for old_rec in [r for r in records if r.get("observed_placement") == PLACE_VAULT_WRONG_SUBFOLDER]:
        modern_rec = old_rec.get("vault_classification") or {}
        key = str(modern_rec.get("classification") or "unknown")
        subfolder_breakdown[key] = int(subfolder_breakdown.get(key, 0)) + 1

    return {
        "version": LEGACY_FOLDER_INTEGRITY_VERSION,
        "generated_utc": _utc_now(),
        "read_only": True,
        "drive_moves_executed": 0,
        "folders_created": 0,
        "live_drive_measured": drive_measured,
        "live_drive_listing_complete": drive_complete,
        "summary": {
            "total_audited_tracks": len(records),
            "observed_placements": {p: int(placement_counts[p]) for p in ALL_PLACEMENTS},
            "observed_placements_by_actual_role": {
                role: {p: int(cnt[p]) for p in ALL_PLACEMENTS if cnt[p]}
                for role, cnt in sorted(placement_by_role.items())
            },
            "vault_correct_total": correct_vault,
            "vault_incorrect_total": incorrect_vault,
            "stale_recorded_path_count": len(stale_recorded_path_ids),
            "executable_move_candidates_count": len(executable_move_candidates),
            "create_on_execute_missing_folder_proposals_count": len(create_on_execute_proposals),
        },
        "acoustic_retirement": {
            "version": "v2.2.10_acoustic_retirement",
            "acoustic_retired": True,
            "active_acoustic_evidence_used": 0,
        },
        "canonical_classification": {
            "version": canonical_report["version"],
            "classification_counts": canonical_report["classification_counts"],
            "readiness_counts": canonical_report["readiness_counts"],
            "reason_counts": canonical_report["reason_counts"],
            "actionable_groups": canonical_report["actionable_groups"],
            "review_cases": canonical_report["review_cases"],
            "subfolder_mismatch_breakdown": subfolder_breakdown,
            "subfolder_mismatch_note": (
                "Alias-only/apparent mislabels are review-only and never authorize a move on string "
                "mismatch alone; pending/unsupported subgenres require owner taxonomy review."
            ),
        },
        "records": records,
        "executable_move_candidates": executable_move_candidates,
        "create_on_execute_proposals": create_on_execute_proposals,
    }
