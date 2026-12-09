"""Field-specific research eligibility (v2.2.5, Workstream C).

Production finding (v2.2.4): standard research excluded tracks already inside the Vault, and a
research batch of 45 tracks produced 42 completions, 132 HTTP requests and **zero** newly resolved
metadata fields. "Research complete" was being reported as if it were progress.

This module makes the *field* the unit of research eligibility, and separates what a run did from
what it achieved:

* :func:`plan_field_research` returns one outcome per file and field, using a fixed vocabulary:
  ``sufficient_evidence``, ``missing_field_evidence``, ``unresolved_recording_identity``,
  ``provider_unavailable``, ``provider_cooldown``, ``provider_quota_exhausted``, ``cache_hit``,
  ``fresh_request``, ``provider_restricted``, ``previously_unsuccessful``,
  ``new_strategy_available``.
* :func:`providers_for_field` never selects a provider that cannot supply the missing field.
* :func:`summarize_outcomes` reports fresh requests, cache reuse, useful new evidence and newly
  resolved fields as separate totals. Cache reuse is never counted as a provider request.
* :func:`targeted_fallback` returns the providers that can still contribute, so a run does not wait
  for every configured provider to reach a terminal state.

The module is pure: no database read, no network call, no write.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .provider_policy import CAPABILITIES

RESEARCH_ELIGIBILITY_VERSION = "v2.2.5_research_eligibility"

OUTCOME_SUFFICIENT = "sufficient_evidence"
OUTCOME_MISSING = "missing_field_evidence"
OUTCOME_IDENTITY = "unresolved_recording_identity"
OUTCOME_UNAVAILABLE = "provider_unavailable"
OUTCOME_COOLDOWN = "provider_cooldown"
OUTCOME_QUOTA = "provider_quota_exhausted"
OUTCOME_CACHE_HIT = "cache_hit"
OUTCOME_FRESH = "fresh_request"
OUTCOME_RESTRICTED = "provider_restricted"
OUTCOME_PREVIOUSLY_UNSUCCESSFUL = "previously_unsuccessful"
OUTCOME_NEW_STRATEGY = "new_strategy_available"

OUTCOMES: tuple = (
    OUTCOME_SUFFICIENT,
    OUTCOME_MISSING,
    OUTCOME_IDENTITY,
    OUTCOME_UNAVAILABLE,
    OUTCOME_COOLDOWN,
    OUTCOME_QUOTA,
    OUTCOME_CACHE_HIT,
    OUTCOME_FRESH,
    OUTCOME_RESTRICTED,
    OUTCOME_PREVIOUSLY_UNSUCCESSFUL,
    OUTCOME_NEW_STRATEGY,
)

# Outcomes that mean "a provider call may be made now".
REQUESTABLE_OUTCOMES = frozenset({OUTCOME_MISSING, OUTCOME_NEW_STRATEGY, OUTCOME_FRESH})

# Outcomes that mean "evidence exists but no HTTP request is needed".
CACHED_OUTCOMES = frozenset({OUTCOME_CACHE_HIT, OUTCOME_SUFFICIENT})

DEFAULT_ATTEMPT_LIMIT = 3

# Provider status vocabulary used by the stored provider audit.
_COOLDOWN_STATUSES = frozenset({"cooldown_deferred", "rate_limited", "deferred_primary_incomplete"})
_QUOTA_STATUSES = frozenset({"quota_exceeded", "budget_exhausted", "auth_error"})
_UNAVAILABLE_STATUSES = frozenset({"not_configured", "disabled_by_policy", "server_error", "network_error", "timeout"})


def providers_for_field(field: str, *, restricted: Iterable[str] = ()) -> List[str]:
    """Providers whose capability set includes ``field``, minus restricted families."""
    name = str(field or "").strip().lower()
    blocked = {str(item).strip().lower() for item in restricted or []}
    return sorted(
        family
        for family, capabilities in CAPABILITIES.items()
        if name in capabilities and family not in blocked
    )


def _status(entry: Mapping[str, Any]) -> str:
    return str(entry.get("status") or "").strip().lower()


def _provider_state(
    family: str, provider_states: Optional[Mapping[str, Any]]
) -> Dict[str, Any]:
    entry = (provider_states or {}).get(family)
    return dict(entry) if isinstance(entry, Mapping) else {}


def plan_field_research(
    *,
    file_id: str,
    field: str,
    field_resolved: bool = False,
    identity_verified: bool = True,
    provider_states: Optional[Mapping[str, Any]] = None,
    cache_has_value: bool = False,
    previous_attempts: int = 0,
    attempt_limit: int = DEFAULT_ATTEMPT_LIMIT,
    new_strategy: bool = False,
    restricted: Iterable[str] = (),
) -> Dict[str, Any]:
    """Decide research eligibility for one file and field.

    ``provider_states`` maps a provider family to its stored audit entry (``status``, optional
    ``retry_after``). ``cache_has_value`` means the local cache already holds a usable value, so a
    provider call would be redundant.
    """
    name = str(field or "").strip().lower()
    candidates = providers_for_field(name, restricted=restricted)
    states = {family: _provider_state(family, provider_states) for family in candidates}

    def result(outcome: str, *, eligible: bool, detail: str, providers: Sequence[str] = ()) -> Dict[str, Any]:
        return {
            "file_id": str(file_id or ""),
            "field": name,
            "outcome": outcome,
            "eligible": bool(eligible),
            "providers": list(providers),
            "detail": detail,
            "previous_attempts": int(previous_attempts or 0),
            "cache_has_value": bool(cache_has_value),
            "new_strategy": bool(new_strategy),
        }

    if field_resolved:
        return result(OUTCOME_SUFFICIENT, eligible=False, detail="the field already has a resolved value")
    if not identity_verified:
        return result(
            OUTCOME_IDENTITY,
            eligible=False,
            detail="the recording identity is unresolved; identity research comes first",
        )
    if not candidates:
        return result(
            OUTCOME_UNAVAILABLE,
            eligible=False,
            detail=f"no configured provider can supply {name or 'this field'}",
        )

    usable: List[str] = []
    cooldown: List[str] = []
    quota: List[str] = []
    unavailable: List[str] = []
    for family, entry in states.items():
        status = _status(entry)
        if status in _QUOTA_STATUSES:
            quota.append(family)
        elif status in _COOLDOWN_STATUSES:
            cooldown.append(family)
        elif status in _UNAVAILABLE_STATUSES:
            unavailable.append(family)
        else:
            usable.append(family)

    if cache_has_value:
        return result(
            OUTCOME_CACHE_HIT,
            eligible=False,
            detail="the local cache already holds a value; no provider request is needed",
            providers=usable,
        )
    if not usable:
        if quota and len(quota) == len(candidates):
            return result(
                OUTCOME_QUOTA,
                eligible=False,
                detail="every provider that can supply this field is out of quota",
                providers=quota,
            )
        if cooldown and len(cooldown) + len(unavailable) == len(candidates):
            return result(
                OUTCOME_COOLDOWN,
                eligible=False,
                detail="every provider that can supply this field is in cooldown",
                providers=cooldown,
            )
        return result(
            OUTCOME_UNAVAILABLE,
            eligible=False,
            detail="no provider that can supply this field is available",
            providers=unavailable,
        )
    if int(previous_attempts or 0) >= int(attempt_limit or DEFAULT_ATTEMPT_LIMIT) and not new_strategy:
        return result(
            OUTCOME_PREVIOUSLY_UNSUCCESSFUL,
            eligible=False,
            detail=(
                f"{previous_attempts} previous attempts did not resolve this field and no new "
                "strategy is available"
            ),
            providers=usable,
        )
    if new_strategy:
        return result(
            OUTCOME_NEW_STRATEGY,
            eligible=True,
            detail="a new research strategy can be tried for this field",
            providers=usable,
        )
    return result(
        OUTCOME_MISSING,
        eligible=True,
        detail="the field is missing and a capable provider is available",
        providers=usable,
    )


def plan_research(
    tracks: Iterable[Mapping[str, Any]],
    *,
    fields: Sequence[str] = ("bpm", "key", "genre", "subgenre"),
    scope: str = "all",
    attempt_limit: int = DEFAULT_ATTEMPT_LIMIT,
    restricted: Iterable[str] = (),
) -> Dict[str, Any]:
    """Build a field-specific research plan for many tracks.

    Each track mapping may carry ``file_id``, ``fields`` (``{name: {"resolved": bool}}``),
    ``identity_verified``, ``provider_states``, ``cache`` (``{field: value}``), ``attempts``
    (``{field: int}``), ``new_strategy`` (``{field: bool}``) and ``restricted``.
    """
    from .library_scope import normalize_scope

    canonical_scope = normalize_scope(scope)
    records: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {name: 0 for name in OUTCOMES}
    per_field: Dict[str, Dict[str, int]] = {}
    tracks_seen = 0
    for track in tracks or []:
        fid = str(track.get("file_id") or "")
        if not fid:
            continue
        tracks_seen += 1
        resolved = dict(track.get("fields") or {})
        cache = dict(track.get("cache") or {})
        attempts = dict(track.get("attempts") or {})
        strategies = dict(track.get("new_strategy") or {})
        track_restricted = list(restricted) + list(track.get("restricted") or [])
        for name in fields:
            record = plan_field_research(
                file_id=fid,
                field=name,
                field_resolved=bool((resolved.get(name) or {}).get("resolved")),
                identity_verified=bool(track.get("identity_verified", True)),
                provider_states=track.get("provider_states") or {},
                cache_has_value=bool(cache.get(name)),
                previous_attempts=int(attempts.get(name) or 0),
                attempt_limit=attempt_limit,
                new_strategy=bool(strategies.get(name)),
                restricted=track_restricted,
            )
            records.append(record)
            counts[record["outcome"]] = counts.get(record["outcome"], 0) + 1
            bucket = per_field.setdefault(name, {})
            bucket[record["outcome"]] = bucket.get(record["outcome"], 0) + 1
    eligible = [record for record in records if record["eligible"]]
    return {
        "version": RESEARCH_ELIGIBILITY_VERSION,
        "scope": canonical_scope,
        "includes_vault": canonical_scope in ("vault", "all"),
        "tracks": tracks_seen,
        "fields": list(fields),
        "counts": counts,
        "per_field": per_field,
        "eligible_fields": len(eligible),
        "eligible_tracks": len({record["file_id"] for record in eligible}),
        "records": records,
        "note": (
            "Standard research covers the whole library, including tracks already in the Vault. "
            "A field is researched only when a capable provider can still contribute it."
        ),
    }


def targeted_fallback(records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Group eligible records by field and provider, so one provider never blocks the rest."""
    by_field: Dict[str, Dict[str, List[str]]] = {}
    for record in records or []:
        if not record.get("eligible"):
            continue
        field = str(record.get("field") or "")
        fid = str(record.get("file_id") or "")
        for family in record.get("providers") or []:
            by_field.setdefault(field, {}).setdefault(str(family), []).append(fid)
    return {
        "version": RESEARCH_ELIGIBILITY_VERSION,
        "by_field": {
            field: {family: sorted(set(ids)) for family, ids in sorted(families.items())}
            for field, families in sorted(by_field.items())
        },
        "note": "Each provider is tried for the fields it can supply; no provider must reach a terminal state.",
    }


