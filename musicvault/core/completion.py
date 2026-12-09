"""Unified whole-library completion dashboard (v2.2.3).

The older reports answered separate questions with separate denominators: membership, placement,
research, acoustic work and Sheet writes. That made three false equivalences easy to read into the
numbers:

* *in the Vault* was treated as *correctly organised* — a file can sit in the wrong parent folder
  (or in the Vault root) and still be a Vault member;
* *research complete* was treated as *metadata complete* — a terminal research outcome includes
  ``no_match``, a provider block and a retry limit, none of which is a resolved field;
* overlapping hold reasons were summed, so one track with three holds inflated the "held" count
  three times.

This module reports each axis with its own explicit numerator and denominator, keeps Vault
membership and placement apart, keeps research terminality and field resolution apart, and counts a
track **once** per hold axis while still listing every secondary reason. It reads persisted evidence
only: no network, no Drive, no Sheet write and no database mutation.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

COMPLETION_VERSION = "v2.2.3_completion"

FIELD_ORDER: Tuple[str, ...] = ("bpm", "key", "genre", "subgenre")
FIELD_LABELS: Dict[str, str] = {
    "bpm": "BPM",
    "key": "Key",
    "genre": "Parent genre",
    "subgenre": "Subgenre",
}

# Placement vocabulary is owned by library_audit; these are the ones this dashboard distinguishes.
_CORRECT_PLACEMENTS = ("parent_correct", "parent_correct_nested")
_CORRECTION_PLACEMENTS = ("parent_correction_needed",)
_SOURCE_HELD_PLACEMENTS = ("source_held",)
_SOURCE_READY_PLACEMENTS = ("source_ready",)
_OVERLAP_PLACEMENTS = ("overlap_source_and_vault",)
_OUTSIDE_PLACEMENTS = ("outside_authorized_roots",)

# Primary hold ordering. A track's first hold by this order is its primary reason; the rest are
# secondary. The ordering is about *actionability*, not severity of the underlying evidence.
_HOLD_PRIORITY: Tuple[str, ...] = (
    "identity",
    "conflict",
    "parent_genre",
    "placement",
    "destination",
    "research",
    "acoustic",
    "bpm",
    "key",
    "subgenre",
    "manual",
    "evidence",
    "filename",
    "other",
)

_RESOLVED_STATES = ("CONFLICT", "PROVISIONAL", "RETAINED")
_ACCEPTED_CONFIDENCE = ("HIGH", "MEDIUM")

# Durable decision states that say "this value is disputed, not settled". They are populated in the
# database but never treated as a resolved authority the Sheet planner may write silently.
_AUTHORITY_CONFLICT_STATES = (
    "CONFLICT",
    "CONFLICT_REVIEW",
    "EXISTING_CONFLICT_REVIEW",
)
_AUTHORITY_LOOKUP_CHUNK = 400


def _load_field_authority(
    db: Any, ids: Sequence[str]
) -> Tuple[Dict[str, Dict[str, Dict[str, Any]]], Dict[str, Dict[str, List[Dict[str, Any]]]]]:
    """Read the durable field authority for exact file IDs (read-only, no network).

    Returns ``(decisions, conflicts)`` where ``decisions[file_id][field]`` is the persisted
    ``field_decisions`` row and ``conflicts[file_id][field]`` lists unresolved
    ``metadata_conflicts`` rows. Every query is chunked below SQLite's host-parameter limit and
    wrapped, so a database without these tables degrades to "no durable authority" instead of a
    crash or a false zero.
    """
    decisions: Dict[str, Dict[str, Dict[str, Any]]] = {}
    conflicts: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    clean_ids = [str(fid) for fid in ids if str(fid).strip()]
    for start in range(0, len(clean_ids), _AUTHORITY_LOOKUP_CHUNK):
        chunk = clean_ids[start : start + _AUTHORITY_LOOKUP_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        try:
            with db._get_connection() as conn:
                rows = conn.execute(
                    "SELECT file_id, field_name, value, level, state, reason FROM field_decisions "
                    f"WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
        except Exception:
            rows = []
        for row in rows:
            decisions.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = {
                "value": str(row["value"] or ""),
                "level": str(row["level"] or ""),
                "state": str(row["state"] or ""),
                "reason": str(row["reason"] or ""),
            }
        try:
            with db._get_connection() as conn:
                conflict_rows = conn.execute(
                    "SELECT file_id, field_name, existing_value, incoming_value, created_utc "
                    f"FROM metadata_conflicts WHERE resolved = 0 AND file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
        except Exception:
            conflict_rows = []
        for row in conflict_rows:
            conflicts.setdefault(str(row["file_id"]), {}).setdefault(
                str(row["field_name"]), []
            ).append(
                {
                    "existing_value": str(row["existing_value"] or ""),
                    "incoming_value": str(row["incoming_value"] or ""),
                    "created_utc": str(row["created_utc"] or ""),
                }
            )
    return decisions, conflicts


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _percent(numerator: Any, denominator: Any) -> Optional[float]:
    try:
        num = float(numerator or 0)
        den = float(denominator or 0)
    except (TypeError, ValueError):
        return None
    if den <= 0:
        return None
    return round(100.0 * num / den, 1)


def _metric(
    numerator: Any,
    denominator: Any,
    *,
    label: str = "",
    unit: str = "tracks",
    note: str = "",
    measured: bool = True,
) -> Dict[str, Any]:
    if not measured:
        return {
            "label": label,
            "numerator": None,
            "denominator": int(denominator or 0),
            "percent": None,
            "unit": unit,
            "measured": False,
            "note": note or "not measured; reported as unknown rather than zero",
        }
    return {
        "label": label,
        "numerator": int(numerator or 0),
        "denominator": int(denominator or 0),
        "percent": _percent(numerator, denominator),
        "unit": unit,
        "measured": True,
        "note": note,
    }


def _field_resolved(entry: Optional[Mapping[str, Any]]) -> bool:
    """Mirror :func:`musicvault.core.validation.field_is_resolved` on a serialized field row."""
    if not entry:
        return False
    if not str(entry.get("value") or "").strip():
        return False
    if str(entry.get("state") or "") in _RESOLVED_STATES:
        return False
    return str(entry.get("confidence") or "").upper() in _ACCEPTED_CONFIDENCE


def _hold(axis: str, code: str, field: str = "", detail: str = "") -> Dict[str, str]:
    return {
        "axis": str(axis or "other"),
        "code": str(code or "unspecified"),
        "field": str(field or ""),
        "detail": str(detail or ""),
    }


def _dedupe_holds(holds: Iterable[Mapping[str, Any]]) -> List[Dict[str, str]]:
    seen: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for item in holds:
        key = (
            str(item.get("axis") or ""),
            str(item.get("code") or ""),
            str(item.get("field") or ""),
        )
        if key not in seen:
            seen[key] = {
                "axis": key[0],
                "code": key[1],
                "field": key[2],
                "detail": str(item.get("detail") or ""),
            }
    return list(seen.values())


def _hold_order(item: Mapping[str, Any]) -> Tuple[int, str, str]:
    axis = str(item.get("axis") or "other")
    try:
        rank = _HOLD_PRIORITY.index(axis)
    except ValueError:
        rank = len(_HOLD_PRIORITY)
    return (rank, str(item.get("code") or ""), str(item.get("field") or ""))


def _placement_map(
    library_audit: Optional[Mapping[str, Any]],
) -> Dict[str, Mapping[str, Any]]:
    if not library_audit:
        return {}
    out: Dict[str, Mapping[str, Any]] = {}
    for row in library_audit.get("records") or []:
        fid = str(row.get("file_id") or "")
        if fid:
            out[fid] = row
    return out


def _count_value(value: Any, field: str = "") -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, Mapping):
        raw = value.get(field) if field else None
        if raw is None:
            raw = value.get("total")
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_mapping(item: Any) -> Dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    data = getattr(item, "__dict__", None)
    if isinstance(data, dict):
        return dict(data)
    return {}


def _optional_key_evidence(key_states: Optional[Sequence[Any]]) -> Optional[Dict[str, Any]]:
    """Summarise an optional key-recovery state list without inventing an acceptance rule.

    A state is treated as resolved only when it carries a usable key value and no hold; every other
    state contributes an explicit hold reason. The source of truth stays the key-recovery module.
    """
    if key_states is None:
        return None
    states = [_as_mapping(item) for item in key_states]
    resolved = 0
    reasons: Dict[str, int] = {}
    for state in states:
        key_value = str(state.get("key") or state.get("value") or state.get("key_value") or "").strip()
        # Only an explicit hold field is a hold. A free-text "reason" can describe a *successful*
        # resolution, so it must never be reinterpreted as a block.
        reason = str(state.get("hold_reason") or state.get("hold") or "")
        status = str(state.get("status") or state.get("state") or "").strip().lower()
        if not reason and status in ("held", "blocked", "stale", "stale_acoustic"):
            reason = status
        if key_value and not reason:
            resolved += 1
        else:
            reasons[reason or "unresolved_no_reason"] = reasons.get(reason or "unresolved_no_reason", 0) + 1
    return {
        "measured": True,
        "total": len(states),
        "resolved": resolved,
        "unresolved": len(states) - resolved,
        "percent_resolved": _percent(resolved, len(states)),
        "hold_reasons": dict(sorted(reasons.items())),
    }


def _optional_acoustic_evidence(acoustic_rows: Optional[Sequence[Mapping[str, Any]]]) -> Optional[Dict[str, Any]]:
    """Count supplied acoustic analysis rows that carry a BPM and a key."""
    if acoustic_rows is None:
        return None
    rows = [_as_mapping(item) for item in acoustic_rows]
    return {
        "measured": True,
        "rows": len(rows),
        "bpm_present": sum(1 for row in rows if row.get("bpm") not in (None, "")),
        "key_present": sum(1 for row in rows if row.get("key") not in (None, "")),
    }


def _normalize_sheet(sheet_summary: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Normalize a supplied Sheet summary; never invent zero for an unread Sheet."""
    if not sheet_summary:
        return {
            "measured": False,
            "present": None,
            "proposed": None,
            "written": None,
            "protected": None,
            "held_for_review": None,
            "by_field": {},
            "note": "no Sheet summary supplied; Sheet presence/write counts are unmeasured",
        }
    measured = bool(sheet_summary.get("measured", True))
    by_field: Dict[str, Any] = {}
    for field in FIELD_ORDER:
        by_field[field] = {
            "present": _count_value((sheet_summary.get("present_by_field") or {}).get(field), field)
            if isinstance(sheet_summary.get("present_by_field"), Mapping)
            else None,
            "proposed": _count_value((sheet_summary.get("proposed_by_field") or {}).get(field), field)
            if isinstance(sheet_summary.get("proposed_by_field"), Mapping)
            else None,
            "written": _count_value((sheet_summary.get("written_by_field") or {}).get(field), field)
            if isinstance(sheet_summary.get("written_by_field"), Mapping)
            else None,
            "protected": _count_value((sheet_summary.get("protected_by_field") or {}).get(field), field)
            if isinstance(sheet_summary.get("protected_by_field"), Mapping)
            else None,
            "held_for_review": _count_value((sheet_summary.get("held_by_field") or {}).get(field), field)
            if isinstance(sheet_summary.get("held_by_field"), Mapping)
            else None,
        }
    return {
        "measured": measured,
        "present": _count_value(sheet_summary.get("present")),
        "proposed": _count_value(sheet_summary.get("proposed")),
        "written": _count_value(sheet_summary.get("written")),
        "protected": _count_value(sheet_summary.get("protected")),
        "held_for_review": _count_value(sheet_summary.get("held_for_review") or sheet_summary.get("held")),
        "by_field": by_field,
        "note": str(sheet_summary.get("note") or ""),
    }


