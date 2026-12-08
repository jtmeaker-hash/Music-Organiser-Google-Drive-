"""Shared, read-only metadata reconciliation across every acceptance surface (v2.2.2).

The library audit, dedicated key recovery, Sheet preview and routing planner intentionally make
different decisions:

* the audit describes *stored evidence* using the shared HIGH/MEDIUM resolver;
* key recovery adds identity, exact-file and licensed-persistence gates before a key is durable;
* the Sheet preview adds manual-lock protection and drift/write gates;
* the routing planner adds parent support, destination existence and approval gates.

Those stages may legitimately count differently. This module makes every difference attributable
instead of promoting weak evidence to make totals agree. It performs zero network calls and zero
writes and never reinterprets a value.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .key_recovery import collect_key_states
from .library_scope import SCOPE_ALL, normalize_scope
from .manual_state import build_manual_snapshot, snapshot_record
from .validation import DisplayField, field_is_resolved, plan_validation

METADATA_RECONCILIATION_VERSION = "v2.2.2"
FIELD_ORDER = ("genre", "subgenre", "bpm", "key")

CATEGORY_ACCEPTED = "accepted"
CATEGORY_LOCKED = "retained_user_lock"
CATEGORY_CONFLICT = "conflicting"
CATEGORY_PROVISIONAL = "provisional"
CATEGORY_RETAINED = "retained_unverified"
CATEGORY_MISSING = "missing"
CATEGORY_UNREADABLE = "unreadable_reason"


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _view(name: str, entry: Optional[Mapping[str, Any]]) -> DisplayField:
    data = dict(entry or {})
    return DisplayField(
        field=name,
        value=str(data.get("value") or ""),
        confidence=str(data.get("confidence") or ""),
        reason=str(data.get("reason") or ""),
        state=str(data.get("state") or ""),
        hint=str(data.get("hint") or ""),
    )


def _classify(
    name: str,
    entry: Mapping[str, Any],
    *,
    locked: bool,
    locked_value: str = "",
) -> Dict[str, Any]:
    view = _view(name, entry)
    reason = str(entry.get("reason") or "")
    state = str(entry.get("state") or "").upper()
    value = view.value or (locked_value if locked else "")
    resolved = field_is_resolved(name, view)
    if not value:
        category = CATEGORY_MISSING
    elif locked:
        category = CATEGORY_LOCKED
    elif state == "CONFLICT" or "conflict" in reason.casefold() or "disput" in reason.casefold():
        category = CATEGORY_CONFLICT
    elif state == "PROVISIONAL":
        category = CATEGORY_PROVISIONAL
    elif state == "RETAINED":
        category = CATEGORY_RETAINED
    elif resolved:
        category = CATEGORY_ACCEPTED
    else:
        category = CATEGORY_UNREADABLE
    return {
        "value": value,
        "confidence": view.confidence,
        "state": view.state,
        "reason": reason,
        "provenance": str(entry.get("provenance") or ""),
        "resolved": resolved,
        "category": category,
        "write_ready": bool(resolved and not locked),
        # A durable user lock is authoritative for routing even though it is never rewritten.
        "routing_ready": bool((resolved and not locked) or (locked and category == CATEGORY_LOCKED)),
    }


def _field_summary(records: Sequence[Mapping[str, Any]], name: str) -> Dict[str, Any]:
    category: Counter = Counter()
    confidence: Counter = Counter()
    reasons: Counter = Counter()
    write_ready = 0
    routing_ready = 0
    for record in records:
        item = (record.get("_reconciliation") or {}).get(name) or {}
        category[str(item.get("category") or CATEGORY_MISSING)] += 1
        if item.get("value"):
            confidence[str(item.get("confidence") or "unknown")] += 1
        if item.get("write_ready"):
            write_ready += 1
        if item.get("routing_ready"):
            routing_ready += 1
        if item.get("reason"):
            reasons[str(item["reason"])] += 1
    return {
        "field": name,
        "total": len(records),
        "with_value": sum(confidence.values()),
        "accepted_resolved": category.get(CATEGORY_ACCEPTED, 0),
        "retained_user_lock": category.get(CATEGORY_LOCKED, 0),
        "provisional": category.get(CATEGORY_PROVISIONAL, 0),
        "conflicting": category.get(CATEGORY_CONFLICT, 0),
        "retained_unverified": category.get(CATEGORY_RETAINED, 0),
        "missing": category.get(CATEGORY_MISSING, 0),
        "unreadable_reason": category.get(CATEGORY_UNREADABLE, 0),
        "write_ready": write_ready,
        "routing_ready": routing_ready,
        "by_confidence": dict(confidence.most_common()),
        "top_reasons": dict(reasons.most_common(12)),
    }


def build_metadata_reconciliation(
    db: Any,
    config: Any,
    *,
    scope: Any = SCOPE_ALL,
    file_ids: Optional[Sequence[str]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the read-only reconciliation report.

    Every key is cross-tabulated against the dedicated recovery state, so a count such as
    "337 audit-resolved versus 86 recovery-verified" becomes a table with explicit reasons rather
    than an unexplained discrepancy.
    """
    canonical = normalize_scope(scope, default=SCOPE_ALL)
    plan = plan_validation(db, config, scope=canonical, file_ids=file_ids, sample_limit=0)
    records_in = list(plan.get("records") or [])
    ids = [str(r.get("file_id")) for r in records_in if r.get("file_id")]
    snapshot = build_manual_snapshot(db, file_ids=ids)
    states = {s.file_id: s for s in collect_key_states(config, db, scope=canonical, file_ids=file_ids)}

    records: List[Dict[str, Any]] = []
    key_recovery_cross: Counter = Counter()
    key_recovery_examples: Dict[str, List[Dict[str, Any]]] = {}
    for record in records_in:
        fid = str(record.get("file_id") or "")
        manual = snapshot_record(snapshot, fid) or {}
        locked_fields = set(manual.get("locked_fields") or [])
        fields = record.get("fields") or {}
        reconciled = {
            name: _classify(
                name,
                fields.get(name) or {},
                locked=name in locked_fields,
                locked_value=str(manual.get(f"locked_{name}") or ""),
            )
            for name in FIELD_ORDER
        }
        key_state = states.get(fid)
        recovery_status = str(getattr(key_state, "status", "") or "not_evaluated")
        audit_resolved = bool((reconciled.get("key") or {}).get("resolved"))
        bucket = f"audit_{'resolved' if audit_resolved else 'unresolved'}__recovery_{recovery_status}"
        key_recovery_cross[bucket] += 1
        if audit_resolved != (recovery_status in ("verified", "locked")):
            reasons = list(getattr(key_state, "reasons", []) or []) if key_state else []
            key_recovery_examples.setdefault(bucket, []).append(
                {
                    "file_id": fid,
                    "audit_resolved": audit_resolved,
                    "recovery_status": recovery_status,
                    "audit_reason": str((reconciled.get("key") or {}).get("reason") or ""),
                    "recovery_acceptance_reason": str(
                        getattr(key_state, "acceptance_reason", "") or ""
                    ),
                    "recovery_reasons": reasons[:4],
                }
            )
        records.append(
            {
                "file_id": fid,
                "name": str(record.get("name") or ""),
                "parent_route_eligible": bool(record.get("parent_route_eligible")),
                "parent_route_reason": str(record.get("parent_route_reason") or ""),
                "destination_status": str(
                    ((record.get("parent_route_contract") or {}).get("destination_status"))
                    or ""
                ),
                "key_recovery_status": recovery_status,
                "_reconciliation": reconciled,
            }
        )

    summaries = {name: _field_summary(records, name) for name in FIELD_ORDER}
    locked_total = sum(1 for r in records if (r["_reconciliation"].get("genre") or {}).get("category") == CATEGORY_LOCKED
                       or (r["_reconciliation"].get("subgenre") or {}).get("category") == CATEGORY_LOCKED)
    routing_ready = sum(1 for r in records if r.get("parent_route_eligible"))
    nested_supported = any(
        "nested" in str((r.get("destination_status") or "")).casefold()
        or "nested" in str((r.get("parent_route_reason") or "")).casefold()
        for r in records
    )

    key_cross_explanations = {
        "audit_resolved__recovery_verified": (
            "same key accepted by both stored-evidence resolution and the dedicated identity/"
            "persistence-gated recovery"
        ),
        "audit_resolved__recovery_locked": (
            "audit value is present but the durable USER_LOCKED key is authoritative"
        ),
        "audit_resolved__recovery_provisional": (
            "stored evidence resolves the key, but recovery requires exact-file or identity-verified "
            "evidence with licensed persistence; retained for review, not promoted"
        ),
        "audit_resolved__recovery_conflict": (
            "stored evidence resolves a value while independent sources disagree; recovery holds it"
        ),
        "audit_resolved__recovery_missing": (
            "the audit count includes a value the dedicated recovery does not accept as recording-level "
            "key evidence"
        ),
        "audit_unresolved__recovery_verified": (
            "recovery found identity-verified evidence that the audit's display resolver did not accept; "
            "inspect for a resolver gap rather than assuming the higher count is correct"
        ),
    }

    report: Dict[str, Any] = {
        "version": METADATA_RECONCILIATION_VERSION,
        "generated_utc": _utc_iso(now),
        "scope": canonical,
        "read_only": True,
        "network_requests": 0,
        "db_mutations": 0,
        "records_evaluated": len(records),
        "fields": summaries,
        "classification": {
            "locked_records": locked_total,
            "routing_ready": routing_ready,
            "routing_blocked": len(records) - routing_ready,
            "nested_routing_supported": True,
            "nested_evidence_seen": nested_supported,
        },
        "key_reconciliation": {
            "audit_resolved": int(summaries["key"]["accepted_resolved"] + summaries["key"]["retained_user_lock"]),
            "recovery_verified_or_locked": sum(
                count for bucket, count in key_recovery_cross.items()
                if bucket.endswith("recovery_verified") or bucket.endswith("recovery_locked")
            ),
            "cross_tab": dict(sorted(key_recovery_cross.items())),
            "explanations": key_cross_explanations,
            "examples": {bucket: rows[:5] for bucket, rows in sorted(key_recovery_examples.items())},
            "policy": (
                "Different acceptance stages are expected to count differently. A key is only durable "
                "when identity, exact-file or licensed-persistence evidence passes; weak evidence is "
                "never promoted to make counters agree."
            ),
        },
        "write_vs_review": {
            "writable_metadata_fields": {
                name: {
                    "write_ready": summary["write_ready"],
                    "excluded_locked": summary["retained_user_lock"],
                    "excluded_conflict": summary["conflicting"],
                    "excluded_provisional": summary["provisional"],
                }
                for name, summary in summaries.items()
            },
            "note": (
                "Write-ready counts exclude manual locks, conflicts and provisional values. Review and "
                "provenance cells are reported separately from writable metadata."
            ),
        },
        "records": records,
        "limitations": [
            "This report reads stored evidence only; it makes no provider, audio or Sheet request.",
            "Counts describe acceptance stages, not accuracy; accuracy needs independent reference labels.",
            "Sheet write readiness is a resolver view, not an authorization; the existing preview/digest gates still apply.",
        ],
    }
    return report
