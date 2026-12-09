"""v2.2.4 parent-genre routing effectiveness audit (read-only).

Production finding: field-level parent eligibility improved from 136 to only 139 tracks while the
completion dashboard still reported 548 tracks with a *resolved* parent genre that its routing rules
did not call routable. That gap is not one problem. It mixes five very different populations:

* a resolved genre with an unverified recording identity (a real safeguard);
* a resolved genre held only because an unrelated provider (a BPM catalogue, the acoustic analyser)
  is still pending (not a parent-genre authority -- no safeguard);
* a resolved genre held by the legacy ``research_not_terminal`` gate after the parent was already
  established (not a safeguard);
* a disputed genre caused by one release entry listing several styles (artificial cross-parent
  conflict; needs one decision, never an automatic pick);
* a resolved genre blocked only because the destination folder does not exist yet (an operational
  gap, not evidence).

This module separates them by exact file ID, states whether each block is legitimate, and produces an
opt-in approval plan for the cases that are safe. It never lowers a confidence threshold, never
removes recording-identity protection, never requires a subgenre, and never moves or creates anything.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .eligibility import GENRE_AUTHORITY_FAMILIES, field_level_parent_eligibility, provider_activity
from .library_scope import normalize_scope
from .progress import DisplayField, STATE_CONFLICT, STATE_PROVISIONAL, STATE_RETAINED
from .validation import plan_validation

AUDIT_VERSION = "v2.2.4"

# One category per in-scope track, so the report always balances.
CAT_READY_MOVE = "ready_move"
CAT_AWAITING_FOLDER = "awaiting_folder_creation"
CAT_ALREADY_PLACED = "already_correctly_placed"
CAT_NEEDS_FOLDER_MAP = "destination_not_checked"
CAT_MANUAL_LOCK = "manual_lock"
CAT_CONTENT_STALE = "content_stale"
CAT_FILENAME_IDENTITY_ONLY = "filename_identity_only"
CAT_UNRESOLVED_IDENTITY = "unresolved_identity"
CAT_DISPUTED_PARENT = "parent_genre_disputed"
CAT_BROAD_RELEASE_TAG = "broad_release_tag_conflict"
CAT_SPECIALIST_GENRE = "specialist_genre_evidence"
CAT_EXCLUDED_EVIDENCE = "parent_evidence_excluded"
CAT_LOW_CONFIDENCE_PARENT = "parent_genre_low_confidence"
CAT_UNSUPPORTED_PARENT = "parent_genre_not_supported"
CAT_PENDING_PARENT_PROVIDER = "pending_parent_provider"
CAT_UNRELATED_PENDING_PROVIDER = "unrelated_pending_provider"
CAT_UNRESOLVED_PARENT = "parent_genre_unresolved"
CAT_STALE_RESEARCH_GATE = "stale_research_gate"
CAT_OTHER_HOLD = "other_hold"

CATEGORIES: Tuple[str, ...] = (
    CAT_READY_MOVE,
    CAT_AWAITING_FOLDER,
    CAT_ALREADY_PLACED,
    CAT_NEEDS_FOLDER_MAP,
    CAT_MANUAL_LOCK,
    CAT_CONTENT_STALE,
    CAT_FILENAME_IDENTITY_ONLY,
    CAT_UNRESOLVED_IDENTITY,
    CAT_DISPUTED_PARENT,
    CAT_BROAD_RELEASE_TAG,
    CAT_SPECIALIST_GENRE,
    CAT_EXCLUDED_EVIDENCE,
    CAT_LOW_CONFIDENCE_PARENT,
    CAT_UNSUPPORTED_PARENT,
    CAT_PENDING_PARENT_PROVIDER,
    CAT_UNRELATED_PENDING_PROVIDER,
    CAT_UNRESOLVED_PARENT,
    CAT_STALE_RESEARCH_GATE,
    CAT_OTHER_HOLD,
)

# Is the block a deliberate safeguard, or a limitation to remove? This is the operator-facing
# distinction the brief asks for, and it is never inferred from the category name alone.
_LEGITIMATE: Dict[str, bool] = {
    CAT_READY_MOVE: True,
    CAT_AWAITING_FOLDER: True,
    CAT_ALREADY_PLACED: True,
    CAT_NEEDS_FOLDER_MAP: True,
    CAT_MANUAL_LOCK: True,
    CAT_CONTENT_STALE: True,
    CAT_FILENAME_IDENTITY_ONLY: True,
    CAT_UNRESOLVED_IDENTITY: True,
    CAT_DISPUTED_PARENT: True,
    CAT_BROAD_RELEASE_TAG: True,
    CAT_SPECIALIST_GENRE: True,
    CAT_EXCLUDED_EVIDENCE: True,
    CAT_LOW_CONFIDENCE_PARENT: True,
    CAT_UNSUPPORTED_PARENT: True,
    CAT_PENDING_PARENT_PROVIDER: True,
    CAT_UNRELATED_PENDING_PROVIDER: False,
    CAT_UNRESOLVED_PARENT: True,
    CAT_STALE_RESEARCH_GATE: False,
    CAT_OTHER_HOLD: True,
}

# Categories that describe an outstanding, legitimate safeguard. They are never auto-routed by the
# safe plan; the operator must resolve the evidence first.
_HELD_CATEGORIES = frozenset(
    {
        CAT_MANUAL_LOCK,
        CAT_CONTENT_STALE,
        CAT_FILENAME_IDENTITY_ONLY,
        CAT_UNRESOLVED_IDENTITY,
        CAT_DISPUTED_PARENT,
        CAT_BROAD_RELEASE_TAG,
        CAT_SPECIALIST_GENRE,
        CAT_EXCLUDED_EVIDENCE,
        CAT_LOW_CONFIDENCE_PARENT,
        CAT_UNSUPPORTED_PARENT,
        CAT_PENDING_PARENT_PROVIDER,
        CAT_UNRESOLVED_PARENT,
        CAT_OTHER_HOLD,
    }
)

_ACCEPTED_LEVELS = frozenset({"HIGH", "MEDIUM"})
_FILENAME_ORIGINS = frozenset({"filename", "filename_parsed", "filename_only"})

SAFE_ROUTE_PLAN_VERSION = "v2.2.4_parent_route_safe"


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _chunks(values: Sequence[str], size: int = 400) -> Iterable[List[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _display_fields(record: Mapping[str, Any]) -> Dict[str, DisplayField]:
    out: Dict[str, DisplayField] = {}
    for name, entry in (record.get("fields") or {}).items():
        item = entry if isinstance(entry, Mapping) else {}
        out[str(name)] = DisplayField(
            field=str(name),
            value=str(item.get("value") or ""),
            confidence=str(item.get("confidence") or ""),
            state=str(item.get("state") or ""),
            reason=str(item.get("reason") or ""),
            hint=str(item.get("hint") or ""),
        )
    for name in ("genre", "subgenre", "bpm", "key"):
        out.setdefault(name, DisplayField(field=name, value=""))
    return out


def _manual_genre_locks(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, str]]:
    """Durable user decisions that own the genre field, keyed by exact file ID."""
    out: Dict[str, Dict[str, str]] = {}
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return out
    with db._get_connection() as conn:
        for chunk in _chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            try:
                for row in conn.execute(
                    "SELECT file_id, value, state FROM field_decisions "
                    f"WHERE field_name = 'genre' AND state IN ('USER_LOCKED','MANUAL_OVERRIDE') "
                    f"AND file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    out.setdefault(str(row["file_id"]), {})["decision"] = str(row["value"] or "")
                for row in conn.execute(
                    "SELECT file_id, value, source FROM manual_field_locks "
                    f"WHERE field_name = 'genre' AND file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    out.setdefault(str(row["file_id"]), {})["lock"] = str(row["value"] or "")
            except Exception:  # noqa: BLE001 - a missing optional table is not an audit failure
                continue
    return out


def _candidate_families(candidates: Sequence[Any]) -> List[str]:
    from ..providers.base import canonical_provider_family

    return sorted(
        {
            canonical_provider_family(getattr(c, "source_family", "") or getattr(c, "provider", ""))
            for c in candidates or []
        }
        - {""}
    )


def _folder_key(name: str) -> str:
    from .organizer import _vault_parent_folder_key

    return _vault_parent_folder_key(name)


def _folder_ids_for(parent: str, vault_folders: Optional[Mapping[str, Sequence[str]]]) -> List[str]:
    if not parent or vault_folders is None:
        return []
    key = _folder_key(parent)
    ids: List[str] = []
    for name, folder_ids in vault_folders.items():
        if _folder_key(str(name)) == key:
            ids.extend(str(item) for item in folder_ids or [] if str(item))
    return sorted(set(ids))


def _destination(
    parent: str,
    current_parent_id: str,
    vault_folders: Optional[Mapping[str, Sequence[str]]],
) -> Dict[str, Any]:
    if vault_folders is None:
        return {
            "checked": False,
            "status": "not_checked",
            "folder_ids": [],
            "destination_id": "",
            "current_parent_id": str(current_parent_id or ""),
        }
    folder_ids = _folder_ids_for(parent, vault_folders)
    if not parent:
        status, destination, reason = "unresolved_parent", "", "no canonical parent genre"
    elif not folder_ids:
        status, destination, reason = (
            "held_missing_destination",
            "",
            f"no existing Vault folder for {parent!r}",
        )
    elif len(folder_ids) > 1:
        status, destination, reason = (
            "held_ambiguous_destination",
            "",
            f"{len(folder_ids)} Vault folders match {parent!r}",
        )
    elif str(current_parent_id or "") == folder_ids[0]:
        status, destination, reason = "already_in_destination", folder_ids[0], ""
    else:
        status, destination, reason = "resolved_existing_vault_folder", folder_ids[0], ""
    return {
        "checked": True,
        "status": status,
        "folder_ids": folder_ids,
        "destination_id": destination,
        "current_parent_id": str(current_parent_id or ""),
        "reason": reason,
    }


def _parent_resolved(genre: DisplayField) -> bool:
    if not genre.value or not genre.confidence:
        return False
    if genre.state in (STATE_CONFLICT, STATE_PROVISIONAL, STATE_RETAINED):
        return False
    return genre.confidence.upper() in _ACCEPTED_LEVELS


def _genre_conflict(record: Mapping[str, Any]) -> Dict[str, Any]:
    resolution = record.get("genre_resolution") or {}
    parents = resolution.get("parents") or {}
    families = sorted({str(f) for fams in parents.values() for f in (fams or [])})
    single_source = len(families) == 1 and len(parents) > 1
    return {
        "state": str(resolution.get("state") or ""),
        "parents": sorted(str(name) for name in parents),
        "families": families,
        "single_source_multi_parent": bool(single_source),
        "reason": str(resolution.get("reason") or ""),
    }


def _classify(
    record: Mapping[str, Any],
    *,
    track: Any,
    candidates: Sequence[Any],
    fields: Dict[str, DisplayField],
    manual: Mapping[str, str],
    vault_folders: Optional[Mapping[str, Sequence[str]]],
    stale_only: bool = False,
) -> Dict[str, Any]:
    file_id = str(record.get("file_id") or "")
    genre = fields["genre"]
    parent = str(genre.value or "")
    resolved = _parent_resolved(genre)
    level = str(genre.confidence or "").upper()
    identity = record.get("identity") or {}
    detail = field_level_parent_eligibility(
        track,
        fields,
        candidates,
        str(record.get("version") or ""),
        str((record.get("stages") or {}).get("research", {}).get("state") or ""),
        str((record.get("stages") or {}).get("research", {}).get("reason") or ""),
    )
    activity = detail.get("provider_activity") or provider_activity(track)
    conflict = _genre_conflict(record)
    families = _candidate_families(candidates)
    destination = _destination(parent, str(record.get("current_parent_id") or ""), vault_folders)
    origin = str(identity.get("identity_origin") or "").lower()
    identity_confidence = str(identity.get("identity_confidence") or "").lower()
    filename_only = bool(
        not detail.get("identity_verified")
        and (
            origin in _FILENAME_ORIGINS
            or identity_confidence in _FILENAME_ORIGINS
            or not (identity.get("has_identity") or False)
        )
    )
    specialist = bool("hdrr" in families or record.get("hdrr_lookup"))
    locked_value = str((manual or {}).get("decision") or (manual or {}).get("lock") or "").strip()
    manual_lock = bool(locked_value) and (not parent or locked_value.casefold() != parent.casefold())
    legacy_routable = bool(record.get("parent_route_eligible"))
    legacy_reason = str(record.get("parent_route_reason") or "")
    field_level_eligible = bool(detail.get("eligible"))
    attribution = str(detail.get("attribution") or "")
    content_stale = bool(getattr(track, "content_stale", False) or getattr(track, "quarantined", False))
    excluded_evidence = bool(
        stale_only
        or legacy_reason == "parent_evidence_excluded"
        or attribution == CAT_EXCLUDED_EVIDENCE
    )

    category = ""
    detect_only = False
    # 1. Integrity and identity first: these are the hardest safeguards.
    if content_stale:
        category = CAT_CONTENT_STALE
    elif manual_lock:
        category = CAT_MANUAL_LOCK
    elif excluded_evidence and not resolved:
        # Explicit policy/version exclusion is the cause, not "no identity": reporting identity here
        # would hide a recoverable evidence-policy case behind an irreversible-sounding label.
        category = CAT_EXCLUDED_EVIDENCE
    elif not detail.get("identity_verified"):
        category = CAT_FILENAME_IDENTITY_ONLY if filename_only else CAT_UNRESOLVED_IDENTITY
    # 2. Genuine parent-genre uncertainty.
    elif conflict["state"] == "parent_conflict":
        category = CAT_BROAD_RELEASE_TAG if conflict["single_source_multi_parent"] else CAT_DISPUTED_PARENT
    elif resolved and attribution in (CAT_DISPUTED_PARENT, CAT_BROAD_RELEASE_TAG, "parent_genre_disputed"):
        category = CAT_BROAD_RELEASE_TAG if conflict["single_source_multi_parent"] else CAT_DISPUTED_PARENT
    elif not resolved and specialist and not conflict["parents"]:
        # Specialist artist-level hints are not a recording-level parent: they stay a suggestion.
        category = CAT_SPECIALIST_GENRE
    elif not resolved and attribution == CAT_EXCLUDED_EVIDENCE:
        category = CAT_EXCLUDED_EVIDENCE
    elif not resolved and activity.get("pending_parent"):
        category = CAT_PENDING_PARENT_PROVIDER
    elif not resolved and attribution == CAT_LOW_CONFIDENCE_PARENT:
        category = CAT_LOW_CONFIDENCE_PARENT
    elif not resolved and attribution == CAT_UNSUPPORTED_PARENT:
        category = CAT_UNSUPPORTED_PARENT
    elif not resolved:
        category = CAT_UNRESOLVED_PARENT
    # 3. Resolved, identity verified, no genre uncertainty: placement decides.
    elif destination["checked"] and destination["status"] == "already_in_destination":
        category = CAT_ALREADY_PLACED
    elif activity.get("pending_parent") and not field_level_eligible:
        category = CAT_PENDING_PARENT_PROVIDER
    elif activity.get("pending_unrelated"):
        # Unrelated providers cannot change the parent genre: the block is not a safeguard.
        category = CAT_UNRELATED_PENDING_PROVIDER
    elif not legacy_routable and not field_level_eligible and attribution in (
        "research_not_started",
        "stale_research_state",
    ):
        category = CAT_STALE_RESEARCH_GATE
    elif not legacy_routable and legacy_reason == "research_not_terminal":
        category = CAT_STALE_RESEARCH_GATE
    elif not destination["checked"]:
        category = CAT_NEEDS_FOLDER_MAP
    elif destination["status"] == "held_missing_destination":
        category = CAT_AWAITING_FOLDER
    elif destination["status"] == "held_ambiguous_destination":
        category = CAT_OTHER_HOLD
    elif destination["status"] == "resolved_existing_vault_folder":
        category = CAT_READY_MOVE
    else:
        category = CAT_OTHER_HOLD

    safe = category in (
        CAT_READY_MOVE,
        CAT_AWAITING_FOLDER,
        CAT_UNRELATED_PENDING_PROVIDER,
        CAT_STALE_RESEARCH_GATE,
    )
    if not resolved:
        safe = False
    if level not in _ACCEPTED_LEVELS:
        safe = False
    if category == CAT_ALREADY_PLACED:
        safe = False  # nothing to approve

    return {
        "file_id": file_id,
        "name": str(record.get("name") or ""),
        "version": str(record.get("version") or ""),
        "location": str(record.get("location") or ""),
        "scope_state": str(record.get("scope_state") or ""),
        "category": category,
        "legitimate_block": bool(_LEGITIMATE.get(category, True)),
        "safe_route": bool(safe),
        "detection_only": bool(detect_only),
        "parent": parent,
        "parent_level": level,
        "parent_state": str(genre.state or ""),
        "parent_resolved": bool(resolved),
        "parent_reason": str(genre.reason or ""),
        "parent_conflict": conflict,
        "identity_verified": bool(detail.get("identity_verified")),
        "identity_origin": origin,
        "identity_confidence": identity_confidence,
        "recording_identity_confidence": str(record.get("recording_identity_confidence") or ""),
        "legacy_routable": legacy_routable,
        "legacy_reason": legacy_reason,
        "field_level_eligible": field_level_eligible,
        "field_level_reason": str(detail.get("reason") or ""),
        "field_level_attribution": attribution,
        "provider_activity": {
            "pending_parent": list(activity.get("pending_parent") or []),
            "pending_unrelated": list(activity.get("pending_unrelated") or []),
            "blocked_parent": list(activity.get("blocked_parent") or []),
            "blocked_unrelated": list(activity.get("blocked_unrelated") or []),
        },
        "genre_authority_families": sorted(GENRE_AUTHORITY_FAMILIES),
        "candidate_families": families,
        "specialist_evidence": specialist,
        "manual_lock": {"locked": bool(locked_value), "value": locked_value},
        "destination": destination,
    }


def audit_parent_routing(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    validation_plan: Optional[Mapping[str, Any]] = None,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Classify every in-scope track by exact file ID. Zero writes, zero network calls."""
    canonical_scope = normalize_scope(scope, default="all")
    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    if file_ids:
        active_map = db.get_candidates_map([str(fid) for fid in file_ids])
        all_map = db.get_candidates_map([str(fid) for fid in file_ids], include_stale=True)
    else:
        active_map = db.get_candidates_map()
        all_map = db.get_candidates_map(include_stale=True)
    candidates_map = active_map
    plan = (
        dict(validation_plan)
        if validation_plan is not None
        else plan_validation(
            db,
            config,
            scope=canonical_scope,
            candidates_map=candidates_map,
            file_ids=file_ids,
        )
    )
    records = list(plan.get("records") or [])
    manual_locks = _manual_genre_locks(db, [str(r.get("file_id") or "") for r in records])

    items: List[Dict[str, Any]] = []
    for record in records:
        file_id = str(record.get("file_id") or "")
        active = candidates_map.get(file_id, [])
        stored = all_map.get(file_id, [])
        items.append(
            _classify(
                record,
                track=tracks.get(file_id),
                candidates=active,
                fields=_display_fields(record),
                manual=manual_locks.get(file_id, {}),
                vault_folders=vault_folders,
                # Every stored candidate was excluded by staleness: the cause of the blank parent
                # is the evidence policy, not a missing recording identity.
                stale_only=bool(stored) and not active,
            )
        )

    categories: Counter = Counter(item["category"] for item in items)
    # The reconciliation is only trustworthy if every track has exactly one category.
    uncategorised = len(items) - sum(categories.values())
    if uncategorised:
        raise RuntimeError(
            f"parent routing audit did not categorise {uncategorised} of {len(items)} track(s)"
        )

    resolved = [item for item in items if item["parent_resolved"]]
    routable = [item for item in items if item["field_level_eligible"]]
    legacy_routable = [item for item in items if item["legacy_routable"]]
    blocked_resolved = [
        item for item in resolved if not (item["field_level_eligible"] or item["legacy_routable"])
    ]
    location_counts: Counter = Counter(item["location"] for item in items)
    legitimacy = {
        name: {"legitimate": _LEGITIMATE.get(name, True), "count": count}
        for name, count in sorted(categories.items())
    }
    return {
        "version": AUDIT_VERSION,
        "mode": "parent_routing_effectiveness",
        "scope": canonical_scope,
        "generated_utc": _utc_iso(now_utc),
        "read_only": True,
        "writes": 0,
        "network_requests": 0,
        "tracks": len(items),
        "vault_root": str(getattr(config, "vault_folder_id", "") or ""),
        "source_root": str(getattr(config, "source_folder_id", "") or ""),
        "records_in_scope": int(plan.get("records_in_scope") or len(items)),
        "totals": {
            "resolved_parent": len(resolved),
            "field_level_routable": len(routable),
            "legacy_routable": len(legacy_routable),
            "resolved_but_not_routable": len(blocked_resolved),
            "already_placed": categories.get(CAT_ALREADY_PLACED, 0),
            "ready_move": categories.get(CAT_READY_MOVE, 0),
            "awaiting_folder_creation": categories.get(CAT_AWAITING_FOLDER, 0),
            "destination_not_checked": categories.get(CAT_NEEDS_FOLDER_MAP, 0),
            "safe_route_available": sum(1 for item in items if item["safe_route"]),
            "illegitimate_blocks": sum(
                count for name, count in categories.items() if not _LEGITIMATE.get(name, True)
            ),
        },
        "location": {name: int(location_counts.get(name, 0)) for name in sorted(location_counts)},
        "categories": {name: int(categories.get(name, 0)) for name in CATEGORIES},
        "category_legitimacy": legitimacy,
        "reconciliation": {
            "tracks": len(items),
            "categorised": int(sum(categories.values())),
            "balanced": int(sum(categories.values())) == len(items),
            "held_categories": sum(categories.get(name, 0) for name in _HELD_CATEGORIES),
        },
        "folder_map_supplied": vault_folders is not None,
        "items": items,
    }


