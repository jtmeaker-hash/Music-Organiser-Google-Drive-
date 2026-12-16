"""One unified metadata authority contract (v2.2.5, Workstream E).

Production finding (v2.2.4): the resolver, the completion dashboard, the parent routing audit, the
Master Sheet planner and the parent movement planner each decided eligibility in their own way. The
parent audit and the completion dashboard disagreed on the same 304 tracks, 359 resolved parent
genres stayed blocked, and 322 of those were waiting on MusicBrainz research that could not change
the parent genre. Meanwhile a missing key blocked a parent route, and a missing genre blocked a
BPM write.

This module is the single contract every consumer reads. It separates nine facts that used to be
collapsed into one "complete" flag:

    evidence_collected -> candidate_available -> resolved_value -> durable_decision
    -> sheet_value -> sheet_update_eligible -> parent_routing_eligible
    -> live_placement_verified -> movement_completed

Rules:

1. Every field is resolved independently. BPM, key, genre and subgenre never gate each other.
2. Pending research never vetoes a sufficiently supported field decision. Only a *genre-authority*
   provider that could still change the parent genre holds a parent route.
3. A missing acoustic row is not a veto. Only a genuine recording conflict, stale file identity,
   quarantine or an unreadable manual authority holds a field.
4. A failed authority read fails closed: it is never read as "no locks and no conflicts".
5. Provenance is classified, not assumed. An acoustic key is never reported as catalogue evidence.

The module is pure: it takes already-loaded records and returns decisions. It reads no database and
writes nothing.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .acoustic_retirement import (
    HOLD_ACOUSTIC_MIXED,
    HOLD_ACOUSTIC_RETIRED,
    HOLD_UNKNOWN_PROVENANCE,
    STATUS_INDEPENDENT,
    STATUS_MANUAL,
    STATUS_MIXED_RETIRED,
    STATUS_RETIRED_ACOUSTIC,
    STATUS_UNKNOWN,
    classify_provenance,
)
from .field_contract import (
    MANUAL_STATES,
    PROVENANCE_ACOUSTIC,
    PROVENANCE_CATALOGUE,
    PROVENANCE_MIXED,
    PROVENANCE_NONE,
    provenance_class,
    provenance_classes,
    values_agree,
)

AUTHORITY_CONTRACT_VERSION = "v2.2.10_authority_contract"

# Trust vocabulary for the canonical per-field decision API. Existing Sheet cells and folder
# agreement never establish trust on their own.
TRUST_MANUAL_OWNER_LOCK = "manual_owner_lock"
TRUST_INDEPENDENT = "independently_supported_recording_evidence"
TRUST_PROVISIONAL = "provisional_suggestion"
TRUST_LEGACY_UNVERIFIED = "legacy_populated_unverified_value"
TRUST_CONFLICT = "conflict"
TRUST_RETIRED = "retired_evidence"
TRUST_UNKNOWN = "unknown"

TRUST_STATUSES: tuple = (
    TRUST_MANUAL_OWNER_LOCK,
    TRUST_INDEPENDENT,
    TRUST_PROVISIONAL,
    TRUST_LEGACY_UNVERIFIED,
    TRUST_CONFLICT,
    TRUST_RETIRED,
    TRUST_UNKNOWN,
)

FIELDS: tuple = ("bpm", "key", "genre", "subgenre")
CORE_FIELDS: tuple = ("bpm", "key", "genre")

# Hold reasons. One primary reason per field, so a report never double counts.
HOLD_NONE = ""
HOLD_MANUAL_LOCK = "manual_lock"
HOLD_CONFLICT = "genuine_recording_conflict"
HOLD_IDENTITY = "stale_or_unverified_identity"
HOLD_QUARANTINE = "quarantined_content"
HOLD_AUTHORITY_UNREADABLE = "manual_authority_unreadable"
HOLD_NO_VALUE = "no_resolved_value"
HOLD_PROVIDER_RESTRICTED = "provider_restricted"
HOLD_PROVIDER_DISABLED = "provider_disabled_by_policy"
HOLD_PROVIDER_TERMS = "provider_terms_not_cleared"
HOLD_STALE_ACOUSTIC = "stale_acoustic_evidence"
HOLD_TEMPO_CONFLICT = "tempo_conflict"
HOLD_KEY_RECOVERY_CONFLICT = "key_recovery_conflict"
HOLD_ALREADY_PERSISTED = "already_persisted"
HOLD_ACOUSTIC_RETIRED = HOLD_ACOUSTIC_RETIRED
HOLD_ACOUSTIC_MIXED = HOLD_ACOUSTIC_MIXED
HOLD_UNKNOWN_PROVENANCE = HOLD_UNKNOWN_PROVENANCE

HOLD_REASONS: tuple = (
    HOLD_MANUAL_LOCK,
    HOLD_CONFLICT,
    HOLD_IDENTITY,
    HOLD_QUARANTINE,
    HOLD_AUTHORITY_UNREADABLE,
    HOLD_NO_VALUE,
    HOLD_PROVIDER_RESTRICTED,
    HOLD_PROVIDER_DISABLED,
    HOLD_PROVIDER_TERMS,
    HOLD_STALE_ACOUSTIC,
    HOLD_TEMPO_CONFLICT,
    HOLD_KEY_RECOVERY_CONFLICT,
    HOLD_ALREADY_PERSISTED,
    HOLD_ACOUSTIC_RETIRED,
    HOLD_ACOUSTIC_MIXED,
    HOLD_UNKNOWN_PROVENANCE,
)

# Placement facts, reported separately from metadata facts.
PLACEMENT_UNKNOWN = "unknown"
PLACEMENT_CORRECT = "correctly_placed"
PLACEMENT_INCORRECT = "incorrectly_placed"

_LEVEL_RANK = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _exact_key(value: Any) -> str:
    """A strict comparison key for manual authority.

    A user lock is compared as the user wrote it, not as a taxonomy family. ``Rawstyle`` and
    ``Hardstyle`` are the same family but different user choices, so automation must not treat the
    lock as satisfied.
    """
    text = " ".join(str(value or "").replace("\u00a0", " ").split()).casefold()
    try:
        number = float(text)
        if number.is_integer():
            text = str(int(number))
    except (TypeError, ValueError):
        pass
    return text


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def field_authority(
    field: str,
    *,
    candidate_value: Any = "",
    candidate_confidence: Any = "",
    provenance: Iterable[Any] = (),
    resolved_value: Any = "",
    durable: Optional[Mapping[str, Any]] = None,
    manual_lock: Optional[Mapping[str, Any]] = None,
    sheet_value: Any = "",
    conflicts: Sequence[Mapping[str, Any]] = (),
    identity_verified: bool = True,
    quarantined: bool = False,
    authority_read_ok: bool = True,
    provider_allowed: bool = True,
    provider_block_reason: str = "",
    pending_research: bool = False,
) -> Dict[str, Any]:
    """Resolve one field's authority and its Sheet write eligibility.

    ``durable`` is the stored ``field_decisions`` row, ``manual_lock`` the ``manual_field_locks`` row,
    ``conflicts`` the unresolved ``metadata_conflicts`` rows for this field. ``pending_research`` is
    reported but never holds a field: a field decision is not a research decision.
    """
    name = _text(field).lower()
    provenance_list = [str(item) for item in provenance or [] if _text(item)]
    classes = provenance_classes(provenance_list)
    klass = provenance_class(provenance_list)
    candidate = _text(candidate_value)
    resolved = _text(resolved_value)
    durable_row = dict(durable or {})
    durable_value = _text(durable_row.get("value"))
    lock_value = _text((manual_lock or {}).get("value"))
    sheet = _text(sheet_value)
    level = _text(candidate_confidence).upper() or _text(durable_row.get("level")).upper()

    # The value the contract reports is the durable decision, then the resolver value, then the
    # candidate. A candidate never outranks a durable decision.
    value = durable_value or resolved or candidate
    if durable_value and resolved and not values_agree(name, durable_value, resolved):
        # A durable decision and the resolver disagree. The durable decision wins and the
        # disagreement is reviewable, not silently resolved.
        value = durable_value

    durable_state = _text(durable_row.get("state")).upper()
    manual_authority = bool(lock_value) or bool(durable_value and durable_state in MANUAL_STATES)
    provenance_status = classify_provenance(
        provenance_list,
        manual_authority=manual_authority,
        analyzer_version=_text(durable_row.get("analyzer_version")),
    )

    hold = HOLD_NONE
    if quarantined:
        hold = HOLD_QUARANTINE
    elif not authority_read_ok:
        hold = HOLD_AUTHORITY_UNREADABLE
    elif lock_value and value and _exact_key(lock_value) != _exact_key(value):
        hold = HOLD_MANUAL_LOCK
    elif not manual_authority and provenance_status["hold"]:
        hold = str(provenance_status["code"])
    elif conflicts:
        hold = HOLD_CONFLICT
    elif not identity_verified:
        hold = HOLD_IDENTITY
    elif not provider_allowed:
        hold = _text(provider_block_reason) or HOLD_PROVIDER_RESTRICTED
    elif not value:
        hold = HOLD_NO_VALUE

    if hold != HOLD_NONE:
        sheet_eligible = False
    elif sheet and values_agree(name, sheet, value):
        hold = HOLD_ALREADY_PERSISTED
        sheet_eligible = False
    else:
        sheet_eligible = True

    # One canonical trust label per field. Folder agreement or an existing Sheet cell never
    # grants trust by itself.
    if manual_authority:
        trust = TRUST_MANUAL_OWNER_LOCK
    elif provenance_status["status"] in (STATUS_RETIRED_ACOUSTIC, STATUS_MIXED_RETIRED):
        trust = TRUST_RETIRED
    elif provenance_status["status"] == STATUS_UNKNOWN:
        trust = TRUST_LEGACY_UNVERIFIED if sheet else TRUST_UNKNOWN
    elif conflicts or hold == HOLD_CONFLICT:
        trust = TRUST_CONFLICT
    elif not value:
        trust = TRUST_UNKNOWN
    elif (
        level in ("MEDIUM", "LOW")
        or durable_state in ("MEDIUM_PROVISIONAL", "PROVISIONAL")
    ):
        trust = TRUST_PROVISIONAL
    elif provenance_status["status"] == STATUS_INDEPENDENT:
        trust = TRUST_INDEPENDENT
    else:
        trust = TRUST_UNKNOWN

    return {
        "field": name,
        "evidence_collected": bool(provenance_list),
        "candidate_available": bool(candidate),
        "candidate_value": candidate,
        "resolved_value": value,
        "resolver_value": resolved,
        "durable_decision": durable_row or None,
        "durable_value": durable_value,
        "manual_lock": dict(manual_lock or {}) or None,
        "sheet_value": sheet,
        "sheet_update_eligible": bool(sheet_eligible),
        "confidence": level,
        "provenance": provenance_list,
        "provenance_class": klass,
        "provenance_classes": classes,
        "acoustic_only": klass == PROVENANCE_ACOUSTIC,
        "acoustic_retired": True,
        "retired_evidence": trust == TRUST_RETIRED,
        "provenance_status": provenance_status["status"],
        "provenance_classification": provenance_status,
        "trust": trust,
        "decision": "hold" if (hold != HOLD_NONE and hold != HOLD_ALREADY_PERSISTED) else (
            "already_persisted" if hold == HOLD_ALREADY_PERSISTED else "write_eligible"
        ),
        "conflicts": [dict(item) for item in conflicts or []],
        "pending_research": bool(pending_research),
        "pending_research_blocks": False,
        "hold_reason": hold,
        "review_required": hold in (HOLD_CONFLICT, HOLD_MANUAL_LOCK, HOLD_AUTHORITY_UNREADABLE),
    }


def canonical_field_decision(
    field: str,
    *,
    candidate_value: Any = "",
    candidate_confidence: Any = "",
    provenance: Iterable[Any] = (),
    resolved_value: Any = "",
    durable: Optional[Mapping[str, Any]] = None,
    manual_lock: Optional[Mapping[str, Any]] = None,
    sheet_value: Any = "",
    conflicts: Sequence[Mapping[str, Any]] = (),
    identity_verified: bool = True,
    quarantined: bool = False,
    authority_read_ok: bool = True,
    provider_allowed: bool = True,
    provider_block_reason: str = "",
    pending_research: bool = False,
) -> Dict[str, Any]:
    """One canonical per-field decision API shared by reconciliation, planners, executors, reports,
    CLI and Local.

    Returns the full :func:`field_authority` record with an explicit ``trust`` label and a
    ``decision`` (``write_eligible`` | ``already_persisted`` | ``hold``). Acoustic evidence is
    retired centrally; unknown provenance holds; explicit owner/manual locks are preserved.
    """
    return field_authority(
        field,
        candidate_value=candidate_value,
        candidate_confidence=candidate_confidence,
        provenance=provenance,
        resolved_value=resolved_value,
        durable=durable,
        manual_lock=manual_lock,
        sheet_value=sheet_value,
        conflicts=conflicts,
        identity_verified=identity_verified,
        quarantined=quarantined,
        authority_read_ok=authority_read_ok,
        provider_allowed=provider_allowed,
        provider_block_reason=provider_block_reason,
        pending_research=pending_research,
    )


def parent_authority(
    *,
    genre_value: Any = "",
    genre_confidence: Any = "",
    genre_provenance: Iterable[Any] = (),
    durable: Optional[Mapping[str, Any]] = None,
    manual_lock: Optional[Mapping[str, Any]] = None,
    conflicts: Sequence[Mapping[str, Any]] = (),
    identity_verified: bool = True,
    quarantined: bool = False,
    authority_read_ok: bool = True,
    provider_allowed: bool = True,
    provider_block_reason: str = "",
    pending_genre_authority: Iterable[Any] = (),
    pending_unrelated_providers: Iterable[Any] = (),
    subgenre_resolved: bool = False,
) -> Dict[str, Any]:
    """Decide parent routing eligibility from parent evidence alone.

    Missing BPM, missing key, a missing optional subgenre and pending providers that cannot supply a
    parent genre are reported and never block. A pending *genre authority* still blocks, because the
    route must not race a provider that could contradict the accepted parent.
    """
    genre = field_authority(
        "genre",
        candidate_value=genre_value,
        candidate_confidence=genre_confidence,
        provenance=genre_provenance,
        durable=durable,
        manual_lock=manual_lock,
        conflicts=conflicts,
        identity_verified=identity_verified,
        quarantined=quarantined,
        authority_read_ok=authority_read_ok,
        provider_allowed=provider_allowed,
        provider_block_reason=provider_block_reason,
    )
    pending_genre = sorted({_text(item).lower() for item in pending_genre_authority or [] if _text(item)})
    pending_other = sorted({_text(item).lower() for item in pending_unrelated_providers or [] if _text(item)})
    hold = genre["hold_reason"]
    if hold == HOLD_NO_VALUE:
        hold = "parent_genre_unresolved"
    elif hold == HOLD_NONE and pending_genre:
        hold = "genre_authority_pending"
    elif hold == HOLD_NONE and _LEVEL_RANK.get(genre["confidence"], 0) < _LEVEL_RANK["MEDIUM"]:
        hold = "parent_genre_low_confidence"
    eligible = hold == HOLD_NONE
    return {
        "field": "genre",
        "parent_value": genre["resolved_value"],
        "parent_confidence": genre["confidence"],
        "parent_provenance": genre["provenance"],
        "parent_routing_eligible": eligible,
        "hold_reason": hold,
        "pending_genre_authority": pending_genre,
        "pending_unrelated_providers": pending_other,
        "pending_unrelated_blocks": False,
        "subgenre_resolved": bool(subgenre_resolved),
        "subgenre_blocks_parent": False,
        "genre": genre,
    }


def track_authority(
    record: Mapping[str, Any],
    *,
    placement: Any = None,
    destination_verified: bool = False,
) -> Dict[str, Any]:
    """Build the full authority record for one track from already-loaded inputs.

    ``record`` may carry ``file_id``, ``fields`` (``{name: {candidate_value, confidence, provenance,
    resolved_value, durable, manual_lock, sheet_value, conflicts}}``), ``identity_verified``,
    ``quarantined``, ``authority_read_ok``, ``pending_genre_authority``,
    ``pending_unrelated_providers`` and ``provider_allowed`` (``{field: bool}``).
    """
    fid = _text(record.get("file_id"))
    fields_in = dict(record.get("fields") or {})
    identity_verified = bool(record.get("identity_verified", True))
    quarantined = bool(record.get("quarantined", False))
    authority_read_ok = bool(record.get("authority_read_ok", True))
    provider_allowed = dict(record.get("provider_allowed") or {})
    provider_block_reason = dict(record.get("provider_block_reason") or {})
    pending = dict(record.get("pending_research") or {})

    fields: Dict[str, Dict[str, Any]] = {}
    for name in FIELDS:
        entry = dict(fields_in.get(name) or {})
        fields[name] = field_authority(
            name,
            candidate_value=entry.get("candidate_value"),
            candidate_confidence=entry.get("confidence"),
            provenance=entry.get("provenance") or (),
            resolved_value=entry.get("resolved_value"),
            durable=entry.get("durable"),
            manual_lock=entry.get("manual_lock"),
            sheet_value=entry.get("sheet_value"),
            conflicts=entry.get("conflicts") or (),
            identity_verified=identity_verified,
            quarantined=quarantined,
            authority_read_ok=authority_read_ok,
            provider_allowed=bool(provider_allowed.get(name, True)),
            provider_block_reason=_text(provider_block_reason.get(name)),
            pending_research=bool(pending.get(name)),
        )

    parent = parent_authority(
        genre_value=fields["genre"]["resolved_value"],
        genre_confidence=fields["genre"]["confidence"],
        genre_provenance=fields["genre"]["provenance"],
        durable=fields["genre"]["durable_decision"],
        manual_lock=fields["genre"]["manual_lock"],
        conflicts=fields["genre"]["conflicts"],
        identity_verified=identity_verified,
        quarantined=quarantined,
        authority_read_ok=authority_read_ok,
        provider_allowed=bool(provider_allowed.get("genre", True)),
        provider_block_reason=_text(provider_block_reason.get("genre")),
        pending_genre_authority=record.get("pending_genre_authority") or (),
        pending_unrelated_providers=record.get("pending_unrelated_providers") or (),
        subgenre_resolved=bool(fields["subgenre"]["resolved_value"]),
    )

    placement_state = PLACEMENT_UNKNOWN
    if placement is not None:
        placement_state = PLACEMENT_CORRECT if bool(placement) else PLACEMENT_INCORRECT

    return {
        "file_id": fid,
        "fields": fields,
        "parent": parent,
        "core_resolved": [name for name in CORE_FIELDS if fields[name]["resolved_value"]],
        "core_complete": all(fields[name]["resolved_value"] for name in CORE_FIELDS),
        "sheet_eligible_fields": [name for name in FIELDS if fields[name]["sheet_update_eligible"]],
        "field_trust": {name: fields[name]["trust"] for name in FIELDS},
        "retired_fields": [name for name in FIELDS if fields[name]["retired_evidence"]],
        "parent_routing_eligible": parent["parent_routing_eligible"],
        "live_placement_verified": bool(destination_verified),
        "placement": placement_state,
        "movement_completed": placement_state == PLACEMENT_CORRECT and bool(destination_verified),
        "identity_verified": identity_verified,
        "quarantined": quarantined,
        "authority_read_ok": authority_read_ok,
    }


def library_authority(records: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Aggregate the contract over many tracks, with one count per fact and no double counting."""
    tracks = [track_authority(record) for record in records or []]
    total = len(tracks)
    per_field: Dict[str, Dict[str, int]] = {}
    for name in FIELDS:
        per_field[name] = {
            "evidence_collected": 0,
            "candidate_available": 0,
            "resolved": 0,
            "durable": 0,
            "sheet_eligible": 0,
            "held": 0,
        }
    holds: Dict[str, int] = {}
    for track in tracks:
        for name in FIELDS:
            entry = track["fields"][name]
            bucket = per_field[name]
            bucket["evidence_collected"] += int(entry["evidence_collected"])
            bucket["candidate_available"] += int(entry["candidate_available"])
            bucket["resolved"] += int(bool(entry["resolved_value"]))
            bucket["durable"] += int(bool(entry["durable_value"]))
            bucket["sheet_eligible"] += int(entry["sheet_update_eligible"])
            if entry["hold_reason"]:
                bucket["held"] += 1
                holds[entry["hold_reason"]] = holds.get(entry["hold_reason"], 0) + 1
    parent_eligible = sum(1 for track in tracks if track["parent_routing_eligible"])
    return {
        "version": AUTHORITY_CONTRACT_VERSION,
        "tracks": total,
        "fields": per_field,
        "holds": dict(sorted(holds.items())),
        "parent_routing_eligible": parent_eligible,
        "parent_routing_held": total - parent_eligible,
        "core_complete": sum(1 for track in tracks if track["core_complete"]),
        "sheet_eligible_tracks": len({track["file_id"] for track in tracks if track["sheet_eligible_fields"]}),
        "movement_completed": sum(1 for track in tracks if track["movement_completed"]),
        "note": (
            "Every fact is counted once per track and field. A resolved value is not a durable "
            "decision, a durable decision is not a Sheet value, and a Sheet value is not a move."
        ),
    }