def summarize_outcomes(
    records: Sequence[Mapping[str, Any]],
    *,
    newly_resolved_fields: int = 0,
    useful_new_evidence: int = 0,
) -> Dict[str, Any]:
    """Separate what a run *did* from what it *achieved*.

    ``fresh_requests`` counts only records whose outcome is ``fresh_request``. A cache hit is never
    a provider request. ``completion`` is reported next to, never instead of, useful evidence.
    """
    counts: Dict[str, int] = {name: 0 for name in OUTCOMES}
    for record in records or []:
        outcome = str(record.get("outcome") or "")
        if outcome in counts:
            counts[outcome] += 1
    fresh = counts[OUTCOME_FRESH]
    cache = counts[OUTCOME_CACHE_HIT]
    completion = sum(1 for record in records or [] if str(record.get("outcome") or "") in CACHED_OUTCOMES)
    return {
        "version": RESEARCH_ELIGIBILITY_VERSION,
        "counts": counts,
        "total": len(list(records or [])),
        "fresh_requests": fresh,
        "cache_hits": cache,
        "completion": completion,
        "useful_new_evidence": int(useful_new_evidence or 0),
        "newly_resolved_fields": int(newly_resolved_fields or 0),
        "achieved_progress": bool(int(useful_new_evidence or 0) or int(newly_resolved_fields or 0)),
        "note": (
            "Completion is not progress. Cache reuse is not a provider request, and a completed "
            "lookup with no new evidence is reported as no achievement."
        ),
    }


def record_request(outcome: str, *, cached: bool = False) -> Dict[str, Any]:
    """Classify one executed lookup as a fresh HTTP request or a cache reuse."""
    name = str(outcome or "").strip().lower()
    if cached or name in CACHED_OUTCOMES:
        return {"outcome": OUTCOME_CACHE_HIT, "fresh_request": False, "http_requests": 0}
    return {"outcome": OUTCOME_FRESH, "fresh_request": True, "http_requests": 1}
