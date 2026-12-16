"""Canonical Vault classification and placement contract (v2.2.10 Phase 02).

This module separates four facts that legacy folder audits used to merge:

1. **Physical live ancestry** — proven from the exact Drive parent chain under the verified Vault
   root ID (folder-name agreement is never proof of location).
2. **Metadata correctness / authority** — decided by the one canonical per-field decision API
   (:func:`musicvault.core.authority_contract.canonical_field_decision`). Folder agreement is not
   musical verification.
3. **Taxonomy compatibility** — canonical parent/subgenre pair, alias-only differences and
   pending/unsupported subgenres.
4. **Actionable destination** — ``metadata_only_ready``, ``move_required_ready``,
   ``already_in_destination``, ``review_required`` or ``held``.

No function here moves a file, creates a folder, writes a Sheet or mutates the database.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .authority_contract import (
    TRUST_CONFLICT,
    TRUST_INDEPENDENT,
    TRUST_LEGACY_UNVERIFIED,
    TRUST_MANUAL_OWNER_LOCK,
    TRUST_PROVISIONAL,
    TRUST_RETIRED,
    TRUST_UNKNOWN,
    canonical_field_decision,
)
from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre, validate_effective_pair
from .matcher import norm

VAULT_PLACEMENT_VERSION = "v2.2.10_vault_placement"

# One mutually exclusive classification per track.
CLASS_VERIFIED_CORRECT = "verified_correct"
CLASS_HISTORICAL_AGREEMENT_UNVERIFIED = "historical_agreement_unverified"
CLASS_ALREADY_CORRECTLY_PLACED = "already_correctly_placed"
CLASS_WRONG_PARENT_SUSPECT = "wrong_parent_suspect"
CLASS_WRONG_SUBGENRE_SUSPECT = "wrong_subgenre_suspect"
CLASS_ALIAS_ONLY = "alias_only"
CLASS_PENDING_SUBGENRE = "pending_subgenre"
CLASS_UNKNOWN = "unknown"
CLASS_AMBIGUOUS = "ambiguous"
CLASS_MISSING_DESTINATION = "missing_destination"
CLASS_CONFLICT = "conflict"

ALL_CLASSIFICATIONS: Tuple[str, ...] = (
    CLASS_VERIFIED_CORRECT,
    CLASS_HISTORICAL_AGREEMENT_UNVERIFIED,
    CLASS_ALREADY_CORRECTLY_PLACED,
    CLASS_WRONG_PARENT_SUSPECT,
    CLASS_WRONG_SUBGENRE_SUSPECT,
    CLASS_ALIAS_ONLY,
    CLASS_PENDING_SUBGENRE,
    CLASS_UNKNOWN,
    CLASS_AMBIGUOUS,
    CLASS_MISSING_DESTINATION,
    CLASS_CONFLICT,
)

# Actionable readiness vocabulary (identical everywhere).
READY_METADATA_ONLY = "metadata_only_ready"
READY_MOVE_REQUIRED = "move_required_ready"
READY_ALREADY_IN_DESTINATION = "already_in_destination"
READY_REVIEW = "review_required"
READY_HELD = "held"

ALL_READINESS: Tuple[str, ...] = (
    READY_METADATA_ONLY,
    READY_MOVE_REQUIRED,
    READY_ALREADY_IN_DESTINATION,
    READY_REVIEW,
    READY_HELD,
)

OWNER_REVIEW_CONTROLS = (
    "confirm_parent",
    "edit_parent",
    "choose_supported_subgenre",
    "edit_subgenre",
    "reject_proposal",
    "open_evidence",
)

_TRUSTED = {TRUST_MANUAL_OWNER_LOCK, TRUST_INDEPENDENT}
_PROVISIONAL = {TRUST_PROVISIONAL, TRUST_LEGACY_UNVERIFIED, TRUST_UNKNOWN}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _folder_key(value: Any) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _decision(
    field: str,
    *,
    value: Any,
    confidence: Any,
    provenance: Iterable[Any],
    durable: Optional[Mapping[str, Any]],
    manual_lock: Optional[Mapping[str, Any]],
    conflicts: Sequence[Mapping[str, Any]],
    sheet_value: Any = "",
) -> Dict[str, Any]:
    return canonical_field_decision(
        field,
        candidate_value=value,
        candidate_confidence=confidence,
        provenance=provenance,
        resolved_value=value,
        durable=durable,
        manual_lock=manual_lock,
        sheet_value=sheet_value,
        conflicts=conflicts,
    )


def _subgenre_taxonomy(parent: str, raw_subgenre: str) -> Dict[str, Any]:
    raw = _text(raw_subgenre)
    if not raw:
        return {
            "raw": "",
            "canonical": "",
            "present": False,
            "supported": False,
            "alias_only": False,
            "pending": True,
            "incompatible": False,
            "reason": "subgenre_absent_optional",
        }
    canon = canonical_subgenre(raw)
    if not canon:
        return {
            "raw": raw,
            "canonical": "",
            "present": True,
            "supported": False,
            "alias_only": False,
            "pending": True,
            "incompatible": False,
            "reason": "unsupported_or_pending_subgenre",
        }
    alias_only = bool(canon and raw.casefold() != canon.casefold())
    if parent:
        ok, pair_reason = validate_effective_pair(parent, canon)
    else:
        ok, pair_reason = True, ""
    return {
        "raw": raw,
        "canonical": canon,
        "present": True,
        "supported": bool(ok),
        "alias_only": bool(alias_only),
        "pending": not bool(ok),
        "incompatible": not bool(ok) and bool(parent),
        "reason": "" if ok else (pair_reason or "subgenre_not_valid_for_parent"),
    }


def classify_vault_track(
    *,
    file_id: str = "",
    name: str = "",
    current_role: str = "vault",
    live_ancestry_verified: bool = False,
    root_verified: bool = False,
    ancestry_ids: Sequence[str] = (),
    ancestry_names: Sequence[str] = (),
    current_parent: str = "",
    current_subfolder: str = "",
    legacy_status: str = "",
    legacy_parent: str = "",
    legacy_subgenre: str = "",
    parent_value: Any = "",
    parent_confidence: Any = "",
    parent_provenance: Iterable[Any] = (),
    parent_durable: Optional[Mapping[str, Any]] = None,
    parent_manual_lock: Optional[Mapping[str, Any]] = None,
    parent_conflicts: Sequence[Mapping[str, Any]] = (),
    parent_sheet_value: Any = "",
    subgenre_value: Any = "",
    subgenre_confidence: Any = "",
    subgenre_provenance: Iterable[Any] = (),
    subgenre_durable: Optional[Mapping[str, Any]] = None,
    subgenre_manual_lock: Optional[Mapping[str, Any]] = None,
    subgenre_conflicts: Sequence[Mapping[str, Any]] = (),
    subgenre_sheet_value: Any = "",
    destination_folder_id: str = "",
    destination_state: str = "",
    destination_ambiguous: bool = False,
    destination_missing: bool = False,
    destination_parent_folder_id: str = "",
    unresolved_parent_reason: str = "",
) -> Dict[str, Any]:
    """Classify one track (Unsorted or existing Vault) without assuming folder agreement is truth."""
    fid = _text(file_id)
    display_name = _text(name) or fid
    names = [_text(item) for item in (ancestry_names or ()) if _text(item)]
    actual_parent = _text(current_parent) or (names[0] if names else "")
    actual_sub = _text(current_subfolder) or (names[1] if len(names) > 1 else "")
    role = _text(current_role).lower() or "unknown"

    parent_dec = _decision(
        "genre",
        value=parent_value,
        confidence=parent_confidence,
        provenance=parent_provenance,
        durable=parent_durable,
        manual_lock=parent_manual_lock,
        conflicts=parent_conflicts,
        sheet_value=parent_sheet_value,
    )
    sub_dec = _decision(
        "subgenre",
        value=subgenre_value,
        confidence=subgenre_confidence,
        provenance=subgenre_provenance,
        durable=subgenre_durable,
        manual_lock=subgenre_manual_lock,
        conflicts=subgenre_conflicts,
        sheet_value=subgenre_sheet_value,
    )

    reasons: List[str] = []
    flags: List[str] = []
    if unresolved_parent_reason:
        reasons.append(f"parent_unresolved:{unresolved_parent_reason}")
        flags.append("parent_unresolved")

    parent_trust = str(parent_dec.get("trust") or TRUST_UNKNOWN)
    parent_hold = str(parent_dec.get("hold_reason") or "")
    parent_val_raw = _text(parent_dec.get("resolved_value") or parent_dec.get("candidate_value"))
    parent_canon = canonical_genre(parent_val_raw) or parent_val_raw
    parent_alias_only = bool(parent_val_raw and parent_canon and parent_val_raw != parent_canon)

    sub_raw = _text(sub_dec.get("resolved_value") or sub_dec.get("candidate_value"))
    sub_tax = _subgenre_taxonomy(parent_canon, sub_raw)
    sub_canon = str(sub_tax["canonical"] or "")
    sub_trust = str(sub_dec.get("trust") or TRUST_UNKNOWN)
    sub_hold = str(sub_dec.get("hold_reason") or "")
    subgenre_trusted = bool(sub_trust in _TRUSTED)
    subgenre_needs_review = bool(sub_raw and not subgenre_trusted)

    if parent_trust == TRUST_RETIRED or parent_hold in (
        "acoustic_evidence_retired",
        "mixed_acoustic_evidence_retired",
    ):
        flags.append("parent_evidence_retired")
        reasons.append("parent_evidence_is_retired_acoustic")
    elif parent_hold == "unknown_provenance_hold":
        flags.append("parent_provenance_unknown")
        reasons.append("parent_provenance_unknown_hold")
    if parent_hold == "genuine_recording_conflict" or parent_conflicts:
        flags.append("parent_conflict")
        reasons.append("parent_genre_conflict")
    if parent_trust == TRUST_PROVISIONAL:
        flags.append("provisional_parent")
        reasons.append("parent_is_provisional_suggestion_not_verified")
    elif parent_trust == TRUST_LEGACY_UNVERIFIED or parent_trust == TRUST_UNKNOWN:
        flags.append("parent_unverified")
        reasons.append("parent_authority_unverified")
    elif parent_trust == TRUST_CONFLICT:
        flags.append("parent_conflict")
        reasons.append("parent_authority_conflict")

    if sub_hold in ("acoustic_evidence_retired", "mixed_acoustic_evidence_retired"):
        flags.append("subgenre_evidence_retired")
        reasons.append("subgenre_evidence_is_retired_acoustic")
    if sub_raw and not sub_tax["supported"]:
        flags.append("unsupported_subgenre")
        reasons.append(f"subgenre_not_supported:{sub_raw}")
    if sub_tax["alias_only"]:
        flags.append("subgenre_alias_only")
        reasons.append(f"subgenre_alias_only:{sub_raw}->{sub_canon}")
    if sub_raw and sub_trust in (TRUST_PROVISIONAL, TRUST_LEGACY_UNVERIFIED, TRUST_UNKNOWN):
        flags.append("subgenre_unverified")
        reasons.append("subgenre_authority_unverified")
    if parent_alias_only:
        flags.append("parent_alias_only")
        reasons.append(f"parent_alias_only:{parent_val_raw}->{parent_canon}")

    live_known = bool(live_ancestry_verified and (root_verified or role == "source"))
    if role != "vault":
        live_known = bool(live_ancestry_verified)
    actual_parent_key = _folder_key(actual_parent)
    target_parent_key = _folder_key(parent_canon)
    live_parent_matches = bool(parent_canon and actual_parent_key == target_parent_key)
    live_sub_matches = bool(sub_canon and _folder_key(actual_sub) == _folder_key(sub_canon))

    legacy_nested = _text(legacy_status).lower() in ("vault_correct_nested", "vault_correct_parent")
    legacy_parent_match = bool(
        legacy_parent and parent_canon and _folder_key(legacy_parent) == target_parent_key
    )

    already_correctly_placed = False
    if live_known and role == "vault":
        if destination_folder_id:
            ancestor_set = {str(a) for a in (ancestry_ids or ()) if str(a)}
            already_correctly_placed = bool(
                destination_folder_id in ancestor_set
                and (actual_parent_key == target_parent_key or not parent_canon)
            )
        elif live_parent_matches:
            if sub_canon and sub_tax["supported"]:
                already_correctly_placed = bool(live_sub_matches or norm(actual_sub) == norm(sub_raw))
            elif not sub_canon:
                already_correctly_placed = True
            else:
                already_correctly_placed = True  # parent matches; subgenre is pending review only

    classification = CLASS_UNKNOWN
    readiness = READY_REVIEW
    suggested_action = "review"
    parent_conf_text = str(parent_confidence or "").strip().upper()
    parent_state_text = str((parent_durable or {}).get("state") or "").strip().upper()
    provisional_style = bool(
        parent_conf_text in ("MEDIUM", "LOW")
        or parent_state_text in ("MEDIUM_PROVISIONAL", "PROVISIONAL", "RETAIN_PROVISIONAL")
    )
    # A provisional legacy/Sheet parent with an unsupported subgenre is reviewable (not verified)
    # even when its provenance is empty/persistence-only; write authority still holds it closed.
    unknown_prov_but_reviewable = bool(
        "parent_provenance_unknown" in flags
        and (parent_sheet_value or provisional_style or (sub_raw and not sub_tax["supported"]))
    )

    # 1. Hard conflicts and unverified membership.
    if "parent_conflict" in flags or role == "conflict":
        classification, readiness, suggested_action = CLASS_CONFLICT, READY_HELD, "resolve_conflict"
    elif "parent_evidence_retired" in flags or "parent_provenance_unknown" in flags:
        if "parent_provenance_unknown" in flags and unknown_prov_but_reviewable:
            # Keep the provenance hold flag, but route to owner review instead of a silent hold.
            if live_known and role == "vault" and live_parent_matches and sub_raw and not sub_tax["supported"]:
                classification = CLASS_WRONG_SUBGENRE_SUSPECT
            elif live_known and role == "vault" and live_parent_matches and (legacy_nested or legacy_parent_match):
                classification = CLASS_HISTORICAL_AGREEMENT_UNVERIFIED
            else:
                classification = CLASS_UNKNOWN
            readiness, suggested_action = READY_REVIEW, "review_parent_and_subgenre_with_evidence"
        else:
            classification = CLASS_UNKNOWN if "parent_provenance_unknown" in flags else CLASS_CONFLICT
            readiness, suggested_action = READY_HELD, "recompute_independent_authority_or_owner_confirm"
    elif role == "vault" and not live_known:
        classification, readiness, suggested_action = CLASS_UNKNOWN, READY_HELD, "verify_live_ancestry"
    elif not parent_canon:
        classification, readiness, suggested_action = CLASS_UNKNOWN, READY_HELD, "resolve_parent_genre"
    elif "parent_unresolved" in flags and not (
        live_known
        and role == "vault"
        and live_parent_matches
        and sub_raw
        and (not sub_tax["supported"] or subgenre_needs_review)
    ):
        classification, readiness, suggested_action = CLASS_UNKNOWN, READY_HELD, "resolve_parent_genre"
    # 2. Provisional / legacy / unknown parent authority is never verified correctness.
    elif parent_trust in _PROVISIONAL or parent_trust == TRUST_CONFLICT:
        if sub_raw and (not sub_tax["supported"] or subgenre_needs_review):
            # Mandatory Bumloco-style regression: provisional parent + unsupported/unverified
            # subgenre that legacy labelled vault_correct_nested. Never verified_correct, never
            # invent a replacement genre/subgenre.
            classification = CLASS_WRONG_SUBGENRE_SUSPECT if (not sub_tax["supported"] or sub_tax["alias_only"]) else CLASS_PENDING_SUBGENRE
            readiness = READY_REVIEW
            suggested_action = "review_parent_and_subgenre_with_evidence"
            flags.append("legacy_false_correctness_prevented")
        elif live_known and role == "vault" and live_parent_matches and (legacy_nested or legacy_parent_match):
            classification = CLASS_HISTORICAL_AGREEMENT_UNVERIFIED
            readiness = READY_REVIEW
            suggested_action = "owner_confirm_or_strengthen_nonacoustic_evidence"
        elif destination_ambiguous:
            classification, readiness, suggested_action = CLASS_AMBIGUOUS, READY_REVIEW, "resolve_ambiguous_destination"
        elif destination_missing or destination_state == "verified_missing":
            classification, readiness, suggested_action = CLASS_MISSING_DESTINATION, READY_METADATA_ONLY, "propose_folder_creation_for_approval"
        else:
            classification, readiness, suggested_action = CLASS_HISTORICAL_AGREEMENT_UNVERIFIED, READY_REVIEW, "owner_review"
    # 3. Trusted parent authority: taxonomy compatibility and live placement.
    elif destination_ambiguous or destination_state == "ambiguous":
        classification, readiness, suggested_action = CLASS_AMBIGUOUS, READY_REVIEW, "resolve_ambiguous_destination"
    elif destination_missing or destination_state in ("verified_missing", "missing"):
        classification, readiness, suggested_action = CLASS_MISSING_DESTINATION, READY_METADATA_ONLY, "propose_folder_creation_for_approval"
    elif sub_raw and not sub_tax["supported"]:
        if live_known and role == "vault" and live_parent_matches:
            classification = CLASS_PENDING_SUBGENRE
            readiness = READY_METADATA_ONLY
            suggested_action = "confirm_or_choose_supported_subgenre"
        else:
            classification = CLASS_WRONG_SUBGENRE_SUSPECT
            readiness = READY_REVIEW
            suggested_action = "review_subgenre_before_move"
    elif subgenre_needs_review:
        # Subgenre present but provisional/legacy/unverified: review; never verified_correct.
        classification = (
            CLASS_WRONG_SUBGENRE_SUSPECT
            if (not live_known or role != "vault" or not live_parent_matches or sub_tax["alias_only"])
            else CLASS_PENDING_SUBGENRE
        )
        readiness = READY_REVIEW
        suggested_action = "review_or_confirm_subgenre_before_claiming_verified"
    elif sub_tax["alias_only"]:
        if live_known and role == "vault" and live_parent_matches and live_sub_matches:
            classification, readiness, suggested_action = CLASS_ALIAS_ONLY, READY_REVIEW, "no_move_alias_only_review_label"
        else:
            classification = CLASS_ALIAS_ONLY if live_parent_matches else CLASS_WRONG_SUBGENRE_SUSPECT
            readiness = READY_REVIEW
            suggested_action = "review_subgenre_alias_before_move"
    elif live_known and role == "vault":
        if already_correctly_placed:
            # Verified correct only when subgenre (when present) is also valid and matches.
            if not sub_raw or (sub_tax["supported"] and (live_sub_matches or not sub_canon)):
                classification = CLASS_VERIFIED_CORRECT
                readiness = READY_ALREADY_IN_DESTINATION
                suggested_action = "none_already_correct"
            elif snapshot_subgenre_mismatch(actual_sub, sub_canon):
                classification = CLASS_PENDING_SUBGENRE
                readiness = READY_METADATA_ONLY
                suggested_action = "confirm_or_choose_supported_subgenre"
            else:
                classification = CLASS_WRONG_SUBGENRE_SUSPECT
                readiness = READY_REVIEW
                suggested_action = "review_subgenre_mismatch_before_move"
        elif live_parent_matches and sub_raw and sub_canon and not live_sub_matches:
            # Parent folder is correct; a subfolder string mismatch alone never authorizes a move.
            classification = CLASS_WRONG_SUBGENRE_SUSPECT
            readiness = READY_REVIEW
            suggested_action = "review_subgenre_mismatch_do_not_move_on_string_alone"
            flags.append("subfolder_mismatch_not_move_authorization")
        else:
            classification = CLASS_WRONG_PARENT_SUSPECT
            readiness = READY_MOVE_REQUIRED
            suggested_action = "review_then_plan_vault_relocation"
    else:
        # Source/unmeasured track with trusted parent authority and resolved destination.
        if live_known and role == "source":
            if destination_folder_id and destination_folder_id in {str(a) for a in (ancestry_ids or ())}:
                classification, readiness, suggested_action = CLASS_VERIFIED_CORRECT, READY_ALREADY_IN_DESTINATION, "already_in_destination"
            else:
                classification = CLASS_VERIFIED_CORRECT
                readiness = READY_MOVE_REQUIRED
                suggested_action = "plan_move_to_verified_destination"
        else:
            classification = CLASS_UNKNOWN
            readiness = READY_REVIEW if parent_trust in _TRUSTED else READY_HELD
            suggested_action = "review_authority_and_live_ancestry"

    if readiness == READY_REVIEW and "review_required" not in flags:
        flags.append("review_required")
    if readiness == READY_HELD and "held" not in flags:
        flags.append("held")

    return {
        "version": VAULT_PLACEMENT_VERSION,
        "file_id": fid,
        "name": display_name,
        "classification": classification,
        "status": classification,
        "readiness": readiness,
        "actionable_group": readiness,
        "review_required": readiness in (READY_REVIEW, READY_HELD),
        "verified_correct": classification == CLASS_VERIFIED_CORRECT and parent_trust in _TRUSTED,
        "already_correctly_placed": bool(already_correctly_placed),
        "live_ancestry_verified": live_known,
        "root_verified": bool(root_verified),
        "current_role": role,
        "current_parent": actual_parent,
        "current_subfolder": actual_sub,
        "target_parent": parent_canon,
        "target_parent_raw": parent_val_raw,
        "target_subgenre": sub_canon,
        "target_subgenre_raw": sub_raw,
        "destination_folder_id": _text(destination_folder_id),
        "destination_state": _text(destination_state),
        "parent_decision": parent_dec,
        "subgenre_decision": sub_dec,
        "parent_trust": parent_trust,
        "subgenre_trust": sub_trust,
        "taxonomy": sub_tax,
        "legacy_status": _text(legacy_status),
        "flags": sorted(set(flags)),
        "reasons": sorted(set(reasons)),
        "suggested_action": suggested_action,
        "owner_controls": list(OWNER_REVIEW_CONTROLS),
        "move_authorized": False,
        "executable": False,
        "no_acoustic_evidence_used": True,
    }


def snapshot_subgenre_mismatch(actual_sub: str, target_canon: str) -> bool:
    """True when the live subfolder is only a formatting/alias variant of a supported subgenre."""
    if not actual_sub or not target_canon:
        return False
    return norm(actual_sub) == norm(target_canon) and _folder_key(actual_sub) == _folder_key(target_canon)


def build_vault_integrity_report(
    records: Iterable[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Aggregate per-track classifications with one count per track (no overlapping counts)."""
    rows = [dict(r) for r in (records or [])]
    classification_counts: Counter = Counter()
    readiness_counts: Counter = Counter()
    reason_counts: Counter = Counter()
    groups: Dict[str, List[str]] = {name: [] for name in ALL_CLASSIFICATIONS}
    review_cases: List[Dict[str, Any]] = []
    for row in rows:
        cls = str(row.get("classification") or CLASS_UNKNOWN)
        classification_counts[cls] += 1
        ready = str(row.get("readiness") or READY_REVIEW)
        readiness_counts[ready] += 1
        for reason in row.get("reasons") or []:
            reason_counts[str(reason)] += 1
        if cls in groups:
            groups[cls].append(str(row.get("file_id") or ""))
        if row.get("review_required"):
            review_cases.append(
                {
                    "file_id": row.get("file_id"),
                    "name": row.get("name"),
                    "classification": cls,
                    "readiness": ready,
                    "flags": list(row.get("flags") or []),
                    "reasons": list(row.get("reasons") or []),
                    "owner_controls": list(row.get("owner_controls") or OWNER_REVIEW_CONTROLS),
                }
            )
    return {
        "version": VAULT_PLACEMENT_VERSION,
        "generated_utc": _utc_now(),
        "read_only": True,
        "folder_moves_executed": 0,
        "folders_created": 0,
        "total": len(rows),
        "classification_counts": {name: int(classification_counts[name]) for name in ALL_CLASSIFICATIONS},
        "readiness_counts": {name: int(readiness_counts[name]) for name in ALL_READINESS},
        "reason_counts": dict(sorted(reason_counts.items())),
        "actionable_groups": {
            READY_METADATA_ONLY: [r["file_id"] for r in rows if r.get("readiness") == READY_METADATA_ONLY],
            READY_MOVE_REQUIRED: [r["file_id"] for r in rows if r.get("readiness") == READY_MOVE_REQUIRED],
            READY_ALREADY_IN_DESTINATION: [r["file_id"] for r in rows if r.get("readiness") == READY_ALREADY_IN_DESTINATION],
            READY_REVIEW: [r["file_id"] for r in rows if r.get("readiness") == READY_REVIEW],
            READY_HELD: [r["file_id"] for r in rows if r.get("readiness") == READY_HELD],
        },
        "review_cases": review_cases,
        "records": rows,
        "note": (
            "Folder agreement is not musical verification. A verified_correct result requires "
            "independent non-acoustic authority or an explicit owner lock plus verified live ancestry."
        ),
    }