def _load_plan(db: Any, config: Any, scope: str, validation_plan: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if validation_plan is not None:
        return dict(validation_plan)
    from .validation import plan_validation

    return plan_validation(db, config, scope=scope)


def _classify_placements(
    records: Sequence[Mapping[str, Any]],
    *,
    config: Any,
    library_audit: Optional[Mapping[str, Any]],
    vault_folders: Optional[Mapping[str, Sequence[str]]],
    vault_folder_parents: Optional[Mapping[str, str]],
    nested_folders: Optional[Mapping[str, Mapping[str, Sequence[str]]]],
) -> Dict[str, Dict[str, Any]]:
    audit_rows = _placement_map(library_audit)
    if audit_rows:
        return {
            fid: {
                "placement": str(row.get("placement") or "unknown_placement"),
                "placement_reason": str(row.get("placement_reason") or ""),
                "route_ready": bool(row.get("route_ready")),
                "classification_ready": bool(row.get("route_ready") or row.get("classification_ready")),
                "route_blocker": str(row.get("route_blocker") or ""),
                "destination_status": str((row.get("destination") or {}).get("status") or ""),
            }
            for fid, row in audit_rows.items()
        }
    from .library_audit import classify_placement

    out: Dict[str, Dict[str, Any]] = {}
    for record in records:
        fid = str(record.get("file_id") or "")
        placement = classify_placement(
            record,
            vault_root=str(getattr(config, "vault_folder_id", "") or ""),
            vault_folders=vault_folders,
            vault_folder_parents=vault_folder_parents,
            source_root=str(getattr(config, "source_folder_id", "") or ""),
            nested_folders=nested_folders,
        )
        out[fid] = {
            "placement": str(placement.get("placement") or "unknown_placement"),
            "placement_reason": str(placement.get("placement_reason") or ""),
            "route_ready": bool(placement.get("route_ready")),
            "classification_ready": bool(placement.get("classification_ready")),
            "route_blocker": str(placement.get("route_blocker") or ""),
            "destination_status": str((placement.get("destination") or {}).get("status") or ""),
        }
    return out


def _track_holds(
    record: Mapping[str, Any],
    placement: Mapping[str, Any],
) -> List[Dict[str, str]]:
    holds: List[Dict[str, str]] = []
    verification = record.get("verification") or {}
    parent_reason = str(record.get("parent_route_reason") or "")
    fields = record.get("fields") or {}
    actions = record.get("field_actions") or {}
    manual = record.get("manual") or {}
    stages = record.get("stages") or {}

    # Identity / verification failure is the first thing an operator must fix.
    if not bool((record.get("identity") or {}).get("engine_identity_trusted")):
        holds.append(_hold("identity", "identity_not_trusted", "identity"))
    if parent_reason in (
        "recording_identity_not_verified",
        "parent_evidence_excluded",
    ):
        holds.append(_hold("identity", parent_reason, "identity"))

    # Parent-genre conflicts and holds.
    if parent_reason in (
        "parent_genre_disputed",
        "parent_genre_unresolved",
        "parent_genre_not_supported",
        "parent_genre_taxonomy_unavailable",
    ) or parent_reason.startswith("parent_genre_confidence_"):
        holds.append(_hold("parent_genre", parent_reason, "genre"))
    elif parent_reason.startswith("research_"):
        # A research gate is not a parent-genre conflict; keeping the axis honest matters because
        # the whole point of field-level eligibility is that these two are different problems.
        holds.append(_hold("research", parent_reason, "research"))
    elif parent_reason and parent_reason not in (
        "parent_and_subgenre_ready",
        "parent_genre_ready_subgenre_review",
    ):
        holds.append(_hold("parent_genre", parent_reason, "genre"))

    # Placement and destination are separate: a Vault member can be in the wrong folder.
    placement_name = str(placement.get("placement") or "")
    if placement_name in (
        _SOURCE_HELD_PLACEMENTS
        + _OVERLAP_PLACEMENTS
        + _OUTSIDE_PLACEMENTS
        + _CORRECTION_PLACEMENTS
    ):
        holds.append(
            _hold(
                "placement",
                str(placement.get("placement_reason") or placement_name or "placed_held"),
                "placement",
            )
        )
    destination_status = str(placement.get("destination_status") or "")
    if destination_status and destination_status not in (
        "resolved_existing_vault_folder",
        "exists",
        "not_checked",
        "",
    ):
        holds.append(_hold("destination", destination_status, "placement"))

    research_state = str((stages.get("research") or {}).get("state") or "")
    if research_state in ("pending", "deferred", "no_engine_attempt", "exhausted", "blocked"):
        holds.append(_hold("research", f"research_{research_state}", "research"))

    for field in FIELD_ORDER:
        action = str((actions.get(field) or {}).get("action") or "")
        reason = str((actions.get(field) or {}).get("reason") or "")
        if action == "hold":
            holds.append(_hold(field, reason or "field_held", field))
        elif action == "waiting_provider":
            holds.append(_hold("research", reason or "waiting_provider", field))

    currency = str((record.get("acoustic_evidence") or {}).get("currency") or "")
    if currency in ("stale_analyzer", "stale_content", "failed"):
        holds.append(_hold("acoustic", f"acoustic_{currency}", "bpm_key"))

    if str(manual.get("status") or "") == "held":
        holds.append(_hold("manual", str(manual.get("reason") or "manual_held"), "manual"))

    if not (record.get("evidence_used") or []) and int(record.get("candidates_count") or 0) > 0:
        holds.append(_hold("evidence", "no_accepted_evidence", "evidence"))

    for gap in (record.get("optional_gaps") or []):
        # A blank optional field is not a hold. It is reported by the optional gap list and must
        # never make a track look incomplete on its own.
        _ = gap
    return _dedupe_holds(holds)


def build_completion_report(
    db: Any,
    config: Any,
    *,
    scope: str = "library",
    library_audit: Optional[Mapping[str, Any]] = None,
    validation_plan: Optional[Mapping[str, Any]] = None,
    key_states: Optional[Sequence[Any]] = None,
    sheet_summary: Optional[Mapping[str, Any]] = None,
    acoustic_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    vault_folder_parents: Optional[Mapping[str, str]] = None,
    nested_folders: Optional[Mapping[str, Mapping[str, Sequence[str]]]] = None,
    include_records: bool = True,
    now: Optional[datetime] = None,
    progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build the whole-library completion report with independent, reconciling axes.

    ``library_audit`` may be supplied to reuse an existing audit (including its live placement), and
    ``validation_plan`` to reuse an existing plan. Without a live Vault folder map, placement is
    reported as ``unknown`` — Vault membership is never promoted to "correctly organised".
    """
    plan = _load_plan(db, config, scope, validation_plan)
    records = [r for r in (plan.get("records") or []) if r.get("included")]
    denominator = len(records)
    placements = _classify_placements(
        records,
        config=config,
        library_audit=library_audit,
        vault_folders=vault_folders,
        vault_folder_parents=vault_folder_parents,
        nested_folders=nested_folders,
    )
    sheet = _normalize_sheet(sheet_summary)
    all_ids = [str(record.get("file_id") or "") for record in records]
    manual_locks: Dict[str, Dict[str, Dict[str, Any]]] = {}
    # SQLite's default host-parameter limit is far below a full library; chunk exact-ID lookups so a
    # large library does not silently report "no protected fields".
    for start in range(0, len(all_ids), 400):
        try:
            manual_locks.update(db.get_manual_field_locks(all_ids[start : start + 400]))
        except Exception:
            continue
    durable_decisions, durable_conflicts = _load_field_authority(db, all_ids)

    placement_counts: Dict[str, int] = {}
    location_counts: Dict[str, int] = {}
    placement_measured = 0
    correctly_organised = 0
    correction_needed = 0
    source_pending = 0
    vault_members = 0
    source_members = 0
    overlap_members = 0
    outside_roots = 0
    source_held = 0
    source_ready = 0
    vault_placement_measured = 0

    field_resolved = {field: 0 for field in FIELD_ORDER}
    field_unresolved = {field: 0 for field in FIELD_ORDER}
    field_protected = {field: 0 for field in FIELD_ORDER}
    field_held = {field: 0 for field in FIELD_ORDER}
    field_held_reasons: Dict[str, Dict[str, int]] = {field: {} for field in FIELD_ORDER}
    manual_protected_total = 0

    # Durable authority (field_decisions / manual_field_locks / unresolved metadata_conflicts).
    # This is what the Sheet planner and the tempo audit must agree with; a resolver result alone is
    # never the decision state.
    authority_resolved = {field: 0 for field in FIELD_ORDER}
    authority_populated = {field: 0 for field in FIELD_ORDER}
    authority_conflict_review = {field: 0 for field in FIELD_ORDER}
    authority_locked = {field: 0 for field in FIELD_ORDER}
    authority_unresolved_conflicts = {field: 0 for field in FIELD_ORDER}
    authority_unresolved_no_durable = {field: 0 for field in FIELD_ORDER}

    research_complete = 0
    research_states: Dict[str, int] = {}
    acoustic_complete = 0
    acoustic_currency: Dict[str, int] = {}
    evidence_collected_tracks = 0
    evidence_accepted_tracks = 0
    evidence_collected_fields: Dict[str, int] = {field: 0 for field in FIELD_ORDER}
    evidence_accepted_fields: Dict[str, int] = {field: 0 for field in FIELD_ORDER}
    evidence_rejected_total = 0

    parent_routing_eligible = 0
    parent_routing_held = 0
    parent_route_reasons: Dict[str, int] = {}
    subgenre_routing_eligible = 0

    primary_holds: Dict[str, int] = {}
    secondary_holds: Dict[str, int] = {}
    tracks_held = 0
    reason_occurrences = 0
    per_track_rows: List[Dict[str, Any]] = []

    total_records = len(records)
    for position, record in enumerate(records, start=1):
        if callable(progress):
            progress(position, total_records, str(record.get("file_id") or ""))
        fid = str(record.get("file_id") or "")
        placement = placements.get(fid) or {
            "placement": "unknown_placement",
            "placement_reason": "vault_folder_map_unavailable",
            "route_ready": False,
            "classification_ready": bool(record.get("parent_route_eligible")),
            "route_blocker": "",
            "destination_status": "",
        }
        placement_name = str(placement.get("placement") or "unknown_placement")
        placement_counts[placement_name] = placement_counts.get(placement_name, 0) + 1
        location = str(record.get("location") or "unknown")
        location_counts[location] = location_counts.get(location, 0) + 1
        if location == "source_only":
            source_pending += 1
            source_members += 1
        elif location == "destination_only":
            vault_members += 1
        elif location == "both":
            overlap_members += 1
            source_members += 1
            vault_members += 1
        elif location in ("unmapped", "stale_root"):
            outside_roots += 1
        if placement_name != "unknown_placement":
            placement_measured += 1
            if location in ("destination_only", "both"):
                vault_placement_measured += 1
        if placement_name in _CORRECT_PLACEMENTS:
            correctly_organised += 1
        elif placement_name in _CORRECTION_PLACEMENTS:
            correction_needed += 1
        elif placement_name in _SOURCE_HELD_PLACEMENTS:
            source_held += 1
        elif placement_name in _SOURCE_READY_PLACEMENTS:
            source_ready += 1

        # Field completion is independent of research terminality.
        fields = record.get("fields") or {}
        confirmed = {str(f) for f in (record.get("user_confirmed_fields") or [])}
        manual = record.get("manual") or {}
        durable_locks = manual_locks.get(fid, {})
        for field in FIELD_ORDER:
            entry = fields.get(field) or {}
            protected = bool(
                field in confirmed
                or field in durable_locks
                or (field == "genre" and str(manual.get("locked_genre") or ""))
                or (field == "subgenre" and str(manual.get("locked_subgenre") or ""))
            )
            if protected:
                field_protected[field] += 1
                manual_protected_total += 1
            durable = (durable_decisions.get(fid) or {}).get(field) or {}
            durable_value = str(durable.get("value") or "").strip()
            durable_state = str(durable.get("state") or "").strip().upper()
            if durable_value:
                authority_populated[field] += 1
            if durable_value and durable_state not in _AUTHORITY_CONFLICT_STATES:
                authority_resolved[field] += 1
            else:
                authority_unresolved_no_durable[field] += 1
            if durable_state in _AUTHORITY_CONFLICT_STATES:
                authority_conflict_review[field] += 1
            if field in durable_locks:
                authority_locked[field] += 1
            unresolved_rows = (durable_conflicts.get(fid) or {}).get(field) or []
            if unresolved_rows:
                authority_unresolved_conflicts[field] += len(unresolved_rows)
            if _field_resolved(entry):
                field_resolved[field] += 1
            else:
                field_unresolved[field] += 1

        research_state = str(((record.get("stages") or {}).get("research") or {}).get("state") or "unknown")
        research_states[research_state] = research_states.get(research_state, 0) + 1
        if research_state == "complete":
            research_complete += 1
        acoustic_state = str(((record.get("stages") or {}).get("acoustic") or {}).get("state") or "unknown")
        acoustic_currency[acoustic_state] = acoustic_currency.get(acoustic_state, 0) + 1
        if acoustic_state == "complete":
            acoustic_complete += 1

        used = list(record.get("evidence_used") or [])
        rejected = list(record.get("evidence_rejected") or [])
        if used or rejected or int(record.get("candidates_count") or 0) > 0:
            evidence_collected_tracks += 1
        if used:
            evidence_accepted_tracks += 1
        evidence_rejected_total += len(rejected)
        for item in used:
            parents = list(item.get("normalized_parents") or [])
            subs = list(item.get("normalized_subgenres") or [])
            if parents:
                evidence_accepted_fields["genre"] += 1
            if subs:
                evidence_accepted_fields["subgenre"] += 1
        for item in rejected:
            if item.get("normalized_parents"):
                evidence_collected_fields["genre"] += 1
            if item.get("normalized_subgenres"):
                evidence_collected_fields["subgenre"] += 1

        if bool(record.get("parent_route_eligible")):
            parent_routing_eligible += 1
            if bool(_field_resolved(fields.get("subgenre"))):
                subgenre_routing_eligible += 1
        else:
            parent_routing_held += 1
            reason = str(record.get("parent_route_reason") or "parent_route_ineligible")
            parent_route_reasons[reason] = parent_route_reasons.get(reason, 0) + 1

        holds = _track_holds(record, placement)
        # Per-field held counts use the field's own hold entry, not the parent's.
        for item in holds:
            field = str(item.get("field") or "")
            if field in FIELD_ORDER and item.get("axis") in (
                "bpm",
                "key",
                "subgenre",
                "parent_genre",
            ):
                field_held[field] += 1
                code = str(item.get("code") or "")
                field_held_reasons[field][code] = field_held_reasons[field].get(code, 0) + 1
        if holds:
            tracks_held += 1
            reason_occurrences += len(holds)
            ordered = sorted(holds, key=_hold_order)
            primary = ordered[0]
            primary_key = f"{primary['axis']}:{primary['code']}"
            primary_holds[primary_key] = primary_holds.get(primary_key, 0) + 1
            for item in ordered[1:]:
                key = f"{item['axis']}:{item['code']}"
                secondary_holds[key] = secondary_holds.get(key, 0) + 1
        if include_records:
            per_track_rows.append(
                {
                    "file_id": fid,
                    "name": record.get("name"),
                    "location": location,
                    "placement": placement_name,
                    "placement_reason": placement.get("placement_reason"),
                    "parent_route_eligible": bool(record.get("parent_route_eligible")),
                    "parent_route_reason": record.get("parent_route_reason"),
                    "research_state": research_state,
                    "acoustic_state": acoustic_state,
                    "fields": {
                        field: {
                            "resolved": _field_resolved(fields.get(field)),
                            "protected": bool(
                                field in confirmed
                                or field in durable_locks
                                or (field == "genre" and str(manual.get("locked_genre") or ""))
                                or (field == "subgenre" and str(manual.get("locked_subgenre") or ""))
                            ),
                            "value": (fields.get(field) or {}).get("value"),
                            "state": (fields.get(field) or {}).get("state"),
                            "confidence": (fields.get(field) or {}).get("confidence"),
                        }
                        for field in FIELD_ORDER
                    },
                    "holds": holds,
                    "primary_hold": (
                        f"{sorted(holds, key=_hold_order)[0]['axis']}:"
                        f"{sorted(holds, key=_hold_order)[0]['code']}"
                        if holds
                        else ""
                    ),
                }
            )

    clean_tracks = denominator - tracks_held
    inventory = dict(plan.get("summary", {}).get("inventory") or {})
    total_stored = int(inventory.get("stored_records") or 0)
    unique_library_ids = int(inventory.get("unique_library_file_ids") or 0)

    def axis(name: str, numerator: int, *, note: str = "", measured: bool = True) -> Dict[str, Any]:
        return _metric(numerator, denominator, label=name, note=note, measured=measured)

    fields_block: Dict[str, Any] = {}
    for field in FIELD_ORDER:
        fields_block[field] = {
            "label": FIELD_LABELS[field],
            "resolved": int(field_resolved[field]),
            "unresolved": int(field_unresolved[field]),
            "held": int(field_held[field]),
            "protected": int(field_protected[field]),
            "denominator": denominator,
            "percent_resolved": _percent(field_resolved[field], denominator),
            "percent_held": _percent(field_held[field], denominator),
            "hold_reasons": dict(sorted(field_held_reasons[field].items())),
            "optional": field == "subgenre",
            "note": (
                "A blank optional subgenre is not a failure; it is counted in unresolved without "
                "being turned into a hold."
                if field == "subgenre"
                else ""
            ),
        }

    field_authority: Dict[str, Any] = {
        "note": (
            "The decision state is the durable field_decisions / manual_field_locks row, not a "
            "resolver result. A value that is populated but marked conflict-review is not settled."
        ),
        "source": "field_decisions + manual_field_locks + unresolved metadata_conflicts",
        "read_only": True,
        "denominator": denominator,
        "unresolved_conflicts_total": int(sum(authority_unresolved_conflicts.values())),
        "fields": {},
    }
    for field in FIELD_ORDER:
        resolved = int(authority_resolved[field])
        unresolved_without_durable = int(authority_unresolved_no_durable[field])
        field_authority["fields"][field] = {
            "label": FIELD_LABELS[field],
            "durable_resolved": resolved,
            "already_populated_in_database": int(authority_populated[field]),
            "durable_conflict_review": int(authority_conflict_review[field]),
            "manual_locked": int(authority_locked[field]),
            "unresolved_conflicts": int(authority_unresolved_conflicts[field]),
            "unresolved_without_durable_value": unresolved_without_durable,
            "denominator": denominator,
            "percent_durable_resolved": _percent(resolved, denominator),
            "reconciles": resolved + unresolved_without_durable == denominator,
        }
    field_authority["reconciles"] = all(
        item["reconciles"] for item in field_authority["fields"].values()
    )

    # v2.2.4: one explicit definition of "library complete". Only BPM, key and parent genre count.
    # Tests passed, research attempts, review cells, optional subgenre and folder membership are
    # reported elsewhere and can never raise this number.
    core_fields = ("bpm", "key", "genre")
    core_resolved = sum(int(field_resolved[field]) for field in core_fields)
    core_denominator = denominator * len(core_fields)
    tracks_core_complete = sum(
        1
        for row in per_track_rows
        if all(bool((row.get("fields") or {}).get(field, {}).get("resolved")) for field in core_fields)
    )
    core_completion = {
        "fields": ["bpm", "key", "parent_genre"],
        "excluded_from_completion": [
            "subgenre (optional)",
            "tests passed",
            "research attempts",
            "supporting review cells",
            "folder membership alone",
        ],
        "resolved_values": core_resolved,
        "field_slots": core_denominator,
        "percent_values_resolved": _percent(core_resolved, core_denominator),
        "tracks_with_all_three": tracks_core_complete,
        "percent_tracks_complete": _percent(tracks_core_complete, denominator),
        "by_field": {field: int(field_resolved[field]) for field in core_fields},
        "note": (
            "Core metadata completion counts resolved BPM, key and parent genre only. It is never a "
            "count of tests, attempts, review cells or folder membership."
        ),
    }

    report: Dict[str, Any] = {
        "version": COMPLETION_VERSION,
        "generated_utc": _utc_iso(now),
        "read_only": True,
        "mutations_performed": False,
        "network_calls": 0,
        "scope": scope,
        "denominator": denominator,
        "inventory": {
            "stored_records": total_stored,
            "unique_library_file_ids": unique_library_ids,
            "source_members": source_members,
            "vault_members": vault_members,
            "overlap_members": overlap_members,
            "outside_roots": outside_roots,
            "audited_records": denominator,
            "location_counts": dict(sorted(location_counts.items())),
        },
        "membership": {
            "source_only_pending_move": source_pending,
            "vault_present": vault_members,
            "in_both_roots": overlap_members,
            "outside_configured_roots": outside_roots,
            "note": (
                "Vault membership is not correct organisation: a Vault member can sit in the "
                "wrong parent folder or in the Vault root."
            ),
        },
        "organisation": {
            "measured": placement_measured > 0,
            "vault_placement_measured": vault_placement_measured,
            "vault_placement_unmeasured": vault_members - vault_placement_measured,
            "correctly_organised": correctly_organised,
            "incorrectly_organised": correction_needed,
            "source_held": source_held,
            "source_ready": source_ready,
            "unknown_placement": denominator - placement_measured,
            "placement_counts": dict(sorted(placement_counts.items())),
            "percent_correct": _percent(correctly_organised, denominator),
            "percent_incorrect": _percent(correction_needed, denominator),
            "percent_unknown": _percent(denominator - placement_measured, denominator),
            "note": (
                "Placement is about the current folder, not root membership: a Vault member can be "
                "in the wrong parent or in the Vault root. Without a live Vault folder map, Vault "
                "placement is unknown and is never assumed correct."
            ),
        },
        "routing": {
            "parent_routing_eligible": parent_routing_eligible,
            "parent_routing_held": parent_routing_held,
            "parent_route_reasons": dict(sorted(parent_route_reasons.items())),
            "subgenre_routing_eligible": subgenre_routing_eligible,
            "percent_parent_eligible": _percent(parent_routing_eligible, denominator),
            "note": (
                "Subgenre routing is complementary and optional; its eligibility is counted "
                "separately from parent routing and never required for parent organisation."
            ),
        },
        "research": {
            "complete": research_complete,
            "incomplete": denominator - research_complete,
            "state_counts": dict(sorted(research_states.items())),
            "percent_complete": _percent(research_complete, denominator),
            "note": (
                "Research completion is not metadata completion: a terminal no_match, retry limit "
                "or provider block is complete research and unresolved metadata."
            ),
        },
        "acoustic": {
            "complete": acoustic_complete,
            "incomplete": denominator - acoustic_complete,
            "currency_counts": dict(sorted(acoustic_currency.items())),
            "percent_complete": _percent(acoustic_complete, denominator),
        },
        "evidence": {
            "collected_tracks": evidence_collected_tracks,
            "accepted_tracks": evidence_accepted_tracks,
            "rejected_entries": evidence_rejected_total,
            "collected_fields": dict(evidence_collected_fields),
            "accepted_fields": dict(evidence_accepted_fields),
            "note": "Evidence collected is not evidence accepted; only accepted entries wrote a field.",
        },
        "key_evidence": _optional_key_evidence(key_states),
        "acoustic_rows": _optional_acoustic_evidence(acoustic_rows),
        "metadata": fields_block,
        "core_completion": core_completion,
        "field_authority": field_authority,
        "sheet": sheet,
        "sheet_writes": {
            "coverage": sheet.get("coverage") if isinstance(sheet, Mapping) else None,
            "proposed_writes": int(
                (sheet.get("proposed_row_updates") if isinstance(sheet, Mapping) else 0) or 0
            ),
            "completed_writes": int(
                (sheet.get("applied_row_updates") if isinstance(sheet, Mapping) else 0) or 0
            ),
            "note": (
                "Proposed and completed Sheet writes are reported separately. A proposed write is "
                "not completion, and a supporting review cell is not a metadata write."
            ),
        },
        "holds": {
            "tracks_held": tracks_held,
            "clean_tracks": clean_tracks,
            "reason_occurrences": reason_occurrences,
            "primary": dict(sorted(primary_holds.items(), key=lambda kv: (-kv[1], kv[0]))),
            "secondary": dict(sorted(secondary_holds.items(), key=lambda kv: (-kv[1], kv[0]))),
            "reconciles": tracks_held + clean_tracks == denominator,
            "note": (
                "A track is counted once as held even when it has several reasons; each distinct "
                "reason is still listed, and the first by action order is its primary reason."
            ),
        },
        "axes": {
            "inventory_total": axis("Inventory records", denominator),
            "source_pending_move": axis("Source tracks awaiting a move", source_pending),
            "correctly_organised": axis(
                "Correctly organised", correctly_organised, note="requires a live Vault folder map"
            ),
            "incorrectly_organised": axis("Incorrectly organised", correction_needed),
            "parent_routing_eligible": axis("Parent routing eligible", parent_routing_eligible),
            "subgenre_routing_eligible": axis("Subgenre routing eligible", subgenre_routing_eligible),
            "research_complete": axis("Research complete", research_complete),
            "acoustic_complete": axis("Acoustic complete", acoustic_complete),
            "evidence_accepted": axis("Tracks with accepted evidence", evidence_accepted_tracks),
            "tracks_held": axis("Tracks with at least one hold", tracks_held),
            "core_metadata_complete_tracks": axis(
                "Tracks with BPM, key and parent genre", tracks_core_complete
            ),
            "bpm_resolved": axis("BPM resolved", field_resolved["bpm"]),
            "key_resolved": axis("Key resolved", field_resolved["key"]),
            "parent_genre_resolved": axis("Parent genre resolved", field_resolved["genre"]),
            "subgenre_resolved": axis("Subgenre resolved", field_resolved["subgenre"]),
        },
        "safety": {
            "no_network": True,
            "no_drive_reads": True,
            "no_sheet_reads": True,
            "no_database_writes": True,
            "no_automatic_repair": True,
        },
        "limitations": [
            "Sheet presence/write counts are unmeasured unless a Sheet summary is supplied.",
            "Placement requires a live Vault folder map; without it, organisation is unknown.",
            "This report never authorises a move or a Sheet write.",
        ],
    }
    if include_records:
        report["tracks"] = per_track_rows
    return report


def hold_attribution(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Return the deduplicated hold attribution stored on a completion report.

    ``primary`` sums to ``tracks_held`` and ``secondary`` counts the additional distinct reasons, so
    a track with three holds is one held track and three reasons rather than three held tracks.
    """
    holds = report.get("holds") or {}
    tracks_held = int(holds.get("tracks_held") or 0)
    clean = int(holds.get("clean_tracks") or 0)
    denominator = int(report.get("denominator") or (tracks_held + clean))
    primary = dict(holds.get("primary") or {})
    secondary = dict(holds.get("secondary") or {})
    return {
        "denominator": denominator,
        "tracks_held": tracks_held,
        "clean_tracks": clean,
        "primary": primary,
        "secondary": secondary,
        "reason_occurrences": int(holds.get("reason_occurrences") or (sum(primary.values()) + sum(secondary.values()))),
        "primary_total": sum(primary.values()),
        "secondary_total": sum(secondary.values()),
        "reconciles": (
            sum(primary.values()) == tracks_held
            and tracks_held + clean == denominator
        ),
        "per_track": [
            {
                "file_id": row.get("file_id"),
                "name": row.get("name"),
                "primary_hold": row.get("primary_hold"),
                "holds": list(row.get("holds") or []),
            }
            for row in (report.get("tracks") or [])
            if row.get("holds")
        ],
        "definition": (
            "primary = the first hold for a track in action order; secondary = every additional "
            "distinct hold. Both are deduplicated by (axis, code, field)."
        ),
    }


def completion_export_rows(report: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Flatten the report into stable CSV rows, one row per metric."""
    rows: List[Dict[str, Any]] = []

    def add(
        section: str,
        metric: str,
        label: str,
        numerator: Any,
        denominator: Any,
        percent: Any,
        unit: str = "tracks",
        note: str = "",
        measured: bool = True,
    ) -> None:
        rows.append(
            {
                "section": section,
                "metric": metric,
                "label": label,
                "numerator": "" if numerator is None else int(numerator),
                "denominator": "" if denominator is None else int(denominator),
                "percent": "" if percent is None else percent,
                "unit": unit,
                "measured": "true" if measured else "false",
                "note": note,
            }
        )

    denominator = int(report.get("denominator") or 0)
    inventory = report.get("inventory") or {}
    for key in (
        "stored_records",
        "unique_library_file_ids",
        "source_members",
        "vault_members",
        "overlap_members",
        "outside_roots",
        "audited_records",
    ):
        add("inventory", key, key.replace("_", " "), inventory.get(key), inventory.get(key), None, "records")

    membership = report.get("membership") or {}
    for key in (
        "source_only_pending_move",
        "vault_present",
        "in_both_roots",
        "outside_configured_roots",
    ):
        add("membership", key, key.replace("_", " "), membership.get(key), denominator, _percent(membership.get(key), denominator))

    organisation = report.get("organisation") or {}
    for key in ("correctly_organised", "incorrectly_organised", "unknown_placement"):
        add(
            "organisation",
            key,
            key.replace("_", " "),
            organisation.get(key),
            denominator,
            _percent(organisation.get(key), denominator),
            note="unmeasured without a live Vault folder map" if not organisation.get("measured") else "",
            measured=bool(organisation.get("measured")),
        )
    for key in ("source_held", "source_ready"):
        add(
            "organisation",
            key,
            key.replace("_", " "),
            organisation.get(key),
            denominator,
            _percent(organisation.get(key), denominator),
        )

    routing = report.get("routing") or {}
    for key in ("parent_routing_eligible", "parent_routing_held", "subgenre_routing_eligible"):
        add("routing", key, key.replace("_", " "), routing.get(key), denominator, _percent(routing.get(key), denominator))

    research = report.get("research") or {}
    for key in ("complete", "incomplete"):
        add("research", key, f"research {key}", research.get(key), denominator, _percent(research.get(key), denominator))

    acoustic = report.get("acoustic") or {}
    for key in ("complete", "incomplete"):
        add("acoustic", key, f"acoustic {key}", acoustic.get(key), denominator, _percent(acoustic.get(key), denominator))

    evidence = report.get("evidence") or {}
    for key in ("collected_tracks", "accepted_tracks"):
        add("evidence", key, key.replace("_", " "), evidence.get(key), denominator, _percent(evidence.get(key), denominator))

    for field in FIELD_ORDER:
        block = (report.get("metadata") or {}).get(field) or {}
        for key in ("resolved", "unresolved", "held", "protected"):
            add(
                "metadata",
                f"{field}_{key}",
                f"{FIELD_LABELS[field]} {key}",
                block.get(key),
                denominator,
                _percent(block.get(key), denominator),
                note=str(block.get("note") or "") if key == "unresolved" else "",
            )

    # v2.2.4: core completion, durable authority and proposed/completed writes each get their own
    # rows, so a CSV consumer can never mistake one axis for another.
    core = report.get("core_completion") or {}
    add(
        "completion",
        "core_metadata_tracks",
        "Tracks with BPM, key and parent genre",
        core.get("tracks_with_all_three"),
        denominator,
        core.get("percent_tracks_complete"),
        note="core completion counts BPM, key and parent genre only",
    )
    add(
        "completion",
        "core_metadata_values",
        "Resolved BPM/key/parent-genre values",
        core.get("resolved_values"),
        core.get("field_slots"),
        core.get("percent_values_resolved"),
        unit="field values",
    )
    authority = report.get("field_authority") or {}
    for field in FIELD_ORDER:
        block = (authority.get("fields") or {}).get(field) or {}
        for key in (
            "durable_resolved",
            "already_populated_in_database",
            "durable_conflict_review",
            "manual_locked",
            "unresolved_conflicts",
            "unresolved_without_durable_value",
        ):
            add(
                "authority",
                f"{field}_{key}",
                f"{FIELD_LABELS[field]} authority {key.replace('_', ' ')}",
                block.get(key),
                denominator,
                _percent(block.get(key), denominator),
                note=str(authority.get("note") or "") if key == "durable_resolved" else "",
            )
    sheet_writes = report.get("sheet_writes") or {}
    for key in ("proposed_writes", "completed_writes"):
        add(
            "sheet_writes",
            key,
            f"Sheet {key.replace('_', ' ')}",
            sheet_writes.get(key),
            denominator,
            _percent(sheet_writes.get(key), denominator),
            note="a proposed write is not completion",
        )

    sheet = report.get("sheet") or {}
    for key in ("present", "proposed", "written", "protected", "held_for_review"):
        add(
            "sheet",
            key,
            f"Sheet {key.replace('_', ' ')}",
            sheet.get(key),
            denominator,
            _percent(sheet.get(key), denominator) if sheet.get(key) is not None else None,
            unit="cells",
            note=str(sheet.get("note") or ""),
            measured=bool(sheet.get("measured")) and sheet.get(key) is not None,
        )

    attribution = hold_attribution(report)
    add(
        "holds",
        "tracks_held",
        "Tracks with at least one hold",
        attribution["tracks_held"],
        denominator,
        _percent(attribution["tracks_held"], denominator),
    )
    add(
        "holds",
        "reason_occurrences",
        "Distinct hold reasons",
        attribution["reason_occurrences"],
        None,
        None,
        unit="reasons",
    )
    for key, count in attribution["primary"].items():
        add("holds_primary", key, key, count, attribution["tracks_held"], _percent(count, attribution["tracks_held"]))
    for key, count in attribution["secondary"].items():
        add("holds_secondary", key, key, count, attribution["reason_occurrences"], _percent(count, attribution["reason_occurrences"]))

    key_evidence = report.get("key_evidence")
    if key_evidence:
        for key in ("resolved", "unresolved"):
            add(
                "key_evidence",
                key,
                f"Key evidence {key}",
                key_evidence.get(key),
                key_evidence.get("total"),
                _percent(key_evidence.get(key), key_evidence.get("total")),
            )
    acoustic_rows = report.get("acoustic_rows")
    if acoustic_rows:
        for key in ("bpm_present", "key_present"):
            add(
                "acoustic_rows",
                key,
                f"Acoustic rows with {key.split('_')[0].upper()}",
                acoustic_rows.get(key),
                acoustic_rows.get("rows"),
                _percent(acoustic_rows.get(key), acoustic_rows.get("rows")),
            )
    return rows


def write_completion_exports(
    report: Mapping[str, Any],
    *,
    json_path: Optional[Path] = None,
    csv_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write the report as JSON and/or CSV (one row per metric). Returns what was written."""
    written: Dict[str, Any] = {"json": "", "csv": "", "rows": 0}
    if json_path:
        path = Path(json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        written["json"] = str(path)
    rows = completion_export_rows(report)
    written["rows"] = len(rows)
    if csv_path:
        path = Path(csv_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=[
                    "section",
                    "metric",
                    "label",
                    "numerator",
                    "denominator",
                    "percent",
                    "unit",
                    "measured",
                    "note",
                ],
            )
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        written["csv"] = str(path)
    return written


def completion_summary_lines(report: Mapping[str, Any]) -> List[str]:
    """Short human summary for the CLI and the interactive menu."""
    inventory = report.get("inventory") or {}
    organisation = report.get("organisation") or {}
    routing = report.get("routing") or {}
    research = report.get("research") or {}
    attribution = hold_attribution(report)
    metadata = report.get("metadata") or {}
    lines = [
        f"Library: {inventory.get('unique_library_file_ids', 0)} unique IDs "
        f"({inventory.get('source_members', 0)} source | {inventory.get('vault_members', 0)} vault | "
        f"{inventory.get('overlap_members', 0)} in both)",
        f"Organisation: {organisation.get('correctly_organised', 0)} correct | "
        f"{organisation.get('incorrectly_organised', 0)} needs correction | "
        f"{organisation.get('unknown_placement', 0)} unknown"
        + ("" if organisation.get("measured") else " (no live folder map: unknown, never assumed correct)"),
        f"Parent routing: {routing.get('parent_routing_eligible', 0)} eligible | "
        f"{routing.get('parent_routing_held', 0)} held",
        f"Research: {research.get('complete', 0)} complete (terminality is not metadata completion)",
        "Fields: "
        + " | ".join(
            f"{FIELD_LABELS[field]} {metadata.get(field, {}).get('percent_resolved', 0)}%"
            for field in FIELD_ORDER
        ),
        f"Holds: {attribution['tracks_held']} track(s) held, {attribution['reason_occurrences']} distinct reason(s)",
    ]
    authority = (report.get("field_authority") or {}).get("fields") or {}
    if authority:
        lines.append(
            "Authority: "
            + " | ".join(
                f"{FIELD_LABELS[field]} {authority.get(field, {}).get('durable_resolved', 0)} durable"
                for field in FIELD_ORDER
            )
            + (
                f" ({int((report.get('field_authority') or {}).get('unresolved_conflicts_total') or 0)} "
                "unresolved conflict cell(s))"
                if int((report.get("field_authority") or {}).get("unresolved_conflicts_total") or 0)
                else ""
            )
        )
    if not (report.get("sheet") or {}).get("measured"):
        lines.append("Sheets: unmeasured (no Sheet summary supplied)")
    return lines