def reconcile_consumers(records: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Prove that dashboard, audit and planner read the same eligibility.

    Each consumer is computed from the same contract, so a disagreement is a contract bug and is
    reported with the exact file IDs.
    """
    tracks = [track_authority(record) for record in records or []]
    dashboard = {track["file_id"]: track["parent_routing_eligible"] for track in tracks}
    audit = {track["file_id"]: track["parent"]["parent_routing_eligible"] for track in tracks}
    planner = {
        track["file_id"]: bool(track["parent_routing_eligible"] and not track["quarantined"])
        for track in tracks
    }
    disagreements = sorted(
        fid for fid in dashboard if not (dashboard[fid] == audit[fid] == planner[fid])
    )
    return {
        "version": AUTHORITY_CONTRACT_VERSION,
        "tracks": len(tracks),
        "dashboard_eligible": sum(1 for value in dashboard.values() if value),
        "audit_eligible": sum(1 for value in audit.values() if value),
        "planner_eligible": sum(1 for value in planner.values() if value),
        "agree": not disagreements,
        "disagreements": disagreements[:100],
        "disagreement_count": len(disagreements),
    }


# ------------------------------------------------------------------------------------------------
# Provenance correction (auditable and reversible)
# ------------------------------------------------------------------------------------------------

def plan_key_provenance_correction(
    records: Iterable[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Find keys whose provenance says catalogue but whose evidence is acoustic.

    Each record carries ``file_id``, ``field`` (``key``), ``value``, ``provenance`` and
    ``analyzer_version``. A key with a stored acoustic analyzer version and no catalogue family is
    misclassified. The plan states the before/after provenance and a digest; it writes nothing.
    """
    items: List[Dict[str, Any]] = []
    for record in records or []:
        if _text(record.get("field")).lower() != "key":
            continue
        provenance = [str(item) for item in record.get("provenance") or [] if _text(item)]
        classes = provenance_classes(provenance)
        analyzer = _text(record.get("analyzer_version"))
        value = _text(record.get("value"))
        if not analyzer or not value:
            continue
        # The stored acoustic key must be the value in question. An acoustic row that disagrees
        # with a catalogue key is a disagreement, not a provenance misclassification.
        if not values_agree("key", record.get("acoustic_value"), value):
            continue
        if PROVENANCE_ACOUSTIC in classes and PROVENANCE_CATALOGUE not in classes:
            continue
        if PROVENANCE_CATALOGUE not in classes:
            continue
        items.append(
            {
                "file_id": _text(record.get("file_id")),
                "field": "key",
                "value": _text(record.get("value")),
                "before_provenance": provenance,
                "after_provenance": sorted(
                    (set(provenance) | {PROVENANCE_ACOUSTIC}) - {PROVENANCE_CATALOGUE}
                ),
                "before_class": provenance_class(provenance),
                "after_class": PROVENANCE_ACOUSTIC,
                "analyzer_version": analyzer,
                "reason": "acoustic_key_was_labelled_catalogue",
            }
        )
    payload = {"version": AUTHORITY_CONTRACT_VERSION, "items": items}
    return {
        **payload,
        "count": len(items),
        "plan_sha256": _digest(payload),
        "reversible": True,
        "writes": 0,
        "note": (
            "The plan is additive and reversible: the previous provenance is kept in the journal so "
            "the correction can be undone. No durable decision value is changed."
        ),
    }


def apply_key_provenance_correction(
    plan: Mapping[str, Any],
    *,
    approval_sha256: str,
    journal: Optional[Any] = None,
) -> Dict[str, Any]:
    """Validate the approval digest and return the journal entries to write.

    The caller persists the entries. A digest mismatch refuses the whole plan, and no entry is
    returned, so a partial correction cannot happen.
    """
    expected = _text(plan.get("plan_sha256"))
    given = _text(approval_sha256)
    if not expected or not given or expected != given:
        raise RuntimeError("approval digest does not match this provenance plan")
    entries = [
        {
            "file_id": item["file_id"],
            "field": "key",
            "before_provenance": item["before_provenance"],
            "after_provenance": item["after_provenance"],
            "value": item["value"],
        }
        for item in plan.get("items") or []
    ]
    if journal is not None:
        for entry in entries:
            journal.write(json.dumps(entry, sort_keys=True) + "\n")
    return {
        "status": "applied",
        "corrected": len(entries),
        "entries": entries,
        "reversible": True,
    }


def provenance_audit(records: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Count provenance classes per field, so a misclassification is visible before a write."""
    counts: Dict[str, Dict[str, int]] = {name: {} for name in FIELDS}
    mixed: List[Dict[str, Any]] = []
    for record in records or []:
        name = _text(record.get("field")).lower()
        if name not in counts:
            continue
        klass = provenance_class(record.get("provenance") or ())
        counts[name][klass] = counts[name].get(klass, 0) + 1
        if klass == PROVENANCE_MIXED:
            mixed.append({"file_id": _text(record.get("file_id")), "field": name})
    return {
        "version": AUTHORITY_CONTRACT_VERSION,
        "by_field": {name: dict(sorted(values.items())) for name, values in counts.items()},
        "mixed": mixed[:100],
        "mixed_count": len(mixed),
        "classes": [PROVENANCE_ACOUSTIC, PROVENANCE_CATALOGUE, PROVENANCE_MIXED, PROVENANCE_NONE],
    }
