"""Shared full-library validation for MusicVault.

Every root is validated by the *same* engine policy: identity, hydration, provider research,
first-party acoustic analysis, taxonomy and confidence rules. This module never invents a parallel
classifier for Vault tracks and never treats a populated folder, a manually filled spreadsheet row
or an imported value as independent corroboration of itself.

Vocabulary
----------
location bucket
    Where a stable Drive file ID is a member: ``source_only``, ``destination_only``, ``both``
    (overlap) or ``unmapped`` (no membership row). A membership that only references a root which is
    not part of this configuration is reported as ``stale_root`` instead of being silently counted.
scope state
    Whether the record takes part in validation: ``included`` or one of the explicit exclusions
    (``excluded_quarantined``, ``excluded_stale``, ``excluded_unmapped``, ``excluded_stale_root``).
verdict
    ``verified`` (engine evidence meets the current acceptance rules), ``review_partial``,
    ``held_review`` (terminal reason needs a human/provider change), ``pending`` (a runnable stage
    remains) or ``excluded``.

All planning is read-only: it reads tracks, root membership, stored candidates and acoustic rows and
performs no network call, no provider request and no write.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..db import Database, _utc_iso
from ..models import Track
from .acoustic_evidence import (
    ACTION_ANALYZE,
    ACTION_COMPLETE,
    ACTION_HOLD,
    AcousticEvidence,
    acoustic_field_action,
    acoustic_stage_state,
    acoustic_work_gate,
    assess_acoustic_evidence,
)
from .progress import (
    CONFLICT_LABEL,
    FIELD_ORDER,
    STATE_CONFLICT,
    STATE_MISSING,
    STATE_PROVISIONAL,
    STATE_RETAINED,
    DisplayField,
    resolve_display_fields,
    resolve_display_fields_detailed,
)

VALIDATION_VERSION = "v2.1.0"

# Optional core fields may be blank without blocking core completion. A blank subgenre is reported
# as an optional gap, never as a problem; a conflict, provisional or retained subgenre value is
# still a genuine evidence state and stays a readiness reason.
OPTIONAL_CORE_FIELDS: Tuple[str, ...] = ("subgenre",)
ACTION_OPTIONAL = "optional_blank"

LOCATION_SOURCE = "source_only"
LOCATION_DESTINATION = "destination_only"
LOCATION_BOTH = "both"
LOCATION_UNMAPPED = "unmapped"
LOCATION_STALE_ROOT = "stale_root"
LOCATION_BUCKETS = (LOCATION_SOURCE, LOCATION_DESTINATION, LOCATION_BOTH, LOCATION_UNMAPPED, LOCATION_STALE_ROOT)

SCOPE_INCLUDED = "included"
SCOPE_QUARANTINED = "excluded_quarantined"
SCOPE_STALE = "excluded_stale"
SCOPE_UNMAPPED = "excluded_unmapped"
SCOPE_STALE_ROOT = "excluded_stale_root"
SCOPE_STATES = (SCOPE_INCLUDED, SCOPE_QUARANTINED, SCOPE_STALE, SCOPE_UNMAPPED, SCOPE_STALE_ROOT)

STAGE_HYDRATION = "hydration"
STAGE_RESEARCH = "research"
STAGE_ACOUSTIC = "acoustic"
STAGE_ORDER = (STAGE_HYDRATION, STAGE_RESEARCH, STAGE_ACOUSTIC)

VERDICT_VERIFIED = "verified"
VERDICT_PARTIAL = "review_partial"
VERDICT_HELD = "held_review"
VERDICT_PENDING = "pending"
VERDICT_EXCLUDED = "excluded"
VERDICT_ORDER = (VERDICT_VERIFIED, VERDICT_PARTIAL, VERDICT_HELD, VERDICT_PENDING, VERDICT_EXCLUDED)

# Research states (derived from persisted evidence, never assumed from a status string alone).
RESEARCH_COMPLETE = "complete"
RESEARCH_PENDING = "pending"
RESEARCH_DEFERRED = "deferred_retry"
RESEARCH_EXHAUSTED = "exhausted_retry_limit"
RESEARCH_BLOCKED = "unresolved_blocked"
RESEARCH_NO_ENGINE_ATTEMPT = "no_engine_attempt"

DEFAULT_MAX_ATTEMPTS = 3
_TRUSTED_HYDRATION_METHODS = (
    "embedded_ranged",
    "embedded_full",
    "full_download",
    "preserved_same_version",
    "combined_header_ranged",
)


# --------------------------------------------------------------------------------------------
# Small pure predicates
# --------------------------------------------------------------------------------------------

def _norm_version(track: Track) -> str:
    return str(track.metadata.version or track.md5 or track.modified_time or "").strip()


def _has_identity(track: Track) -> bool:
    return bool(track.metadata.artist.strip() and track.metadata.title.strip())


def _version_matches(stamped: str, version: str) -> bool:
    stamped = (stamped or "").strip()
    version = (version or "").strip()
    return not stamped or not version or stamped == version


def hydration_state(track: Track) -> Tuple[str, str]:
    """Return ``(state, reason)`` for the hydration stage from persisted evidence only."""
    if track.quarantined:
        return "excluded", "quarantined"
    if track.content_stale:
        return "excluded", "content_stale"
    ver = _norm_version(track)
    status = (track.hydration_status or "pending").strip() or "pending"
    method = (track.hydration_method or "").strip()
    if status in ("success", "partial") and _version_matches(track.hydration_version, ver):
        trusted = any(method.startswith(prefix) for prefix in _TRUSTED_HYDRATION_METHODS)
        return "complete", "trusted_inspection" if trusted else f"status_{status}"
    if status == "permanent_unsupported":
        return "unsupported", "permanent_unsupported"
    if status == "unresolved" and _version_matches(track.hydration_version, ver):
        # Inspected and genuinely tagless: hydration cannot progress further by retrying.
        return "insufficient", "inspected_without_identity"
    if status == "retryable_failure":
        if track.hydration_attempts >= 4:
            return "exhausted", "hydration_retry_limit"
        return "pending", "retryable_failure"
    if track.hydration_version and not _version_matches(track.hydration_version, ver):
        return "pending", "version_changed"
    return "pending", "not_inspected"


def research_state(track: Track, now_iso: str = "", max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> Tuple[str, str]:
    """Return ``(state, reason)`` for the research stage from persisted evidence only."""
    if track.quarantined:
        return "excluded", "quarantined"
    if track.content_stale:
        return "excluded", "content_stale"
    status = (track.research_status or "pending").strip() or "pending"
    ver = _norm_version(track)
    version_changed = bool(track.research_version and ver and track.research_version != ver)
    if version_changed:
        return RESEARCH_PENDING, "version_changed"
    if status in ("success", "partial", "no_match") and not track.research_incomplete:
        if track.research_attempts <= 0:
            # A copied/imported status without any engine attempt is not engine validation.
            return RESEARCH_NO_ENGINE_ATTEMPT, "status_without_engine_attempt"
        return RESEARCH_COMPLETE, f"terminal_{status}"
    if status == "unresolved":
        return RESEARCH_BLOCKED, "unresolved_provider_block"
    next_retry = (track.research_next_retry_utc or "").strip()
    if track.research_attempts >= max_attempts:
        return RESEARCH_EXHAUSTED, "research_retry_limit"
    if next_retry and now_iso and next_retry > now_iso:
        return RESEARCH_DEFERRED, f"retry_after:{next_retry}"
    if status == "pending" and track.research_attempts > 0:
        # A consumed attempt that stayed due (e.g. a provider answered without terminal evidence) is
        # still pending work. The reason makes the counter reconciliation explicit instead of hiding it.
        return RESEARCH_PENDING, "pending_after_attempt"
    if status == "pending" and track.research_last_utc:
        # A recorded attempt that never advanced the attempt counter still counts as pending work.
        return RESEARCH_PENDING, "pending_after_recorded_lookup"
    return RESEARCH_PENDING, "due"


def acoustic_state(track: Track, analysis: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """Return ``(state, reason)`` for the acoustic stage from the canonical currency rule.

    File-content freshness and analyzer-algorithm freshness are assessed separately: an old
    analyzer version is stale evidence even when the file has not changed, and is eligible for one
    targeted re-analysis (see ``acoustic_evidence``).
    """
    if track.quarantined:
        return "excluded", "quarantined"
    if track.content_stale:
        return "excluded", "content_stale"
    return acoustic_stage_state(assess_acoustic_evidence(analysis, _norm_version(track)))


def _confidence_accepted(confidence: str) -> bool:
    return (confidence or "").upper() in ("HIGH", "MEDIUM")


def optional_field_gaps(fields: Dict[str, DisplayField]) -> List[str]:
    """Blank optional fields, reported separately from problems (never a hold or a failure)."""
    gaps: List[str] = []
    for name in OPTIONAL_CORE_FIELDS:
        item = fields.get(name)
        if item is None or not item.value:
            gaps.append(f"{name}:missing_optional")
    return gaps


def core_fields_readiness(fields: Dict[str, DisplayField]) -> Tuple[bool, str]:
    """Read-only acceptance rule for the core fields (shared with research exports).

    Only HIGH/MEDIUM confidence is production-acceptable; retained embedded tags, provisional
    low-confidence values and conflicts are explicitly not ready. A *blank optional* field
    (``OPTIONAL_CORE_FIELDS``) is not a problem: it is reported by ``optional_field_gaps`` so a
    missing optional subgenre can never on its own make core completion false. This is a validation
    view, never a write authorization.
    """
    problems: List[str] = []
    for name in FIELD_ORDER:
        item = fields.get(name)
        if item is None or not item.value:
            if name not in OPTIONAL_CORE_FIELDS:
                problems.append(f"{name}:missing")
            continue
        if item.state == STATE_CONFLICT:
            problems.append(f"{name}:conflict")
            continue
        if item.state == STATE_PROVISIONAL:
            problems.append(f"{name}:provisional_low_confidence")
            continue
        if item.state == STATE_RETAINED:
            problems.append(f"{name}:retained_unverified")
            continue
        if name in ("genre", "subgenre") and not _confidence_accepted(item.confidence):
            problems.append(f"{name}:confidence_{item.confidence or 'unknown'}")
    if problems:
        return False, ",".join(problems)
    return True, "all_core_fields_resolved"


def field_is_resolved(name: str, item: Optional[DisplayField]) -> bool:
    """True only when stored evidence accepts the field under the existing HIGH/MEDIUM policy."""
    if item is None or not item.value:
        return False
    if item.state in (STATE_CONFLICT, STATE_PROVISIONAL, STATE_RETAINED):
        return False
    return _confidence_accepted(item.confidence)


def field_action_plan(
    fields: Dict[str, DisplayField],
    research_stage_state: str,
    evidence: AcousticEvidence,
) -> Dict[str, Dict[str, str]]:
    """Derive one honest next action per core field (no writes, no provider calls)."""
    actions: Dict[str, Dict[str, str]] = {}
    for name in ("bpm", "key"):
        action, reason = acoustic_field_action(evidence, field_is_resolved(name, fields[name]))
        actions[name] = {"action": action, "reason": reason}

    research_pending = research_stage_state in (
        RESEARCH_PENDING,
        RESEARCH_DEFERRED,
        RESEARCH_NO_ENGINE_ATTEMPT,
    )
    for name in ("genre", "subgenre"):
        item = fields[name]
        if field_is_resolved(name, item):
            action, reason = ACTION_COMPLETE, "field_resolved_by_evidence"
        elif item.state == STATE_CONFLICT:
            action, reason = ACTION_HOLD, "conflicting_evidence_review"
        elif name in OPTIONAL_CORE_FIELDS and not item.value:
            # Optional field left blank: nothing is missing that a workflow must recover, so no
            # research, provider or acoustic action may be demanded on its behalf.
            action, reason = ACTION_OPTIONAL, "optional_field_blank"
        elif research_stage_state == RESEARCH_DEFERRED:
            action, reason = "waiting_provider", "research_deferred_retry"
        elif research_pending:
            action, reason = "research_due", "research_stage_pending"
        elif research_stage_state == RESEARCH_EXHAUSTED:
            action, reason = ACTION_HOLD, "research_retry_limit"
        elif research_stage_state == RESEARCH_BLOCKED:
            action, reason = ACTION_HOLD, "research_provider_blocked"
        elif research_stage_state == RESEARCH_COMPLETE:
            action, reason = ACTION_HOLD, "no_additional_evidence_route"
        else:
            action, reason = ACTION_HOLD, "research_not_terminal"
        actions[name] = {"action": action, "reason": reason}
    return actions


def _recording_identity_verified(candidates: Sequence[Any], version: str) -> bool:
    from ..providers.base import canonical_provider_family

    for candidate in candidates:
        family = canonical_provider_family(
            getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
        )
        if family == "wikidata":
            continue
        if str(getattr(candidate, "verification", "") or "") not in (
            "ISRC supported",
            "Duration supported",
        ):
            continue
        candidate_version = str(getattr(candidate, "content_version", "") or "").strip()
        if not candidate_version or not version or candidate_version == version:
            return True
    return False


def _candidate_parent_genres(candidates: Sequence[Any], version: str) -> set:
    """Distinct canonical parent genres supported by recording-verified candidates."""
    from ..providers.base import canonical_provider_family
    from .genre import canonical_genre

    parents = set()
    for candidate in candidates:
        if canonical_provider_family(
            getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
        ) == "wikidata":
            continue
        if str(getattr(candidate, "verification", "") or "") not in (
            "ISRC supported",
            "Duration supported",
        ):
            continue
        candidate_version = str(getattr(candidate, "content_version", "") or "").strip()
        if candidate_version and version and candidate_version != version:
            continue
        for raw in (getattr(candidate, "genre", None) or [])[:1]:
            parent = canonical_genre(str(raw))
            if parent:
                parents.add(parent)
    return parents


def parent_route_eligibility(
    fields: Dict[str, DisplayField],
    candidates: Sequence[Any],
    version: str,
    research_stage_state: str,
    *,
    track: Optional[Track] = None,
    research_reason: str = "",
    field_level: bool = False,
    provider_states: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Read-only parent-folder route rule (separate from full verification).

    An exact recording with a reliable, undisputed parent genre may be proposed for a
    parent-folder-only preview even while the subgenre needs review. Missing BPM/key never blocks
    that preview by itself. A disputed parent genre still holds. This NEVER authorizes a move.

    ``field_level=True`` opts into the v2.2.3 contract (:mod:`musicvault.core.eligibility`): a
    non-terminal research stage no longer blocks by itself when the identity and parent-genre
    evidence are complete, while identity, conflict, provider-authority and staleness safeguards
    are retained. The default path is unchanged for every existing caller.
    """
    if field_level:
        from .eligibility import field_level_parent_eligibility

        result = field_level_parent_eligibility(
            track,
            fields,
            candidates,
            version,
            research_stage_state,
            research_reason,
            provider_states=provider_states,
        )
        return bool(result["eligible"]), str(result["reason"])
    if research_stage_state != RESEARCH_COMPLETE:
        return False, "research_not_terminal"
    if not _recording_identity_verified(candidates, version):
        return False, "recording_identity_not_verified"

    genre = fields["genre"]
    reason_text = (genre.reason or "").lower()
    legacy_missing_phrase = reason_text.strip() == "missing or conflicting"
    reason_indicates_dispute = (not legacy_missing_phrase) and (
        "multiple parent genres" in reason_text
        or "parent_conflict" in reason_text
        or "disputed" in reason_text
        or "conflict" in reason_text
    )
    if (
        genre.state == STATE_CONFLICT
        or reason_indicates_dispute
        or len(_candidate_parent_genres(candidates, version)) > 1
    ):
        return False, "parent_genre_disputed"
    if not genre.value or genre.state in (STATE_MISSING, STATE_PROVISIONAL, STATE_RETAINED):
        return False, "parent_genre_unresolved"
    if not _confidence_accepted(genre.confidence):
        return False, f"parent_genre_confidence_{genre.confidence or 'unknown'}"
    try:
        from .genre import canonical_genre

        if not canonical_genre(genre.value):
            return False, "parent_genre_not_supported"
    except Exception:
        return False, "parent_genre_taxonomy_unavailable"

    if field_is_resolved("subgenre", fields["subgenre"]):
        return True, "parent_and_subgenre_ready"
    return True, "parent_genre_ready_subgenre_review"


