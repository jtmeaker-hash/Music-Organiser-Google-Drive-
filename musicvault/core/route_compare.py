"""Exact-ID comparison of a validation export and a move-plan export (v2.1.6).

The v2.1.5 device evidence showed a validation export with 190 parent-route-eligible pending source
records and a live move plan with 99 parent-only proposals, 110 holds and 19 records outside planner
scope. Comparing totals cannot say *why* an individual track diverged. This module joins the two
exports by exact stable Drive ID and classifies every overlap, so a device run can attribute each
difference to a specific planner hold instead of guessing.

It is deliberately offline: it reads two parsed JSON objects, never contacts Drive/Sheets, and never
treats a missing record as a contradiction. File IDs are kept in the local report; the summary
counts are safe to publish.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

REPORT_VERSION = "1.0"

# Planner hold reasons that explain a validation-eligible track, in precedence order.
_HOLD_CATEGORY = {
    "missing_genre_evidence": "planner_missing_parent",
    "conflicting_evidence": "planner_conflict",
    "provisional_requires_track_review": "planner_requires_corroboration",
    "missing_destination_folder": "planner_missing_destination",
    "ambiguous_destination_folder": "planner_ambiguous_destination",
    "destination_not_allowlisted": "planner_destination_not_allowlisted",
    "destination_equals_source": "planner_destination_equals_source",
    "unexpected_parent": "planner_unexpected_parent",
    "text_only_identity": "planner_identity_unverified",
    "incompatible_genre_subgenre_pair": "planner_incompatible_pair",
    "not_in_inventory": "planner_not_in_inventory",
    "stale_or_quarantined": "planner_stale_or_quarantined",
    "not_in_live_source": "planner_not_in_live_source",
}


def _index_plan(plan: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """One row per exact ID the plan evaluated, with its planner-side state."""
    out: Dict[str, Dict[str, Any]] = {}
    for item in plan.get("items") or []:
        fid = str(item.get("file_id") or "")
        if fid:
            out[fid] = {"state": "executable_item", "reason": "", "parent": item.get("destination_name"), "record": item}
    preview = plan.get("parent_route_preview") or {}
    for proposal in preview.get("proposals") or []:
        fid = str(proposal.get("file_id") or "")
        if fid and fid not in out:
            out[fid] = {
                "state": "parent_proposal",
                "reason": str(proposal.get("destination_status") or ""),
                "parent": proposal.get("parent_genre"),
                "record": proposal,
            }
    for hold in plan.get("holds") or []:
        fid = str(hold.get("file_id") or "")
        if fid and fid not in out:
            out[fid] = {
                "state": "hold",
                "reason": str(hold.get("reason") or ""),
                "parent": "",
                "record": hold,
            }
    return out


def _index_records(payload: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    records = payload.get("records")
    if records is None:
        records = payload.get("tracks") or []
    out: Dict[str, Dict[str, Any]] = {}
    for record in records or []:
        fid = str(record.get("file_id") or "")
        if fid:
            out[fid] = record
    return out


def classify_pair(validation: Mapping[str, Any], plan_state: Mapping[str, Any]) -> str:
    """Explain one ID: did the validation-side eligibility survive into the planner?"""
    eligible = bool(validation.get("parent_route_eligible"))
    state = str(plan_state.get("state") or "")
    if not eligible:
        return "validation_not_eligible"
    if state in ("executable_item", "parent_proposal"):
        return "consistent"
    if state == "hold":
        return _HOLD_CATEGORY.get(str(plan_state.get("reason") or ""), "planner_other_hold")
    return "not_in_live_plan_scope"


def divergence_class(category: str) -> str:
    """Group a category by what the difference actually tells the reader.

    Only ``planner_*`` categories and unexplained categories are divergences between the two
    exports. ``validation_not_eligible`` describes a record the validation side itself did not deem
    eligible, and ``not_in_live_plan_scope`` is a known scope boundary, so neither is evidence of a
    routing conflict.
    """
    name = str(category or "")
    if name == "consistent":
        return "consistent"
    if name == "validation_not_eligible":
        return "outside_validation_routing_scope"
    if name == "not_in_live_plan_scope":
        return "outside_live_plan_scope"
    if name.startswith("planner_"):
        return "planner_hold"
    return "unexplained_divergence"


def compare_exports(validation: Mapping[str, Any], plan: Mapping[str, Any], *, sample_limit: int = 25) -> Dict[str, Any]:
    """Join two exports by exact ID and classify every difference.

    ``sample_limit`` caps each category's sample list; totals are always complete. A record present
    in only one export is reported as scoped-out, never as a mismatch.
    """
    validation_records = _index_records(validation)
    plan_rows = _index_plan(plan)
    rows: List[Dict[str, Any]] = []
    categories: Dict[str, int] = {}
    samples: Dict[str, List[Dict[str, Any]]] = {}

    for fid, record in validation_records.items():
        plan_state = plan_rows.get(fid) or {"state": "not_in_plan_scope", "reason": "", "parent": "", "record": {}}
        category = classify_pair(record, plan_state)
        categories[category] = categories.get(category, 0) + 1
        row = {
            "file_id": fid,
            "name": str(record.get("name") or ""),
            "validation_parent": str(
                (record.get("accepted_parent") or "")
                or ((record.get("genre") or {}).get("value") if isinstance(record.get("genre"), dict) else "")
            ),
            "validation_confidence": str(
                (record.get("genre_confidence") or "")
                or ((record.get("genre") or {}).get("confidence") if isinstance(record.get("genre"), dict) else "")
            ),
            "validation_parent_route_eligible": bool(record.get("parent_route_eligible")),
            "plan_state": str(plan_state.get("state") or ""),
            "plan_reason": str(plan_state.get("reason") or ""),
            "plan_parent": str(plan_state.get("parent") or ""),
            "category": category,
        }
        if category != "consistent":
            rows.append(row)
            bucket = samples.setdefault(category, [])
            if len(bucket) < sample_limit:
                bucket.append(row)

    plan_only = [fid for fid in plan_rows if fid not in validation_records]
    plan_only_categories: Dict[str, int] = {}
    for fid in plan_only:
        state = plan_rows[fid]["state"]
        label = f"plan_only_{state}"
        plan_only_categories[label] = plan_only_categories.get(label, 0) + 1

    total = len(validation_records)
    consistent = categories.get("consistent", 0)
    grouped: Dict[str, int] = {}
    planner_holds: Dict[str, int] = {}
    unexplained: Dict[str, int] = {}
    for category, count in categories.items():
        bucket = divergence_class(category)
        grouped[bucket] = grouped.get(bucket, 0) + count
        if bucket == "planner_hold":
            planner_holds[category] = count
        elif bucket == "unexplained_divergence":
            unexplained[category] = count
    return {
        "report_version": REPORT_VERSION,
        "mode": "read_only_export_comparison",
        "write_performed": False,
        "generated_from": {
            "validation_records": total,
            "plan_rows": len(plan_rows),
            "plan_items": len(plan.get("items") or []),
            "plan_parent_proposals": len((plan.get("parent_route_preview") or {}).get("proposals") or []),
            "plan_holds": len(plan.get("holds") or []),
        },
        "counts": {
            "validation_records": total,
            "consistent": consistent,
            "differing": total - consistent,
            "not_in_plan_scope": categories.get("not_in_live_plan_scope", 0),
            "validation_not_eligible": categories.get("validation_not_eligible", 0),
            "planner_holds": sum(planner_holds.values()),
            "unexplained_divergence": sum(unexplained.values()),
            "not_a_divergence": grouped.get("outside_validation_routing_scope", 0)
            + grouped.get("outside_live_plan_scope", 0),
            "plan_only_exact_ids": len(plan_only),
        },
        "divergence": {
            "outside_validation_routing_scope": grouped.get("outside_validation_routing_scope", 0),
            "outside_live_plan_scope": grouped.get("outside_live_plan_scope", 0),
            "planner_hold_total": sum(planner_holds.values()),
            "planner_holds": {k: planner_holds[k] for k in sorted(planner_holds)},
            "unexplained_total": sum(unexplained.values()),
            "unexplained": {k: unexplained[k] for k in sorted(unexplained)},
            "interpretation": (
                "Only planner holds and unexplained categories are differences between the two "
                "exports. A record the validation side did not deem eligible, or one outside the "
                "live plan listing, is a scope boundary and is not reported as a conflict."
            ),
        },
        "categories": {k: categories[k] for k in sorted(categories)},
        "plan_only_categories": {k: plan_only_categories[k] for k in sorted(plan_only_categories)},
        "samples": {k: samples[k] for k in sorted(samples)},
        "rows": rows,
        "notes": [
            "A track absent from the plan export is 'not_in_live_plan_scope', not a proven contradiction: "
            "the plan only evaluates the live listed scope.",
            "A planner hold is a decision, not an error: read the category before changing evidence or policy.",
            "File IDs are kept local; publish only the counts.",
            "Exports are historical snapshots. Rebuild both after any evidence or policy change.",
        ],
    }


def summarize(comparison: Mapping[str, Any]) -> Sequence[str]:
    """Short lines for the CLI."""
    counts = comparison.get("counts") or {}
    divergence = comparison.get("divergence") or {}
    lines = [
        f"validation records: {counts.get('validation_records', 0)}",
        f"consistent: {counts.get('consistent', 0)}",
        f"differing: {counts.get('differing', 0)}",
        "  not a divergence (scope boundaries): "
        f"validation not eligible {divergence.get('outside_validation_routing_scope', 0)}, "
        f"outside live plan scope {divergence.get('outside_live_plan_scope', 0)}",
        f"  planner holds: {divergence.get('planner_hold_total', 0)}",
    ]
    for category, count in (divergence.get("planner_holds") or {}).items():
        lines.append(f"    {category}: {count}")
    unexplained = divergence.get("unexplained") or {}
    if unexplained:
        lines.append(f"  unexplained divergence: {divergence.get('unexplained_total', 0)}")
        for category, count in unexplained.items():
            lines.append(f"    {category}: {count}")
    elif not divergence.get("planner_hold_total"):
        lines.append("  no routing divergence: the remaining differences are scope boundaries")
    return lines
