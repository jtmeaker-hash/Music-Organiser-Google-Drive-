"""v2.2.4 guided advancement: assess, plan, approve, apply, revalidate, report.

The engine already stores far more knowledge than it uses. This module turns that into one operator
workflow instead of a chain of disconnected commands:

1. :func:`assess_library` measures the library state on independent axes (inventory, evidence,
   research terminality, resolver metadata, durable authority, confidence, Sheet coverage, parent
   routing, placement, source-to-Vault movement, optional subgenre).
2. :func:`plan_advancement` names the next useful steps in priority order and builds a filtered safe
   recovery approval plan. Value corrections, unresolved conflicts and already-persisted values are
   deliberately outside that safe plan.
3. :func:`run_advancement` executes only the steps whose approval digest the operator passed. An
   external Google step is always refused here with the exact reason, because a Sheet or Drive write
   needs its own separate approval.
4. :func:`compare_advancement` reports before/after by exact file ID: newly resolved, corrected,
   unchanged, unresolved and regressed.

Core metadata completion means BPM, key and parent genre only. Tests passed, research attempts,
supporting review cells and folder membership never count as metadata completion.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from . import live_progress
from .evidence_recovery import (
    apply_recovery_plan,
    build_recovery_plan,
    compute_recovery_plan_sha256,
)
from .field_contract import (
    FIELD_CONTRACT_VERSION,
    RECOVERY_ALREADY_PERSISTED,
    RECOVERY_CONFLICT_REVIEW,
    RECOVERY_CORRECTION,
    RECOVERY_PROVIDER_RESTRICTED,
    classify_recovery,
    summarize_recovery,
    values_agree,
)

ADVANCE_VERSION = "v2.2.4"
CHECKPOINT_SCHEMA = "v2.2.4_guided_advance_checkpoint"

FIELD_ORDER = ("bpm", "key", "genre", "subgenre")
CORE_FIELDS = ("bpm", "key", "genre")

STEP_PERSIST_SAFE = "persist_safe_evidence"
STEP_IDENTITY = "recording_identity_gaps"
STEP_PARENT = "parent_genre_disagreements"
STEP_KEY = "key_evidence"
STEP_BPM = "bpm_evidence"
STEP_SUBGENRE = "subgenre_suggestions"

STEP_ORDER = (
    STEP_PERSIST_SAFE,
    STEP_IDENTITY,
    STEP_PARENT,
    STEP_KEY,
    STEP_BPM,
    STEP_SUBGENRE,
)

MODE_READ_ONLY = "read_only"
MODE_LOCAL_WRITE = "local_write"
MODE_EXTERNAL_GOOGLE = "external_google"

STATE_APPLIED = "applied"
STATE_REFUSED = "refused"
STATE_READ_ONLY = "read_only"
STATE_SKIPPED = "skipped"
STATE_FAILED = "failed"

_MANUAL_STATES = {"USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"}


# ------------------------------------------------------------------------------------------------
# Small helpers
# ------------------------------------------------------------------------------------------------


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _chunks(values: Sequence[str], size: int = 400) -> Iterable[List[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _empty_field_map(value: int = 0) -> Dict[str, int]:
    return {field: value for field in FIELD_ORDER}


# ------------------------------------------------------------------------------------------------
# Assessment
# ------------------------------------------------------------------------------------------------


def _field_states(tracks: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per-file field state used by both the summary and the before/after comparison."""
    out: Dict[str, Dict[str, Any]] = {}
    for row in tracks:
        fid = str(row.get("file_id") or "")
        if not fid:
            continue
        fields = row.get("fields") or {}
        out[fid] = {
            field: {
                "resolved": bool((fields.get(field) or {}).get("resolved")),
                "value": (fields.get(field) or {}).get("value"),
                "confidence": (fields.get(field) or {}).get("confidence"),
                "protected": bool((fields.get(field) or {}).get("protected")),
            }
            for field in FIELD_ORDER
        }
    return out


def _durable_states(
    db: Any, file_ids: Sequence[str]
) -> Tuple[Dict[str, Dict[str, Dict[str, str]]], List[Dict[str, str]]]:
    """Durable decision state per file and field, read without a write."""
    out: Dict[str, Dict[str, Dict[str, str]]] = {}
    errors: List[Dict[str, str]] = []
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return out, errors
    try:
        with db._get_connection() as conn:
            for chunk in _chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT file_id, field_name, value, level, state FROM field_decisions "
                    f"WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    out.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = {
                        "value": str(row["value"] or ""),
                        "level": str(row["level"] or "").upper(),
                        "state": str(row["state"] or "").upper(),
                    }
    except Exception as exc:  # noqa: BLE001
        errors.append({"table": "field_decisions", "error": f"{type(exc).__name__}: {exc}"[:300]})
    return out, errors


