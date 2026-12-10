"""Field-level parent routing eligibility (v2.2.3).

The pre-v2.2.3 gate was one blanket condition: a track whose research stage was not *terminal*
could never be proposed for a parent-folder route, even when its recording identity and parent genre
were already established by reliable, undisputed recording-specific evidence. In production that
single condition attributed 1,303 holds to ``research_not_terminal`` without saying whether the
work outstanding was a missing BPM, a missing Camelot key, an optional subgenre, an unrelated
provider cooldown or a genuine parent-genre uncertainty.

This module keeps the legitimate safeguards and makes the *field* the unit of evidence:

* recording identity (ISRC / duration supported) is still required;
* a disputed, unresolved, unsupported or low-confidence parent genre still holds;
* stale/quarantined content and excluded parent evidence still hold;
* a provider that could still change the **parent genre** and has not completed its lookup still
  holds — the route does not race a pending genre authority;
* missing BPM, missing key, a missing optional subgenre and pending providers that cannot supply a
  parent genre do **not** hold the parent route.

Nothing here reads the network, writes anything or authorises a move. The module is a pure
classification of already-persisted evidence; every hold carries one primary category plus
secondaries, so overlapping reasons are never double counted.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..providers.base import canonical_provider_family

ELIGIBILITY_VERSION = "v2.2.3"

# Families that can supply a *recording-specific parent genre*. A pending lookup in one of these
# families may still change the parent decision, so the parent route waits for it. Everything else
# (BPM/key catalogues, acoustic analysis, wikidata hints) cannot manufacture or veto a parent genre
# and therefore never blocks a parent-only route on its own.
GENRE_AUTHORITY_FAMILIES = frozenset({"musicbrainz", "discogs", "sonovault", "hdrr"})

_TERMINAL_PROVIDER_STATUSES = frozenset(
    {"not_configured", "disabled_by_policy", "sufficient_evidence"}
)
_PENDING_PROVIDER_STATUSES = frozenset(
    {
        "retryable_failure",
        "timeout",
        "rate_limited",
        "cooldown_deferred",
        "network_error",
        "server_error",
        "request_error",
        "budget_exhausted",
        "deferred_primary_incomplete",
        "pending",
    }
)

# Primary hold categories. These strings are the public vocabulary of the report, so they must stay
# stable: operators reconcile their before/after figures against them.
CATEGORY_CONTENT_STALE = "content_stale"
CATEGORY_IDENTITY_UNVERIFIED = "identity_unverified"
CATEGORY_PARENT_GENRE_DISPUTED = "parent_genre_disputed"
CATEGORY_PARENT_GENRE_UNRESOLVED = "parent_genre_unresolved"
CATEGORY_PARENT_GENRE_NOT_SUPPORTED = "parent_genre_not_supported"
CATEGORY_PARENT_GENRE_LOW_CONFIDENCE = "parent_genre_low_confidence"
CATEGORY_PARENT_EVIDENCE_EXCLUDED = "parent_evidence_excluded"
CATEGORY_PROVIDER_PENDING_PARENT = "provider_activity_pending_for_parent"
CATEGORY_PROVIDER_BLOCKED_PARENT = "provider_blocked_for_parent"
CATEGORY_PROVIDER_PENDING_UNRELATED = "provider_activity_pending_unrelated"
CATEGORY_PROVIDER_BLOCKED_UNRELATED = "provider_blocked_unrelated"
CATEGORY_STALE_RESEARCH_STATE = "stale_research_state"
CATEGORY_RESEARCH_NOT_STARTED = "research_not_started"
CATEGORY_UNRELATED_OPTIONAL_FIELD = "unrelated_optional_field_incomplete"

# Categories that describe outstanding work which cannot change the parent decision.
_NON_BLOCKING_CATEGORIES = frozenset(
    {
        CATEGORY_PROVIDER_PENDING_UNRELATED,
        CATEGORY_PROVIDER_BLOCKED_UNRELATED,
        CATEGORY_UNRELATED_OPTIONAL_FIELD,
    }
)

# Reasons kept byte-compatible with the pre-v2.2.3 vocabulary where the same hold applies, so a
# comparison report does not relabel an unchanged hold.
_REASON_BY_CATEGORY = {
    CATEGORY_CONTENT_STALE: "content_stale",
    CATEGORY_IDENTITY_UNVERIFIED: "recording_identity_not_verified",
    CATEGORY_PARENT_GENRE_DISPUTED: "parent_genre_disputed",
    CATEGORY_PARENT_GENRE_UNRESOLVED: "parent_genre_unresolved",
    CATEGORY_PARENT_GENRE_NOT_SUPPORTED: "parent_genre_not_supported",
    CATEGORY_PARENT_EVIDENCE_EXCLUDED: "parent_evidence_excluded",
    CATEGORY_PROVIDER_PENDING_PARENT: "parent_evidence_pending_provider",
    CATEGORY_PROVIDER_BLOCKED_PARENT: "parent_evidence_provider_blocked",
    CATEGORY_RESEARCH_NOT_STARTED: "research_not_started",
    CATEGORY_STALE_RESEARCH_STATE: "stale_research_state",
}

RESEARCH_PENDING_STATES = frozenset({"pending", "deferred_retry"})
RESEARCH_NOT_STARTED_STATES = frozenset({"no_engine_attempt"})
RESEARCH_EXHAUSTED_STATES = frozenset({"exhausted_retry_limit"})
RESEARCH_BLOCKED_STATES = frozenset({"unresolved_blocked"})


# --------------------------------------------------------------------------------------------
# Provider audit parsing (defensive: the JSON column is untrusted stored text)
# --------------------------------------------------------------------------------------------

def _load_provider_audit(track: Any) -> Dict[str, Any]:
    raw = getattr(track, "provider_calls_json", "") if track is not None else ""
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        loaded = json.loads(str(raw or "") or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _normalize_provider_states(provider_states: Optional[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Map provider audits to ``family -> entry`` without trusting their shape."""
    out: Dict[str, Dict[str, Any]] = {}
    for name, entry in (provider_states or {}).items():
        if str(name) == "_meta" or not isinstance(entry, Mapping):
            continue
        family = canonical_provider_family(str(name))
        if not family or family == "unknown":
            continue
        normalized = dict(entry)
        prior = out.get(family)
        if prior is None:
            out[family] = normalized
            continue
        # Two labels for one family (e.g. GetSongBPM / GetSongKEY) are the same source. A pending
        # entry wins, because the route must wait for the family, not for the friendlier label.
        if _provider_pending(normalized) or not _provider_pending(prior):
            out[family] = normalized
    return out