def _persisted_provider_audit(track: Track) -> Dict[str, Any]:
    """Read the per-track provider audit persisted by the research policy (read-only)."""
    try:
        data = json.loads(getattr(track, "provider_calls_json", "") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def provider_audit_summary(track: Track) -> Dict[str, Any]:
    """Compact, secret-free per-provider audit persisted by the research policy (read-only)."""
    raw = _persisted_provider_audit(track)
    out: Dict[str, Any] = {}
    for provider_name, entry in raw.items():
        if provider_name == "_meta" or not isinstance(entry, dict):
            continue
        out[str(provider_name)] = {
            key: entry.get(key)
            for key in (
                "status",
                "lookup_result",
                "lookup_provenance",
                "lookup_detail",
                "error_kind",
                "http",
                "matches",
                "from_cache",
                "request_made",
                "actual_calls",
                "cache_hits",
                "skipped_calls",
                "lookup_completed",
                "retryable",
                "retry_until_utc",
                "waiting_on",
                "query_artist",
                "query_title",
                "query_isrc",
            )
        }
    return out


def hdrr_lookup_summary(
    candidates: Sequence[Any],
    research_done: bool,
    provider_audit: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Describe stored HDRR evidence honestly; never infer an unrecorded lookup result."""
    from ..providers.base import canonical_provider_family

    audit = (provider_audit or {}).get("HDRR") or (provider_audit or {}).get("hdrr") or {}
    recorded_audit = str(audit.get("lookup_result") or "") if isinstance(audit, dict) else ""
    audit_provenance = str(audit.get("lookup_provenance") or "") if isinstance(audit, dict) else ""
    hdrr = [
        c
        for c in candidates
        if canonical_provider_family(getattr(c, "source_family", "") or getattr(c, "provider", ""))
        == "hdrr"
    ]
    audit_detail = audit.get("lookup_detail") if isinstance(audit, dict) else {}
    common = {
        "invoked": bool(audit),
        "status": str(audit.get("status") or "") if isinstance(audit, dict) else "",
        "from_cache": bool(audit.get("from_cache")) if isinstance(audit, dict) else False,
        "request_made": bool(audit.get("request_made")) if isinstance(audit, dict) else False,
        "lookup_detail": dict(audit_detail) if isinstance(audit_detail, dict) else {},
    }
    if not hdrr:
        return {
            **common,
            "result": recorded_audit or ("no_stored_track_match" if research_done else "not_invoked"),
            "track_matches": 0,
            "provisional_track_matches": 0,
            "provenance": audit_provenance or "not_recorded",
        }
    recorded = next(
        (
            str((getattr(c, "source_metadata", None) or {}).get("lookup_result") or "")
            for c in hdrr
            if str((getattr(c, "source_metadata", None) or {}).get("lookup_result") or "")
        ),
        "",
    )
    track_matches = [
        c for c in hdrr if str(getattr(c, "match_confidence", "") or "") in ("exact", "fuzzy_conservative")
    ]
    provisional = [
        c
        for c in track_matches
        if (
            str(getattr(c, "genre_evidence_kind", "") or "") == "artist_derived"
            or (getattr(c, "source_metadata", None) or {}).get("genre_provenance_status")
            == "artist_level_genre_only"
        )
    ]
    if track_matches:
        return {
            **common,
            "result": recorded or recorded_audit or "track_level_candidate",
            "track_matches": len(track_matches),
            "provisional_track_matches": len(provisional),
            "provenance": audit_provenance or "stored_candidate",
        }
    return {
        **common,
        "result": recorded or recorded_audit or "artist_level_hint_only",
        "track_matches": 0,
        "provisional_track_matches": 0,
        "provenance": audit_provenance or "stored_candidate",
    }


def candidate_evidence_summary(candidates: Sequence[Any], max_items: int = 50) -> List[Dict[str, Any]]:
    """Secret-free per-candidate evidence for exact-ID diagnostics (read-only).

    This reports what the engine actually stored: provider/source family, identity confidence,
    edition tokens, ISRC/duration support, taxonomy labels and the recorded lookup provenance.
    It never infers a rejected edition that was not persisted; HDRR rejected-edition counts live in
    ``hdrr_lookup.lookup_detail`` instead.
    """
    from .matcher import extract_version_tokens

    rows: List[Dict[str, Any]] = []
    for candidate in list(candidates)[: max(0, int(max_items))]:
        verification = str(getattr(candidate, "verification", "") or "")
        low = verification.casefold()
        rejected_reason = ""
        if "identity mismatch" in low:
            rejected_reason = "identity_mismatch"
        elif "version conflict" in low:
            rejected_reason = "edition_conflict"
        elif "isrc conflict" in low:
            rejected_reason = "isrc_conflict"
        elif "duration conflict" in low:
            rejected_reason = "duration_conflict"
        elif "text only" in low or "title-only" in low:
            rejected_reason = "text_only_unverified"
        title = str(getattr(candidate, "title", "") or "")
        _base, editions, remixer = extract_version_tokens(title)
        meta = dict(getattr(candidate, "source_metadata", None) or {})
        rows.append(
            {
                "provider": str(getattr(candidate, "provider", "") or ""),
                "source_family": str(getattr(candidate, "source_family", "") or ""),
                "title": title,
                "artists": list(getattr(candidate, "artists", None) or []),
                "duration": getattr(candidate, "duration", None),
                "isrc": str(getattr(candidate, "isrc", "") or ""),
                "bpm": getattr(candidate, "bpm", None),
                "key": str(getattr(candidate, "key", "") or ""),
                "genre": list(getattr(candidate, "genre", None) or []),
                "raw_source_genre": list(getattr(candidate, "raw_source_genre", None) or []),
                "verification": verification,
                "identity_accepted": verification in ("ISRC supported", "Duration supported"),
                "rejected_reason": rejected_reason,
                "match_confidence": str(getattr(candidate, "match_confidence", "") or ""),
                "genre_evidence_kind": str(getattr(candidate, "genre_evidence_kind", "") or ""),
                "content_version": str(getattr(candidate, "content_version", "") or ""),
                "release_year": getattr(candidate, "release_year", None),
                "edition_tokens": sorted(editions),
                "remixer": remixer or "",
                "is_remix": bool(meta.get("is_remix") or remixer),
                "is_collaboration": bool(meta.get("is_collaboration")),
                "lookup_result": str(meta.get("lookup_result") or ""),
                "lookup_provenance": str(meta.get("lookup_provenance") or ""),
                "lookup_detail": dict(meta.get("lookup_detail") or {}),
                "isrc_match": bool(meta.get("isrc_match")),
                "genre_provenance_status": str(meta.get("genre_provenance_status") or ""),
                "url": str(getattr(candidate, "url", "") or ""),
            }
        )
    return rows


def field_provenance(name: str, item: DisplayField, research_done: bool) -> str:
    """Classify where a resolved value came from without inventing engine support."""
    if item.state == STATE_CONFLICT:
        return "conflict"
    if not item.value:
        return "missing"
    reason = (item.reason or "").lower()
    if "user confirmed" in reason:
        return "user_confirmed"
    if item.state == STATE_RETAINED or "embedded tag only" in reason or "retained" in reason:
        return "embedded_tag_unverified"
    if item.state == STATE_PROVISIONAL or (item.confidence or "").upper() == "LOW":
        return "engine_low_confidence" if research_done else "low_confidence_unknown_source"
    if "local_acoustic" in reason or "acoustic" in reason:
        return "engine_acoustic"
    if "artist rule" in reason or "explicit track exception" in reason or "explicit approved" in reason:
        return "artist_rule"
    if research_done:
        return "engine_recording_supported"
    return "unknown_provenance"


# --------------------------------------------------------------------------------------------
# Inventory / membership reconciliation
# --------------------------------------------------------------------------------------------

def _membership_map(conn: Any) -> Dict[str, List[Dict[str, Any]]]:
    rows = conn.execute(
        "SELECT file_id, role, root_id, parent_id, path_json, ambiguous FROM root_membership"
    ).fetchall()
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        try:
            path = json.loads(r["path_json"] or "[]")
        except (ValueError, TypeError):
            path = []
        out.setdefault(str(r["file_id"]), []).append(
            {
                "role": str(r["role"] or ""),
                "root_id": str(r["root_id"] or ""),
                "parent_id": str(r["parent_id"] or ""),
                "path": path if isinstance(path, list) else [],
                "ambiguous": bool(r["ambiguous"]),
            }
        )
    return out


def classify_location(
    memberships: Sequence[Dict[str, Any]],
    source_root_id: str,
    vault_root_id: str,
) -> Tuple[str, str]:
    """Return ``(location_bucket, current_parent_id)`` for one stable file ID."""
    authorized = [m for m in memberships if m["root_id"] in (source_root_id, vault_root_id) and m["root_id"]]
    if not authorized:
        return (LOCATION_STALE_ROOT if memberships else LOCATION_UNMAPPED), ""
    roles = {m["role"] for m in authorized}
    parent = next((m["parent_id"] for m in authorized if m["role"] == "destination"), "") or (
        authorized[0]["parent_id"] if authorized else ""
    )
    if "source" in roles and "destination" in roles:
        return LOCATION_BOTH, parent
    if "source" in roles:
        return LOCATION_SOURCE, parent
    if "destination" in roles:
        return LOCATION_DESTINATION, parent
    # Authorized root but no recognised role label: keep it visible rather than guessing.
    return LOCATION_UNMAPPED, parent


def scope_state_for(track: Track, location: str) -> Tuple[str, str]:
    if track.quarantined:
        return SCOPE_QUARANTINED, track.quarantine_reason or "quarantined"
    if track.content_stale:
        return SCOPE_STALE, "content_stale"
    if location == LOCATION_UNMAPPED:
        return SCOPE_UNMAPPED, "no_root_membership"
    if location == LOCATION_STALE_ROOT:
        return SCOPE_STALE_ROOT, "membership_root_not_authorized"
    return SCOPE_INCLUDED, ""


# --------------------------------------------------------------------------------------------
# Per-track validation
# --------------------------------------------------------------------------------------------

def _empty_fields(reason: str) -> Dict[str, DisplayField]:
    return {
        name: DisplayField(field=name, value="", state=STATE_MISSING, confidence="", reason=reason)
        for name in FIELD_ORDER
    }


def _acoustic_raw_prediction(analysis: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Expose the stored raw acoustic measurement separately from accepted metadata.

    A LOW key stays a raw prediction: exporting it must never look like an accepted field value. Every
    value here is read from the stored row; nothing is reconstructed when it was not persisted.
    """
    if not analysis:
        return {"available": False, "accepted_by_engine": False}
    return {
        "available": True,
        "accepted_by_engine": False,
        "acceptance": "raw_prediction_only; field acceptance is decided separately",
        "raw_key": analysis.get("raw_key") or "",
        "key": analysis.get("key") or "",
        "key_confidence": analysis.get("key_confidence") or "",
        "key_reason": analysis.get("key_reason") or "",
        "key_correlation": analysis.get("key_correlation"),
        "key_margin": analysis.get("key_margin"),
        "raw_bpm": analysis.get("raw_bpm"),
        "bpm": analysis.get("bpm"),
        "bpm_confidence": analysis.get("bpm_confidence") or "",
        "bpm_reason": analysis.get("bpm_reason") or "",
        "windows_analyzed": analysis.get("windows_analyzed"),
        "seconds_analyzed": analysis.get("seconds_analyzed"),
        "decode_method": analysis.get("decode_method") or "",
        "bytes_transferred": analysis.get("bytes_transferred"),
        "analysis_ms": analysis.get("analysis_ms"),
        "analyzer_version": analysis.get("analyzer_version") or "",
        "content_version": analysis.get("content_version") or "",
    }


def evaluate_track(
    track: Track,
    *,
    candidates: Sequence[Any],
    analysis: Optional[Dict[str, Any]],
    memberships: Sequence[Dict[str, Any]],
    source_root_id: str,
    vault_root_id: str,
    now_iso: str = "",
    artist_rules: Optional[Iterable[Any]] = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    hdrr_policy: Optional[Dict[str, Any]] = None,
    user_overrides: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Evaluate one track against the shared policy (pure; reads nothing, writes nothing)."""
    location, current_parent = classify_location(memberships, source_root_id, vault_root_id)
    scope_state, scope_reason = scope_state_for(track, location)
    ver = _norm_version(track)
    hyd_state, hyd_reason = hydration_state(track)
    res_state, res_reason = research_state(track, now_iso=now_iso, max_attempts=max_attempts)
    evidence = assess_acoustic_evidence(analysis, ver)
    ac_state, ac_reason = acoustic_stage_state(evidence)
    has_identity = _has_identity(track)

    research_done = res_state == RESEARCH_COMPLETE
    if candidates or research_done:
        fields, proposal = resolve_display_fields_detailed(
            track.metadata,
            list(candidates),
            artist_rules=artist_rules,
            file_id=track.file_id,
            hdrr_policy=hdrr_policy,
            user_overrides=user_overrides,
        )
    else:
        fields, proposal = _empty_fields("engine research not completed"), {}
    if proposal:
        from .rules import canonical_evidence

        evidence_bundle = canonical_evidence(list(candidates), proposal)
    else:
        evidence_bundle = {"used": [], "rejected": []}
    ready, readiness_reasons = core_fields_readiness(fields)
    provenance = {name: field_provenance(name, fields[name], research_done) for name in FIELD_ORDER}
    actions = field_action_plan(fields, res_state, evidence)
    parent_route_ok, parent_route_reason = parent_route_eligibility(fields, candidates, ver, res_state)
    persisted_audit = _persisted_provider_audit(track)
    hdrr_lookup = hdrr_lookup_summary(candidates, research_done, persisted_audit)

    pending_stage = ""
    verdict = VERDICT_PENDING
    reason = ""
    stages: Dict[str, Dict[str, str]] = {
        STAGE_HYDRATION: {"state": hyd_state, "reason": hyd_reason},
        STAGE_RESEARCH: {"state": res_state, "reason": res_reason},
        STAGE_ACOUSTIC: {"state": ac_state, "reason": ac_reason},
    }

    if scope_state != SCOPE_INCLUDED:
        verdict, reason = VERDICT_EXCLUDED, scope_reason or scope_state
    elif not has_identity:
        if hyd_state == "pending":
            verdict, pending_stage, reason = VERDICT_PENDING, STAGE_HYDRATION, "identity_missing_needs_inspection"
        elif hyd_state == "exhausted":
            verdict, reason = VERDICT_HELD, "hydration_retry_limit"
        elif hyd_state == "unsupported":
            verdict, reason = VERDICT_HELD, "hydration_permanently_unsupported"
        else:
            verdict, reason = VERDICT_HELD, f"missing_identity_after_{hyd_state}"
    elif res_state in (RESEARCH_PENDING, RESEARCH_DEFERRED, RESEARCH_NO_ENGINE_ATTEMPT):
        verdict, pending_stage = VERDICT_PENDING, STAGE_RESEARCH
        reason = res_reason
    elif res_state == RESEARCH_EXHAUSTED:
        verdict, reason = VERDICT_HELD, "research_retry_limit"
    elif res_state == RESEARCH_BLOCKED:
        verdict, reason = VERDICT_HELD, "research_provider_blocked"
    else:
        # Research is terminal at the current version. BPM/key may still be recoverable from audio,
        # including after a terminal no_match: a missing genre citation must not starve acoustic work.
        unresolved_core = [
            name
            for name in ("bpm", "key")
            if fields[name].state in (STATE_MISSING, STATE_PROVISIONAL, STATE_RETAINED, STATE_CONFLICT)
            or not _confidence_accepted(fields[name].confidence)
        ]
        if unresolved_core and ac_state == "pending":
            verdict, pending_stage, reason = VERDICT_PENDING, STAGE_ACOUSTIC, ac_reason
        elif any(fields[name].state == STATE_CONFLICT for name in FIELD_ORDER):
            conflicts = ",".join(name for name in FIELD_ORDER if fields[name].state == STATE_CONFLICT)
            verdict, reason = VERDICT_HELD, f"conflict:{conflicts}"
        elif unresolved_core and ac_state == "complete":
            # Current evidence exists but does not resolve the field. Repeating the same analyzer on
            # the same bytes is not a justified retry; hold with an explicit reason.
            verdict, reason = VERDICT_HELD, "acoustic_evidence_insufficient_no_retry"
        elif (track.research_status or "") == "no_match":
            # Terminal: no catalogue match means genre/subgenre cannot become engine-verified.
            verdict, reason = VERDICT_HELD, "research_no_match"
        elif ac_state == "insufficient" and (fields["bpm"].value in ("", CONFLICT_LABEL) or fields["key"].value in ("", CONFLICT_LABEL)):
            verdict, reason = VERDICT_HELD, f"acoustic_{ac_reason}"
        elif ready:
            verdict, reason = VERDICT_VERIFIED, "core_fields_resolved"
        elif any(fields[name].value for name in ("genre", "bpm")):
            verdict, reason = VERDICT_PARTIAL, readiness_reasons
        else:
            verdict, reason = VERDICT_HELD, "insufficient_recording_evidence"

    legacy_fields_present = bool(
        (track.metadata.embedded_genre or "").strip()
        or (track.metadata.embedded_bpm or "").strip()
        or (track.metadata.embedded_key or "").strip()
    )
    if research_done and (candidates or analysis):
        evidence_origin = "engine_supported"
    elif research_done:
        evidence_origin = "engine_research_without_candidates"
    elif legacy_fields_present or track.metadata.artist.strip():
        evidence_origin = "no_engine_evidence"
    else:
        evidence_origin = "unknown_provenance"

    return {
        "file_id": track.file_id,
        "name": track.name,
        "version": ver,
        "file_size_bytes": int(track.size or 0),
        "size_known": bool(track.size and int(track.size) > 0),
        "location": location,
        "current_parent_id": current_parent,
        "location_ambiguous": bool(track.location_ambiguous or any(m["ambiguous"] for m in memberships)),
        "scope_state": scope_state,
        "scope_reason": scope_reason,
        "included": scope_state == SCOPE_INCLUDED,
        "is_live_source_record": bool(track.is_live_source),
        "identity": {
            "artist": track.metadata.artist,
            "title": track.metadata.title,
            "has_identity": has_identity,
            "identity_origin": track.metadata.identity_origin,
            "identity_confidence": track.metadata.identity_confidence,
            "engine_identity_trusted": track.metadata.identity_confidence in ("verified_embedded", "sheet_exact_id"),
        },
        "stages": stages,
        "pending_stage": pending_stage,
        "research_terminal_status": track.research_status,
        "research_attempts": track.research_attempts,
        "research_deferrals": track.research_deferrals,
        "research_next_retry_utc": track.research_next_retry_utc or None,
        "acoustic_analyzer_version": (analysis or {}).get("analyzer_version"),
        "acoustic_evidence": {**evidence.to_dict(), "raw_prediction": _acoustic_raw_prediction(analysis)},
        "acoustic_execution_eligible": bool(acoustic_work_gate(evidence)[0]),
        "acoustic_execution_reason": acoustic_work_gate(evidence)[1],
        "field_actions": actions,
        "parent_route_eligible": bool(parent_route_ok),
        "parent_route_reason": parent_route_reason,
        "parent_route_subgenre_review": bool(
            parent_route_ok and parent_route_reason == "parent_genre_ready_subgenre_review"
        ),
        "hdrr_lookup": hdrr_lookup,
        "provider_audit": provider_audit_summary(track),
        "fields": {
            name: {
                "value": fields[name].value or None,
                "confidence": fields[name].confidence or None,
                "state": fields[name].state,
                "provenance": provenance[name],
                "reason": fields[name].reason or None,
                "hint": fields[name].hint or None,
            }
            for name in FIELD_ORDER
        },
        "core_fields_ready": bool(ready),
        "readiness_reasons": readiness_reasons,
        "legacy_fields_present": legacy_fields_present,
        "engine_evidence_origin": evidence_origin,
        "engine_researched": bool(track.research_attempts > 0 and research_done),
        "engine_acoustic": ac_state == "complete",
        "verdict": verdict,
        "verdict_reason": reason,
        "candidates_count": len(candidates),
        # --- one authoritative decision object, shared by preview/diagnose/coverage/sheet preview ---
        "decision_policy": str((proposal.get("genre_policy_version") or "") or ""),
        "genre_resolution": proposal.get("genre_resolution") or {},
        "accepted_parent": str(proposal.get("accepted_parent") or ""),
        "accepted_parent_trusted": bool(proposal.get("accepted_parent_trusted")),
        "parent_hints": proposal.get("parent_hints") or {},
        "evidence_used": evidence_bundle["used"],
        "evidence_rejected": evidence_bundle["rejected"],
        "hdrr_subgenre_policy": proposal.get("hdrr_subgenre_policy") or {},
        "non_promotion_hints": list(proposal.get("non_promotion_hints") or []),
        "artist_rule_override_fields": list(proposal.get("artist_rule_override_fields") or []),
        "user_confirmed_fields": list(proposal.get("user_confirmed_fields") or []),
        "user_override_conflicts": list(proposal.get("user_override_conflicts") or []),
        "recording_identity_confidence": str(proposal.get("recording_identity_confidence") or ""),
    }


# --------------------------------------------------------------------------------------------
# Library plan
# --------------------------------------------------------------------------------------------

def _scope_filter(scope: str) -> Tuple[str, ...]:
    """Location buckets for a scope, via the shared v2.1.7 library-scope contract.

    ``library`` stays a working alias for ``all`` and an unknown spelling raises instead of
    silently widening to the whole library. All-library includes the unknown/stale-root buckets so
    those memberships are reported explicitly as excluded rather than disappearing from the totals.
    """
    from .library_scope import scope_locations

    return scope_locations(scope)


def plan_validation(
    db: Database,
    config: Any,
    *,
    scope: str = "library",
    artist_rules: Optional[Iterable[Any]] = None,
    now_utc: Optional[datetime] = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    sample_limit: int = 10,
    tracks: Optional[Sequence[Track]] = None,
    memberships: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    candidates_map: Optional[Dict[str, List[Any]]] = None,
    acoustic_map: Optional[Dict[str, Dict[str, Any]]] = None,
    file_ids: Optional[Sequence[str]] = None,
    hdrr_policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the read-only validation plan. Zero network calls, zero writes.

    ``file_ids`` is a strict allowlist: only those exact stable IDs are planned, unknown IDs are
    reported, and no other track is ever added. An empty/omitted allowlist keeps scope semantics.
    """
    now_dt = now_utc or datetime.now(timezone.utc)
    now_iso = _utc_iso(now_dt)
    source_root = str(getattr(config, "source_folder_id", "") or "")
    vault_root = str(getattr(config, "vault_folder_id", "") or "")

    if tracks is None or memberships is None or acoustic_map is None:
        with closing(db._get_connection()) as conn:
            all_tracks = list(tracks) if tracks is not None else db.get_all_tracks()
            if memberships is None:
                memberships = _membership_map(conn)
            if acoustic_map is None:
                acoustic_map = {
                    str(r["file_id"]): dict(r) for r in conn.execute("SELECT * FROM acoustic_analyses").fetchall()
                }
    else:
        all_tracks = list(tracks)

    requested_ids: List[str] = []
    unknown_ids: List[str] = []
    selection_mode = "scope"
    library_record_count = len(all_tracks)
    if file_ids:
        selection_mode = "exact_file_ids"
        for fid in file_ids:
            value = str(fid or "").strip()
            if value and value not in requested_ids:
                requested_ids.append(value)
        known_ids = {t.file_id for t in all_tracks}
        unknown_ids = [fid for fid in requested_ids if fid not in known_ids]
        wanted_ids = set(requested_ids) & known_ids
        all_tracks = [t for t in all_tracks if t.file_id in wanted_ids]

    if candidates_map is None:
        candidates_map = db.get_candidates_map([t.file_id for t in all_tracks])

    if artist_rules is None:
        try:
            from .artist_rules import load_artist_rules

            # Read-only plan: never seed or upgrade artist rules in the database. The in-memory
            # default keeps the classification effect identical to a persisting load.
            artist_rules = load_artist_rules(
                db=db,
                config=config,
                active_only=True,
                seed_defaults=False,
                ephemeral_defaults=True,
            )
        except Exception:
            artist_rules = []

    if hdrr_policy is None:
        from .rules import hdrr_policy_from_config

        hdrr_policy = hdrr_policy_from_config(config)

    # Durable user-confirmed sheet selections are locks, never suggestions. Load them once so every
    # read-only surface renders the same locked value and future scans cannot overwrite it.
    user_overrides_by_file: Dict[str, Dict[str, str]] = {}
    with closing(db._get_connection()) as conn:
        for row in conn.execute(
            "SELECT file_id, field_name, value FROM field_decisions WHERE state='USER_LOCKED'"
        ).fetchall():
            value = str(row["value"] or "").strip()
            if value:
                user_overrides_by_file.setdefault(str(row["file_id"]), {})[
                    str(row["field_name"])
                ] = value

    wanted_locations = _scope_filter(scope)
    records: List[Dict[str, Any]] = []
    location_counts: Counter = Counter()
    scope_counts: Counter = Counter()
    verdict_counts: Counter = Counter()
    verdicts_by_location: Dict[str, Counter] = {bucket: Counter() for bucket in LOCATION_BUCKETS}
    stage_counts: Counter = Counter()
    hold_reasons: Counter = Counter()
    samples: Dict[str, List[str]] = {v: [] for v in VERDICT_ORDER}
    provenance_counts: Counter = Counter()
    field_action_counts: Counter = Counter()
    acoustic_currency_counts: Counter = Counter()
    parent_route_counts: Counter = Counter()
    parent_route_hold_reasons: Counter = Counter()

    for track in all_tracks:
        roles = memberships.get(track.file_id, [])
        record = evaluate_track(
            track,
            candidates=candidates_map.get(track.file_id, []),
            analysis=acoustic_map.get(track.file_id),
            user_overrides=user_overrides_by_file.get(track.file_id),
            memberships=roles,
            source_root_id=source_root,
            vault_root_id=vault_root,
            now_iso=now_iso,
            artist_rules=artist_rules,
            max_attempts=max_attempts,
            hdrr_policy=hdrr_policy,
        )
        # v2.1.6 P0B: a descriptive parent and a route-eligible parent are not the same claim.
        # ``evaluate_track`` resolves from every stored candidate; the routing contract excludes
        # policy-disabled, stale, wikidata and content-mismatched evidence first. When those
        # exclusions are non-empty, the route fields are taken from the shared contract so a
        # validation export can never call a record eligible on evidence the planner must reject.
        if record.get("included"):
            try:
                from .coverage import _disabled_families
                from .manual_state import build_manual_snapshot, snapshot_record
                from .routing import assess_route, candidate_exclusions as _route_exclusions

                track_candidates = candidates_map.get(track.file_id, [])
                _usable, route_excluded = _route_exclusions(
                    track, track_candidates, disabled_families=_disabled_families(config)
                )
                if route_excluded:
                    manual_snapshot = build_manual_snapshot(db, file_ids=[track.file_id])
                    routing = assess_route(
                        track,
                        track_candidates,
                        disabled_families=_disabled_families(config),
                        artist_rules=artist_rules,
                        hdrr_policy=hdrr_policy,
                        manual_state=snapshot_record(manual_snapshot, track.file_id),
                        research_state=str(
                            (record.get("stages") or {}).get(STAGE_RESEARCH, {}).get("state") or ""
                        ),
                    )
                    record["parent_route_descriptive_eligible"] = bool(
                        record.get("parent_route_eligible")
                    )
                    record["parent_route_descriptive_reason"] = record.get("parent_route_reason") or ""
                    record["parent_route_eligible"] = bool(routing["parent_route"]["eligible"])
                    record["parent_route_reason"] = str(routing["parent_route"]["reason"] or "")
                    record["parent_route_subgenre_review"] = bool(
                        routing["parent_route"]["eligible"]
                        and routing["parent_route"]["subgenre_review_outstanding"]
                    )
                    record["parent_route_contract"] = {
                        "contract_version": routing["contract_version"],
                        # The parent the contract actually decided on, so a read-only report
                        # resolves the destination from the same value the planner would use.
                        "parent": str((routing.get("parent_route") or {}).get("parent") or ""),
                        "excluded": (routing.get("evidence") or {}).get("excluded") or {},
                        "decision_digest": routing["decision_digest"],
                    }
            except Exception as exc:  # fail closed: never claim eligibility the contract cannot prove
                record["parent_route_descriptive_eligible"] = bool(
                    record.get("parent_route_eligible")
                )
                record["parent_route_descriptive_reason"] = record.get("parent_route_reason") or ""
                record["parent_route_eligible"] = False
                record["parent_route_reason"] = "routing_contract_error"
                record["parent_route_subgenre_review"] = False
                record["parent_route_contract"] = {"error": str(exc)}
        location_counts[record["location"]] += 1
        scope_counts[record["scope_state"]] += 1
        if record["location"] not in wanted_locations:
            continue
        records.append(record)
        verdict_counts[record["verdict"]] += 1
        verdicts_by_location[record["location"]][record["verdict"]] += 1
        provenance_counts[record["engine_evidence_origin"]] += 1
        for name, info in (record.get("field_actions") or {}).items():
            field_action_counts[f"{name}:{info.get('action')}"] += 1
        acoustic_currency_counts[
            str((record.get("acoustic_evidence") or {}).get("currency") or "unknown")
        ] += 1
        if record["included"]:
            if record.get("parent_route_eligible"):
                parent_route_counts["eligible"] += 1
                if record.get("parent_route_subgenre_review"):
                    parent_route_counts["subgenre_review_required"] += 1
            else:
                parent_route_hold_reasons[str(record.get("parent_route_reason") or "unknown")] += 1
        if record["pending_stage"]:
            stage_counts[record["pending_stage"]] += 1
        if record["verdict"] in (VERDICT_HELD, VERDICT_PARTIAL):
            hold_reasons[record["verdict_reason"].split(",")[0]] += 1
        if len(samples[record["verdict"]]) < max(0, int(sample_limit)):
            samples[record["verdict"]].append(record["file_id"])

    if requested_ids:
        selected_ids = {t.file_id for t in all_tracks}
        selected_memberships = {
            fid: rows for fid, rows in memberships.items() if fid in selected_ids
        }
        source_ids = sum(1 for rows in selected_memberships.values() if any(r["role"] == "source" for r in rows))
        dest_ids = sum(1 for rows in selected_memberships.values() if any(r["role"] == "destination" for r in rows))
        unique_ids = len(selected_memberships)
        overlap_ids = sum(
            1
            for rows in selected_memberships.values()
            if {r["role"] for r in rows} >= {"source", "destination"}
        )
    else:
        with closing(db._get_connection()) as conn:
            source_ids = conn.execute(
                "SELECT COUNT(DISTINCT file_id) FROM root_membership WHERE role='source'"
            ).fetchone()[0]
            dest_ids = conn.execute(
                "SELECT COUNT(DISTINCT file_id) FROM root_membership WHERE role='destination'"
            ).fetchone()[0]
            unique_ids = conn.execute("SELECT COUNT(DISTINCT file_id) FROM root_membership").fetchone()[0]
            overlap_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT file_id FROM root_membership GROUP BY file_id HAVING COUNT(DISTINCT role) > 1)"
            ).fetchone()[0]

    included_records = [r for r in records if r["included"]]
    summary = {
        "validation_version": VALIDATION_VERSION,
        "scope": scope,
        "generated_utc": now_iso,
        "selection": {
            "mode": selection_mode,
            "requested_file_ids": requested_ids,
            "known_selected": len(all_tracks),
            "unknown_file_ids": unknown_ids,
            "library_stored_records": int(library_record_count),
            "expanded_beyond_allowlist": False,
        },
        "authorized_roots": {"source": source_root, "destination": vault_root},
        "inventory": {
            "stored_records": len(all_tracks),
            "unique_library_file_ids": int(unique_ids),
            "source_membership_file_ids": int(source_ids),
            "destination_membership_file_ids": int(dest_ids),
            "overlapping_root_file_ids": int(overlap_ids),
        },
        "location": {bucket: int(location_counts.get(bucket, 0)) for bucket in LOCATION_BUCKETS},
        "scope_states": {state: int(scope_counts.get(state, 0)) for state in SCOPE_STATES},
        "records_in_scope": len(records),
        "included_records": len(included_records),
        "verdicts": {v: int(verdict_counts.get(v, 0)) for v in VERDICT_ORDER},
        "verdicts_by_location": {
            bucket: {v: int(verdicts_by_location[bucket].get(v, 0)) for v in VERDICT_ORDER}
            for bucket in LOCATION_BUCKETS
        },
        "pending_stages": {stage: int(stage_counts.get(stage, 0)) for stage in STAGE_ORDER},
        "hold_reasons": dict(hold_reasons.most_common()),
        "evidence_origin": dict(provenance_counts),
        "parent_route": {
            "eligible": int(parent_route_counts["eligible"]),
            "subgenre_review_required": int(parent_route_counts["subgenre_review_required"]),
            "included_records": len(included_records),
            "not_eligible": len(included_records) - int(parent_route_counts["eligible"]),
            "not_eligible_reasons": dict(parent_route_hold_reasons.most_common()),
        },
        "field_actions": dict(field_action_counts),
        "acoustic_evidence": dict(acoustic_currency_counts),
        "samples": samples,
        "reconciles": (
            sum(verdict_counts.values()) == len(records)
            and sum(location_counts.values()) == len(all_tracks)
            and sum(scope_counts.values()) == len(all_tracks)
        ),
    }
    return {"summary": summary, "records": records}


# --------------------------------------------------------------------------------------------
# Bounded execution
# --------------------------------------------------------------------------------------------

def _default_stage_runners(
    config: Any,
    db: Database,
    drive: Any,
    providers_override: Optional[Dict[str, Any]],
    max_mib: float,
    max_file_mib: float,
) -> Dict[str, Callable[[List[Track]], Dict[str, Any]]]:
    def _hydrate(tracks: List[Track]) -> Dict[str, Any]:
        from .hydrator import hydrate_live_inventory

        summary = hydrate_live_inventory(
            db=db,
            drive_service=drive,
            limit=len(tracks),
            max_mib=max_mib,
            max_file_ranged_mib=max_file_mib,
            selected_tracks=tracks,
            secret_values=config.known_secrets(),
        )
        return {"attempted": summary.attempted, "bytes": summary.bytes_transferred}

    def _research(tracks: List[Track]) -> Dict[str, Any]:
        from .researcher import execute_research_batch

        summary = execute_research_batch(
            config=config,
            db=db,
            limit=max(1, len(tracks)),
            providers_override=providers_override,
            selected_tracks=tracks,
        )
        return {
            "attempted": summary.attempted,
            "attempts_consumed": summary.attempts_consumed,
            "attempted_with_deferral": summary.attempted_with_deferral,
            "deferred_without_attempt": summary.deferred_without_attempt,
            "completed": summary.completed_tracks,
            "no_match": summary.no_match,
            "match_verified": summary.matched_verified,
            "match_review_only": summary.matched_review_only,
            "deferred_reason_counts": dict(summary.deferred_reason_counts),
            "provider_outcome_counts": {
                str(k): dict(v) for k, v in (summary.provider_outcome_counts or {}).items()
            },
            "provider_telemetry": {
                str(k): dict(v) for k, v in (summary.provider_telemetry or {}).items()
            },
        }

    def _acoustic(tracks: List[Track]) -> Dict[str, Any]:
        from .scan_orchestrator import execute_acoustic_batch

        summary = execute_acoustic_batch(
            config,
            db,
            drive,
            scope="all",
            file_ids=[t.file_id for t in tracks],
            limit=len(tracks),
            max_mib=max_mib,
            max_file_mib=max_file_mib,
        )
        # Keep the executor's per-ID outcomes and reasons: a selected ID that never reached the
        # analyzer must never be reported as an empty skip.
        passthrough = {
            k: v for k, v in summary.items() if k not in ("results",)
        }
        passthrough["promoted"] = summary["candidates_promoted"]
        passthrough["bytes"] = summary["bytes_transferred"]
        return passthrough

    return {STAGE_HYDRATION: _hydrate, STAGE_RESEARCH: _research, STAGE_ACOUSTIC: _acoustic}


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def unattempted_stage_entries(stage_info: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Explicit per-ID reasons for tracks a stage selected but did not attempt."""
    entries: List[Dict[str, Any]] = []
    for item in stage_info.get("per_file") or []:
        if not isinstance(item, dict):
            continue
        if item.get("outcome") in ("skipped", "deferred"):
            entries.append(
                {
                    "file_id": str(item.get("file_id") or ""),
                    "name": str(item.get("name") or ""),
                    "outcome": str(item.get("outcome") or ""),
                    "reason": str(item.get("reason") or "unspecified"),
                }
            )
    return entries


def build_execution_summary(stages: Dict[str, Any]) -> Dict[str, Any]:
    """Aggregate requested/planned/eligible/attempted/completed/failed/skipped/deferred counters.

    Only a stage that reports per-ID telemetry can prove every selected ID is accounted for; stages
    that do not are listed explicitly instead of being guessed at.
    """
    totals = {
        "requested": 0,
        "planned": 0,
        "eligible": 0,
        "attempted": 0,
        "completed": 0,
        "failed": 0,
        "skipped": 0,
        "deferred": 0,
    }
    per_stage: Dict[str, Dict[str, Any]] = {}
    with_detail: List[str] = []
    without_detail: List[str] = []
    unattempted: List[Dict[str, Any]] = []
    no_op: List[str] = []
    reconciles = True
    for stage, info in (stages or {}).items():
        if not isinstance(info, dict):
            continue
        selected = _as_int(info.get("selected"))
        attempted = _as_int(info.get("attempted"))
        if info.get("planned_count") is not None:
            requested = _as_int(info.get("requested_count")) or _as_int(info.get("planned_count"))
            planned = _as_int(info.get("planned_count"))
            eligible = _as_int(info.get("eligible_count"))
            completed = _as_int(info.get("completed"))
            skipped = _as_int(info.get("skipped"))
            deferred = _as_int(info.get("deferred"))
            with_detail.append(str(stage))
            if info.get("reconciles") is False:
                reconciles = False
            for entry in info.get("unattempted") or []:
                unattempted.append({**entry, "stage": str(stage)})
        else:
            requested = selected
            planned = selected
            eligible = selected
            completed = attempted
            skipped = 0
            deferred = max(0, selected - attempted)
            without_detail.append(str(stage))
        failed = max(0, attempted - completed)
        totals["requested"] += requested
        totals["planned"] += planned
        totals["eligible"] += eligible
        totals["attempted"] += attempted
        totals["completed"] += completed
        totals["failed"] += failed
        totals["skipped"] += skipped
        totals["deferred"] += deferred
        per_stage[str(stage)] = {
            "selected": selected,
            "requested": requested,
            "planned": planned,
            "eligible": eligible,
            "attempted": attempted,
            "completed": completed,
            "failed": failed,
            "skipped": skipped,
            "deferred": deferred,
            "per_id_telemetry": info.get("planned_count") is not None,
        }
        if selected and not attempted:
            no_op.append(str(stage))
    return {
        "totals": totals,
        "stages": per_stage,
        "unattempted": unattempted,
        "no_op_stages": no_op,
        "stages_with_per_id_telemetry": with_detail,
        "stages_without_per_id_telemetry": without_detail,
        "reconciles": reconciles,
    }


def run_validation(
    config: Any,
    db: Database,
    *,
    scope: str = "library",
    limit: int = 10,
    dry_run: bool = False,
    max_mib: float = 32.0,
    max_file_mib: float = 2.0,
    resume: bool = False,
    drive: Any = None,
    providers_override: Optional[Dict[str, Any]] = None,
    stage_runners: Optional[Dict[str, Callable[[List[Track]], Dict[str, Any]]]] = None,
    now_utc: Optional[datetime] = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    file_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Plan and (unless ``dry_run``) execute only the missing stages for a bounded track batch.

    Execution order is hydration -> research -> acoustic. Each stage is followed by a fresh
    evidence-based re-plan, so a track that no longer needs a stage is not touched. All progress is
    persisted in ``validation_runs`` / ``validation_work`` (additive tables) and in the existing
    per-stage tables, which makes a re-run idempotent and interruption-safe.
    """
    started = time.monotonic()
    plan = plan_validation(
        db, config, scope=scope, now_utc=now_utc, max_attempts=max_attempts, file_ids=file_ids
    )
    pending = [r for r in plan["records"] if r["verdict"] == VERDICT_PENDING]
    batch_ids = [r["file_id"] for r in pending[: max(0, int(limit)) if int(limit) > 0 else len(pending)]]

    result: Dict[str, Any] = {
        "validation_version": VALIDATION_VERSION,
        "scope": scope,
        "mode": "dry_run" if dry_run else "applied_checkpointed",
        "run_id": None,
        "limit": int(limit),
        "selection": plan["summary"].get("selection"),
        "plan_before": plan["summary"],
        "batch": {"selected": len(batch_ids), "file_ids": batch_ids, "pending_total": len(pending)},
        "budget": {
            "max_mib": float(max_mib),
            "max_file_mib": float(max_file_mib),
            "total_cap_bytes": max(65536, int(float(max_mib) * 1024 * 1024)),
            "per_file_cap_bytes": max(131072, int(float(max_file_mib) * 1024 * 1024)),
            "note": (
                "Configured per-run total and per-file ranged byte allowances for the hydration "
                "and acoustic stages; a stage reports its own effective allowances and bytes used."
            ),
        },
        "stages": {},
        "execution": {},
        "records": [],
        "elapsed_seconds": 0.0,
    }
    if dry_run:
        batch_set = set(batch_ids)
        result["records"] = [r for r in plan["records"] if r["file_id"] in batch_set]
        result["plan_after"] = plan["summary"]
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
        return result

    run_id = db.start_validation_run(
        scope=scope,
        mode="applied_checkpointed",
        selection={"limit": int(limit), "resume": bool(resume)},
        resume=bool(resume),
    )
    result["run_id"] = run_id
    runners = stage_runners or _default_stage_runners(
        config, db, drive, providers_override, max_mib, max_file_mib
    )

    current = plan
    interrupted = False
    try:
        for stage in STAGE_ORDER:
            by_id = {t.file_id: t for t in db.get_all_tracks()}
            stage_tracks = [
                by_id[fid]
                for fid in batch_ids
                if any(r["file_id"] == fid and r["pending_stage"] == stage for r in current["records"])
                and fid in by_id
                and not by_id[fid].quarantined
            ]
            if not stage_tracks:
                result["stages"][stage] = {"selected": 0, "skipped": "no_track_needs_stage"}
                continue
            db.save_validation_work(run_id, [(t.file_id, stage, "running", {}) for t in stage_tracks])
            try:
                stage_summary = dict(runners[stage](stage_tracks) or {})
                attempted_count = _as_int(stage_summary.get("attempted"))
                stage_info: Dict[str, Any] = {"selected": len(stage_tracks), **stage_summary}
                stage_info["unattempted_count"] = max(0, len(stage_tracks) - attempted_count)
                stage_info["unattempted_ids_reported"] = stage_summary.get("planned_count") is not None
                unattempted = unattempted_stage_entries(stage_info)
                if unattempted:
                    stage_info["unattempted"] = unattempted
                result["stages"][stage] = stage_info
                db.save_validation_work(
                    run_id,
                    [(t.file_id, stage, "ran", dict(stage_summary)) for t in stage_tracks],
                )
            except KeyboardInterrupt:
                db.save_validation_work(run_id, [(t.file_id, stage, "interrupted", {}) for t in stage_tracks])
                raise
            current = plan_validation(
                db, config, scope=scope, max_attempts=max_attempts, file_ids=file_ids
            )
    except KeyboardInterrupt:
        interrupted = True
    finally:
        final = plan_validation(
            db, config, scope=scope, max_attempts=max_attempts, file_ids=file_ids
        )
        batch_set = set(batch_ids)
        batch_records = [r for r in final["records"] if r["file_id"] in batch_set]
        result["records"] = batch_records
        result["plan_after"] = final["summary"]
        result["aggregate"] = aggregate_stage_counters(result.get("stages") or {})
        result["execution"] = build_execution_summary(result.get("stages") or {})
        acoustic_per_file = {
            str(entry.get("file_id") or ""): entry
            for entry in ((result["stages"].get(STAGE_ACOUSTIC) or {}).get("per_file") or [])
        }
        for rec in batch_records:
            execution = acoustic_per_file.get(rec["file_id"])
            if execution:
                rec["acoustic_execution"] = execution
        db.save_validation_work(
            run_id,
            [
                (r["file_id"], "verdict", r["verdict"], {"reason": r["verdict_reason"], "pending_stage": r["pending_stage"]})
                for r in batch_records
            ],
        )
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
        db.finish_validation_run(
            run_id,
            status="interrupted" if interrupted else "completed",
            summary={
                "scope": scope,
                "selected": len(batch_ids),
                "verdicts": dict(Counter(r["verdict"] for r in batch_records)),
                "elapsed_seconds": result["elapsed_seconds"],
            },
        )
    if interrupted:
        result["interrupted"] = True
    return result


# --------------------------------------------------------------------------------------------
# Reporting helpers
# --------------------------------------------------------------------------------------------

def aggregate_stage_counters(stages: Dict[str, Any]) -> Dict[str, Any]:
    """Secret-free aggregate of bounded execution stage summaries.

    ``provider_calls``/``provider_cache_hits`` are reported only when the research stage supplied
    telemetry; an absent counter is not guessed as zero network activity.
    """
    provider_outcomes: Dict[str, Dict[str, int]] = {}
    deferrals: Dict[str, int] = {}
    per_stage: Dict[str, Dict[str, Any]] = {}
    totals = {
        "attempted": 0,
        "bytes_transferred": 0,
        "provider_calls": 0,
        "provider_cache_hits": 0,
        "deferrals": 0,
        "requested": 0,
        "planned": 0,
        "eligible": 0,
        "completed": 0,
        "failed": 0,
        "skipped": 0,
        "deferred": 0,
    }
    telemetry_seen = False
    for stage, info in (stages or {}).items():
        if not isinstance(info, dict):
            continue
        attempted = int(info.get("attempted") or 0)
        byte_count = int(info.get("bytes") or 0)
        totals["attempted"] += attempted
        totals["bytes_transferred"] += byte_count
        totals["requested"] += _as_int(info.get("requested_count"))
        totals["planned"] += _as_int(info.get("planned_count"))
        totals["eligible"] += _as_int(info.get("eligible_count"))
        totals["completed"] += _as_int(info.get("completed"))
        totals["failed"] += _as_int(info.get("failed"))
        totals["skipped"] += _as_int(info.get("skipped"))
        totals["deferred"] += _as_int(info.get("deferred"))
        stage_out: Dict[str, Any] = {
            "selected": int(info.get("selected") or 0),
            "attempted": attempted,
            "skipped": info.get("skipped") or "",
            "bytes_transferred": byte_count,
        }
        telemetry = info.get("provider_telemetry") or {}
        if isinstance(telemetry, dict) and telemetry:
            telemetry_seen = True
            for provider, values in telemetry.items():
                if not isinstance(values, dict):
                    continue
                totals["provider_calls"] += int(values.get("calls") or 0)
                totals["provider_cache_hits"] += int(values.get("cache_hits") or 0)
                stage_out.setdefault("providers", {})[str(provider)] = {
                    "calls": int(values.get("calls") or 0),
                    "cache_hits": int(values.get("cache_hits") or 0),
                    "status": str(values.get("status") or ""),
                }
        for provider, counts in (info.get("provider_outcome_counts") or {}).items():
            if isinstance(counts, dict):
                bucket = provider_outcomes.setdefault(str(provider), {})
                for outcome, count in counts.items():
                    bucket[str(outcome)] = bucket.get(str(outcome), 0) + int(count or 0)
        for reason, count in (info.get("deferred_reason_counts") or {}).items():
            deferrals[str(reason)] = deferrals.get(str(reason), 0) + int(count or 0)
        totals["deferrals"] += int((info.get("deferred_without_attempt") or 0))
        per_stage[str(stage)] = stage_out
    totals["provider_telemetry_reported"] = telemetry_seen
    return {
        "totals": totals,
        "stages": per_stage,
        "provider_outcomes": provider_outcomes,
        "deferral_reasons": deferrals,
    }


def validation_summary_lines(summary: Dict[str, Any]) -> List[str]:
    """Compact read-only lines for status output (no fake completion)."""
    inv = summary["inventory"]
    lines = [
        (
            f"  Inventory:   stored_records={inv['stored_records']} | "
            f"unique_library_file_ids={inv['unique_library_file_ids']} = "
            f"source {inv['source_membership_file_ids']} + destination "
            f"{inv['destination_membership_file_ids']} - overlap {inv['overlapping_root_file_ids']}"
        ),
        "  Location:    " + " | ".join(f"{k}={v}" for k, v in summary["location"].items()),
        "  Scope:       " + " | ".join(f"{k}={v}" for k, v in summary["scope_states"].items()),
        "  Validation:  " + " | ".join(f"{k}={v}" for k, v in summary["verdicts"].items()),
        "  Pending:     " + " | ".join(f"{k}={v}" for k, v in summary["pending_stages"].items()),
    ]
    if summary.get("hold_reasons"):
        lines.append(
            "  Held/review: " + " | ".join(f"{k}={v}" for k, v in list(summary["hold_reasons"].items())[:8])
        )
    if summary.get("evidence_origin"):
        lines.append("  Evidence:    " + " | ".join(f"{k}={v}" for k, v in summary["evidence_origin"].items()))
    route = summary.get("parent_route") or {}
    if route:
        lines.append(
            f"  Parent route: eligible={route.get('eligible', 0)} "
            f"(subgenre review={route.get('subgenre_review_required', 0)}) | "
            f"not_eligible={route.get('not_eligible', 0)}"
        )
    acoustic = summary.get("acoustic_evidence") or {}
    if acoustic:
        lines.append(
            "  Acoustic:    "
            + " | ".join(
                f"{name}={acoustic.get(name, 0)}"
                for name in ("current", "stale_analyzer", "stale_content", "failed", "missing")
            )
        )
    return lines


def normalized_field_value(name: str, raw: Any) -> str:
    """Normalize one field value for cross-surface comparison (empty == missing, integer BPM).

    Parity is asserted on *normalized* values: ``None`` and ``""`` are the same absence, ``150.0``
    and ``150`` are the same tempo, and surrounding whitespace is irrelevant. Conflict stays a
    distinct value (``CONFLICT``) because it is a real decision, not a missing one.
    """
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if text.upper() in ("CONFLICT", "CONFLICTING"):
        return CONFLICT_LABEL.upper()
    if name == "bpm":
        try:
            return str(int(round(float(text))))
        except (TypeError, ValueError):
            return text
    return text


def normalized_decisions(fields: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """Normalize a record's ``fields`` block for parity checks (value + confidence + reason)."""
    out: Dict[str, Dict[str, str]] = {}
    for name in FIELD_ORDER:
        info = fields.get(name) or {}
        out[name] = {
            "value": normalized_field_value(name, info.get("value")),
            "confidence": str(info.get("confidence") or "").upper(),
            "state": str(info.get("state") or ""),
            "reason": str(info.get("reason") or ""),
        }
    return out


def record_display_fields(record: Dict[str, Any]) -> Dict[str, DisplayField]:
    """Rebuild DisplayField objects from a validation record for progress-line rendering."""
    out: Dict[str, DisplayField] = {}
    for name in FIELD_ORDER:
        info = (record.get("fields") or {}).get(name) or {}
        out[name] = DisplayField(
            field=name,
            value=str(info.get("value") or ""),
            confidence=str(info.get("confidence") or ""),
            state=str(info.get("state") or STATE_MISSING),
            reason=str(info.get("reason") or ""),
            hint=str(info.get("hint") or ""),
        )
    return out


def validation_export_rows(records: Iterable[Dict[str, Any]], verbose: bool = False) -> List[Dict[str, Any]]:
    """Flatten validation records into formula-safe CSV rows (stable IDs, explicit provenance)."""
    from ..cli.formatting import short_file_id

    rows: List[Dict[str, Any]] = []
    for r in records:
        row: Dict[str, Any] = {
            "file_id": short_file_id(r["file_id"], verbose=verbose),
            "name": r["name"],
            "location": r["location"],
            "scope_state": r["scope_state"],
            "included": r["included"],
            "verdict": r["verdict"],
            "verdict_reason": r["verdict_reason"],
            "pending_stage": r["pending_stage"],
            "research_terminal_status": r["research_terminal_status"],
            "research_attempts": r["research_attempts"],
            "research_deferrals": r["research_deferrals"],
            "research_next_retry_utc": r["research_next_retry_utc"] or "",
            "hydration_state": r["stages"][STAGE_HYDRATION]["state"],
            "hydration_reason": r["stages"][STAGE_HYDRATION]["reason"],
            "acoustic_state": r["stages"][STAGE_ACOUSTIC]["state"],
            "acoustic_reason": r["stages"][STAGE_ACOUSTIC]["reason"],
            "acoustic_analyzer_version": r.get("acoustic_analyzer_version") or "",
            "acoustic_currency": (r.get("acoustic_evidence") or {}).get("currency") or "",
            "acoustic_content_current": (r.get("acoustic_evidence") or {}).get("content_version_matches"),
            "acoustic_analyzer_current": (r.get("acoustic_evidence") or {}).get("analyzer_version_matches"),
            "acoustic_retryable": (r.get("acoustic_evidence") or {}).get("retryable"),
            "acoustic_raw_key": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("raw_key") or "",
            "acoustic_predicted_key": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("key") or "",
            "acoustic_key_confidence": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("key_confidence") or "",
            "acoustic_key_reason": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("key_reason") or "",
            "acoustic_key_correlation": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("key_correlation"),
            "acoustic_key_margin": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("key_margin"),
            "acoustic_windows_analyzed": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("windows_analyzed"),
            "acoustic_decode_method": ((r.get("acoustic_evidence") or {}).get("raw_prediction") or {}).get("decode_method") or "",
            "acoustic_accepted_key": (r.get("fields") or {}).get("key", {}).get("value") or "",
            "acoustic_accepted_key_confidence": (r.get("fields") or {}).get("key", {}).get("confidence") or "",
            "file_size_bytes": r.get("file_size_bytes", 0),
            "size_known": r.get("size_known", False),
            "acoustic_execution_eligible": r.get("acoustic_execution_eligible"),
            "acoustic_execution_reason": r.get("acoustic_execution_reason") or "",
            "acoustic_outcome": (r.get("acoustic_execution") or {}).get("outcome") or "",
            "acoustic_attempt_reason": (r.get("acoustic_execution") or {}).get("reason") or "",
            "acoustic_status_after": (r.get("acoustic_execution") or {}).get("status") or "",
            "acoustic_bytes_transferred": (r.get("acoustic_execution") or {}).get("bytes", 0),
            "acoustic_analyzer_before": (r.get("acoustic_execution") or {}).get("analyzer_before") or "",
            "acoustic_analyzer_after": (r.get("acoustic_execution") or {}).get("analyzer_after") or "",
            "acoustic_currency_after": (r.get("acoustic_execution") or {}).get("evidence_currency_after") or "",
            "acoustic_bpm_candidate": (r.get("acoustic_execution") or {}).get("bpm_candidate"),
            "acoustic_key_candidate": (r.get("acoustic_execution") or {}).get("key_candidate") or "",
            "acoustic_bpm_confidence_after": (r.get("acoustic_execution") or {}).get("bpm_confidence_after") or "",
            "acoustic_key_confidence_after": (r.get("acoustic_execution") or {}).get("key_confidence_after") or "",
            "hdrr_lookup_result": (r.get("hdrr_lookup") or {}).get("result") or "",
            "hdrr_lookup_provenance": (r.get("hdrr_lookup") or {}).get("provenance") or "",
            "hdrr_lookup_invoked": (r.get("hdrr_lookup") or {}).get("invoked"),
            "hdrr_rejected_total": ((r.get("hdrr_lookup") or {}).get("lookup_detail") or {}).get("rejected_total", 0),
            "candidate_evidence_count": r.get("candidate_evidence_count", r.get("candidates_count", 0)),
            "candidate_rejected_count": len(r.get("candidate_rejected") or []),
            "provider_audit_providers": ",".join(sorted((r.get("provider_audit") or {}).keys())),
            "provider_audit_requests": sum(
                1
                for entry in (r.get("provider_audit") or {}).values()
                if isinstance(entry, dict) and entry.get("request_made")
            ),
            "provider_audit_cache_hits": sum(
                int(entry.get("cache_hits") or 0)
                for entry in (r.get("provider_audit") or {}).values()
                if isinstance(entry, dict)
            ),
            "parent_route_eligible": r.get("parent_route_eligible", False),
            "parent_route_reason": r.get("parent_route_reason") or "",
            "genre_action": (r.get("field_actions") or {}).get("genre", {}).get("action", ""),
            "subgenre_action": (r.get("field_actions") or {}).get("subgenre", {}).get("action", ""),
            "key_action": (r.get("field_actions") or {}).get("key", {}).get("action", ""),
            "bpm_action": (r.get("field_actions") or {}).get("bpm", {}).get("action", ""),
            "core_fields_ready": r["core_fields_ready"],
            "readiness_reasons": r["readiness_reasons"],
            "legacy_fields_present": r["legacy_fields_present"],
            "engine_evidence_origin": r["engine_evidence_origin"],
            "engine_researched": r["engine_researched"],
            "engine_acoustic": r["engine_acoustic"],
            "current_parent_id": r["current_parent_id"],
            "location_ambiguous": r["location_ambiguous"],
            "candidates_count": r["candidates_count"],
            "proposed_destination": "",
        }
        for name in FIELD_ORDER:
            info = r["fields"][name]
            row[name] = info["value"] or ""
            row[f"{name}_confidence"] = info["confidence"] or ""
            row[f"{name}_state"] = info["state"]
            row[f"{name}_provenance"] = info["provenance"]
            row[f"{name}_reason"] = info["reason"] or ""
        rows.append(row)
    return rows


VALIDATION_CSV_FIELDS = [
    "file_id",
    "name",
    "location",
    "scope_state",
    "included",
    "verdict",
    "verdict_reason",
    "pending_stage",
    "research_terminal_status",
    "research_attempts",
    "research_deferrals",
    "research_next_retry_utc",
    "hydration_state",
    "hydration_reason",
    "acoustic_state",
    "acoustic_reason",
    "acoustic_analyzer_version",
    "acoustic_currency",
    "acoustic_content_current",
    "acoustic_analyzer_current",
    "acoustic_retryable",
    "acoustic_raw_key",
    "acoustic_predicted_key",
    "acoustic_key_confidence",
    "acoustic_key_reason",
    "acoustic_key_correlation",
    "acoustic_key_margin",
    "acoustic_windows_analyzed",
    "acoustic_decode_method",
    "acoustic_accepted_key",
    "acoustic_accepted_key_confidence",
    "hdrr_lookup_result",
    "hdrr_lookup_provenance",
    "hdrr_lookup_invoked",
    "hdrr_rejected_total",
    "candidate_evidence_count",
    "candidate_rejected_count",
    "provider_audit_providers",
    "provider_audit_requests",
    "provider_audit_cache_hits",
    "parent_route_eligible",
    "parent_route_reason",
    "genre_action",
    "subgenre_action",
    "key_action",
    "bpm_action",
    "core_fields_ready",
    "readiness_reasons",
    "legacy_fields_present",
    "engine_evidence_origin",
    "engine_researched",
    "engine_acoustic",
    "current_parent_id",
    "location_ambiguous",
    "candidates_count",
    "proposed_destination",
    "genre",
    "genre_confidence",
    "genre_state",
    "genre_provenance",
    "genre_reason",
    "subgenre",
    "subgenre_confidence",
    "subgenre_state",
    "subgenre_provenance",
    "subgenre_reason",
    "key",
    "key_confidence",
    "key_state",
    "key_provenance",
    "key_reason",
    "bpm",
    "bpm_confidence",
    "bpm_state",
    "bpm_provenance",
    "bpm_reason",
    "file_size_bytes",
    "size_known",
    "acoustic_execution_eligible",
    "acoustic_execution_reason",
    "acoustic_outcome",
    "acoustic_attempt_reason",
    "acoustic_status_after",
    "acoustic_bytes_transferred",
    "acoustic_analyzer_before",
    "acoustic_analyzer_after",
    "acoustic_currency_after",
    "acoustic_bpm_candidate",
    "acoustic_key_candidate",
    "acoustic_bpm_confidence_after",
    "acoustic_key_confidence_after",
]