def _confidence_split(tracks: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    by_field: Dict[str, Dict[str, int]] = {}
    for field in FIELD_ORDER:
        counts: Counter = Counter()
        for row in tracks:
            entry = (row.get("fields") or {}).get(field) or {}
            if not entry.get("resolved"):
                continue
            level = str(entry.get("confidence") or "UNKNOWN").upper() or "UNKNOWN"
            counts[level] += 1
        by_field[field] = dict(sorted(counts.items()))
    resolved_total = sum(sum(level.values()) for level in by_field.values())
    return {
        "by_field": by_field,
        "resolved_field_total": resolved_total,
        "note": (
            "Confidence describes the evidence behind a resolved value. It is measured per field "
            "and is never used as a completion count on its own."
        ),
    }


def _core_completion(
    tracks: Sequence[Mapping[str, Any]], denominator: int
) -> Dict[str, Any]:
    """Core completion is BPM, key and parent genre. Nothing else contributes."""
    complete = 0
    missing: Dict[str, int] = _empty_field_map()
    for row in tracks:
        fields = row.get("fields") or {}
        resolved = {field: bool((fields.get(field) or {}).get("resolved")) for field in CORE_FIELDS}
        for field, ok in resolved.items():
            if not ok:
                missing[field] += 1
        if all(resolved.values()):
            complete += 1
    percent = round(100.0 * complete / denominator, 2) if denominator else None
    return {
        "fields": list(CORE_FIELDS),
        "tracks_complete": complete,
        "tracks_incomplete": max(0, denominator - complete),
        "denominator": denominator,
        "percent_complete": percent,
        "missing_by_field": missing,
        "subgenre_optional": True,
        "excluded_from_completion": [
            "tests_passed",
            "research_attempts",
            "supporting_review_cells",
            "folder_membership",
            "sheet_rows_written",
            "subgenre",
        ],
        "note": (
            "Core completion counts a track only when BPM, key and parent genre are all resolved. "
            "Tests passed, research attempts, review cells and folder membership never count."
        ),
    }


def _unresolved_conflict_map(
    db: Any, file_ids: Sequence[str]
) -> Tuple[Dict[Tuple[str, str], List[Dict[str, str]]], List[Dict[str, str]]]:
    """Read unresolved conflicts by (file, field). A failed read is reported, never hidden."""
    out: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
    errors: List[Dict[str, str]] = []
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return out, errors
    try:
        with db._get_connection() as conn:
            for chunk in _chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT file_id, field_name, existing_value, incoming_value, "
                    "existing_source, incoming_source "
                    f"FROM metadata_conflicts WHERE resolved = 0 AND file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    key = (str(row["file_id"]), str(row["field_name"]))
                    out.setdefault(key, []).append(
                        {
                            "existing": str(row["existing_value"] or ""),
                            "incoming": str(row["incoming_value"] or ""),
                            "existing_source": str(row["existing_source"] or ""),
                            "incoming_source": str(row["incoming_source"] or ""),
                        }
                    )
    except Exception as exc:  # noqa: BLE001 - recorded; consumers fail closed
        errors.append({"table": "metadata_conflicts", "error": f"{type(exc).__name__}: {exc}"[:300]})
    return out, errors


def _identity_gaps(db: Any, in_scope: Set[str]) -> Tuple[List[str], List[Dict[str, str]]]:
    gaps: List[str] = []
    errors: List[Dict[str, str]] = []
    try:
        with db._get_connection() as conn:
            rows = conn.execute(
                "SELECT file_id FROM tracks WHERE quarantined = 0 "
                "AND (TRIM(COALESCE(artist, '')) = '' OR TRIM(COALESCE(title, '')) = '')"
            ).fetchall()
            for row in rows:
                fid = str(row["file_id"])
                if not in_scope or fid in in_scope:
                    gaps.append(fid)
    except Exception as exc:  # noqa: BLE001
        errors.append({"table": "tracks", "error": f"{type(exc).__name__}: {exc}"[:300]})
    return sorted(gaps), errors


def _stale_acoustic_fields(
    db: Any, in_scope: Set[str]
) -> Tuple[Dict[str, List[str]], List[Dict[str, str]]]:
    """Fields whose only acoustic evidence came from an analyzer version that cannot supply them."""
    out: Dict[str, List[str]] = {"bpm": [], "key": []}
    errors: List[Dict[str, str]] = []
    try:
        from .acoustic_evidence import analyzer_version_supports_field

        with db._get_connection() as conn:
            rows = conn.execute(
                "SELECT file_id, bpm, key, analyzer_version, status FROM acoustic_analyses"
            ).fetchall()
            for row in rows:
                fid = str(row["file_id"])
                if in_scope and fid not in in_scope:
                    continue
                version = str(row["analyzer_version"] or "")
                if row["bpm"] is not None and not analyzer_version_supports_field(version, "bpm"):
                    out["bpm"].append(fid)
                if str(row["key"] or "").strip() and not analyzer_version_supports_field(version, "key"):
                    out["key"].append(fid)
    except Exception as exc:  # noqa: BLE001
        errors.append({"table": "acoustic_analyses", "error": f"{type(exc).__name__}: {exc}"[:300]})
    return {name: sorted(set(ids)) for name, ids in out.items()}, errors


def assess_library(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    sheet_summary: Optional[Mapping[str, Any]] = None,
    validation_plan: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read-only whole-library state on independent axes. No write, no network."""
    from .completion import build_completion_report

    report = build_completion_report(
        db,
        config,
        scope=scope,
        validation_plan=validation_plan,
        sheet_summary=sheet_summary,
        include_records=True,
        now=now,
    )
    tracks = list(report.get("tracks") or [])
    denominator = _int_or_zero(report.get("denominator"))
    inventory = dict(report.get("inventory") or {})
    membership = dict(report.get("membership") or {})
    organisation = dict(report.get("organisation") or {})
    routing = dict(report.get("routing") or {})
    research = dict(report.get("research") or {})
    evidence = dict(report.get("evidence") or {})
    metadata = dict(report.get("metadata") or {})
    field_authority = dict(report.get("field_authority") or {})
    sheet = dict(report.get("sheet") or {})
    subgenre = dict(metadata.get("subgenre") or {})

    durable_tracks, durable_errors = _durable_states(
        db, [str(row.get("file_id") or "") for row in tracks]
    )
    resolver_derived = {
        field: _int_or_zero((metadata.get(field) or {}).get("resolved")) for field in FIELD_ORDER
    }
    durable = {
        field: _int_or_zero(
            ((field_authority.get("fields") or {}).get(field) or {}).get("durable_resolved")
        )
        for field in FIELD_ORDER
    }
    return {
        "version": ADVANCE_VERSION,
        "mode": "library_assessment",
        "generated_utc": _utc_iso(now),
        "scope": scope,
        "read_only": True,
        "writes": 0,
        "network_requests": 0,
        "denominator": denominator,
        "inventory": {
            "stored_records": _int_or_zero(inventory.get("stored_records")),
            "unique_library_file_ids": _int_or_zero(inventory.get("unique_library_file_ids")),
            "source_tracks": _int_or_zero(membership.get("source_only_pending_move"))
            + _int_or_zero(membership.get("in_both_roots")),
            "vault_tracks": _int_or_zero(membership.get("vault_present")),
            "in_both_roots": _int_or_zero(membership.get("in_both_roots")),
            "outside_configured_roots": _int_or_zero(membership.get("outside_configured_roots")),
            "audited_records": denominator,
        },
        "evidence_collected": {
            "tracks": _int_or_zero(evidence.get("collected_tracks")),
            "accepted_tracks": _int_or_zero(evidence.get("accepted_tracks")),
            "accepted_fields": dict(evidence.get("accepted_fields") or {}),
        },
        "research_terminal": {
            "complete": _int_or_zero(research.get("complete")),
            "incomplete": _int_or_zero(research.get("incomplete")),
            "percent_complete": research.get("percent_complete"),
            "state_counts": dict(research.get("state_counts") or {}),
        },
        "resolver_metadata": {
            "by_field": resolver_derived,
            "denominator": denominator,
            "fields": {
                field: {
                    "resolved": _int_or_zero((metadata.get(field) or {}).get("resolved")),
                    "unresolved": _int_or_zero((metadata.get(field) or {}).get("unresolved")),
                    "held": _int_or_zero((metadata.get(field) or {}).get("held")),
                    "percent_resolved": (metadata.get(field) or {}).get("percent_resolved"),
                }
                for field in FIELD_ORDER
            },
        },
        "durable_authority": {
            "by_field": durable,
            "denominator": denominator,
            "unresolved_conflicts_total": _int_or_zero(
                field_authority.get("unresolved_conflicts_total")
            ),
            "reconciles": bool(field_authority.get("reconciles")),
            "note": (
                "Durable authority is the field_decisions / manual_field_locks row, not a resolver "
                "result. It is reported next to resolver metadata, never instead of it."
            ),
        },
        "confidence": _confidence_split(tracks),
        "sheet": {
            "measured": bool(sheet.get("measured", sheet.get("writes_measured", False))),
            "coverage": sheet,
            "note": "Sheet coverage stays unmeasured unless a Sheet summary is supplied.",
        },
        "parent_routing": {
            "eligible": _int_or_zero(routing.get("parent_routing_eligible")),
            "held": _int_or_zero(routing.get("parent_routing_held")),
            "reasons": dict(routing.get("parent_route_reasons") or {}),
            "percent_eligible": routing.get("percent_parent_eligible"),
        },
        "placement": {
            "measured": bool(organisation.get("measured")),
            "correctly_organised": _int_or_zero(organisation.get("correctly_organised")),
            "incorrectly_organised": _int_or_zero(organisation.get("incorrectly_organised")),
            "unknown": _int_or_zero(organisation.get("unknown_placement")),
        },
        "source_to_vault": {
            "awaiting_move": _int_or_zero(membership.get("source_only_pending_move")),
            "note": "A pending Source track is not a completed movement.",
        },
        "subgenre": {
            "resolved": _int_or_zero(subgenre.get("resolved")),
            "unresolved": _int_or_zero(subgenre.get("unresolved")),
            "optional": True,
        },
        "core_completion": _core_completion(tracks, denominator),
        "tracks": _field_states(tracks),
        "durable_tracks": durable_tracks,
        "durable_errors": durable_errors,
        "safety": {
            "no_database_writes": True,
            "no_sheet_reads": True,
            "no_drive_calls": True,
            "no_network": True,
        },
        "limitations": list(report.get("limitations") or []),
    }


# ------------------------------------------------------------------------------------------------
# Plan
# ------------------------------------------------------------------------------------------------


def _classify_plan(
    plan: Mapping[str, Any],
    conflicts: Mapping[Tuple[str, str], Sequence[Mapping[str, Any]]],
    conflict_errors: Sequence[Mapping[str, str]],
) -> Dict[str, Any]:
    """Classify every proposed recovery field and build the safe subset."""
    records: List[Dict[str, Any]] = []
    safe_items: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    for item in plan.get("items") or []:
        fid = str(item.get("file_id") or "")
        safe_fields: Dict[str, Any] = {}
        for name, change in (item.get("fields") or {}).items():
            # A failed conflict lookup is fail-closed: every field is treated as conflicted.
            field_conflicts: Sequence[Mapping[str, Any]] = (
                [{"existing": "unknown", "incoming": "unknown"}]
                if conflict_errors
                else conflicts.get((fid, name), [])
            )
            record = classify_recovery(
                name,
                evidence_value=change.get("after"),
                resolved_value=change.get("before"),
                sheet_value=change.get("sheet_value") or "",
                decision=None,
                level=str(change.get("confidence") or ""),
                conflicts=field_conflicts,
                provider_allowed=True,
                identity_known=True,
            )
            entry = {
                "file_id": fid,
                "name": str(item.get("name") or ""),
                "field": name,
                "before": str(change.get("before") or ""),
                "after": str(change.get("after") or ""),
                "confidence": str(change.get("confidence") or ""),
                "provenance": list(change.get("provenance") or []),
                "evidence_category": str(change.get("category") or ""),
                **record,
            }
            records.append(entry)
            if record["safe_to_approve"]:
                safe_fields[name] = change
            else:
                excluded.append(
                    {
                        **entry,
                        "reason": record["detail"],
                        "requires": "a separate review approval for this class",
                    }
                )
        if safe_fields:
            clone = dict(item)
            clone["fields"] = safe_fields
            clone["sheet_proposals"] = [
                proposal
                for proposal in (item.get("sheet_proposals") or [])
                if str(proposal.get("field") or "") in safe_fields
            ]
            safe_items.append(clone)
    return {
        "records": records,
        "safe_items": safe_items,
        "excluded": excluded,
        "summary": summarize_recovery(records),
    }


def _safe_plan(plan: Mapping[str, Any], safe_items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """A real evidence-recovery plan for the safe subset, so its own apply gate accepts it."""
    subset = dict(plan)
    subset["items"] = [dict(item) for item in safe_items]
    projected: Counter = Counter()
    projected_new: Counter = Counter()
    for item in subset["items"]:
        for name, change in (item.get("fields") or {}).items():
            projected[name] += 1
            if not change.get("before") or not values_agree(
                name, change.get("before"), change.get("after")
            ):
                projected_new[name] += 1
    subset["projected_recovered_fields"] = {
        field: int(projected.get(field, 0)) for field in plan.get("fields") or []
    }
    subset["projected_newly_usable_fields"] = {
        field: int(projected_new.get(field, 0)) for field in plan.get("fields") or []
    }
    subset["counts"] = {
        **dict(plan.get("counts") or {}),
        "tracks_with_recovery": len(subset["items"]),
        "recoverable_fields": sum(projected.values()),
        "safe_subset": True,
    }
    subset["safety"] = {
        **dict(plan.get("safety") or {}),
        "safe_subset_only": True,
        "corrections_excluded": True,
        "conflicts_excluded": True,
        "already_persisted_excluded": True,
    }
    subset["plan_sha256"] = compute_recovery_plan_sha256(subset)
    return subset


def _step(
    name: str,
    *,
    mode: str,
    ready: bool,
    reason: str,
    counts: Mapping[str, Any],
    action: str,
    approval: Optional[Mapping[str, Any]] = None,
    detail: str = "",
) -> Dict[str, Any]:
    return {
        "step": name,
        "mode": mode,
        "ready": bool(ready),
        "reason": reason,
        "counts": dict(counts),
        "action": action,
        "approval": dict(approval or {}),
        "detail": detail,
    }


def plan_advancement(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    fields: Optional[Iterable[str]] = None,
    sheet_rows: Optional[Any] = None,
    sheet_summary: Optional[Mapping[str, Any]] = None,
    assessment: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read-only advancement plan with a filtered, digest-bound safe recovery plan."""
    current = dict(assessment or {}) or assess_library(
        db, config, scope=scope, sheet_summary=sheet_summary, now=now
    )
    in_scope = set((current.get("tracks") or {}).keys())
    plan = build_recovery_plan(
        db, config, scope=scope, fields=fields, sheet_rows=sheet_rows, now=now
    )
    conflicts, conflict_errors = _unresolved_conflict_map(
        db, [str(item.get("file_id") or "") for item in plan.get("items") or []]
    )
    classified = _classify_plan(plan, conflicts, conflict_errors)
    safe_plan = _safe_plan(plan, classified["safe_items"])
    safe_actions = sum(len(item.get("fields") or {}) for item in safe_plan["items"])
    safe_digest = str(safe_plan.get("plan_sha256") or "")

    identity_ids, identity_errors = _identity_gaps(db, in_scope)
    stale, stale_errors = _stale_acoustic_fields(db, in_scope)
    conflict_counts = {field: 0 for field in FIELD_ORDER}
    for (_fid, field), rows in conflicts.items():
        if field in conflict_counts:
            conflict_counts[field] += len(rows)

    metadata = dict(current.get("resolver_metadata") or {}).get("fields") or {}
    steps: List[Dict[str, Any]] = [
        _step(
            STEP_PERSIST_SAFE,
            mode=MODE_LOCAL_WRITE,
            ready=bool(safe_plan["items"]),
            reason=(
                f"{safe_actions} field(s) across {len(safe_plan['items'])} track(s) are ready to "
                "persist from cached evidence"
                if safe_plan["items"]
                else "no cached evidence is safe to persist without a review"
            ),
            counts={
                "tracks": len(safe_plan["items"]),
                "actions": safe_actions,
                "classes": classified["summary"]["classes"],
                "safe_total": classified["summary"]["safe_total"],
                "review_total": classified["summary"]["review_total"],
                "excluded_corrections": classified["summary"]["classes"][RECOVERY_CORRECTION],
                "excluded_conflicts": classified["summary"]["classes"][RECOVERY_CONFLICT_REVIEW],
                "excluded_already_persisted": classified["summary"]["classes"][
                    RECOVERY_ALREADY_PERSISTED
                ],
                "excluded_provider_restricted": classified["summary"]["classes"][
                    RECOVERY_PROVIDER_RESTRICTED
                ],
            },
            action="apply_recovery_plan(local field_decisions only)",
            approval={
                "required": "plan_sha256",
                "plan_sha256": safe_digest,
                "journal": "written before the first value",
            },
            detail=(
                "Safe classes only: existing_ready, newly_resolved, confidence_upgrade. Corrections, "
                "unresolved conflicts, provider-restricted and already-persisted values are excluded."
            ),
        ),
        _step(
            STEP_IDENTITY,
            mode=MODE_READ_ONLY,
            ready=bool(identity_ids) and not identity_errors,
            reason=(
                f"{len(identity_ids)} track(s) have no embedded artist or title"
                if not identity_errors
                else "the identity lookup failed: " + identity_errors[0]["error"]
            ),
            counts={"tracks": len(identity_ids), "sample_file_ids": identity_ids[:20]},
            action="targeted identity research (separate run)",
            detail="Duration alone is never accepted as a recording match.",
        ),
        _step(
            STEP_PARENT,
            mode=MODE_READ_ONLY,
            ready=bool(conflict_counts["genre"]) and not conflict_errors,
            reason=(
                f"{conflict_counts['genre']} unresolved parent-genre conflict(s) need review"
                if not conflict_errors
                else "the conflict lookup failed: " + conflict_errors[0]["error"]
            ),
            counts={
                "conflicts": conflict_counts["genre"],
                "routing_eligible": (current.get("parent_routing") or {}).get("eligible", 0),
                "routing_held": (current.get("parent_routing") or {}).get("held", 0),
                "reasons": (current.get("parent_routing") or {}).get("reasons", {}),
            },
            action="parent routing audit and review",
            detail="An unresolved parent genre never blocks an eligible BPM or key write.",
        ),
        _step(
            STEP_KEY,
            mode=MODE_READ_ONLY,
            ready=bool(
                _int_or_zero((metadata.get("key") or {}).get("unresolved"))
                or conflict_counts["key"]
                or stale["key"]
            ),
            reason=(
                f"{_int_or_zero((metadata.get('key') or {}).get('unresolved'))} track(s) have no "
                f"resolved key; {len(stale['key'])} need a targeted reanalysis; "
                f"{conflict_counts['key']} conflict(s)"
            ),
            counts={
                "unresolved": _int_or_zero((metadata.get("key") or {}).get("unresolved")),
                "stale_acoustic": len(stale["key"]),
                "conflicts": conflict_counts["key"],
                "sample_file_ids": stale["key"][:20],
            },
            action="targeted key evidence research",
        ),
        _step(
            STEP_BPM,
            mode=MODE_READ_ONLY,
            ready=bool(
                _int_or_zero((metadata.get("bpm") or {}).get("unresolved"))
                or conflict_counts["bpm"]
                or stale["bpm"]
            ),
            reason=(
                f"{_int_or_zero((metadata.get('bpm') or {}).get('unresolved'))} track(s) have no "
                f"resolved BPM; {len(stale['bpm'])} need a targeted reanalysis; "
                f"{conflict_counts['bpm']} conflict(s)"
            ),
            counts={
                "unresolved": _int_or_zero((metadata.get("bpm") or {}).get("unresolved")),
                "stale_acoustic": len(stale["bpm"]),
                "conflicts": conflict_counts["bpm"],
                "sample_file_ids": stale["bpm"][:20],
            },
            action="targeted BPM research and tempo resolution",
        ),
        _step(
            STEP_SUBGENRE,
            mode=MODE_READ_ONLY,
            ready=bool(_int_or_zero((current.get("subgenre") or {}).get("unresolved"))),
            reason=(
                f"{_int_or_zero((current.get('subgenre') or {}).get('unresolved'))} track(s) have no "
                "subgenre; this step is optional"
            ),
            counts={"unresolved": _int_or_zero((current.get("subgenre") or {}).get("unresolved"))},
            action="suggested subgenre workflow (optional, editable)",
            detail="Subgenre never gates parent routing and is never required.",
        ),
    ]

    result: Dict[str, Any] = {
        "version": ADVANCE_VERSION,
        "mode": "guided_advancement_plan",
        "generated_utc": _utc_iso(now),
        "scope": scope,
        "read_only": True,
        "writes": 0,
        "field_contract_version": FIELD_CONTRACT_VERSION,
        "steps": steps,
        "step_order": [step["step"] for step in steps],
        "safe_recovery_plan": safe_plan,
        "safe_plan_sha256": safe_digest,
        "recovery_classes": classified["summary"]["classes"],
        "recovery_summary": classified["summary"],
        "excluded_recovery": classified["excluded"],
        "recovery_records": classified["records"],
        "conflict_lookup_errors": conflict_errors,
        "assessment": {
            "denominator": current.get("denominator"),
            "core_completion": current.get("core_completion"),
            "inventory": current.get("inventory"),
            "research_terminal": current.get("research_terminal"),
            "parent_routing": current.get("parent_routing"),
        },
        "assessment_digest": _digest(
            {
                "denominator": current.get("denominator"),
                "core": current.get("core_completion"),
                "resolver": (current.get("resolver_metadata") or {}).get("by_field"),
                "durable": (current.get("durable_authority") or {}).get("by_field"),
            }
        ),
        "safety": {
            "no_sheet_writes": True,
            "no_drive_calls": True,
            "no_provider_calls": True,
            "no_database_writes": True,
            "corrections_require_review": True,
        },
        "limitations": [
            "This plan never writes. A local step needs its own approval digest.",
            "An external Google step is always refused here and needs its own separate approval.",
            "A safe field is not a correction: a differing stored value stays in review.",
        ],
    }
    return result


# ------------------------------------------------------------------------------------------------
# Before / after comparison
# ------------------------------------------------------------------------------------------------


def compare_advancement(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> Dict[str, Any]:
    """Compare two assessments by exact file ID and field. Regressions are named, not hidden."""
    old = before.get("tracks") or {}
    new = after.get("tracks") or {}
    old_durable = before.get("durable_tracks") or {}
    new_durable = after.get("durable_tracks") or {}
    details: List[Dict[str, Any]] = []
    counts = {
        "newly_resolved": _empty_field_map(),
        "corrected": _empty_field_map(),
        "unchanged": _empty_field_map(),
        "unresolved": _empty_field_map(),
        "regressed": _empty_field_map(),
    }
    durable_counts = {"gained": _empty_field_map(), "lost": _empty_field_map()}
    for fid in sorted(set(old) | set(new)):
        old_fields = old.get(fid) or {}
        new_fields = new.get(fid) or {}
        if not old_fields or not new_fields:
            details.append(
                {
                    "file_id": fid,
                    "field": "",
                    "outcome": "not_measured",
                    "reason": "the track is missing from one of the two assessments",
                }
            )
            continue
        for field in FIELD_ORDER:
            was = old_fields.get(field) or {}
            now = new_fields.get(field) or {}
            was_resolved = bool(was.get("resolved"))
            is_resolved = bool(now.get("resolved"))
            old_value = was.get("value")
            new_value = now.get("value")
            if was_resolved and not is_resolved:
                outcome = "regressed"
            elif was_resolved and is_resolved and old_value and new_value and not values_agree(
                field, old_value, new_value
            ):
                outcome = "corrected"
            elif not was_resolved and is_resolved:
                outcome = "newly_resolved"
            elif is_resolved:
                outcome = "unchanged"
            else:
                outcome = "unresolved"
            counts[outcome][field] += 1
            if outcome != "unchanged":
                details.append(
                    {
                        "file_id": fid,
                        "field": field,
                        "outcome": outcome,
                        "before": old_value,
                        "after": new_value,
                        "before_confidence": was.get("confidence"),
                        "after_confidence": now.get("confidence"),
                    }
                )
        for field in FIELD_ORDER:
            was_durable = str(((old_durable.get(fid) or {}).get(field) or {}).get("value") or "")
            is_durable = str(((new_durable.get(fid) or {}).get(field) or {}).get("value") or "")
            if not was_durable and is_durable:
                durable_counts["gained"][field] += 1
                details.append(
                    {
                        "file_id": fid,
                        "field": field,
                        "outcome": "durable_gained",
                        "before": "",
                        "after": is_durable,
                    }
                )
            elif was_durable and not is_durable:
                durable_counts["lost"][field] += 1
                details.append(
                    {
                        "file_id": fid,
                        "field": field,
                        "outcome": "durable_lost",
                        "before": was_durable,
                        "after": "",
                    }
                )
    core_before = int((before.get("core_completion") or {}).get("tracks_complete") or 0)
    core_after = int((after.get("core_completion") or {}).get("tracks_complete") or 0)
    regressions = [item for item in details if item["outcome"] == "regressed"]
    return {
        "version": ADVANCE_VERSION,
        "mode": "guided_advancement_comparison",
        "by_field": counts,
        "durable_by_field": durable_counts,
        "totals": {
            "newly_resolved": sum(counts["newly_resolved"].values()),
            "corrected": sum(counts["corrected"].values()),
            "unchanged": sum(counts["unchanged"].values()),
            "unresolved": sum(counts["unresolved"].values()),
            "regressed": sum(counts["regressed"].values()),
            "durable_gained": sum(durable_counts["gained"].values()),
            "durable_lost": sum(durable_counts["lost"].values()),
        },
        "core_completion_before": core_before,
        "core_completion_after": core_after,
        "core_completion_change": core_after - core_before,
        "has_regressions": bool(regressions),
        "regressions": regressions[:100],
        "details": details[:500],
        "note": (
            "A regression is a field that was resolved before the run and is not resolved after it. "
            "It is reported even when the total completion rose."
        ),
    }


# ------------------------------------------------------------------------------------------------
# Checkpoints
# ------------------------------------------------------------------------------------------------


def _checkpoint_payload(state: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in state.items() if key != "checkpoint_sha256"}


def save_checkpoint(path: Any, state: Mapping[str, Any], *, now: Optional[datetime] = None) -> str:
    """Write a digest-bound checkpoint atomically. Returns its digest."""
    target = Path(path)
    payload = {
        **_checkpoint_payload(dict(state)),
        "schema": CHECKPOINT_SCHEMA,
        "version": ADVANCE_VERSION,
        "saved_utc": _utc_iso(now),
    }
    payload["checkpoint_sha256"] = _digest(_checkpoint_payload(payload))
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(target)
    return str(payload["checkpoint_sha256"])


def load_checkpoint(path: Any) -> Dict[str, Any]:
    """Read a checkpoint and refuse it unless its digest and schema both match."""
    target = Path(path)
    if not target.is_file():
        raise RuntimeError(f"checkpoint not found: {target}")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"checkpoint is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("checkpoint is not a JSON object")
    if str(payload.get("schema") or "") != CHECKPOINT_SCHEMA:
        raise RuntimeError(
            f"checkpoint schema '{payload.get('schema')}' is not {CHECKPOINT_SCHEMA}"
        )
    expected = str(payload.get("checkpoint_sha256") or "")
    if not expected or _digest(_checkpoint_payload(payload)) != expected:
        raise RuntimeError("checkpoint digest does not match its content")
    return payload


# ------------------------------------------------------------------------------------------------
# Execution
# ------------------------------------------------------------------------------------------------


def _approval_digest(approvals: Mapping[str, Any], step: str) -> str:
    value = (approvals or {}).get(step)
    if value is None:
        value = (approvals or {}).get("plan_sha256")
    if isinstance(value, Mapping):
        value = value.get("plan_sha256") or value.get("sha256") or ""
    return str(value or "").strip()


def run_advancement(
    db: Any,
    config: Any,
    *,
    approvals: Optional[Mapping[str, Any]] = None,
    scope: str = "all",
    fields: Optional[Iterable[str]] = None,
    sheet_rows: Optional[Any] = None,
    journal_path: Optional[Any] = None,
    max_steps: int = 0,
    checkpoint_path: Optional[Any] = None,
    completed_steps: Optional[Iterable[str]] = None,
    now: Optional[datetime] = None,
    progress: bool = True,
) -> Dict[str, Any]:
    """Execute only approved steps. External Google steps are always refused here."""
    approvals = dict(approvals or {})
    already_done = {str(step) for step in (completed_steps or [])}
    plan = plan_advancement(db, config, scope=scope, fields=fields, sheet_rows=sheet_rows, now=now)
    steps = [step for step in plan["steps"] if step["step"] not in already_done]
    if int(max_steps) > 0:
        steps = steps[: int(max_steps)]

    before = assess_library(db, config, scope=scope, now=now)
    started = _utc_iso(now)
    results: List[Dict[str, Any]] = []
    counts = {"steps": len(steps), "applied": 0, "refused": 0, "read_only": 0, "skipped": 0, "failed": 0}
    database_writes = 0

    context = (
        live_progress.operation(
            config,
            "Guided advancement",
            operation_name="guided_advance",
            total=len(steps),
            detail=f"scope={scope}",
        )
        if progress
        else None
    )
    runner = context.__enter__() if context is not None else None
    try:
        if runner is not None:
            runner.set_stage("planning", total=len(steps), detail="steps selected")
        for index, step in enumerate(steps, start=1):
            name = step["step"]
            if step["mode"] == MODE_EXTERNAL_GOOGLE:
                reason = (
                    "external_write_requires_separate_approval: approve the Sheet/Drive plan digest "
                    "and run its own write command; this workflow never performs an external write"
                )
                results.append({**step, "state": STATE_REFUSED, "reason": reason})
                counts["refused"] += 1
                continue
            if step["mode"] == MODE_READ_ONLY:
                results.append(
                    {
                        **step,
                        "state": STATE_READ_ONLY,
                        "executed": False,
                        "reason": step["reason"],
                    }
                )
                counts["read_only"] += 1
                if runner is not None:
                    runner.set_stage(name, total=len(steps))
                    runner.item(name=name, advance=1)
                continue
            required = str((step.get("approval") or {}).get("plan_sha256") or "")
            given = _approval_digest(approvals, name)
            if not given:
                reason = (
                    "missing_approval: pass the approved plan_sha256 for this step "
                    f"({required[:12]}…)"
                )
                results.append({**step, "state": STATE_REFUSED, "reason": reason})
                counts["refused"] += 1
                continue
            if not required or given != required:
                reason = "approval_mismatch: the given digest does not match this plan"
                results.append({**step, "state": STATE_REFUSED, "reason": reason})
                counts["refused"] += 1
                continue
            if config.get_bool("DRY_RUN", True):
                reason = (
                    "DRY_RUN is true: local metadata writes are disabled. Set DRY_RUN=false to run "
                    "the approved local step."
                )
                results.append({**step, "state": STATE_REFUSED, "reason": reason})
                counts["refused"] += 1
                continue

            actions = int((step.get("counts") or {}).get("actions") or 0)
            if runner is not None:
                # The apply denominator is the number of approved actions, never the library size.
                runner.set_stage(name, total=actions)
            try:
                outcome = apply_recovery_plan(
                    db,
                    config,
                    plan["safe_recovery_plan"],
                    given,
                    journal_path=Path(journal_path) if journal_path else None,
                    now=now,
                )
            except RuntimeError as exc:
                results.append(
                    {**step, "state": STATE_REFUSED, "reason": f"refused_by_apply_gate: {exc}"}
                )
                counts["refused"] += 1
                if runner is not None:
                    runner.error(f"apply refused: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 - reported, never hidden
                results.append(
                    {**step, "state": STATE_FAILED, "reason": f"{type(exc).__name__}: {exc}"[:500]}
                )
                counts["failed"] += 1
                if runner is not None:
                    runner.error(f"apply failed: {exc}")
                continue

            recovered = dict(outcome.get("recovered_by_field") or {})
            applied_actions = int(sum(_int_or_zero(value) for value in recovered.values()))
            database_writes += applied_actions
            results.append(
                {
                    **step,
                    "state": STATE_APPLIED,
                    "executed": True,
                    "result": {
                        "status": str(outcome.get("status") or ""),
                        "manifest_id": str(outcome.get("manifest_id") or ""),
                        "recovered_by_field": recovered,
                        "previously_unavailable_now_usable": dict(
                            outcome.get("previously_unavailable_now_usable") or {}
                        ),
                        "already_applied": _int_or_zero(outcome.get("already_applied")),
                        "protected_blocked": len(outcome.get("blocked_protected") or []),
                    },
                }
            )
            counts["applied"] += 1
            if runner is not None:
                runner.set_progress(
                    processed=applied_actions,
                    counters={"recovered": applied_actions},
                    detail=f"{applied_actions} approved action(s) written",
                    force=True,
                )
        # Fail-closed wording: a run that applied nothing is not reported as a completed run.
        if runner is not None:
            if counts["applied"] or counts["read_only"]:
                runner.finish(
                    live_progress.STATE_COMPLETED,
                    detail=(
                        f"applied={counts['applied']} read_only={counts['read_only']} "
                        f"refused={counts['refused']} failed={counts['failed']}"
                    ),
                )
            elif counts["refused"] or counts["failed"]:
                reason = next(
                    (
                        str(item.get("reason") or "")
                        for item in results
                        if item.get("state") in (STATE_REFUSED, STATE_FAILED)
                    ),
                    "no step was executed",
                )
                # A refused run is reported as refused, never as cancelled or completed.
                runner.refuse(reason[:300], code="step_refused")
            else:
                runner.finish(live_progress.STATE_COMPLETED, detail="no step selected")
    except KeyboardInterrupt:
        if runner is not None:
            runner.finish(live_progress.STATE_INTERRUPTED, detail="interrupted by user")
        raise
    finally:
        if context is not None:
            context.__exit__(None, None, None)

    after = assess_library(db, config, scope=scope, now=now) if database_writes else None
    comparison = compare_advancement(before, after) if after else None
    improvement_measured = bool(
        comparison
        and (
            comparison["totals"]["newly_resolved"]
            or comparison["totals"]["corrected"]
            or comparison["totals"]["durable_gained"]
        )
    )
    result: Dict[str, Any] = {
        "version": ADVANCE_VERSION,
        "mode": "guided_advancement_run",
        "scope": scope,
        "started_utc": started,
        "finished_utc": _utc_iso(now),
        "plan_sha256": plan["safe_plan_sha256"],
        "assessment_digest": plan["assessment_digest"],
        "steps": results,
        "counts": counts,
        "before": plan["assessment"],
        "after": (
            {
                "core_completion": after.get("core_completion"),
                "resolver_metadata": after.get("resolver_metadata"),
                "durable_authority": after.get("durable_authority"),
            }
            if after
            else None
        ),
        "comparison": comparison,
        "improvement_measured": improvement_measured,
        "state": (
            STATE_APPLIED
            if counts["applied"]
            else (STATE_REFUSED if counts["refused"] and not counts["read_only"] else STATE_READ_ONLY)
        ),
        "refused_steps": [
            {"step": item["step"], "reason": item.get("reason", "")}
            for item in results
            if item.get("state") == STATE_REFUSED
        ],
        "safety": {
            "external_writes": 0,
            "sheet_writes": 0,
            "drive_writes": 0,
            "provider_calls": 0,
            "database_writes": database_writes,
        },
        "limitations": [
            "Only the safe recovery class is applied here; corrections and conflicts need review.",
            "An external Google write always needs its own separate approval and command.",
        ],
    }
    if checkpoint_path is not None:
        completed = sorted(already_done | {item["step"] for item in results if item.get("state") != STATE_FAILED})
        result["checkpoint"] = {
            "path": str(checkpoint_path),
            "completed_steps": completed,
            "sha256": save_checkpoint(
                checkpoint_path,
                {
                    "scope": scope,
                    "assessment_digest": plan["assessment_digest"],
                    "completed_steps": completed,
                    "steps": [
                        {"step": item["step"], "state": item.get("state", "")} for item in results
                    ],
                    "counts": counts,
                },
                now=now,
            ),
        }
    return result


def resume_advancement(
    db: Any,
    config: Any,
    *,
    checkpoint_path: Any,
    approvals: Optional[Mapping[str, Any]] = None,
    scope: str = "all",
    fields: Optional[Iterable[str]] = None,
    sheet_rows: Optional[Any] = None,
    journal_path: Optional[Any] = None,
    max_steps: int = 0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Resume from a verified checkpoint. A tampered checkpoint is refused, not trusted."""
    try:
        checkpoint = load_checkpoint(checkpoint_path)
    except RuntimeError as exc:
        return {
            "version": ADVANCE_VERSION,
            "mode": "guided_advancement_run",
            "state": STATE_REFUSED,
            "reason": f"checkpoint_rejected: {exc}",
            "counts": {"steps": 0, "applied": 0, "refused": 1, "read_only": 0, "skipped": 0},
            "steps": [],
            "safety": {"external_writes": 0, "database_writes": 0},
        }
    completed = [str(step) for step in (checkpoint.get("completed_steps") or [])]
    result = run_advancement(
        db,
        config,
        approvals=approvals,
        scope=scope or str(checkpoint.get("scope") or "all"),
        fields=fields,
        sheet_rows=sheet_rows,
        journal_path=journal_path,
        max_steps=max_steps,
        checkpoint_path=checkpoint_path,
        completed_steps=completed,
        now=now,
    )
    result["resumed_from"] = {
        "path": str(checkpoint_path),
        "completed_steps": completed,
    }
    return result


def advancement_summary_lines(result: Mapping[str, Any], limit: int = 8) -> List[str]:
    """Compact operator text for a menu or CLI entry point."""
    lines: List[str] = []
    if str(result.get("mode") or "") == "guided_advancement_plan":
        core = (result.get("assessment") or {}).get("core_completion") or {}
        lines.append(
            "Core metadata completion (BPM + key + parent genre): "
            f"{core.get('tracks_complete', 0)}/{core.get('denominator', 0)} "
            f"({core.get('percent_complete')}%)"
        )
        for step in result.get("steps") or []:
            lines.append(
                f"  {'READY ' if step.get('ready') else 'WAIT  '} {step['step']}: {step['reason']}"
            )
        lines.append(
            "Safe recovery: "
            + ", ".join(
                f"{name}={count}"
                for name, count in (result.get("recovery_classes") or {}).items()
                if count
            )
        )
        lines.append(f"Safe plan digest: {result.get('safe_plan_sha256', '')}")
        return lines
    counts = dict(result.get("counts") or {})
    lines.append(
        f"Guided advancement {result.get('state', '')}: applied={counts.get('applied', 0)} "
        f"refused={counts.get('refused', 0)} read_only={counts.get('read_only', 0)} "
        f"failed={counts.get('failed', 0)}"
    )
    for step in (result.get("steps") or [])[:limit]:
        lines.append(
            f"  {step['step']}: {step.get('state', '')}"
            + (f" — {step.get('reason', '')}" if step.get("state") == STATE_REFUSED else "")
        )
    comparison = result.get("comparison")
    if comparison:
        totals = comparison["totals"]
        lines.append(
            "Before/after: "
            f"newly resolved {totals['newly_resolved']}, corrected {totals['corrected']}, "
            f"unchanged {totals['unchanged']}, regressed {totals['regressed']}; "
            f"core completion {comparison['core_completion_before']} -> "
            f"{comparison['core_completion_after']}"
        )
    elif result.get("state") == STATE_REFUSED:
        lines.append("No improvement is claimed: nothing was applied.")
    return lines
