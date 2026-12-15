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


def _reason_indicates_conflict(reason: str) -> bool:
    """Return True when ``reason`` describes an actual conflict rather than absence of conflict.

    Explicitly ignores negated phrases such as ``no material conflict`` (used by the HDRR
    preferred subgenre policy when a subgenre is accepted cleanly).
    """
    low = str(reason or "").casefold()
    if not low:
        return False
    for negation in ("no material conflict", "no conflict", "without conflict", "non-conflicting"):
        low = low.replace(negation, "")
    return "conflict" in low or "disput" in low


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
    elif state == "CONFLICT" or (not resolved and _reason_indicates_conflict(reason)):
        category = CATEGORY_CONFLICT
    elif resolved:
        category = CATEGORY_ACCEPTED
    elif state == "PROVISIONAL":
        category = CATEGORY_PROVISIONAL
    elif state == "RETAINED":
        category = CATEGORY_RETAINED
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
        "write_ready": bool(resolved and not locked and category == CATEGORY_ACCEPTED),
        # A durable user lock is authoritative for routing even though it is never rewritten.
        "routing_ready": bool((resolved and not locked and category == CATEGORY_ACCEPTED) or (locked and category == CATEGORY_LOCKED)),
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


def build_sheet_authority_reconciliation(
    db: Any,
    config: Any,
    *,
    sheet_plan: Optional[Mapping[str, Any]] = None,
    metadata_report: Optional[Mapping[str, Any]] = None,
    execution_result: Optional[Mapping[str, Any]] = None,
    scope: Any = SCOPE_ALL,
    file_ids: Optional[Sequence[str]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Per-exact-ID, per-field reconciliation across audit, durable state, key recovery, Sheet planner, routing and execution.

    Read-only: zero network calls, zero database mutations. Keeps metadata writes, type-only
    repairs, supporting review/provenance cells and actual execution strictly separate so no
    count is double-counted or conflated across stages.
    """
    from .field_contract import load_field_authority

    meta = (
        dict(metadata_report)
        if metadata_report is not None
        else build_metadata_reconciliation(db, config, scope=scope, file_ids=file_ids, now=now)
    )
    meta_records = {str(r.get("file_id") or ""): r for r in (meta.get("records") or []) if r.get("file_id")}
    plan = dict(sheet_plan or {})
    plan_rows_by_id = {
        str(r.get("file_id") or ""): r for r in (plan.get("rows") or []) if r.get("file_id")
    }
    plan_holds_terms: Dict[tuple, Dict[str, Any]] = {}
    for entry in ((plan.get("holds") or {}).get("terms_held_candidates") or []):
        plan_holds_terms[(str(entry.get("file_id") or ""), str(entry.get("field") or ""))] = entry
    plan_holds_disc: Dict[tuple, Dict[str, Any]] = {}
    for entry in ((plan.get("holds") or {}).get("discrepancies_held_for_review") or []):
        plan_holds_disc[(str(entry.get("file_id") or ""), str(entry.get("field") or ""))] = entry
    plan_holds_auth: Dict[tuple, Dict[str, Any]] = {}
    for entry in (plan.get("authority_held") or []):
        plan_holds_auth[(str(entry.get("file_id") or ""), str(entry.get("field") or ""))] = entry

    executed_written_ids: set = set()
    if execution_result:
        for item in (execution_result.get("items") or []):
            if str(item.get("state") or "") in ("written", "already_applied"):
                executed_written_ids.add(str(item.get("file_id") or ""))

    all_ids = sorted(set(meta_records) | set(plan_rows_by_id))
    if file_ids is not None:
        wanted = {str(fid).strip() for fid in file_ids if str(fid).strip()}
        all_ids = [fid for fid in all_ids if fid in wanted]

    authority = load_field_authority(db, all_ids, include_acoustic=False)
    decisions_map = authority.get("decisions") or {}
    locks_map = authority.get("locks") or {}
    conflicts_map = authority.get("conflicts") or {}
    key_states = {
        s.file_id: s
        for s in collect_key_states(config, db, scope=normalize_scope(scope, default=SCOPE_ALL), file_ids=all_ids or None)
    }

    field_counters: Dict[str, Dict[str, int]] = {
        name: {
            "total_tracks": 0,
            "available_value": 0,
            "accepted": 0,
            "provisional": 0,
            "conflict": 0,
            "existing_preserved": 0,
            "newly_written_proposal": 0,
            "type_only_repair": 0,
            "licensing_hold": 0,
            "manual_lock": 0,
            "review_only": 0,
            "actual_execution": 0,
        }
        for name in FIELD_ORDER
    }

    records_out: List[Dict[str, Any]] = []
    for fid in all_ids:
        mr = meta_records.get(fid) or {}
        pr = plan_rows_by_id.get(fid) or {}
        fc_by_field = {
            str(fc.get("field") or ""): fc for fc in (pr.get("field_changes") or []) if fc.get("field")
        }
        ks = key_states.get(fid)
        row_fields: Dict[str, Dict[str, Any]] = {}
        for name in FIELD_ORDER:
            ctr = field_counters[name]
            ctr["total_tracks"] += 1
            m_entry = ((mr.get("_reconciliation") or {}).get(name)) or {}
            m_cat = str(m_entry.get("category") or CATEGORY_MISSING)
            m_val = str(m_entry.get("value") or "")
            dur = (decisions_map.get(fid) or {}).get(name) or {}
            lock = (locks_map.get(fid) or {}).get(name) or {}
            db_confs = (conflicts_map.get(fid) or {}).get(name) or []
            fc = fc_by_field.get(name)
            terms_h = plan_holds_terms.get((fid, name))
            disc_h = plan_holds_disc.get((fid, name))
            auth_h = plan_holds_auth.get((fid, name))
            kr_status = str(getattr(ks, "status", "") or "") if name == "key" else ""

            is_locked = bool(lock) or m_cat == CATEGORY_LOCKED or str(dur.get("state") or "").upper() in (
                "USER_LOCKED",
                "MANUAL_OVERRIDE",
                "MANUAL",
            )
            is_conflict = (
                m_cat == CATEGORY_CONFLICT
                or bool(db_confs)
                or (name == "key" and kr_status == "conflict")
                or bool(auth_h and "conflict" in str(auth_h.get("code") or ""))
            )
            is_type_repair = bool(fc and fc.get("type_only_repair"))
            is_new_proposal = bool(fc and not fc.get("type_only_repair"))
            is_licensing_hold = bool(terms_h)
            is_existing_preserved = bool(disc_h)
            is_executed = bool(fid in executed_written_ids and (is_new_proposal or is_type_repair))

            if m_val or str(dur.get("value") or "") or (fc and fc.get("after")):
                ctr["available_value"] += 1
            if m_cat == CATEGORY_ACCEPTED and not is_conflict:
                ctr["accepted"] += 1
            if m_cat == CATEGORY_PROVISIONAL or (name == "key" and kr_status == "provisional"):
                ctr["provisional"] += 1
            if is_conflict:
                ctr["conflict"] += 1
            if is_locked:
                ctr["manual_lock"] += 1
            if is_licensing_hold:
                ctr["licensing_hold"] += 1
            if is_existing_preserved:
                ctr["existing_preserved"] += 1
            if is_new_proposal:
                ctr["newly_written_proposal"] += 1
            if is_type_repair:
                ctr["type_only_repair"] += 1
            if not is_new_proposal and not is_type_repair and (m_val or is_conflict or is_licensing_hold or is_existing_preserved):
                ctr["review_only"] += 1
            if is_executed:
                ctr["actual_execution"] += 1

            persistence_reason = ""
            if is_new_proposal:
                persistence_reason = "proposed_write"
            elif is_type_repair:
                persistence_reason = "proposed_type_only_repair"
            elif is_locked:
                persistence_reason = "manual_lock"
            elif auth_h:
                persistence_reason = str(auth_h.get("code") or "authority_held")
            elif is_licensing_hold:
                persistence_reason = "provider_terms_not_cleared"
            elif is_existing_preserved:
                persistence_reason = "existing_sheet_value_preserved"
            elif is_conflict:
                persistence_reason = "key_recovery_conflict" if (name == "key" and kr_status == "conflict") else "conflicting_evidence"
            elif m_cat == CATEGORY_ACCEPTED:
                persistence_reason = "audit_resolved_not_proposed_in_plan"
            else:
                persistence_reason = m_cat

            row_fields[name] = {
                "audit_value": m_val,
                "audit_category": m_cat,
                "audit_write_ready": bool(m_entry.get("write_ready")),
                "audit_reason": str(m_entry.get("reason") or ""),
                "durable_value": str(dur.get("value") or ""),
                "durable_state": str(dur.get("state") or ""),
                "durable_level": str(dur.get("level") or ""),
                "manual_locked": is_locked,
                "key_recovery_status": kr_status if name == "key" else "",
                "sheet_proposed": bool(fc),
                "sheet_after": str(fc.get("after") or "") if fc else "",
                "sheet_value_type": str(fc.get("value_type") or "") if fc else "",
                "sheet_type_only_repair": is_type_repair,
                "persistence_reason": persistence_reason,
                "actual_executed": is_executed,
            }
        records_out.append(
            {
                "file_id": fid,
                "name": str(mr.get("name") or pr.get("track_name") or ""),
                "row_num": int(pr.get("row_num") or 0),
                "routing_eligible": bool(mr.get("parent_route_eligible")),
                "routing_reason": str(mr.get("parent_route_reason") or ""),
                "destination_status": str(mr.get("destination_status") or ""),
                "fields": row_fields,
            }
        )

    plan_summary = {
        "present": bool(plan),
        "plan_version": int(plan.get("plan_version") or 0),
        "plan_sha256": str(plan.get("plan_sha256") or ""),
        "row_count": int(plan.get("row_count") or 0),
        "metadata_field_writes": int(plan.get("metadata_field_writes") or 0),
        "type_only_repair_writes": int(plan.get("type_only_repair_writes") or 0),
        "review_cell_writes": int(plan.get("review_cell_writes") or 0),
        "total_cell_writes": int(plan.get("cell_count") or 0),
        "executable": bool(plan.get("executable", False)),
    }
    return {
        "version": METADATA_RECONCILIATION_VERSION,
        "generated_utc": _utc_iso(now),
        "read_only": True,
        "network_requests": 0,
        "db_mutations": 0,
        "records_evaluated": len(records_out),
        "fields": field_counters,
        "sheet_plan": plan_summary,
        "routing": dict(meta.get("classification") or {}),
        "key_reconciliation": dict(meta.get("key_reconciliation") or {}),
        "records": records_out,
    }


def compare_sheet_plans(
    old_plan: Mapping[str, Any], new_plan: Mapping[str, Any]
) -> Dict[str, Any]:
    """Compute exact-ID, per-field deltas between an old master Sheet plan and a new master Sheet plan."""
    def _index(plan_obj: Mapping[str, Any]) -> Dict[tuple, Dict[str, Any]]:
        out: Dict[tuple, Dict[str, Any]] = {}
        for row in plan_obj.get("rows") or []:
            fid = str(row.get("file_id") or "")
            for fc in row.get("field_changes") or []:
                field = str(fc.get("field") or "")
                out[(fid, field)] = {
                    "file_id": fid,
                    "row_num": int(row.get("row_num") or 0),
                    "track_name": str(row.get("track_name") or ""),
                    "field": field,
                    "before": str(fc.get("before") or ""),
                    "after": str(fc.get("after") or ""),
                    "value_type": str(fc.get("value_type") or ""),
                    "before_value_type": str(fc.get("before_value_type") or ""),
                    "type_only_repair": bool(fc.get("type_only_repair", False)),
                    "confidence": str(fc.get("confidence") or ""),
                    "reason": str(fc.get("reason") or ""),
                }
        return out

    old_idx = _index(old_plan)
    new_idx = _index(new_plan)
    new_auth_holds = {
        (str(h.get("file_id") or ""), str(h.get("field") or "")): h
        for h in (new_plan.get("authority_held") or [])
    }

    added: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    changed: List[Dict[str, Any]] = []
    unchanged_value_type_upgraded = 0
    unchanged_identical = 0

    for key in sorted(set(old_idx) | set(new_idx)):
        o = old_idx.get(key)
        n = new_idx.get(key)
        if o is None and n is not None:
            added.append(n)
        elif n is None and o is not None:
            hold_info = new_auth_holds.get(key) or {}
            removed.append(
                {
                    **o,
                    "removed_code": str(hold_info.get("code") or ""),
                    "removed_reason": str(hold_info.get("reason") or ""),
                }
            )
        elif o is not None and n is not None:
            if o["after"] != n["after"] or o["before"] != n["before"] or o["type_only_repair"] != n["type_only_repair"]:
                changed.append({"old": o, "new": n})
            elif o["value_type"] != n["value_type"]:
                unchanged_value_type_upgraded += 1
            else:
                unchanged_identical += 1

    per_field_delta: Dict[str, Dict[str, int]] = {}
    for field in FIELD_ORDER:
        old_c = sum(1 for k in old_idx if k[1] == field)
        new_c = sum(1 for k in new_idx if k[1] == field)
        per_field_delta[field] = {
            "old": old_c,
            "new": new_c,
            "delta": new_c - old_c,
            "added": sum(1 for x in added if x["field"] == field),
            "removed": sum(1 for x in removed if x["field"] == field),
            "changed": sum(1 for x in changed if x["new"]["field"] == field),
        }

    return {
        "old_plan_sha256": str(old_plan.get("plan_sha256") or ""),
        "new_plan_sha256": str(new_plan.get("plan_sha256") or ""),
        "old_total_field_changes": len(old_idx),
        "new_total_field_changes": len(new_idx),
        "unchanged_identical": unchanged_identical,
        "unchanged_value_type_upgraded": unchanged_value_type_upgraded,
        "per_field": per_field_delta,
        "added": added,
        "removed": removed,
        "changed": changed,
    }