def reconcile_blocked_resolved(audit: Mapping[str, Any]) -> Dict[str, Any]:
    """Explain, by exact file ID, why a resolved parent genre is not routable.

    The result separates legitimate safeguards from engine limitations. ``unrelated_provider_activity``
    is the population the brief calls out: providers that cannot supply a parent genre were allowed
    to hold a parent decision. It is proved here with the exact families and file IDs, and the safe
    plan routes those files without weakening any threshold or identity rule.
    """
    items = [item for item in (audit.get("items") or []) if item.get("parent_resolved")]
    # "Blocked" is the dashboard's own view: the legacy gate did not call the route routable. A track
    # that the field-level contract would route is exactly the discrepancy this report explains.
    blocked = [item for item in items if not item.get("legacy_routable")]
    causes: Dict[str, Dict[str, Any]] = {}
    for item in blocked:
        name = str(item.get("category") or CAT_OTHER_HOLD)
        entry = causes.setdefault(
            name,
            {
                "category": name,
                "count": 0,
                "legitimate": bool(_LEGITIMATE.get(name, True)),
                "file_ids": [],
                "detail": "",
            },
        )
        entry["count"] += 1
        if len(entry["file_ids"]) < 20:
            entry["file_ids"].append(str(item.get("file_id") or ""))
    for name, entry in causes.items():
        if name == CAT_UNRELATED_PENDING_PROVIDER:
            entry["detail"] = (
                "providers that cannot change the parent genre are pending; the parent decision is "
                "already supported by recording evidence"
            )
        elif name == CAT_STALE_RESEARCH_GATE:
            entry["detail"] = (
                "the legacy research gate withheld the route after the parent was established; "
                "field-level eligibility does not need that gate"
            )
        elif name == CAT_BROAD_RELEASE_TAG:
            entry["detail"] = (
                "one release entry lists several styles; choosing one would be arbitrary, so the "
                "route waits for a single parent decision"
            )
        elif name == CAT_AWAITING_FOLDER:
            entry["detail"] = "the destination folder does not exist yet"
        elif name == CAT_PENDING_PARENT_PROVIDER:
            entry["detail"] = "a genre authority is still pending and could change the parent"

    unrelated = causes.get(CAT_UNRELATED_PENDING_PROVIDER, {})
    unrelated_items = [item for item in blocked if item.get("category") == CAT_UNRELATED_PENDING_PROVIDER]
    families: Counter = Counter()
    for item in unrelated_items:
        for family in (item.get("provider_activity") or {}).get("pending_unrelated") or []:
            families[str(family)] += 1
    # A broad release-tag conflict leaves the parent blank, so it is reported from the full audit,
    # not only from the resolved population.
    broad = [
        item
        for item in (audit.get("items") or [])
        if item.get("category") == CAT_BROAD_RELEASE_TAG
    ]
    recoverable = [item for item in blocked if item.get("safe_route")]
    irreducible = [item for item in blocked if not item.get("safe_route")]
    hidden_by_legacy = [
        item for item in blocked if item.get("field_level_eligible")
    ]
    return {
        "version": AUDIT_VERSION,
        "resolved_parent": len(items),
        "legacy_routable": len(items) - len(blocked),
        "field_level_routable": len(
            [item for item in items if item.get("field_level_eligible")]
        ),
        "blocked": len(blocked),
        "hidden_by_legacy_gate": len(hidden_by_legacy),
        "hidden_by_legacy_file_ids": [
            str(item.get("file_id") or "") for item in hidden_by_legacy[:50]
        ],
        "causes": {name: causes[name] for name in sorted(causes)},
        "unrelated_provider_activity": {
            "count": int(unrelated.get("count") or 0),
            "legitimate": False,
            "file_ids": list(unrelated.get("file_ids") or [])[:20],
            "families": dict(sorted(families.items())),
            "families_are_genre_authorities": sorted(
                family for family in families if family in GENRE_AUTHORITY_FAMILIES
            ),
            "routable_in_safe_plan": len(
                [item for item in unrelated_items if item.get("safe_route")]
            ),
        },
        "broad_release_tag_conflicts": {
            "count": len(broad),
            "artificial_single_source": len(
                [item for item in broad if (item.get("parent_conflict") or {}).get("single_source_multi_parent")]
            ),
            "file_ids": [str(item.get("file_id") or "") for item in broad[:20]],
            "auto_routed": 0,
        },
        "recoverable_count": len(recoverable),
        "irreducible_count": len(irreducible),
        "recoverable_file_ids": [str(item.get("file_id") or "") for item in recoverable[:50]],
        "irreducible_causes": sorted(
            {str(item.get("category") or "") for item in irreducible}
        ),
    }


