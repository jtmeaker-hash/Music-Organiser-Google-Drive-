"""One canonical routing contract for every surface (v2.1.6).

Before this module, `validate`/`diagnose` resolved a parent genre from *all* stored candidates while
`move-plan` pre-filtered candidates (policy-disabled provider families, content-version mismatch)
before it ever asked the resolver. Both were internally consistent, but a track could therefore be
``parent_route_eligible`` in a validation export and appear as ``missing_genre_evidence`` in a move
plan with no explanation. That is exactly the 78 v2.1.5 SonoVault cases.

This module separates the decisions that were previously conflated, in this order:

1. ``metadata``      - the resolved parent/subgenre value, confidence, state and provenance;
2. ``identity``      - how recording identity was established, independent of genre;
3. ``manual``        - the user's explicit Sheet selection / durable lock state (v2.1.6 P0A);
4. ``parent_route``  - the read-only parent-folder route rule (validation's canonical rule);
5. ``destination``   - exact existing Vault folder resolution (only when a folder map is supplied);
6. ``approval``      - whether an explicit per-ID approval could authorise a parent-only move;
7. ``execution``     - whether an executor may act on that approval right now.

Every candidate that a layer removes is listed in ``excluded_candidates`` with a reason, so a blank
parent is attributed to a specific cause (``provider_disabled_by_policy``,
``content_version_mismatch``, ...) instead of a generic "no genre". Nothing here reads the network,
writes a file, contacts a provider or authorises a move.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..providers.base import canonical_provider_family
from .coverage import _identity_verification_status, decisions as coverage_decisions
from .genre import canonical_genre, canonical_subgenre, validate_effective_pair
from .manual_state import (
    gate_allows_route,
    locked_tuple_state,
    snapshot_gate,
)
from .organizer import _vault_parent_folder_key, safe_segment
from .acoustic_retirement import candidate_provenance_status
from .owner_taxonomy import (
    POLICY_DEFAULT,
    normalize_owner_taxonomy_policy,
    resolve_organisation_route,
)
from .progress import DisplayField, STATE_CONFLICT, STATE_MISSING
from .rules import independent_genre_family_count, is_fuzzy_or_unverified_match
from .validation import parent_route_eligibility

CONTRACT_VERSION = "routing_contract_v2.1.6"

# Provenance labels that describe a preserved human value, a local tag or an artist preference
# rather than independent evidence about this recording.
NON_EVIDENCE_FAMILIES = frozenset({"embedded", "manual", "artist_rule"})

# Stored candidate states that mean "do not use this candidate at all" in a route decision.
_EXCLUSION_STALE = "stale_evidence"
_EXCLUSION_DISABLED = "provider_disabled_by_policy"
_EXCLUSION_TERMS = "provider_terms_not_cleared"
_EXCLUSION_WIKIDATA = "wikidata_inferred_evidence"
_EXCLUSION_VERSION = "content_version_mismatch"
_EXCLUSION_ACOUSTIC_RETIRED = "acoustic_evidence_retired"
_EXCLUSION_UNKNOWN_PROVENANCE = "unknown_provenance_hold"

_DESTINATION_RESOLVED = "resolved_existing_vault_folder"


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def track_version(track: Any) -> str:
    """The content version the route decision is bound to (never guessed)."""
    metadata = getattr(track, "metadata", None)
    return str(getattr(metadata, "version", "") or "")


def _family(candidate: Any) -> str:
    return canonical_provider_family(
        getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
    )


def candidate_exclusions(
    track: Any,
    candidates: Sequence[Any],
    *,
    disabled_families: Optional[Iterable[str]] = None,
    cleared_families: Optional[Iterable[str]] = None,
) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Split stored candidates into usable evidence and explicitly excluded evidence.

    Only the filters that *remove* a candidate are applied here. Fuzzy/text-only candidates stay in
    the usable list because the resolver already refuses to let them vote; the identity layer
    reports them instead.
    """
    disabled = {str(f).strip().casefold() for f in (disabled_families or []) if str(f).strip()}
    cleared = (
        {str(f).strip().casefold() for f in cleared_families if str(f).strip()}
        if cleared_families is not None
        else None
    )
    version = track_version(track)
    usable: List[Any] = []
    excluded: List[Dict[str, Any]] = []
    for candidate in candidates or []:
        fam = _family(candidate)
        reason = ""
        if bool(getattr(candidate, "is_stale", False)):
            reason = _EXCLUSION_STALE
        elif fam in disabled:
            reason = _EXCLUSION_DISABLED
        elif fam == "wikidata":
            reason = _EXCLUSION_WIKIDATA
        elif cleared is not None and fam not in cleared:
            reason = _EXCLUSION_TERMS
        else:
            stored_version = str(getattr(candidate, "content_version", "") or "")
            if stored_version and version and stored_version != version:
                reason = _EXCLUSION_VERSION
        if not reason:
            prov = candidate_provenance_status(candidate)
            if prov.get("hold"):
                reason = str(prov.get("code") or _EXCLUSION_UNKNOWN_PROVENANCE)
        if reason:
            excluded.append(
                {
                    "family": fam,
                    "provider": str(getattr(candidate, "provider", "") or ""),
                    "reason": reason,
                    "verification": str(getattr(candidate, "verification", "") or ""),
                    "content_version": str(getattr(candidate, "content_version", "") or ""),
                }
            )
        else:
            usable.append(candidate)
    return usable, excluded