def _provider_pending(entry: Mapping[str, Any]) -> bool:
    status = str(entry.get("status") or "").strip().lower()
    if status in _TERMINAL_PROVIDER_STATUSES:
        return False
    if _provider_hard_blocked(entry):
        # A hard block is a permanent stop for this lookup, not "still in flight".
        return False
    if entry.get("lookup_completed") is True:
        return False
    if entry.get("retryable") is True:
        return True
    if status in _PENDING_PROVIDER_STATUSES:
        return True
    if str(entry.get("waiting_on") or "").strip():
        return True
    if entry.get("lookup_completed") is False:
        return True
    return False


def _provider_hard_blocked(entry: Mapping[str, Any]) -> bool:
    status = str(entry.get("status") or "").strip().lower()
    return status in {"unresolved", "auth_error", "quota_exceeded", "not_configured_blocked"} or bool(
        entry.get("hard_blocked")
    )


def provider_activity(
    track: Any = None,
    provider_states: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify outstanding provider activity by whether it can still change the parent genre.

    Returns ``{"pending_parent": [...], "pending_unrelated": [...], "blocked_parent": [...],
    "blocked_unrelated": [...], "families": {...}, "meta": {...}, "source": "audit"|"supplied"}``.
    Families are canonical names, never raw labels, so one source is never counted twice.
    """
    if provider_states is not None:
        states = _normalize_provider_states(provider_states)
        meta: Dict[str, Any] = {}
        source = "supplied"
    else:
        audit = _load_provider_audit(track)
        meta = audit.get("_meta") if isinstance(audit.get("_meta"), dict) else {}
        states = _normalize_provider_states(audit)
        source = "audit"
    pending_parent: List[str] = []
    pending_unrelated: List[str] = []
    blocked_parent: List[str] = []
    blocked_unrelated: List[str] = []
    for family, entry in sorted(states.items()):
        if _provider_hard_blocked(entry):
            (blocked_parent if family in GENRE_AUTHORITY_FAMILIES else blocked_unrelated).append(family)
        elif _provider_pending(entry):
            (pending_parent if family in GENRE_AUTHORITY_FAMILIES else pending_unrelated).append(family)
    return {
        "pending_parent": pending_parent,
        "pending_unrelated": pending_unrelated,
        "blocked_parent": blocked_parent,
        "blocked_unrelated": blocked_unrelated,
        "families": {f: {"pending": _provider_pending(e), "status": str(e.get("status") or "")} for f, e in states.items()},
        "meta": meta,
        "source": source,
    }


# --------------------------------------------------------------------------------------------
# Field evidence
# --------------------------------------------------------------------------------------------

def _genre_field(fields: Mapping[str, Any]) -> Any:
    return fields.get("genre")


def _field_resolved(name: str, fields: Mapping[str, Any]) -> bool:
    from .validation import field_is_resolved

    return field_is_resolved(name, fields.get(name))


def _parent_evidence(
    fields: Mapping[str, Any],
    candidates: Sequence[Any],
    version: str,
) -> Dict[str, Any]:
    """Assess the parent-genre evidence alone, independently of BPM/key/subgenre."""
    from .genre import canonical_genre
    from .validation import (
        _candidate_parent_genres,
        _confidence_accepted,
        _recording_identity_verified,
    )
    from .progress import STATE_CONFLICT, STATE_MISSING, STATE_PROVISIONAL, STATE_RETAINED

    genre = _genre_field(fields)
    value = str(getattr(genre, "value", "") or "")
    state = str(getattr(genre, "state", "") or "")
    confidence = str(getattr(genre, "confidence", "") or "").upper()
    reason_text = str(getattr(genre, "reason", "") or "").lower()

    verified_parents = _candidate_parent_genres(list(candidates), version)
    # Never conflate a legacy empty-evidence reason ('missing or conflicting') with an actual
    # parent-genre dispute; conversely, catch explicit multi-parent release conflicts reliably.
    legacy_missing_phrase = reason_text.strip() == "missing or conflicting"
    reason_indicates_dispute = (not legacy_missing_phrase) and (
        "multiple parent genres" in reason_text
        or "parent_conflict" in reason_text
        or "disputed" in reason_text
        or "conflict" in reason_text
    )
    disputed = bool(
        state == STATE_CONFLICT
        or reason_indicates_dispute
        or len(verified_parents) > 1
    )
    supported = ""
    if value:
        try:
            supported = canonical_genre(value) or ""
        except Exception:
            supported = ""
    unresolved = (not value) or state in (STATE_MISSING, STATE_PROVISIONAL, STATE_RETAINED)
    low_confidence = bool(value) and not unresolved and not _confidence_accepted(confidence)
    taxonomy_ok = bool(supported)

    complete = bool(
        _recording_identity_verified(list(candidates), version)
        and not disputed
        and not unresolved
        and not low_confidence
        and taxonomy_ok
    )
    return {
        "identity_verified": _recording_identity_verified(list(candidates), version),
        "value": value,
        "state": state,
        "confidence": confidence,
        "disputed": disputed,
        "unresolved": unresolved,
        "low_confidence": low_confidence,
        "taxonomy_supported": taxonomy_ok,
        "canonical_parent": supported,
        "verified_parents": sorted(verified_parents),
        "complete": complete,
    }


def _blocker(category: str, field: str, blocks_parent: bool, detail: str = "") -> Dict[str, Any]:
    return {
        "category": category,
        "field": field,
        "blocks_parent": bool(blocks_parent),
        "detail": detail,
    }


def _research_category(
    research_state: str,
    parent: Mapping[str, Any],
    activity: Mapping[str, Any],
) -> Tuple[str, str]:
    """Pick the primary category for a non-terminal research stage.

    The research state is only the *primary* reason when it explains why parent evidence is absent;
    when a parent genre is present but genuinely uncertain, that uncertainty is the primary reason
    and the research state becomes a secondary explanation.
    """
    if parent.get("disputed"):
        return CATEGORY_PARENT_GENRE_DISPUTED, "recording-specific parents disagree"
    if parent.get("unresolved") or not parent.get("value"):
        if activity.get("pending_parent"):
            return CATEGORY_PROVIDER_PENDING_PARENT, "genre authority still pending: " + ", ".join(
                activity["pending_parent"]
            )
        if activity.get("blocked_parent"):
            return CATEGORY_PROVIDER_BLOCKED_PARENT, "genre authority blocked: " + ", ".join(
                activity["blocked_parent"]
            )
        if research_state in RESEARCH_NOT_STARTED_STATES:
            return CATEGORY_RESEARCH_NOT_STARTED, "research has no recorded engine attempt"
        if research_state in RESEARCH_EXHAUSTED_STATES:
            return CATEGORY_STALE_RESEARCH_STATE, "research retry limit reached without parent evidence"
        if research_state in RESEARCH_BLOCKED_STATES:
            return CATEGORY_PROVIDER_BLOCKED_PARENT, "research blocked without parent evidence"
        return CATEGORY_PARENT_GENRE_UNRESOLVED, "no accepted parent genre evidence"
    if parent.get("low_confidence"):
        return (
            CATEGORY_PARENT_GENRE_LOW_CONFIDENCE,
            f"parent genre confidence {parent.get('confidence') or 'unknown'}",
        )
    if not parent.get("taxonomy_supported"):
        return CATEGORY_PARENT_GENRE_NOT_SUPPORTED, "parent genre is outside the canonical taxonomy"
    return CATEGORY_PARENT_GENRE_UNRESOLVED, "parent genre is not usable"


def field_level_parent_eligibility(
    track: Any,
    fields: Mapping[str, Any],
    candidates: Sequence[Any],
    version: str,
    research_state: str,
    research_reason: str = "",
    provider_states: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Decide whether this track's **parent route** is eligible, field by field.

    Returns a JSON-serialisable record. ``eligible`` is True only when every blocker that can
    change the parent decision is absent; optional field gaps and unrelated provider activity are
    reported but never block. ``attribution`` is exactly one primary category per track, with
    ``secondary`` categories listed separately so aggregate reports cannot double count.
    """
    state = str(research_state or "")
    parent = _parent_evidence(fields, candidates, version)
    activity = provider_activity(track, provider_states)
    blockers: List[Dict[str, Any]] = []

    stale_detail = ""
    if track is not None:
        if bool(getattr(track, "quarantined", False)):
            stale_detail = "track is quarantined"
        elif bool(getattr(track, "content_stale", False)):
            stale_detail = "track content is stale"
    if stale_detail:
        blockers.append(_blocker(CATEGORY_CONTENT_STALE, "content", True, stale_detail))

    if not parent["identity_verified"]:
        blockers.append(
            _blocker(
                CATEGORY_IDENTITY_UNVERIFIED,
                "identity",
                True,
                "no ISRC/duration-supported recording identity",
            )
        )

    parent_category = ""
    parent_detail = ""
    if parent["disputed"]:
        parent_category = CATEGORY_PARENT_GENRE_DISPUTED
        parent_detail = "recording-specific evidence names multiple parents: " + ", ".join(
            parent["verified_parents"]
        )
    elif parent["unresolved"] or not parent["value"]:
        if state and state != "complete":
            # Attribute an absent parent to the reason it is absent (not started, provider pending,
            # provider blocked, stale checkpoint) instead of the generic "unresolved".
            parent_category, parent_detail = _research_category(state, parent, activity)
        else:
            parent_category = CATEGORY_PARENT_GENRE_UNRESOLVED
            parent_detail = "no accepted parent genre value"
    elif parent["low_confidence"]:
        parent_category = CATEGORY_PARENT_GENRE_LOW_CONFIDENCE
        parent_detail = f"confidence {parent['confidence'] or 'unknown'} is below the acceptance floor"
    elif not parent["taxonomy_supported"]:
        parent_category = CATEGORY_PARENT_GENRE_NOT_SUPPORTED
        parent_detail = f"parent genre {parent['value']!r} is outside the canonical taxonomy"
    if parent_category:
        blockers.append(_blocker(parent_category, "genre", True, parent_detail))

    # A pending genre authority is a real safeguard: the route must not race a provider that could
    # still contradict the accepted parent. Providers that cannot supply a parent genre never block.
    # When the parent is *already* attributed to that pending authority, it is one hold, not two.
    if activity["pending_parent"] and parent_category != CATEGORY_PROVIDER_PENDING_PARENT:
        blockers.append(
            _blocker(
                CATEGORY_PROVIDER_PENDING_PARENT,
                "genre",
                True,
                "genre authority lookup not completed: " + ", ".join(activity["pending_parent"]),
            )
        )
    if activity["blocked_parent"] and parent_category != CATEGORY_PROVIDER_BLOCKED_PARENT:
        blockers.append(
            _blocker(
                CATEGORY_PROVIDER_BLOCKED_PARENT,
                "genre",
                True,
                "genre authority blocked: " + ", ".join(activity["blocked_parent"]),
            )
        )
    if activity["pending_unrelated"]:
        blockers.append(
            _blocker(
                CATEGORY_PROVIDER_PENDING_UNRELATED,
                "",
                False,
                "pending providers cannot change the parent genre: "
                + ", ".join(activity["pending_unrelated"]),
            )
        )
    if activity["blocked_unrelated"]:
        blockers.append(
            _blocker(
                CATEGORY_PROVIDER_BLOCKED_UNRELATED,
                "",
                False,
                "blocked providers cannot change the parent genre: "
                + ", ".join(activity["blocked_unrelated"]),
            )
        )

    # Research state is reported separately from the parent evidence. A non-terminal state is not a
    # problem by itself; it is only the explanation for missing evidence (or a stale checkpoint).
    research_blocker_category = ""
    if state and state != "complete":
        parent_absent = parent["unresolved"] or not parent["value"]
        if state in RESEARCH_NOT_STARTED_STATES and parent_absent:
            research_blocker_category = CATEGORY_RESEARCH_NOT_STARTED
            blockers.append(
                _blocker(CATEGORY_RESEARCH_NOT_STARTED, "research", True, "research has not run")
            )
        elif state in RESEARCH_EXHAUSTED_STATES and parent_absent:
            research_blocker_category = CATEGORY_STALE_RESEARCH_STATE
            blockers.append(
                _blocker(
                    CATEGORY_STALE_RESEARCH_STATE,
                    "research",
                    True,
                    "research exhausted its retry budget before parent evidence was accepted",
                )
            )
        elif state in (RESEARCH_PENDING_STATES | RESEARCH_BLOCKED_STATES) and parent_absent:
            # The cause is already attributed to the parent/genre blocker above; record it as a
            # secondary explanation rather than inventing a second primary hold.
            research_blocker_category = (
                CATEGORY_PROVIDER_PENDING_PARENT
                if state in RESEARCH_PENDING_STATES
                else CATEGORY_PROVIDER_BLOCKED_PARENT
            )

    optional_outstanding: List[str] = [
        name for name in ("bpm", "key", "subgenre") if not _field_resolved(name, fields)
    ]
    if optional_outstanding:
        blockers.append(
            _blocker(
                CATEGORY_UNRELATED_OPTIONAL_FIELD,
                ",".join(optional_outstanding),
                False,
                "optional fields outstanding: " + ", ".join(optional_outstanding),
            )
        )

    blocking = [b for b in blockers if b["blocks_parent"]]
    if blocking:
        # Precedence: content integrity, identity, genuine genre uncertainty, then pending
        # authority, then missing research. Deterministic regardless of dict ordering.
        order = [
            CATEGORY_CONTENT_STALE,
            CATEGORY_IDENTITY_UNVERIFIED,
            CATEGORY_PARENT_GENRE_DISPUTED,
            CATEGORY_PARENT_GENRE_UNRESOLVED,
            CATEGORY_PARENT_GENRE_NOT_SUPPORTED,
            CATEGORY_PARENT_GENRE_LOW_CONFIDENCE,
            CATEGORY_PROVIDER_BLOCKED_PARENT,
            CATEGORY_PROVIDER_PENDING_PARENT,
            CATEGORY_RESEARCH_NOT_STARTED,
            CATEGORY_STALE_RESEARCH_STATE,
        ]
        ranked = sorted(
            blocking,
            key=lambda b: order.index(b["category"]) if b["category"] in order else len(order),
        )
        primary = ranked[0]["category"]
        reason = _REASON_BY_CATEGORY.get(primary, primary)
        if primary == CATEGORY_PARENT_GENRE_LOW_CONFIDENCE:
            reason = f"parent_genre_confidence_{parent['confidence'].lower() or 'unknown'}"
        # Every other cause (blocking or merely outstanding) is a secondary explanation.
        secondary = list(
            dict.fromkeys(b["category"] for b in blockers if b["category"] != primary)
        )
    else:
        primary = ""
        secondary = list(dict.fromkeys(b["category"] for b in blockers))
        reason = (
            "parent_and_subgenre_ready"
            if _field_resolved("subgenre", fields)
            else "parent_genre_ready_subgenre_review"
        )

    eligible = not blocking
    return {
        "eligibility_version": ELIGIBILITY_VERSION,
        "eligible": eligible,
        "reason": reason,
        "research_state": state,
        "research_reason": str(research_reason or ""),
        "research_terminal": state == "complete",
        "parent_evidence_complete": bool(parent["complete"]),
        "identity_verified": bool(parent["identity_verified"]),
        "parent_genre": parent["value"],
        "parent_genre_confidence": parent["confidence"],
        "canonical_parent": parent["canonical_parent"],
        "verified_parents": parent["verified_parents"],
        "optional_fields_outstanding": optional_outstanding,
        "blockers": blockers,
        "attribution": primary,
        "secondary": secondary,
        "provider_activity": activity,
        "research_blocker_category": research_blocker_category,
    }


# --------------------------------------------------------------------------------------------
# Aggregate comparison / attribution
# --------------------------------------------------------------------------------------------

def _as_record(record: Mapping[str, Any]) -> Mapping[str, Any]:
    return record if isinstance(record, Mapping) else {}


def _default_blocker(record: Mapping[str, Any]) -> str:
    """Legacy-contract attribution for one record, without needing the new engine."""
    if record.get("default_eligible") is True:
        return ""
    explicit = str(record.get("default_category") or "")
    if explicit:
        return explicit
    reason = str(record.get("default_reason") or "")
    if reason == "research_not_terminal":
        return CATEGORY_STALE_RESEARCH_STATE
    if reason == "recording_identity_not_verified":
        return CATEGORY_IDENTITY_UNVERIFIED
    if reason == "parent_genre_disputed":
        return CATEGORY_PARENT_GENRE_DISPUTED
    if reason.startswith("parent_genre_confidence_"):
        return CATEGORY_PARENT_GENRE_LOW_CONFIDENCE
    if reason == "parent_genre_not_supported":
        return CATEGORY_PARENT_GENRE_NOT_SUPPORTED
    if reason == "parent_genre_unresolved":
        return CATEGORY_PARENT_GENRE_UNRESOLVED
    if reason == "parent_evidence_excluded":
        return CATEGORY_PARENT_EVIDENCE_EXCLUDED
    return reason or CATEGORY_PARENT_GENRE_UNRESOLVED


def compare_parent_eligibility(records: Iterable[Mapping[str, Any]], *, field_level: bool = True) -> Dict[str, Any]:
    """Before/after comparison of the legacy gate and the field-level contract.

    Each record may already carry ``default``/``field_level`` assessment dicts, or the raw inputs
    (``track``, ``fields``, ``candidates``, ``version``, ``research_state``, ``research_reason``,
    ``provider_states``) from which both are computed. A record is counted exactly once in each
    aggregate; overlapping reasons are reported as secondaries.
    """
    before_counts: Dict[str, int] = {}
    after_counts: Dict[str, int] = {}
    before_eligible = 0
    after_eligible = 0
    newly_eligible: List[Dict[str, Any]] = []
    still_held: List[Dict[str, Any]] = []
    regressed: List[Dict[str, Any]] = []
    kept: List[Dict[str, Any]] = []
    total = 0

    for raw in records or []:
        record = _as_record(raw)
        total += 1
        default = record.get("default") if isinstance(record.get("default"), Mapping) else None
        field = record.get("field_level") if isinstance(record.get("field_level"), Mapping) else None
        if field is None:
            field = field_level_parent_eligibility(
                record.get("track"),
                record.get("fields") or {},
                record.get("candidates") or [],
                str(record.get("version") or ""),
                str(record.get("research_state") or ""),
                str(record.get("research_reason") or ""),
                provider_states=record.get("provider_states"),
            )
        if default is None:
            default = {}
        default_eligible = (
            bool(default.get("eligible"))
            if "eligible" in default
            else bool(record.get("default_eligible"))
        )
        default_category = _default_blocker({**record, "default_eligible": default_eligible, **default}) if not default_eligible else ""
        field_eligible = bool(field.get("eligible"))
        field_category = str(field.get("attribution") or "")
        fid = str(record.get("file_id") or getattr(record.get("track"), "file_id", "") or "")

        before_eligible += int(default_eligible)
        after_eligible += int(field_eligible)
        if default_category:
            before_counts[default_category] = before_counts.get(default_category, 0) + 1
        if field_category:
            after_counts[field_category] = after_counts.get(field_category, 0) + 1

        entry = {
            "file_id": fid,
            "before_reason": str(default.get("reason") or record.get("default_reason") or ""),
            "after_reason": str(field.get("reason") or ""),
            "category": field_category,
            "secondary": list(field.get("secondary") or []),
        }
        if default_eligible and not field_eligible:
            regressed.append(entry)
        elif not default_eligible and field_eligible:
            newly_eligible.append(entry)
        elif not default_eligible and not field_eligible:
            still_held.append(entry)
        else:
            kept.append(entry)

    return {
        "eligibility_version": ELIGIBILITY_VERSION,
        "field_level": bool(field_level),
        "total": total,
        "before": {
            "eligible": before_eligible,
            "held": total - before_eligible,
            "attribution": dict(sorted(before_counts.items())),
        },
        "after": {
            "eligible": after_eligible,
            "held": total - after_eligible,
            "attribution": dict(sorted(after_counts.items())),
        },
        "newly_eligible": len(newly_eligible),
        "still_held": len(still_held),
        "regressed": len(regressed),
        "unchanged_eligible": len(kept),
        "samples": {
            "newly_eligible": newly_eligible[:50],
            "still_held": still_held[:50],
            "regressed": regressed[:50],
        },
    }


def exclusion_attribution(records: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Group holds by one primary category with secondary reasons and sample file IDs.

    The ``total`` is the number of records, never the number of reasons, so a track held for three
    overlapping reasons is one hold with three named causes.
    """
    primary: Dict[str, int] = {}
    secondary: Dict[str, int] = {}
    samples: Dict[str, List[str]] = {}
    total = 0
    for raw in records or []:
        record = _as_record(raw)
        field = record.get("field_level") if isinstance(record.get("field_level"), Mapping) else record
        if field.get("eligible"):
            continue
        total += 1
        category = str(field.get("attribution") or record.get("category") or "unknown")
        primary[category] = primary.get(category, 0) + 1
        fid = str(record.get("file_id") or "")
        if fid and len(samples.setdefault(category, [])) < 10:
            samples[category].append(fid)
        for item in field.get("secondary") or []:
            secondary[str(item)] = secondary.get(str(item), 0) + 1
    return {
        "total_held": total,
        "primary": dict(sorted(primary.items())),
        "secondary": dict(sorted(secondary.items())),
        "samples": {k: samples[k] for k in sorted(samples)},
    }