def plan_safe_parent_routes(
    audit: Mapping[str, Any],
    *,
    approve_levels: Sequence[str] = ("HIGH", "MEDIUM"),
    require_identity: bool = True,
    require_existing_folder: bool = False,
    max_items: int = 0,
) -> Dict[str, Any]:
    """Opt-in approval plan for resolved, identity-safe parent routes.

    The plan never lowers a confidence threshold, never routes an unverified identity when
    ``require_identity`` is true, and never requires a subgenre. A missing parent folder becomes an
    explicit folder-creation proposal; nothing is created at plan time.
    """
    levels = {str(level).upper() for level in approve_levels}
    items: List[Dict[str, Any]] = []
    folders: Dict[str, Dict[str, Any]] = {}
    skipped: Counter = Counter()

    for item in audit.get("items") or []:
        file_id = str(item.get("file_id") or "")
        if not item.get("parent_resolved"):
            skipped["parent_not_resolved"] += 1
            continue
        if not item.get("safe_route"):
            skipped[str(item.get("category") or "held")] += 1
            continue
        destination_info = item.get("destination") or {}
        if audit.get("folder_map_supplied") is False and not destination_info.get("checked"):
            # Without a live Vault folder map nothing is guessed: the route waits for the read.
            skipped["destination_folder_map_not_supplied"] += 1
            continue
        if str(item.get("parent_level") or "").upper() not in levels:
            skipped["confidence_outside_approval_levels"] += 1
            continue
        if require_identity and not item.get("identity_verified"):
            skipped["recording_identity_not_verified"] += 1
            continue
        lock_value = str((item.get("manual_lock") or {}).get("value") or "").strip()
        if lock_value and lock_value.casefold() != str(item.get("parent") or "").casefold():
            # A protected cell that disagrees with the resolved parent owns the decision.
            skipped["manual_lock"] += 1
            continue
        if (item.get("parent_conflict") or {}).get("state") == "parent_conflict":
            skipped["parent_genre_disputed"] += 1
            continue
        destination = item.get("destination") or {}
        destination_id = str(destination.get("destination_id") or "")
        if require_existing_folder and not destination_id:
            skipped["destination_folder_missing"] += 1
            continue
        folder_name = str(item.get("parent") or "")
        if not destination_id and folder_name:
            folders.setdefault(
                folder_name,
                {
                    "folder_name": folder_name,
                    "parent_folder_id": str(audit.get("vault_root") or ""),
                    "requires_explicit_approval": True,
                    "created": False,
                },
            )
        location = str(item.get("location") or "")
        route_kind = "source_to_vault" if location == "source_only" else "vault_correction"
        items.append(
            {
                "file_id": file_id,
                "name": str(item.get("name") or ""),
                "parent": folder_name,
                "accepted_parent": folder_name,
                "parent_genre": folder_name,
                "level": str(item.get("parent_level") or ""),
                "route_kind": route_kind,
                "origin_root": "source" if location == "source_only" else "destination",
                "current_parent_id": str((item.get("destination") or {}).get("current_parent_id") or ""),
                "destination_id": destination_id,
                "requires_folder_creation": not bool(destination_id),
                "reason": str(item.get("category") or ""),
                "evidence": {
                    "identity_verified": bool(item.get("identity_verified")),
                    "legacy_reason": str(item.get("legacy_reason") or ""),
                    "field_level_reason": str(item.get("field_level_reason") or ""),
                    "candidate_families": list(item.get("candidate_families") or []),
                },
            }
        )

    items.sort(key=lambda entry: entry["file_id"])
    if int(max_items or 0) > 0:
        items = items[: int(max_items)]
    folder_list = [folders[name] for name in sorted(folders)]
    policy = {
        "approve_levels": sorted(levels),
        "require_identity": bool(require_identity),
        "require_existing_folder": bool(require_existing_folder),
        "require_resolved_parent": True,
        "subgenre_required": False,
        "thresholds_lowered": False,
        "identity_protection_removed": False,
        "license_restrictions_bypassed": False,
        "folder_creation_at_plan_time": False,
    }
    digest_payload = {
        "version": SAFE_ROUTE_PLAN_VERSION,
        "policy": policy,
        "items": [
            {
                key: entry[key]
                for key in (
                    "file_id",
                    "parent",
                    "level",
                    "route_kind",
                    "destination_id",
                    "requires_folder_creation",
                    "origin_root",
                )
            }
            for entry in items
        ],
        "folders_to_create": [entry["folder_name"] for entry in folder_list],
    }
    return {
        "version": SAFE_ROUTE_PLAN_VERSION,
        "plan_mode": "parent_route_safe",
        "read_only": True,
        "writes": 0,
        "drive_moves": 0,
        "approval": {
            "required": True,
            "explicit": True,
            "digest": f"sha256:{_digest(digest_payload)}",
            "note": "this plan performs nothing; approval is bound to plan_sha256",
        },
        "policy": policy,
        "summary": {
            "items": len(items),
            "folders_to_create": len(folder_list),
            "source_to_vault": sum(1 for entry in items if entry["route_kind"] == "source_to_vault"),
            "vault_corrections": sum(
                1 for entry in items if entry["route_kind"] == "vault_correction"
            ),
            "awaiting_folder_creation": sum(
                1 for entry in items if entry["requires_folder_creation"]
            ),
            "skipped": dict(sorted(skipped.items())),
        },
        "items": items,
        "folders_to_create": folder_list,
        "plan_sha256": _digest(digest_payload),
    }


def parent_routing_audit_lines(report: Mapping[str, Any], limit: int = 8) -> List[str]:
    """Short operator lines for the CLI."""
    totals = report.get("totals") or {}
    lines = [
        f"Parent routing: {totals.get('resolved_parent', 0)} resolved, "
        f"{totals.get('field_level_routable', 0)} routable, "
        f"{totals.get('resolved_but_not_routable', 0)} resolved but not routable",
        f"Placement: {totals.get('ready_move', 0)} ready, "
        f"{totals.get('awaiting_folder_creation', 0)} awaiting folder, "
        f"{totals.get('already_placed', 0)} already placed, "
        f"{totals.get('destination_not_checked', 0)} folder map not checked",
        f"Not a safeguard: {totals.get('illegitimate_blocks', 0)} track(s) held by unrelated "
        "provider activity or the stale research gate",
    ]
    for name, entry in list((report.get("category_legitimacy") or {}).items())[:limit]:
        if not entry.get("count"):
            continue
        kind = "legitimate" if entry.get("legitimate") else "limitation"
        lines.append(f"  {name}: {entry['count']} ({kind})")
    return lines
