"""Field-level Master Sheet planning (v2.2.5, Workstream F).

Production finding (v2.2.4): the Master Sheet planner proposed 730 writes across 676 tracks -- 651
BPM, 79 key, zero parent genre and zero subgenre. 725 of those values already matched previously
resolved metadata, five BPM proposals had conflicting resolver states, and acoustic key decisions
were represented as catalogue provenance. The planner also treated an existing populated cell as if
it were a manual lock, so an incorrect machine value could never be corrected.

This module plans one field at a time:

* BPM, key, parent genre and subgenre each have their own update eligibility. An optional subgenre
  never prevents an unrelated BPM or key write.
* An existing populated cell is classified as ``correct``, ``incorrect_machine_value`` or
  ``manual_override_preserved``. A machine value is never assumed correct and never treated as a lock.
* A manual lock or manual decision is preserved and reported, never overwritten.
* Every proposal states current, proposed and previously resolved values, plus confidence, source
  and hold reason.
* Duplicate writes are impossible: one proposal per file and field, and a repeated proposal is
  dropped with a named reason.
* Restricted provider data is never proposed for a write.
* The Suggested Subgenre column is a separate advisory field. It never replaces User Subgenre, and
  suggestion display eligibility is separate from accepted metadata and from file movement.

The module is pure: it plans, it does not write.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .authority_contract import FIELDS, field_authority
from .field_contract import values_agree
from .genre_diagnostics import is_placeholder_value

SHEET_PLAN_VERSION = "v2.2.6_sheet_field_plan"

PROPOSAL_CATEGORY_PLACEHOLDER = "placeholder_replacement"

STATE_MISSING = "missing"
STATE_CORRECT = "correct"
STATE_INCORRECT_MACHINE = "incorrect_machine_value"
STATE_MANUAL_PRESERVED = "manual_override_preserved"
STATE_HELD_CONFLICT = "held_conflict"
STATE_HELD_AUTHORITY = "held_authority_unreadable"
STATE_RESTRICTED = "provider_restricted"
STATE_NO_VALUE = "no_resolved_value"
STATE_PLACEHOLDER = "placeholder_replacement"
STATE_ADVISORY = "advisory_only"

PROPOSAL_WRITE = "write"
PROPOSAL_HOLD = "hold"
PROPOSAL_NONE = "none"

# Sheet columns maintained by the subgenre workflow. The advisory column is separate by design.
SUBGENRE_COLUMNS = (
    "User Subgenre",
    "Suggested Subgenre",
    "Subgenre Source",
    "Subgenre Sync Status",
)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def classify_cell(
    *,
    field: str,
    sheet_value: Any,
    resolved_value: Any,
    manual_lock: Optional[Mapping[str, Any]] = None,
    manual_decision: bool = False,
    machine_generated: bool = True,
    conflicts: Sequence[Mapping[str, Any]] = (),
    authority_read_ok: bool = True,
    provider_allowed: bool = True,
    suggestion: Any = "",
) -> Dict[str, Any]:
    """Classify one existing Sheet cell against the resolved value."""
    name = _text(field).lower()
    sheet = _text(sheet_value)
    resolved = _text(resolved_value)
    lock_value = _text((manual_lock or {}).get("value"))
    if not authority_read_ok:
        state = STATE_HELD_AUTHORITY
    elif conflicts:
        state = STATE_HELD_CONFLICT
    elif not provider_allowed:
        state = STATE_RESTRICTED
    elif lock_value or manual_decision:
        state = STATE_MANUAL_PRESERVED
    elif not resolved:
        state = STATE_NO_VALUE
    elif sheet and is_placeholder_value(name, sheet) and not is_placeholder_value(name, resolved):
        # Unfinished metadata, kept in its own reviewable category. A manual lock, conflict or
        # protected cell above still wins.
        state = STATE_PLACEHOLDER
    elif not sheet:
        state = STATE_MISSING
    elif values_agree(name, sheet, resolved):
        state = STATE_CORRECT
    elif machine_generated:
        state = STATE_INCORRECT_MACHINE
    else:
        state = STATE_MANUAL_PRESERVED
    return {
        "field": name,
        "sheet_value": sheet,
        "resolved_value": resolved,
        "state": state,
        "machine_generated": bool(machine_generated),
        "manual_lock": dict(manual_lock or {}) or None,
        "manual_decision": bool(manual_decision),
        "suggestion": _text(suggestion),
        "suggestion_is_advisory": name == "subgenre",
    }


def build_sheet_plan(
    tracks: Iterable[Mapping[str, Any]],
    *,
    fields: Sequence[str] = FIELDS,
    restricted_fields: Iterable[str] = (),
) -> Dict[str, Any]:
    """Build an exact field-level correction plan.

    Each track mapping carries ``file_id``, ``name``, ``fields`` (``{name: {sheet_value,
    resolved_value, confidence, provenance, manual_lock, manual_decision, machine_generated,
    conflicts, previously_resolved}}``), ``authority_read_ok`` and ``suggestion`` (the advisory
    Suggested Subgenre value).
    """
    restricted = {_text(item).lower() for item in restricted_fields or []}
    proposals: List[Dict[str, Any]] = []
    seen: Dict[tuple, Dict[str, Any]] = {}
    duplicates: List[Dict[str, Any]] = []
    counts = {
        "tracks": 0,
        "fields_considered": 0,
        "write": 0,
        "hold": 0,
        "none": 0,
        "by_field": {name: {"write": 0, "hold": 0, "none": 0} for name in FIELDS},
        "by_state": {},
        "duplicate_suppressed": 0,
        "restricted_suppressed": 0,
    }
    for track in tracks or []:
        fid = _text(track.get("file_id"))
        if not fid:
            continue
        counts["tracks"] += 1
        authority_read_ok = bool(track.get("authority_read_ok", True))
        suggestion = _text(track.get("suggestion"))
        for name in fields:
            entry = dict((track.get("fields") or {}).get(name) or {})
            counts["fields_considered"] += 1
            classification = classify_cell(
                field=name,
                sheet_value=entry.get("sheet_value"),
                resolved_value=entry.get("resolved_value"),
                manual_lock=entry.get("manual_lock"),
                manual_decision=bool(entry.get("manual_decision")),
                machine_generated=bool(entry.get("machine_generated", True)),
                conflicts=entry.get("conflicts") or (),
                authority_read_ok=authority_read_ok,
                provider_allowed=name not in restricted,
                suggestion=suggestion if name == "subgenre" else "",
            )
            state = classification["state"]
            counts["by_state"][state] = counts["by_state"].get(state, 0) + 1
            if name in restricted:
                outcome = PROPOSAL_HOLD
                hold_reason = "provider_restricted"
                counts["restricted_suppressed"] += 1
            elif state in (STATE_MISSING, STATE_INCORRECT_MACHINE, STATE_PLACEHOLDER):
                outcome = PROPOSAL_WRITE
                hold_reason = ""
            elif state in (STATE_HELD_CONFLICT, STATE_HELD_AUTHORITY, STATE_RESTRICTED):
                outcome = PROPOSAL_HOLD
                hold_reason = state
            else:
                outcome = PROPOSAL_NONE
                hold_reason = state
            key = (fid, name)
            if key in seen:
                counts["duplicate_suppressed"] += 1
                duplicates.append({"file_id": fid, "field": name, "reason": "duplicate_proposal"})
                continue
            proposal = {
                "file_id": fid,
                "name": _text(track.get("name")),
                "field": name,
                "outcome": outcome,
                "state": state,
                "current_value": classification["sheet_value"],
                "proposed_value": classification["resolved_value"],
                "previously_resolved": _text(entry.get("previously_resolved")),
                "confidence": _text(entry.get("confidence")).upper(),
                "source": list(entry.get("provenance") or []),
                "hold_reason": hold_reason,
                "category": PROPOSAL_CATEGORY_PLACEHOLDER if state == STATE_PLACEHOLDER else "",
                "placeholder": state == STATE_PLACEHOLDER,
                "machine_generated": classification["machine_generated"],
                "manual_lock": classification["manual_lock"],
                "advisory_suggestion": classification["suggestion"],
                "advisory_only": name == "subgenre" and bool(classification["suggestion"]),
            }
            seen[key] = proposal
            proposals.append(proposal)
            counts[outcome] += 1
            counts["by_field"][name][outcome] += 1

    writes = [item for item in proposals if item["outcome"] == PROPOSAL_WRITE]
    payload = {
        "version": SHEET_PLAN_VERSION,
        "proposals": proposals,
        "counts": counts,
        "writes": len(writes),
        "tracks_with_writes": len({item["file_id"] for item in writes}),
        "fields": list(fields),
        "subgenre_optional": True,
        "subgenre_blocks_other_fields": False,
        "duplicates": duplicates,
        "safety": {
            "no_sheet_writes": True,
            "manual_overrides_preserved": True,
            "machine_values_not_assumed_correct": True,
            "restricted_data_excluded": True,
            "duplicate_writes_prevented": True,
        },
        "note": (
            "Each field is planned on its own. An optional subgenre never prevents an unrelated "
            "BPM or key write, and the Suggested Subgenre column is advisory only."
        ),
    }
    payload["plan_sha256"] = _digest({"proposals": proposals, "counts": counts})
    return payload


def apply_sheet_plan(
    plan: Mapping[str, Any],
    *,
    approval_sha256: str,
    journal: Optional[Any] = None,
) -> Dict[str, Any]:
    """Validate approval and return the exact cells to write.

    A digest mismatch refuses the whole plan. A duplicate file/field pair is refused, and a held or
    advisory-only proposal is never returned as a write.
    """
    expected = _text(plan.get("plan_sha256"))
    given = _text(approval_sha256)
    if not expected or not given or expected != given:
        raise RuntimeError("approval digest does not match this Sheet plan")
    entries: List[Dict[str, Any]] = []
    seen = set()
    refused: List[Dict[str, Any]] = []
    for proposal in plan.get("proposals") or []:
        if proposal.get("outcome") != PROPOSAL_WRITE:
            continue
        key = (_text(proposal.get("file_id")), _text(proposal.get("field")))
        if key in seen:
            refused.append({**proposal, "reason": "duplicate_write"})
            continue
        if not _text(proposal.get("proposed_value")):
            refused.append({**proposal, "reason": "empty_proposed_value"})
            continue
        seen.add(key)
        entries.append(
            {
                "file_id": key[0],
                "field": key[1],
                "current_value": _text(proposal.get("current_value")),
                "proposed_value": _text(proposal.get("proposed_value")),
                "confidence": _text(proposal.get("confidence")),
                "source": list(proposal.get("source") or []),
            }
        )
    if journal is not None:
        for entry in entries:
            journal.write(json.dumps(entry, sort_keys=True) + "\n")
    return {
        "status": "approved",
        "writes": len(entries),
        "entries": entries,
        "refused": refused,
        "rollback": {
            "available": True,
            "entries": [
                {
                    "file_id": entry["file_id"],
                    "field": entry["field"],
                    "restore_value": entry["current_value"],
                }
                for entry in entries
            ],
        },
    }


def subgenre_advisory(
    *,
    user_subgenre: Any,
    suggested_subgenre: Any,
    suggestion_source: Any = "",
    sync_status: Any = "",
    manual_lock: bool = False,
) -> Dict[str, Any]:
    """Describe the advisory subgenre columns without changing User Subgenre.

    Display eligibility, accepted metadata and file movement are three separate decisions.
    """
    user = _text(user_subgenre)
    suggested = _text(suggested_subgenre)
    display = bool(suggested) and suggested != user
    return {
        "columns": list(SUBGENRE_COLUMNS),
        "user_subgenre": user,
        "suggested_subgenre": suggested,
        "subgenre_source": _text(suggestion_source),
        "subgenre_sync_status": _text(sync_status),
        "display_eligible": display,
        "accepted_metadata": False,
        "movement_eligible": False,
        "manual_override_authority": bool(manual_lock or user),
        "replaces_user_subgenre": False,
        "note": (
            "A suggestion is displayed for review. It never replaces User Subgenre, never becomes "
            "accepted metadata on its own, and never authorises a move."
        ),
    }


def readback_diagnostic(
    *,
    sheet_rows: Sequence[Mapping[str, Any]],
    database_subgenres: int = 0,
    locks_read: int = 0,
    locks_expected: Optional[int] = None,
) -> Dict[str, Any]:
    """Check that existing Sheet values and locks are actually read.

    The v2.2.4 suggestion audit reported every current subgenre as blank. That is a read failure,
    not an empty column, when the database holds subgenres.
    """
    rows = list(sheet_rows or [])
    blank_subgenre = sum(1 for row in rows if not _text(row.get("subgenre") or row.get("User Subgenre")))
    blank_bpm = sum(1 for row in rows if not _text(row.get("bpm")))
    blank_key = sum(1 for row in rows if not _text(row.get("key")))
    read_failure = bool(database_subgenres and rows and blank_subgenre == len(rows))
    lock_shortfall = None
    if locks_expected is not None:
        lock_shortfall = max(0, int(locks_expected) - int(locks_read))
    return {
        "version": SHEET_PLAN_VERSION,
        "rows": len(rows),
        "blank_subgenre": blank_subgenre,
        "blank_bpm": blank_bpm,
        "blank_key": blank_key,
        "database_subgenres": int(database_subgenres),
        "locks_read": int(locks_read),
        "locks_expected": locks_expected,
        "lock_shortfall": lock_shortfall,
        "subgenre_read_failure": read_failure,
        "ok": not read_failure and not lock_shortfall,
        "note": (
            "An all-blank subgenre read is reported as a read failure when the database holds "
            "subgenres. It is never reported as an empty column."
        ),
    }


def confirm_parent_and_subgenre(
    *,
    file_id: str,
    proposed_parent: Any,
    proposed_subgenre: Any,
    operator_confirmed: bool = False,
    independent_parent_evidence: bool = False,
    user_subgenre: Any = "",
) -> Dict[str, Any]:
    """A safe path to confirm a parent correction and its subgenre together."""
    from .genre import canonical_genre, canonical_subgenre, validate_effective_pair

    parent = canonical_genre(proposed_parent) or _text(proposed_parent)
    subgenre = canonical_subgenre(proposed_subgenre) or _text(proposed_subgenre)
    compatible, reason = validate_effective_pair(parent, subgenre)
    authorised = bool(operator_confirmed or independent_parent_evidence)
    return {
        "file_id": _text(file_id),
        "proposed_parent": parent,
        "proposed_subgenre": subgenre,
        "taxonomy_compatible": compatible,
        "taxonomy_reason": reason,
        "authorised": bool(authorised and compatible),
        "authority": (
            "operator_confirmation"
            if operator_confirmed
            else ("independent_evidence" if independent_parent_evidence else "none")
        ),
        "preserves_user_subgenre": bool(_text(user_subgenre)),
        "writes": 0,
        "note": (
            "A parent correction needs operator confirmation or independently permitted evidence. "
            "A parent hint alone never authorises parent metadata."
        ),
    }