def summarize_exclusions(excluded: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Deterministic counts for diagnostics, no identifiers."""
    by_reason: Dict[str, int] = {}
    by_family: Dict[str, int] = {}
    for entry in excluded:
        reason = str(entry.get("reason") or "")
        family = str(entry.get("family") or "unknown")
        by_reason[reason] = by_reason.get(reason, 0) + 1
        by_family[family] = by_family.get(family, 0) + 1
    return {
        "total": len(excluded),
        "by_reason": {k: by_reason[k] for k in sorted(by_reason)},
        "by_family": {k: by_family[k] for k in sorted(by_family)},
    }


def _as_display_field(name: str, entry: Mapping[str, Any]) -> DisplayField:
    """Normalise a coverage decision entry into the validation field object."""
    raw_state = str(entry.get("state") or STATE_MISSING)
    # coverage.decisions historically spells the conflict state "conflicting".
    state = STATE_CONFLICT if raw_state in ("conflict", "conflicting") else raw_state
    return DisplayField(
        field=name,
        value=str(entry.get("value") or ""),
        confidence=str(entry.get("confidence") or ""),
        state=state,
        reason=str(entry.get("reason") or ""),
    )


def _genre_families(entry: Mapping[str, Any]) -> List[str]:
    return sorted(
        {str(f) for f in (entry.get("provenance") or []) if str(f)} - NON_EVIDENCE_FAMILIES
    )


def _folder_norm(value: Any) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def destination_layer(
    parent: str,
    *,
    parents: Optional[Sequence[str]],
    vault_folders: Optional[Mapping[str, Sequence[str]]],
    source_folder_id: str,
    allowlist_folder_ids: Optional[Sequence[str]] = None,
    subgenre: str = "",
    nested_folders: Optional[Mapping[str, Mapping[str, Sequence[str]]]] = None,
    parent_folder_id_map: Optional[Mapping[str, str]] = None,
    require_exact_nested: bool = False,
    vault_listing_complete: bool = True,
    nested_listing_complete: Optional[Mapping[str, bool]] = None,
    vault_folder_id: str = "",
    origin_verified_in_configured_roots: bool = False,
    ancestor_folder_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Resolve an existing ``Vault/<Parent>`` or ``Vault/<Parent>/<Subgenre>`` folder.

    ``vault_folders`` is the Vault root's direct children. ``nested_folders`` optionally maps a
    resolved parent folder id to that folder's direct children, so a matching subgenre folder can be
    used when it exists. When ``require_exact_nested=False`` (the default), subgenre is optional:
    when absent or not present, the verified parent folder remains the destination and the file is
    never flattened out of a correct nested placement.

    When ``require_exact_nested=True`` (e.g. opt-in owner organisation taxonomy routing to
    ``Hardstyle/Happy Hardcore``), both the unique parent direct child of Vault AND the unique
    nested child of that exact parent must be proven from complete listings with non-overlapping
    ancestry; missing, ambiguous, or incomplete folders hold closed and NEVER fall back to root,
    the parent alone, or any other branch. No folder is created, renamed or guessed here.
    """
    if vault_folders is None:
        return {
            "checked": False,
            "status": "not_checked",
            "parent_folder_key": "",
            "folder_ids": [],
            "parent_folder_id": "",
            "destination_id": "",
            "nested": False,
            "subgenre": str(subgenre or ""),
            "require_exact_nested": bool(require_exact_nested),
            "destination_path": "",
            "resolved_via_user_map": False,
            "reason": "no live Vault folder map was supplied",
        }
    if not vault_listing_complete and require_exact_nested:
        return {
            "checked": True,
            "status": "held_incomplete_vault_listing",
            "parent_folder_key": "",
            "folder_ids": [],
            "parent_folder_id": "",
            "destination_id": "",
            "nested": False,
            "subgenre": str(subgenre or ""),
            "require_exact_nested": True,
            "destination_path": f"{parent}/{subgenre}" if (parent and subgenre) else str(parent or ""),
            "resolved_via_user_map": False,
            "reason": "Vault root folder listing was incomplete; cannot prove unique custom nested destination",
        }
    if not parent or not safe_segment(parent):
        return {
            "checked": True,
            "status": "unresolved_parent",
            "parent_folder_key": "",
            "folder_ids": [],
            "parent_folder_id": "",
            "destination_id": "",
            "nested": False,
            "subgenre": str(subgenre or ""),
            "require_exact_nested": bool(require_exact_nested),
            "destination_path": "",
            "resolved_via_user_map": False,
            "reason": "no canonical parent genre to map to a folder",
        }
    if require_exact_nested and (not subgenre or not safe_segment(subgenre)):
        return {
            "checked": True,
            "status": "held_missing_custom_nested_destination",
            "parent_folder_key": _vault_parent_folder_key(parent),
            "folder_ids": [],
            "parent_folder_id": "",
            "destination_id": "",
            "nested": False,
            "subgenre": str(subgenre or ""),
            "require_exact_nested": True,
            "destination_path": str(parent),
            "resolved_via_user_map": False,
            "reason": "custom nested organisation policy requires a valid subgenre folder segment",
        }
    key = _vault_parent_folder_key(parent)
    folder_ids: List[str] = []
    for folder_name, ids in (vault_folders or {}).items():
        if _vault_parent_folder_key(folder_name) == key:
            folder_ids.extend(str(i) for i in ids if str(i))
    folder_ids = list(dict.fromkeys(folder_ids))
    # Explicit user-approved parent_folder_id_map may disambiguate multiple verified Vault root-child folders.
    # Never accepts an ID that is not in the live verified direct-child folder_ids list!
    resolved_via_user_map = False
    if len(folder_ids) > 1 and parent_folder_id_map:
        mapped_id = ""
        for map_k, map_v in parent_folder_id_map.items():
            if _vault_parent_folder_key(str(map_k)) == key:
                mapped_id = str(map_v or "").strip()
                break
        if mapped_id and mapped_id in folder_ids:
            folder_ids = [mapped_id]
            resolved_via_user_map = True
    current = [str(p) for p in (parents or [])]
    allowlist = {str(a) for a in (allowlist_folder_ids or []) if str(a)}
    parent_folder_id = folder_ids[0] if len(folder_ids) == 1 else ""
    nested_id = ""
    nested_status = ""
    nested_reason = ""
    if parent_folder_id and subgenre:
        if require_exact_nested:
            parent_children_complete = (
                nested_folders is not None
                and parent_folder_id in nested_folders
                and (
                    nested_listing_complete is None
                    or bool(nested_listing_complete.get(parent_folder_id, False))
                )
            )
            if not parent_children_complete:
                nested_status = "held_incomplete_nested_listing"
                nested_reason = (
                    f"direct child listing for {parent!r} ({parent_folder_id}) was unavailable or incomplete; "
                    f"cannot prove unique {parent}/{subgenre} destination"
                )
        if not nested_status and nested_folders:
            wanted = _folder_norm(subgenre)
            matches: List[str] = []
            for child_name, ids in (nested_folders.get(parent_folder_id) or {}).items():
                if _folder_norm(child_name) == wanted:
                    matches.extend(str(i) for i in ids if str(i))
            matches = list(dict.fromkeys(matches))
            if len(matches) > 1:
                nested_status = "held_ambiguous_destination"
                nested_reason = f"{len(matches)} nested Vault folders match {parent}/{subgenre}"
            elif matches:
                cand_nested_id = matches[0]
                if cand_nested_id in (parent_folder_id, str(vault_folder_id or "")):
                    nested_status = "held_overlapping_ancestry"
                    nested_reason = (
                        f"nested destination {cand_nested_id} overlaps with parent or Vault root ancestry"
                    )
                else:
                    nested_id = cand_nested_id
            elif require_exact_nested:
                nested_status = "held_missing_custom_nested_destination"
                nested_reason = (
                    f"no unique existing {subgenre!r} direct child found under Vault/{parent} "
                    f"({parent_folder_id}); refusing fallback to parent or root"
                )

    if nested_status:
        status, reason, destination = nested_status, nested_reason, ""
    elif len(folder_ids) > 1:
        status, reason, destination = "held_ambiguous_destination", f"{len(folder_ids)} Vault folders match {parent!r}", ""
    elif not folder_ids:
        status = "held_missing_custom_parent" if require_exact_nested else "held_missing_destination"
        reason = f"no existing Vault folder for {parent!r}"
        destination = ""
    elif require_exact_nested and not nested_id:
        status = "held_missing_custom_nested_destination"
        reason = f"no verified nested Vault folder for {parent}/{subgenre}"
        destination = ""
    else:
        target = nested_id or parent_folder_id
        ancestor_set = {str(a) for a in (ancestor_folder_ids or []) if str(a)}
        if target in current or target in ancestor_set:
            status, reason, destination = "already_in_destination", "file is already in the resolved destination", target
        elif (
            source_folder_id
            and source_folder_id not in current
            and not origin_verified_in_configured_roots
            and not (ancestor_set and source_folder_id in ancestor_set)
        ):
            status, reason, destination = "held_unexpected_parent", "current parents do not include the configured source", target
        elif target == source_folder_id:
            status, reason, destination = "held_destination_equals_source", "resolved destination is the source folder", target
        elif allowlist and target not in allowlist:
            status, reason, destination = "held_not_allowlisted", "destination is outside the supplied folder allowlist", target
        else:
            status, reason, destination = _DESTINATION_RESOLVED, "", target
    is_nested = bool(nested_id) and destination == nested_id
    return {
        "checked": True,
        "status": status,
        "parent_folder_key": key,
        "folder_ids": folder_ids,
        "parent_folder_id": parent_folder_id,
        "destination_id": destination,
        "nested": is_nested,
        "subgenre": str(subgenre or ""),
        "require_exact_nested": bool(require_exact_nested),
        "destination_path": f"{parent}/{subgenre}" if (is_nested or require_exact_nested) else str(parent),
        "resolved_via_user_map": resolved_via_user_map,
        "reason": reason,
    }


def _digest_payload(routing: Mapping[str, Any]) -> Dict[str, Any]:
    metadata = routing.get("metadata") or {}
    identity = routing.get("identity") or {}
    parent_route = routing.get("parent_route") or {}
    destination = routing.get("destination") or {}
    manual = routing.get("manual") or {}
    payload: Dict[str, Any] = {
        "contract": CONTRACT_VERSION,
        "file_id": str(routing.get("file_id") or ""),
        "version": str(routing.get("version") or ""),
        "parent": str(parent_route.get("parent") or ""),
        "manual": {
            "status": str(manual.get("status") or ""),
            "reason": str(manual.get("reason") or ""),
            "snapshot": str(manual.get("snapshot") or ""),
            "sheet_checked": bool(manual.get("sheet_checked")),
        },
        "subgenre": str(metadata.get("subgenre") or ""),
        "genre_confidence": str(metadata.get("genre_confidence") or ""),
        "genre_families": list(metadata.get("genre_families") or []),
        "identity": str(identity.get("status") or ""),
        "destination_id": str(destination.get("destination_id") or ""),
        "destination_status": str(destination.get("status") or ""),
        "destination_nested": bool(destination.get("nested")),
        "excluded": (routing.get("evidence") or {}).get("excluded") or {},
    }
    # v2.2.7 (F-11): fixed previously unreachable dead branch after ``return`` so the opted-in
    # field-level contract is genuinely bound into ``decision_digest`` while keeping legacy digests identical.
    research = routing.get("research") or {}
    if research.get("field_level"):
        payload["research_field_level"] = {
            "state": str(research.get("state") or ""),
            "terminal": bool(research.get("terminal")),
            "reason": str(research.get("reason") or ""),
            "parent_evidence_complete": bool(
                (research.get("field_level_detail") or {}).get("parent_evidence_complete")
            ),
        }
    org = routing.get("organisation") or {}
    if str(org.get("policy") or POLICY_DEFAULT) != POLICY_DEFAULT or bool(org.get("override_applied")):
        payload["owner_taxonomy"] = {
            "policy": str(org.get("policy") or ""),
            "policy_version": str(org.get("policy_version") or ""),
            "override_applied": bool(org.get("override_applied")),
            "org_parent": str(org.get("org_parent") or ""),
            "org_subgenre": str(org.get("org_subgenre") or ""),
            "org_path": str(org.get("org_path") or ""),
            "require_exact_nested": bool(org.get("require_exact_nested")),
            "parent_folder_id": str(destination.get("parent_folder_id") or ""),
            "destination_id": str(destination.get("destination_id") or ""),
        }
    return payload


def decision_digest(routing: Mapping[str, Any]) -> str:
    """Stable digest of exactly what an approval binds to (no timestamps)."""
    blob = json.dumps(_digest_payload(routing), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def assess_route(
    track: Any,
    candidates: Sequence[Any],
    *,
    disabled_families: Optional[Iterable[str]] = None,
    cleared_families: Optional[Iterable[str]] = None,
    artist_rules: Optional[Iterable[Any]] = None,
    hdrr_policy: Optional[Dict[str, Any]] = None,
    manual: Optional[Dict[str, Any]] = None,
    manual_state: Optional[Mapping[str, Any]] = None,
    manual_require_sheet: bool = False,
    research_state: str = "complete",
    research_reason: str = "",
    field_level_eligibility: bool = False,
    provider_states: Optional[Mapping[str, Any]] = None,
    source_folder_id: str = "",
    parents: Optional[Sequence[str]] = None,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    allowlist_folder_ids: Optional[Sequence[str]] = None,
    nested_folders: Optional[Mapping[str, Mapping[str, Sequence[str]]]] = None,
    folder_mapping: Optional[Mapping[str, Any]] = None,
    parent_folder_id_map: Optional[Mapping[str, str]] = None,
    owner_taxonomy_policy: Optional[str] = None,
    vault_listing_complete: bool = True,
    nested_listing_complete: Optional[Mapping[str, bool]] = None,
    vault_folder_id: str = "",
    origin_verified_in_configured_roots: bool = False,
    ancestor_folder_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Return the layered, read-only routing decision for one track.

    ``research_state`` uses the validation stage vocabulary: only a terminal ``complete`` state may
    reach a parent route. Destination layers are only evaluated when ``vault_folders`` is supplied,
    so offline callers report ``not_checked`` rather than a fabricated folder.

    ``manual_state`` is one file's record from :mod:`musicvault.core.manual_state`; when supplied
    its durable locks are authoritative and its gate is bound into the decision digest.
    ``manual_require_sheet=True`` makes a Sheet-less (``locks_only``) snapshot ineligible for
    approval, which is how the parent-only executor refuses to act without the authority read.
    """
    version = track_version(track)
    usable, excluded = candidate_exclusions(
        track,
        candidates,
        disabled_families=disabled_families,
        cleared_families=cleared_families,
    )
    manual_gate = snapshot_gate(
        {"files": {str(getattr(track, "file_id", "") or ""): manual_state}}
        if manual_state
        else None,
        str(getattr(track, "file_id", "") or ""),
    )
    if manual_state:
        manual_gate["sheet_checked"] = bool(manual_state.get("sheet_checked"))
        manual_gate["mode"] = str(manual_state.get("mode") or manual_gate.get("mode") or "")
    effective_manual = locked_tuple_state(manual_state) if manual_state else (manual or {})
    field_data, _tempo_hint = coverage_decisions(
        track,
        usable,
        effective_manual,
        artist_rules=artist_rules,
        hdrr_policy=hdrr_policy,
    )
    genre_entry = field_data.get("genre") or {}
    subgenre_entry = field_data.get("subgenre") or {}
    fields = {
        "genre": _as_display_field("genre", genre_entry),
        "subgenre": _as_display_field("subgenre", subgenre_entry),
        "bpm": _as_display_field("bpm", field_data.get("bpm") or {}),
        "key": _as_display_field("key", field_data.get("key") or {}),
    }
    field_level_detail: Dict[str, Any] = {}
    if not usable and excluded:
        # Every stored candidate was removed by policy/version/staleness. Reporting "identity not
        # verified" here would hide the real cause, so the route names the exclusion explicitly.
        parent_ok, parent_reason = False, "parent_evidence_excluded"
    else:
        parent_ok, parent_reason = parent_route_eligibility(
            fields,
            usable,
            version,
            research_state,
            track=track,
            research_reason=research_reason,
            field_level=bool(field_level_eligibility),
            provider_states=provider_states,
        )
        if field_level_eligibility:
            from .eligibility import field_level_parent_eligibility

            field_level_detail = field_level_parent_eligibility(
                track,
                fields,
                usable,
                version,
                research_state,
                research_reason,
                provider_states=provider_states,
            )
    parent = canonical_genre(str(genre_entry.get("value") or "")) if parent_ok else ""
    families = _genre_families(genre_entry)
    confidence = str(genre_entry.get("confidence") or "").upper()
    identity_status = _identity_verification_status(track, usable)

    metadata = {
        "genre": str(genre_entry.get("value") or ""),
        "genre_confidence": confidence,
        "genre_state": str(genre_entry.get("state") or ""),
        "genre_reason": str(genre_entry.get("reason") or ""),
        "genre_families": families,
        "genre_evidence_kind": str(genre_entry.get("genre_evidence_kind") or ""),
        "subgenre": str(subgenre_entry.get("value") or ""),
        "subgenre_confidence": str(subgenre_entry.get("confidence") or "").upper(),
        "subgenre_state": str(subgenre_entry.get("state") or ""),
        "subgenre_reason": str(subgenre_entry.get("reason") or ""),
    }

    identity = {
        "status": identity_status,
        "verified": identity_status in ("isrc_supported", "duration_supported"),
        "isrc_present": bool(getattr(getattr(track, "metadata", None), "isrc", "") or ""),
    }

    parent_route = {
        "eligible": bool(parent_ok),
        "reason": parent_reason,
        "parent": parent,
        "evidence_available": bool(usable),
        "taxonomy_supported": bool(parent),
        "subgenre_review_outstanding": not bool(subgenre_entry.get("value")),
    }
    manual_ok, manual_reason = gate_allows_route(
        manual_gate, require_sheet=bool(manual_require_sheet)
    )
    manual_layer = {
        "checked": bool(manual_gate.get("checked")),
        "status": str(manual_gate.get("status") or "not_checked"),
        "reason": str(manual_gate.get("reason") or "") if not manual_ok else "",
        "detail": str(manual_gate.get("detail") or ""),
        "eligible": bool(manual_ok),
        "source": "sheet+field_decisions" if manual_gate.get("sheet_checked") else "field_decisions",
        "sheet_checked": bool(manual_gate.get("sheet_checked")),
        "snapshot": str(manual_gate.get("snapshot") or ""),
        "sheet_row": int((manual_state or {}).get("sheet_row") or 0),
        "user_genre": str((manual_state or {}).get("user_genre") or ""),
        "user_subgenre": str((manual_state or {}).get("user_subgenre") or ""),
        "locked_genre": str((manual_state or {}).get("locked_genre") or ""),
        "locked_subgenre": str((manual_state or {}).get("locked_subgenre") or ""),
    }

    # A single-source MEDIUM parent may be reviewed explicitly, but never promoted silently.
    single_source_medium = bool(parent) and confidence == "MEDIUM" and (
        independent_genre_family_count(set(families)) < 2
    )
    sub = str(subgenre_entry.get("value") or "")
    pair_ok = True
    pair_reason = ""
    if parent and sub:
        pair_ok, pair_reason = validate_effective_pair(parent, sub)
    routing: Dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "checked_utc": _utc_now_iso(),
        "file_id": str(getattr(track, "file_id", "") or ""),
        "name": str(getattr(getattr(track, "metadata", None), "title", "") or ""),
        "version": version,
        "evidence": {
            "candidates_total": len(list(candidates or [])),
            "candidates_usable": len(usable),
            "excluded": summarize_exclusions(excluded),
            "excluded_candidates": excluded,
        },
        "metadata": metadata,
        "identity": identity,
        "manual": manual_layer,
        "parent_route": parent_route,
        "research": {
            "state": str(research_state or ""),
            "reason": str(research_reason or ""),
            "terminal": str(research_state or "") == "complete",
            "field_level": bool(field_level_eligibility),
            "field_level_detail": field_level_detail,
        },
    }

    # Separate musical classification from optional opt-in owner organisation routing.
    # Original provider evidence and musical labels in ``metadata`` are never relabeled.
    norm_org_policy = normalize_owner_taxonomy_policy(owner_taxonomy_policy)
    organisation = resolve_organisation_route(
        policy=norm_org_policy,
        parent_eligible=bool(parent_ok),
        musical_parent=parent,
        musical_subgenre=str(subgenre_entry.get("value") or ""),
        raw_genre_label=str(genre_entry.get("value") or ""),
        manual_locked_genre=manual_layer.get("locked_genre") or "",
        manual_locked_subgenre=manual_layer.get("locked_subgenre") or "",
        manual_ok=bool(manual_ok),
    )
    routing["organisation"] = organisation

    # An operator-approved mapping resolves an ambiguous raw label to a canonical destination. It
    # affects only where the file would go; parent-route eligibility still uses the stored evidence.
    destination_parent = str(organisation["org_parent"]) if organisation["override_applied"] else parent
    destination_subgenre = (
        str(organisation["org_subgenre"])
        if organisation["override_applied"]
        else str(subgenre_entry.get("value") or "")
    )
    require_exact_nested = bool(organisation.get("require_exact_nested"))
    if folder_mapping and not organisation["override_applied"]:
        from .vault_folders import normalize_folder_mapping

        normalized_mapping = normalize_folder_mapping(folder_mapping)
        for candidate_key in (
            f"{parent}/{destination_subgenre}",
            parent,
            str(genre_entry.get("value") or ""),
        ):
            match = normalized_mapping.get(_folder_norm(candidate_key))
            if match:
                destination_parent = str(match.get("parent") or destination_parent)
                destination_subgenre = str(match.get("subgenre") or "")
                break
    destination = destination_layer(
        destination_parent,
        parents=parents,
        vault_folders=vault_folders,
        source_folder_id=source_folder_id,
        allowlist_folder_ids=allowlist_folder_ids,
        subgenre=destination_subgenre,
        nested_folders=nested_folders,
        parent_folder_id_map=parent_folder_id_map,
        require_exact_nested=require_exact_nested,
        vault_listing_complete=bool(vault_listing_complete),
        nested_listing_complete=nested_listing_complete,
        vault_folder_id=str(vault_folder_id or ""),
        origin_verified_in_configured_roots=bool(origin_verified_in_configured_roots),
        ancestor_folder_ids=ancestor_folder_ids,
    )
    routing["destination"] = destination

    if not parent_ok:
        approval_reason = parent_reason or "parent_route_inelegible"
        approval_eligible = False
    elif not manual_ok:
        approval_reason = manual_reason or "manual_state_unavailable"
        approval_eligible = False
    elif not pair_ok:
        approval_reason = f"incompatible_genre_subgenre_pair:{pair_reason}"
        approval_eligible = False
    else:
        approval_reason = "explicit_review_required" if single_source_medium else "ready"
        approval_eligible = True
    routing["approval"] = {
        "eligible": approval_eligible,
        "reason": approval_reason,
        "explicit_review_required": single_source_medium,
    }

    execution_ok = bool(
        approval_eligible
        and destination.get("status") == _DESTINATION_RESOLVED
        and destination.get("destination_id")
    )
    if not approval_eligible:
        execution_reason = approval_reason
    elif destination.get("status") != _DESTINATION_RESOLVED:
        execution_reason = str(destination.get("status") or "destination_unresolved")
    else:
        execution_reason = "eligible_requires_explicit_plan_approval"
    routing["execution"] = {
        "eligible": execution_ok,
        "reason": execution_reason,
        "approval_bound": True,
    }
    routing["decision_digest"] = decision_digest(routing)
    return routing


def explain_route(routing: Mapping[str, Any]) -> List[str]:
    """Short human lines for the CLI: one per layer."""
    metadata = routing.get("metadata") or {}
    identity = routing.get("identity") or {}
    parent_route = routing.get("parent_route") or {}
    destination = routing.get("destination") or {}
    manual = routing.get("manual") or {}
    approval = routing.get("approval") or {}
    execution = routing.get("execution") or {}
    evidence = routing.get("evidence") or {}
    lines = [
        f"metadata: parent={metadata.get('genre') or '-'} ({metadata.get('genre_confidence') or '?'}) "
        f"subgenre={metadata.get('subgenre') or '-'} source={','.join(metadata.get('genre_families') or []) or '-'}",
        f"identity: {identity.get('status') or 'unknown'}",
        f"manual: {manual.get('status') or 'not_checked'}"
        + (f" ({manual.get('reason')})" if manual.get("reason") else "")
        + (f" row={manual.get('sheet_row')}" if manual.get("sheet_row") else ""),
        f"parent route: {'eligible' if parent_route.get('eligible') else 'held'} "
        f"({parent_route.get('reason') or '-'})",
        f"destination: {destination.get('status') or 'not_checked'}"
        + (f" -> {destination.get('destination_id')}" if destination.get("destination_id") else ""),
        f"approval: {'eligible' if approval.get('eligible') else 'held'} ({approval.get('reason') or '-'})",
        f"execution: {'eligible' if execution.get('eligible') else 'held'} ({execution.get('reason') or '-'})",
    ]
    org = routing.get("organisation") or {}
    if org.get("override_applied"):
        lines.append(
            f"organisation: policy={org.get('policy')} ({org.get('policy_version')}) "
            f"musical={org.get('musical_parent') or '-'}/{org.get('musical_subgenre') or '-'} -> "
            f"org_path={org.get('org_path') or '-'}"
        )
    excluded = evidence.get("excluded") or {}
    if excluded.get("total"):
        reasons = ", ".join(f"{k}={v}" for k, v in (excluded.get("by_reason") or {}).items())
        lines.append(f"excluded evidence: {excluded['total']} candidate(s) ({reasons})")
    return lines
