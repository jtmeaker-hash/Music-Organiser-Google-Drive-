"""v2.2.3 key-hold attribution and key-only recovery from reusable cached evidence.

The production Tracks preview reported ``2,141`` key-field holds, ``768`` stale acoustic key-field
exclusions, ``96`` stale acoustic candidate exclusions and ``139`` key candidates held under
provider terms. Those are four different problems wearing one label, and the old plan could only
say "missing key". This module separates them, so the operator can see what is actually blocking a
key and which of it can be recovered **without a single new network call or a second audio analysis**.

Hold categories (exactly one primary per track, secondary reasons retained):

``missing_key_evidence``
    No recording-level key evidence at all. An embedded tag is a reference hint, never evidence.
``stale_acoustic_key_evidence``
    An acoustic key was measured by an analyzer older than the key path's minimum version. The
    measurement is kept as historical evidence but cannot be applied: it needs *targeted key
    re-analysis*, not a new library pass.
``low_confidence_acoustic_key``
    Current acoustic measurement, but LOW confidence: held for review, never promoted.
``catalogue_disagreement``
    Two independent authoritative sources give different keys. Never tie-broken silently.
``identity_mismatch``
    A catalogue value exists but the candidate is text-only (identity not verified), so it cannot be
    attached to this recording.
``provider_retention_hold``
    Recording-verified value from a terms-gated provider that is not cleared for persistence.
``manual_or_protected_key``
    A manual lock (or existing user-locked decision) is authoritative and is preserved.
``resolved``
    A verified, current key with no material conflict.

The companion plan reuses only evidence that is valid **now**: a current-analyzer acoustic key, or
a recording-verified catalogue value from a permitted source. It never invents a key, never touches
BPM, and refuses a manual lock. Stale acoustic evidence is reported as an *action* (targeted
re-analysis) rather than being written as if it were current.

Persistence is local and explicit: :func:`apply_key_only_recovery` needs the exact plan digest, a
journal, ``DRY_RUN=false`` and either ``KEY_RECOVERY_APPLY_ENABLED=true`` or an explicit
``allow_local_apply=True`` from the operator-facing approval. It writes only ``field_decisions``
rows and a key-research run record; it never writes a Sheet cell, never moves a file and never
re-runs acoustic analysis.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from ..providers.base import canonical_provider_family
from .acoustic_evidence import analyzer_version_supports_field
from .camelot import (
    CAMELOT_DROPDOWN_VALUES,
    CAMELOT_KEYS,
    CONFIDENCE_RANK,
    camelot_to_musical,
    canonical_camelot,
)
from .key_recovery import KeyState, collect_key_states
from .library_scope import normalize_scope
from .provider_registry import get_provider

KEY_AUDIT_VERSION = "v2.2.3"
KEY_ONLY_PLAN_MODE = "key_only_recovery_plan"
KEY_ONLY_JOURNAL_KIND = "key_only_recovery_apply"

CATEGORY_MISSING = "missing_key_evidence"
CATEGORY_STALE_ACOUSTIC = "stale_acoustic_key_evidence"
CATEGORY_LOW_ACOUSTIC = "low_confidence_acoustic_key"
CATEGORY_DISAGREEMENT = "catalogue_disagreement"
CATEGORY_IDENTITY = "identity_mismatch"
CATEGORY_RETENTION = "provider_retention_hold"
CATEGORY_MANUAL = "manual_or_protected_key"
CATEGORY_RESOLVED = "resolved"

KEY_HOLD_CATEGORIES: tuple = (
    CATEGORY_MISSING,
    CATEGORY_STALE_ACOUSTIC,
    CATEGORY_LOW_ACOUSTIC,
    CATEGORY_DISAGREEMENT,
    CATEGORY_IDENTITY,
    CATEGORY_RETENTION,
    CATEGORY_MANUAL,
    CATEGORY_RESOLVED,
)

# Categories whose blocking reason is licensing/policy rather than the absence of measurement.
TERMS_CATEGORIES = (CATEGORY_RETENTION,)

STRONG_VERIFICATIONS = ("ISRC supported", "Duration supported")
ACCEPTED_CONFIDENCES = ("HIGH", "MEDIUM")
_VERIFICATION_RANK = {
    "ISRC supported": 3,
    "Duration supported": 2,
    "Text only": 1,
    "Title-only review": 0,
    "Review only (inferred)": 0,
}

ACTION_APPLY = "apply_cached_evidence"
ACTION_REANALYSE = "targeted_key_reanalysis"
ACTION_REVIEW_CONFLICT = "review_conflict"
ACTION_CONFIGURE = "configure_or_clear_provider"
ACTION_MANUAL = "manual_review"
ACTION_NONE = "none"

# The five reconciliation buckets. Every track whose cached evidence could be reused lands in
# exactly one of them, so option 35's "cached evidence available" and option 36's "recoverable
# keys" can never disagree without naming the exact file IDs that differ.
BUCKET_CACHED = "cached_evidence_available"
BUCKET_ALREADY_VERIFIED = "already_verified_no_change_required"
BUCKET_UPGRADE = "authority_upgrade_available"
BUCKET_CORRECTION = "actual_key_correction_available"
BUCKET_EXCLUDED = "excluded_candidates"

RECOVERY_BUCKETS: tuple = (
    BUCKET_CACHED,
    BUCKET_ALREADY_VERIFIED,
    BUCKET_UPGRADE,
    BUCKET_CORRECTION,
    BUCKET_EXCLUDED,
)

# Authority levels of a stored key. ``USER_LOCKED`` is an explicit human decision and outranks
# everything; a recovery may raise an authority level but never lower one.
_DURABLE_AUTHORITY_RANK = {
    "USER_LOCKED": 4,
    "HIGH_LOCKED": 3,
    "VERIFIED": 3,
    "ACCEPTED": 3,
    "MEDIUM_PROVISIONAL": 2,
    "PROVISIONAL": 2,
    "REVIEW": 1,
    "SUGGESTED": 1,
}
_LEVEL_RANK = {"USER": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}
_DURABLE_AUTHORITY_DEFAULT_RANK = 1

_HOLD_FIELDS = (
    "file_id",
    "name",
    "artist",
    "title",
    "category",
    "reason",
    "detail",
    "status",
    "current_key",
    "confidence",
    "provenance",
    "secondary_reasons",
    "candidate_comparisons",
    "acoustic",
    "conflicts",
    "reusable",
    "durable_authority",
    "recovery_bucket",
    "recovery_bucket_reason",
    "next_action",
)


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _confidence(value: Any, default: str = "LOW") -> str:
    text = str(value or "").strip().upper()
    return text if text in CONFIDENCE_RANK else default


def _version_matches(stamped: Any, version: Any) -> bool:
    left = str(stamped or "").strip()
    right = str(version or "").strip()
    return not left or not right or left == right


def _durable_rank(state: str, level: str) -> int:
    """Authority rank of a stored key row: the stronger of its state and its level."""
    return max(
        _DURABLE_AUTHORITY_RANK.get(str(state or "").strip().upper(), _DURABLE_AUTHORITY_DEFAULT_RANK),
        _LEVEL_RANK.get(str(level or "").strip().upper(), 0),
    )


def _durable_key_rows(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Read the *durable* metadata authority for ``key``.

    A :class:`KeyState` status is a transient resolver result: it is recomputed on every run from
    candidates and acoustic rows and is never proof that a key was persisted. Only
    ``field_decisions`` and ``manual_field_locks`` hold a stored key, so only those two tables may
    answer "is this key already in the library".
    """
    ids = [str(f) for f in file_ids if str(f).strip()]
    out: Dict[str, Dict[str, Any]] = {}
    if not ids:
        return out
    try:
        locks = db.get_manual_field_locks(file_ids=ids, field_name="key")
    except Exception:
        locks = {}
    decisions: Dict[str, Dict[str, Any]] = {}
    with db._get_connection() as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT file_id, value, level, state, reason, updated_utc FROM field_decisions "
                f"WHERE field_name = 'key' AND file_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                decisions[str(row["file_id"])] = dict(row)
    for fid in ids:
        lock = (locks.get(fid) or {}).get("key") or {}
        decision = decisions.get(fid) or {}
        lock_key = canonical_camelot(lock.get("value"))
        decision_key = canonical_camelot(decision.get("value"))
        state = str(decision.get("state") or "").strip().upper()
        level = str(decision.get("level") or "").strip().upper()
        out[fid] = {
            "present": bool(lock_key or decision_key),
            "key": lock_key or decision_key,
            "source": "manual_lock" if lock_key else ("field_decision" if decision_key else ""),
            "state": state,
            "level": level,
            "rank": _durable_rank(state, level),
            "manual_locked": bool(lock_key),
            "reason": str(decision.get("reason") or "")[:300],
            "updated_utc": str(decision.get("updated_utc") or lock.get("updated_utc") or ""),
        }
    return out


def _recovery_bucket(
    reusable: Mapping[str, Any],
    durable: Mapping[str, Any],
) -> Dict[str, Any]:
    """Place one cached-evidence candidate in exactly one plan bucket, with its reason.

    The safeguards are unchanged and explicit: a manual lock, a ``USER_LOCKED`` decision and an
    existing *stronger* durable authority are excluded and named, never silently overwritten.
    """
    key = canonical_camelot(reusable.get("key"))
    confidence = _confidence(reusable.get("confidence"))
    proposed_level = "HIGH" if confidence == "HIGH" else "MEDIUM"
    proposed_state = "HIGH_LOCKED" if confidence == "HIGH" else "MEDIUM_PROVISIONAL"
    proposed_rank = _LEVEL_RANK.get(proposed_level, 1)
    durable_key = canonical_camelot(durable.get("key"))
    durable_state = str(durable.get("state") or "").strip().upper()
    durable_rank = int(durable.get("rank") or 0)
    base = {
        "key": key,
        "confidence": confidence,
        "proposed_level": proposed_level,
        "proposed_state": proposed_state,
        "proposed_rank": proposed_rank,
        "durable_key": durable_key,
        "durable_state": durable_state,
        "durable_rank": durable_rank,
    }
    if bool(durable.get("manual_locked")):
        return {**base, "bucket": BUCKET_EXCLUDED, "reason": "manual_lock_preserved", "action": ""}
    if durable_state == "USER_LOCKED":
        return {
            **base,
            "bucket": BUCKET_EXCLUDED,
            "reason": "existing_user_locked_decision",
            "action": "",
        }
    if not durable_key:
        return {
            **base,
            "bucket": BUCKET_CORRECTION,
            "reason": "key_not_in_durable_authority",
            "action": "persist_verified_key",
        }
    if durable_key == key:
        if durable_rank >= proposed_rank:
            return {
                **base,
                "bucket": BUCKET_ALREADY_VERIFIED,
                "reason": "durable_authority_already_matches",
                "action": "",
            }
        return {
            **base,
            "bucket": BUCKET_UPGRADE,
            "reason": f"durable_authority_{durable_state.lower() or 'review'}_below_{proposed_state.lower()}",
            "action": "upgrade_authority",
        }
    if durable_rank > proposed_rank:
        return {
            **base,
            "bucket": BUCKET_EXCLUDED,
            "reason": "existing_stronger_durable_authority",
            "action": "",
        }
    return {
        **base,
        "bucket": BUCKET_CORRECTION,
        "reason": f"durable_authority_holds_{durable_key}",
        "action": "correct_key",
    }


def _acoustic_rows(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    ids = [str(f) for f in file_ids if str(f).strip()]
    out: Dict[str, Dict[str, Any]] = {}
    if not ids:
        return out
    with db._get_connection() as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT file_id, status, bpm, bpm_confidence, raw_bpm, key, key_confidence, "
                "analyzer_version, content_version, key_reason, bpm_reason "
                f"FROM acoustic_analyses WHERE file_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out[str(row["file_id"])] = dict(row)
    return out


def _cleared_families(config: Any) -> set:
    if config is None:
        return set()
    if bool(getattr(config, "provider_terms_cleared", False)):
        return {"*"}
    try:
        from .licensing import resolve_cleared_families

        cleared, _audit = resolve_cleared_families(config)
        return {str(family).strip().lower() for family in cleared}
    except Exception:
        return set()


def _persistence_allowed(config: Any, family: str, capability: Any, cleared: set) -> bool:
    """Mirror the key engine: only terms-gated persistence needs an explicit clearance."""
    if capability is None or capability.persistence != "terms_gated":
        return True
    if config is None:
        return False
    if "*" in cleared:
        return True
    return str(family or "").strip().lower() in cleared


def _candidate_view(
    candidate: Any,
    track_version: str,
    *,
    config: Any,
    cleared: set,
) -> Dict[str, Any]:
    family = canonical_provider_family(
        getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
    )
    capability = get_provider(family) or get_provider(str(getattr(candidate, "provider", "") or ""))
    meta = getattr(candidate, "source_metadata", {}) or {}
    verification = str(getattr(candidate, "verification", "") or "")
    content_version = str(getattr(candidate, "content_version", "") or "")
    key = canonical_camelot(getattr(candidate, "key", None))
    # v2.2.4: "ISRC supported" / "Duration supported" on a first-party acoustic candidate describes
    # the file identity, not an independent catalogue match. A local reading is never recorded as
    # recording-verified catalogue evidence.
    identity_verified = verification in STRONG_VERIFICATIONS and family != "local_acoustic"
    version_compatible = _version_matches(content_version, track_version)
    persistence_allowed = _persistence_allowed(config, family, capability, cleared)
    confidence = _confidence(
        meta.get("key_confidence")
        or (capability.key_confidence_ceiling if capability else "MEDIUM")
    )
    stale = bool(getattr(candidate, "is_stale", False))
    accepted = bool(
        key
        and not stale
        and identity_verified
        and version_compatible
        and persistence_allowed
        and confidence in ACCEPTED_CONFIDENCES
    )
    if not key:
        decision = "no_key"
    elif stale:
        decision = "stale_candidate"
    elif not identity_verified:
        decision = "identity_not_verified"
    elif not version_compatible:
        decision = "content_version_changed"
    elif not persistence_allowed:
        decision = "terms_gated_not_cleared"
    elif confidence not in ACCEPTED_CONFIDENCES:
        decision = f"confidence_{confidence}_below_gate"
    else:
        decision = "accepted"
    return {
        "provider": str(getattr(candidate, "provider", "") or ""),
        "source_family": family,
        "key": key,
        "confidence": confidence,
        "verification": verification,
        "content_version": content_version,
        "version_compatible": version_compatible,
        "stale": stale,
        "identity_verified": identity_verified,
        "persistence": (capability.persistence if capability else ""),
        "persistence_allowed": persistence_allowed,
        "licence": (capability.licence if capability else ""),
        "attribution": (capability.attribution if capability else ""),
        "candidate_title": str(getattr(candidate, "title", "") or ""),
        "candidate_artists": list(getattr(candidate, "artists", []) or []),
        "accepted": accepted,
        "decision": decision,
    }


def _reusable_key(
    state: KeyState,
    comparisons: Sequence[Mapping[str, Any]],
    acoustic: Mapping[str, Any],
    key_current: bool,
) -> Optional[Dict[str, Any]]:
    """Evidence that may be applied *now*, with no new measurement and no new provider call.

    Current-analyzer acoustic evidence wins (it measures the exact file). Otherwise a single
    unanimous recording-verified catalogue value may be reused. Any disagreement between usable
    sources, or a manual lock, yields ``None``: that is a review, not a recovery.
    """
    if state.manual_locked:
        return None

    acoustic_key = canonical_camelot(acoustic.get("key"))
    acoustic_conf = _confidence(acoustic.get("key_confidence"))
    acoustic_usable = bool(
        acoustic_key
        and str(acoustic.get("status") or "") == "completed"
        and analyzer_version_supports_field(str(acoustic.get("analyzer_version") or ""), "key")
        and key_current
        and acoustic_conf in ACCEPTED_CONFIDENCES
    )

    accepted = [item for item in comparisons if item.get("accepted")]
    distinct = sorted({str(item["key"]) for item in accepted})
    if acoustic_usable and distinct:
        conflicting = [key for key in distinct if key != acoustic_key]
        if conflicting:
            return None
        if len(distinct) == 1 and distinct[0] == acoustic_key:
            return {
                "key": acoustic_key,
                "confidence": acoustic_conf,
                "source": "current_acoustic_evidence",
                "provenance": f"acoustic:{acoustic_conf.lower()}",
                "agreement_count": 2,
                "candidate_keys": distinct,
            }
    if acoustic_usable:
        return {
            "key": acoustic_key,
            "confidence": acoustic_conf,
            "source": "current_acoustic_evidence",
            "provenance": f"acoustic:{acoustic_conf.lower()}",
            "agreement_count": 1,
            "candidate_keys": [],
        }
    if len(distinct) == 1:
        key = distinct[0]
        best = sorted(
            [item for item in accepted if str(item.get("key")) == key],
            key=lambda item: (
                CONFIDENCE_RANK.get(str(item.get("confidence") or "LOW"), 1),
                _VERIFICATION_RANK.get(str(item.get("verification") or ""), 0),
                str(item.get("provider") or ""),
            ),
            reverse=True,
        )[0]
        return {
            "key": key,
            "confidence": str(best.get("confidence") or "MEDIUM"),
            "source": "recording_verified_catalogue",
            "provenance": f"provider:{best.get('provider')}",
            "provider": str(best.get("provider") or ""),
            "source_family": str(best.get("source_family") or ""),
            "agreement_count": len(accepted),
            "candidate_keys": distinct,
        }
    if len(distinct) > 1:
        return None
    return None


def _classify_one(
    state: KeyState,
    comparisons: Sequence[Mapping[str, Any]],
    acoustic: Mapping[str, Any],
    durable: Mapping[str, Any],
) -> Dict[str, Any]:
    key_current = bool(analyzer_version_supports_field(str(acoustic.get("analyzer_version") or ""), "key"))
    acoustic_key = canonical_camelot(acoustic.get("key"))
    acoustic_conf = _confidence(acoustic.get("key_confidence"))
    acoustic_completed = str(acoustic.get("status") or "") == "completed"
    acoustic_current = bool(acoustic_key and acoustic_completed and key_current)
    stale_acoustic = bool(acoustic_key and acoustic_completed and not key_current)
    low_acoustic = bool(acoustic_current and acoustic_conf not in ACCEPTED_CONFIDENCES)

    accepted = [item for item in comparisons if item.get("accepted")]
    distinct_accepted = sorted({str(item["key"]) for item in accepted})

    # A conflict is hard only when *current* evidence disagrees. The key engine records a conflict
    # whenever the acoustic measurement and a catalogue value differ, even when the acoustic
    # measurement was produced by an analyzer that the key path no longer uses. Counting that as a
    # disagreement would let stale evidence block a recording-verified value forever, so the
    # currency of the acoustic measurement decides here.
    current_keys = set(distinct_accepted)
    if acoustic_current and acoustic_key:
        current_keys.add(acoustic_key)
    hard_conflicts: List[Dict[str, Any]] = []
    soft_conflicts: List[Dict[str, Any]] = []
    for conflict in state.conflicts:
        if len(current_keys) > 1:
            hard_conflicts.append(conflict)
        else:
            soft_conflicts.append(conflict)
    identity_failures = [
        item for item in comparisons if item.get("key") and not item.get("identity_verified")
    ]
    retention_failures = [
        item
        for item in comparisons
        if item.get("key")
        and item.get("identity_verified")
        and not item.get("persistence_allowed")
    ]
    low_catalogue = [
        item
        for item in comparisons
        if item.get("key")
        and item.get("identity_verified")
        and item.get("persistence_allowed")
        and str(item.get("confidence") or "LOW") not in ACCEPTED_CONFIDENCES
    ]

    secondary: List[str] = []
    reusable = _reusable_key(state, comparisons, acoustic, acoustic_current)

    if state.manual_locked or state.status == "locked":
        category = CATEGORY_MANUAL
        reason = "manual_key_lock_preserved"
        detail = "a manual or user-locked key is authoritative and is never overwritten by recovery"
        action = ACTION_NONE
        reusable = None
    elif hard_conflicts or len(distinct_accepted) > 1:
        category = CATEGORY_DISAGREEMENT
        reason = "independent_sources_disagree"
        conflicting = sorted(
            {
                str(conflict.get("chosen") or "")
                for conflict in hard_conflicts
                if str(conflict.get("chosen") or "")
            }
            | set(distinct_accepted)
        )
        detail = "authoritative key sources disagree: " + (", ".join(k for k in conflicting if k) or "unknown")
        action = ACTION_REVIEW_CONFLICT
        reusable = None
    elif retention_failures:
        category = CATEGORY_RETENTION
        providers = sorted({str(item.get("provider") or "") for item in retention_failures})
        reason = "provider_terms_gate"
        detail = "recording-verified key held under provider retention terms: " + ", ".join(providers)
        action = ACTION_CONFIGURE
        reusable = None
    elif identity_failures and not accepted:
        category = CATEGORY_IDENTITY
        reason = "catalogue_identity_not_verified"
        detail = "a catalogue key exists but the candidate is not recording-identity verified"
        action = ACTION_MANUAL
        reusable = None
    elif stale_acoustic:
        category = CATEGORY_STALE_ACOUSTIC
        reason = "stale_acoustic_key_analyzer_version"
        detail = (
            "acoustic key measured by analyzer "
            f"{str(acoustic.get('analyzer_version') or 'unknown')}; the key path requires 2.2.0+"
        )
        action = ACTION_APPLY if reusable else ACTION_REANALYSE
    elif low_acoustic:
        category = CATEGORY_LOW_ACOUSTIC
        reason = "acoustic_key_confidence_low"
        detail = "current acoustic key is LOW confidence: held for review, never promoted"
        action = ACTION_APPLY if reusable else ACTION_MANUAL
    elif state.status in ("verified",) and not hard_conflicts:
        category = CATEGORY_RESOLVED
        reason = "verified_recording_level_key"
        detail = f"{state.current_key} accepted from {state.provenance}"
        action = ACTION_NONE
        reusable = None
    else:
        category = CATEGORY_MISSING
        reason = "no_recording_level_key_evidence"
        if low_catalogue:
            secondary.append("catalogue_confidence_below_gate")
            detail = "only low-confidence catalogue key evidence is stored"
        elif state.embedded_key:
            secondary.append("embedded_tag_reference_only")
            detail = "only an embedded tag hint is stored; it is never sufficient on its own"
        else:
            detail = "no usable key evidence is stored"
        action = ACTION_APPLY if reusable else ACTION_REANALYSE

    if soft_conflicts:
        secondary.append("stale_acoustic_disagreement_ignored")
    if low_catalogue and category != CATEGORY_MISSING:
        secondary.append("catalogue_confidence_below_gate")
    if stale_acoustic and category not in (CATEGORY_STALE_ACOUSTIC, CATEGORY_MANUAL):
        secondary.append("stale_acoustic_key_evidence_retained")
    if state.key_reanalysis_eligible and category != CATEGORY_STALE_ACOUSTIC:
        secondary.append("key_reanalysis_available")
    if reusable:
        secondary.append(f"reusable:{reusable['source']}")

    bucket: Dict[str, Any] = {}
    if reusable:
        bucket = _recovery_bucket(reusable, durable)
        if bucket["bucket"] == BUCKET_ALREADY_VERIFIED:
            # The durable authority already holds this exact key at an equal or stronger level.
            action = ACTION_NONE
            secondary.append("durable_authority_already_matches")
        elif bucket["bucket"] == BUCKET_EXCLUDED:
            action = ACTION_NONE
            secondary.append(f"excluded:{bucket['reason']}")
        elif bucket["bucket"] == BUCKET_UPGRADE:
            secondary.append("authority_upgrade_available")

    return {
        "file_id": state.file_id,
        "name": state.name,
        "artist": state.artist,
        "title": state.title,
        "category": category,
        "reason": reason,
        "detail": detail,
        "status": state.status,
        "current_key": state.current_key,
        "confidence": state.confidence,
        "provenance": state.provenance,
        "secondary_reasons": sorted(set(secondary)),
        "candidate_comparisons": [dict(item) for item in comparisons],
        "acoustic": {
            "key": acoustic_key,
            "confidence": acoustic_conf,
            "status": str(acoustic.get("status") or ""),
            "analyzer_version": str(acoustic.get("analyzer_version") or ""),
            "current_for_key": acoustic_current,
            "stale_for_key": stale_acoustic,
            "content_version": str(acoustic.get("content_version") or ""),
            "reason": str(acoustic.get("key_reason") or ""),
            "bpm": acoustic.get("bpm"),
            "bpm_confidence": str(acoustic.get("bpm_confidence") or ""),
            "bpm_analyzer_current": bool(
                acoustic.get("bpm") is not None
                and analyzer_version_supports_field(str(acoustic.get("analyzer_version") or ""), "bpm")
            ),
        },
        "conflicts": [dict(conflict) for conflict in hard_conflicts],
        "soft_conflicts": [dict(conflict) for conflict in soft_conflicts],
        "reusable": reusable,
        "durable_authority": {
            "present": bool(durable.get("present")),
            "key": str(durable.get("key") or ""),
            "source": str(durable.get("source") or ""),
            "state": str(durable.get("state") or ""),
            "level": str(durable.get("level") or ""),
            "manual_locked": bool(durable.get("manual_locked")),
            "updated_utc": str(durable.get("updated_utc") or ""),
        },
        "recovery_bucket": bucket.get("bucket"),
        "recovery_bucket_reason": str(bucket.get("reason") or ""),
        "recovery_durable_action": str(bucket.get("action") or ""),
        "next_action": action,
    }


def classify_key_holds(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    now_utc: Optional[datetime] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """Attribute every in-scope key hold to exactly one primary category. Read-only.

    ``progress_callback(index, total, file_id)`` is an optional, purely observational hook for the
    shared live-progress reporter: one call per in-scope hold with a 1-based index, the exact total
    and the file ID. A failing callback is ignored and never aborts the audit.
    """
    canonical_scope = normalize_scope(scope, default="all")
    states = collect_key_states(config, db, scope=canonical_scope, now_utc=now_utc)
    ids = [state.file_id for state in states]
    candidates = db.get_candidates_map(ids, include_stale=True) if ids else {}
    acoustic_rows = _acoustic_rows(db, ids)
    durable_rows = _durable_key_rows(db, ids)
    cleared = _cleared_families(config)

    holds: List[Dict[str, Any]] = []
    total_states = len(states)
    for position, state in enumerate(states, start=1):
        if progress_callback is not None:
            try:
                progress_callback(position, total_states, str(state.file_id))
            except Exception:
                pass
        comparisons = [
            _candidate_view(
                candidate,
                state.content_version,
                config=config,
                cleared=cleared,
            )
            for candidate in candidates.get(state.file_id, [])
        ]
        holds.append(
            _classify_one(
                state,
                comparisons,
                acoustic_rows.get(state.file_id, {}),
                durable_rows.get(state.file_id, {}),
            )
        )

    counts = {category: 0 for category in KEY_HOLD_CATEGORIES}
    secondary_counts: Dict[str, int] = {}
    actions: Dict[str, int] = {}
    for hold in holds:
        counts[hold["category"]] = counts.get(hold["category"], 0) + 1
        actions[hold["next_action"]] = actions.get(hold["next_action"], 0) + 1
        for reason in hold["secondary_reasons"]:
            secondary_counts[reason] = secondary_counts.get(reason, 0) + 1

    recoverable = [hold for hold in holds if hold.get("reusable")]
    bucket_ids: Dict[str, List[str]] = {name: [] for name in RECOVERY_BUCKETS}
    excluded_reasons: Dict[str, int] = {}
    for hold in holds:
        name = hold.get("recovery_bucket")
        if not name:
            continue
        bucket_ids[name].append(str(hold["file_id"]))
        if name == BUCKET_EXCLUDED:
            reason = str(hold.get("recovery_bucket_reason") or "unspecified")
            excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
    bucket_ids[BUCKET_CACHED] = sorted(str(hold["file_id"]) for hold in recoverable)
    bucket_counts = {name: len(bucket_ids[name]) for name in RECOVERY_BUCKETS}
    bucket_total = sum(
        bucket_counts[name]
        for name in (BUCKET_ALREADY_VERIFIED, BUCKET_UPGRADE, BUCKET_CORRECTION, BUCKET_EXCLUDED)
    )
    reanalysis_ids = sorted(
        str(hold["file_id"]) for hold in holds if hold["next_action"] == ACTION_REANALYSE
    )
    resolver_verified_unpersisted = sorted(
        str(hold["file_id"])
        for hold in holds
        if hold.get("status") == "verified"
        and not (hold.get("durable_authority") or {}).get("present")
    )
    payload = {
        "version": KEY_AUDIT_VERSION,
        "mode": "key_hold_attribution",
        "scope": canonical_scope,
        "generated_utc": _utc_iso(now_utc),
        "read_only": True,
        "camelot_values": list(CAMELOT_DROPDOWN_VALUES),
        "categories": list(KEY_HOLD_CATEGORIES),
        "total_tracks": len(holds),
        "counts": counts,
        "counts_by_secondary_reason": dict(sorted(secondary_counts.items())),
        "counts_by_next_action": dict(sorted(actions.items())),
        "recoverable_without_new_analysis": len(recoverable),
        # Five explicit buckets, reconciled by exact file ID (see ``recovery_reconciliation``).
        "recovery_buckets": bucket_counts,
        "recovery_bucket_file_ids": {name: bucket_ids[name] for name in RECOVERY_BUCKETS},
        "excluded_candidates": [
            {
                "file_id": str(hold["file_id"]),
                "name": str(hold.get("name") or ""),
                "category": str(hold.get("category") or ""),
                "reason": str(hold.get("recovery_bucket_reason") or ""),
                "durable_key": str((hold.get("durable_authority") or {}).get("key") or ""),
                "durable_state": str((hold.get("durable_authority") or {}).get("state") or ""),
                "proposed_key": str((hold.get("reusable") or {}).get("key") or ""),
                "detail": str(hold.get("detail") or ""),
            }
            for hold in holds
            if hold.get("recovery_bucket") == BUCKET_EXCLUDED
        ],
        "excluded_candidate_reasons": dict(sorted(excluded_reasons.items())),
        "recovery_reconciliation": {
            "cached_evidence_available": len(recoverable),
            "bucket_total": bucket_total,
            "reconciled": len(recoverable) == bucket_total,
            "identity": (
                "exact file_id: every track with reusable cached evidence lands in exactly one of "
                "already_verified / authority_upgrade / key_correction / excluded"
            ),
        },
        "durable_authority": {
            "source": "field_decisions(key) + manual_field_locks(key); never a resolver status",
            "keys_stored": sum(1 for hold in holds if (hold.get("durable_authority") or {}).get("present")),
            "resolver_verified_not_stored": len(resolver_verified_unpersisted),
            "resolver_verified_not_stored_file_ids": resolver_verified_unpersisted,
        },
        "requires_targeted_reanalysis": len(reanalysis_ids),
        "requires_targeted_reanalysis_file_ids": reanalysis_ids,
        "terms_holds": sum(1 for hold in holds if hold["category"] in TERMS_CATEGORIES),
        "identity_holds": counts.get(CATEGORY_IDENTITY, 0),
        "stale_acoustic_holds": counts.get(CATEGORY_STALE_ACOUSTIC, 0),
        "manual_protected": counts.get(CATEGORY_MANUAL, 0),
        # Explicitly separate licensing eligibility from metadata confidence.
        "licensing_holds_are_confidence_holds": False,
        "holds": holds,
    }
    digest_payload = {
        "version": payload["version"],
        "scope": payload["scope"],
        "categories": payload["categories"],
        "holds": [{key: hold.get(key) for key in _HOLD_FIELDS} for hold in holds],
    }
    payload["audit_sha256"] = _digest(digest_payload)
    return payload


def _plan_item(hold: Mapping[str, Any]) -> Dict[str, Any]:
    reusable = hold["reusable"] or {}
    key = canonical_camelot(reusable.get("key"))
    durable = hold.get("durable_authority") or {}
    # The identity claim must come from the evidence that supplies the key, not from any candidate on
    # the row (a first-party acoustic row used to make every plan item look identity-verified).
    supporting = [
        item
        for item in hold.get("candidate_comparisons") or []
        if key and canonical_camelot(item.get("key")) == key
    ]
    identity_verified = any(item.get("identity_verified") for item in supporting)
    return {
        "file_id": str(hold["file_id"]),
        "name": str(hold.get("name") or ""),
        "category": str(hold.get("category") or ""),
        "reason": str(hold.get("reason") or ""),
        "recovery_bucket": str(hold.get("recovery_bucket") or ""),
        "bucket_reason": str(hold.get("recovery_bucket_reason") or ""),
        "recovery_kind": str(hold.get("recovery_durable_action") or ""),
        "durable_authority_present": bool(durable.get("present")),
        "durable_previous_value": str(durable.get("key") or ""),
        "durable_previous_state": str(durable.get("state") or ""),
        "durable_previous_level": str(durable.get("level") or ""),
        "previous_key": str(hold.get("current_key") or ""),
        "previous_status": str(hold.get("status") or ""),
        "previous_confidence": str(hold.get("confidence") or ""),
        "key": key,
        "musical_key": camelot_to_musical(key),
        "confidence": str(reusable.get("confidence") or "MEDIUM"),
        "provenance": str(reusable.get("provenance") or ""),
        "evidence_source": str(reusable.get("source") or ""),
        "agreement_count": int(reusable.get("agreement_count") or 0),
        "candidate_keys": list(reusable.get("candidate_keys") or []),
        "recording_identity_verified": identity_verified,
        "evidence_class": (
            "catalogue" if identity_verified else ("acoustic" if key else "none")
        ),
        "hold_reason": str(hold.get("reason") or ""),
        "hold_detail": str(hold.get("detail") or ""),
        "acoustic_bpm_preserved": (
            hold.get("acoustic", {}).get("bpm") if isinstance(hold.get("acoustic"), Mapping) else None
        ),
    }


def plan_key_only_recovery(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    now_utc: Optional[datetime] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """Build the immutable, read-only plan of keys recoverable from cached evidence."""
    audit = classify_key_holds(
        db,
        config,
        scope=scope,
        now_utc=now_utc,
        progress_callback=progress_callback,
    )
    items: List[Dict[str, Any]] = []
    invalid_camelot: List[Dict[str, str]] = []
    for hold in audit["holds"]:
        # Only a genuine durable-authority change is planned. "Already verified" now means the key
        # is stored in field_decisions/manual_field_locks, never that a resolver reported it.
        if hold.get("recovery_bucket") not in (BUCKET_UPGRADE, BUCKET_CORRECTION):
            continue
        item = _plan_item(hold)
        if item["key"] not in CAMELOT_KEYS:
            invalid_camelot.append(
                {"file_id": item["file_id"], "reason": "invalid_camelot_value", "key": item["key"]}
            )
            continue
        items.append(item)
    items.sort(key=lambda item: item["file_id"])

    counts_by_category: Dict[str, int] = {}
    counts_by_confidence: Dict[str, int] = {}
    counts_by_kind: Dict[str, int] = {}
    for item in items:
        counts_by_category[item["category"]] = counts_by_category.get(item["category"], 0) + 1
        counts_by_confidence[item["confidence"]] = (
            counts_by_confidence.get(item["confidence"], 0) + 1
        )
        counts_by_kind[item["recovery_kind"]] = counts_by_kind.get(item["recovery_kind"], 0) + 1

    buckets = audit["recovery_buckets"]
    plan_ids = [item["file_id"] for item in items]
    already_verified_ids = list(audit["recovery_bucket_file_ids"][BUCKET_ALREADY_VERIFIED])
    excluded_ids = list(audit["recovery_bucket_file_ids"][BUCKET_EXCLUDED])
    invalid_ids = [entry["file_id"] for entry in invalid_camelot]
    partitioned = len(plan_ids) + len(already_verified_ids) + len(excluded_ids) + len(invalid_ids)
    reconciliation = {
        "audit_sha256": audit["audit_sha256"],
        "cached_evidence_available": audit["recoverable_without_new_analysis"],
        "already_verified_no_change_required": buckets[BUCKET_ALREADY_VERIFIED],
        "authority_upgrade_available": buckets[BUCKET_UPGRADE],
        "actual_key_correction_available": buckets[BUCKET_CORRECTION],
        "excluded_candidates": buckets[BUCKET_EXCLUDED],
        "excluded_candidate_reasons": dict(audit.get("excluded_candidate_reasons") or {}),
        "plan_items": len(items),
        "plan_item_file_ids": plan_ids,
        "already_verified_file_ids": already_verified_ids,
        "excluded_candidate_file_ids": excluded_ids,
        "invalid_camelot_excluded": invalid_camelot,
        "partitioned": partitioned,
        "reconciled": (
            audit["recoverable_without_new_analysis"] == partitioned
            and len(set(plan_ids)) == len(plan_ids)
            and not (set(plan_ids) & (set(already_verified_ids) | set(excluded_ids) | set(invalid_ids)))
        ),
        "identity": (
            "exact file_id: cached evidence = plan items + already verified + excluded candidates; "
            "no file_id appears in two buckets"
        ),
        "requires_targeted_reanalysis": audit["requires_targeted_reanalysis"],
        "requires_targeted_reanalysis_matches_ids": (
            audit["requires_targeted_reanalysis"]
            == len(audit.get("requires_targeted_reanalysis_file_ids") or [])
        ),
    }

    payload: Dict[str, Any] = {
        "version": KEY_AUDIT_VERSION,
        "mode": KEY_ONLY_PLAN_MODE,
        "scope": audit["scope"],
        "generated_utc": _utc_iso(now_utc),
        "read_only": True,
        "writes": "field_decisions(key) only; never BPM, never a Sheet cell, never a Drive move",
        "camelot_values": list(CAMELOT_DROPDOWN_VALUES),
        "audit_sha256": audit["audit_sha256"],
        "items": items,
        "summary": {
            "tracks_scanned": audit["total_tracks"],
            "recoverable_keys": len(items),
            "cached_evidence_available": audit["recoverable_without_new_analysis"],
            "already_verified_no_change_required": buckets[BUCKET_ALREADY_VERIFIED],
            "authority_upgrade_available": buckets[BUCKET_UPGRADE],
            "actual_key_correction_available": buckets[BUCKET_CORRECTION],
            "excluded_candidates": buckets[BUCKET_EXCLUDED],
            "excluded_candidate_reasons": dict(audit.get("excluded_candidate_reasons") or {}),
            "counts_by_category": dict(sorted(counts_by_category.items())),
            "counts_by_confidence": dict(sorted(counts_by_confidence.items())),
            "counts_by_recovery_kind": dict(sorted(counts_by_kind.items())),
            "requires_targeted_reanalysis": audit["requires_targeted_reanalysis"],
            "held_for_terms": audit["terms_holds"],
            "manual_protected": audit["manual_protected"],
            "bpm_values_touched": 0,
            "new_provider_calls": 0,
            "new_audio_analyses": 0,
        },
        "reconciliation": reconciliation,
        "hold_counts": audit["counts"],
        "hold_counts_by_next_action": audit["counts_by_next_action"],
        "routing_policy": {
            "missing_key_blocks_parent_routing": False,
            "note": "key recovery never gates or delays parent-genre routing",
        },
    }
    digest_payload = {
        "version": payload["version"],
        "mode": payload["mode"],
        "scope": payload["scope"],
        "camelot_values": payload["camelot_values"],
        "items": items,
    }
    payload["plan_sha256"] = _digest(digest_payload)
    payload["plan_sha256_basis"] = "version+mode+scope+camelot_values+items"
    return payload


def _write_journal(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(record), sort_keys=True) + "\n")


def _apply_gate(config: Any, allow_local_apply: bool) -> bool:
    if bool(getattr(config, "dry_run", True)):
        return False
    if allow_local_apply:
        return True
    return bool(getattr(config, "key_recovery_apply_enabled", False))


def apply_key_only_recovery(
    db: Any,
    config: Any,
    plan: Mapping[str, Any],
    confirm_sha256: str,
    *,
    journal_path: Optional[Path] = None,
    allow_local_apply: bool = False,
    now_utc: Optional[datetime] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """Persist the approved key decisions locally, revalidating every item first.

    Idempotent: an item whose decision already holds the planned key is reported as
    ``already_applied`` rather than written twice. BPM is never written, cleared or re-decided;
    the count of preserved BPM measurements is returned for the operator.
    """
    if not isinstance(plan, Mapping):
        raise RuntimeError("Refusing key-only recovery: plan must be a parsed JSON object.")
    if str(plan.get("mode") or "") != KEY_ONLY_PLAN_MODE:
        raise RuntimeError("Refusing key-only recovery: plan mode is not key_only_recovery_plan.")
    if str(plan.get("version") or "") != KEY_AUDIT_VERSION:
        raise RuntimeError("Refusing key-only recovery: unsupported plan version.")
    if journal_path is None:
        raise RuntimeError("Refusing key-only recovery: a journal path is required.")
    items = list(plan.get("items") or [])
    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    recomputed = _digest(
        {
            "version": str(plan.get("version") or ""),
            "mode": str(plan.get("mode") or ""),
            "scope": str(plan.get("scope") or ""),
            "camelot_values": list(plan.get("camelot_values") or []),
            "items": items,
        }
    )
    if not expected or given != expected or recomputed != expected:
        raise RuntimeError(
            "Refusing key-only recovery: --confirm-sha256 does not match the approved plan digest."
        )
    if not _apply_gate(config, allow_local_apply):
        return {
            "version": KEY_AUDIT_VERSION,
            "status": "refused",
            "applied": 0,
            "reason": "DRY_RUN must be false and KEY_RECOVERY_APPLY_ENABLED=true (or an explicit local approval)",
            "plan_sha256": expected,
        }

    scope = str(plan.get("scope") or "all")
    fresh = classify_key_holds(
        db, config, scope=scope, now_utc=now_utc, progress_callback=progress_callback
    )
    by_id = {hold["file_id"]: hold for hold in fresh["holds"]}

    now = _utc_iso(now_utc)
    journal_path = Path(journal_path)
    run_id = db.start_key_research_run(
        "key_only_recovery_apply",
        scope=scope,
        selection={"plan_sha256": expected},
        now_utc=now_utc,
    )

    applied: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    bpm_preserved = 0

    for item in items:
        file_id = str(item.get("file_id") or "")
        key = canonical_camelot(item.get("key"))
        hold = by_id.get(file_id)
        if hold is None:
            skipped.append({"file_id": file_id, "reason": "not_in_scope"})
            continue
        if hold["category"] == CATEGORY_MANUAL:
            skipped.append({"file_id": file_id, "reason": "manual_lock_preserved"})
            continue
        reusable = hold.get("reusable") or {}
        if not reusable or canonical_camelot(reusable.get("key")) != key:
            held.append(
                {
                    "file_id": file_id,
                    "reason": "evidence_changed_since_approval",
                    "planned_key": key,
                    "current_evidence": (reusable or {}).get("key", ""),
                }
            )
            continue
        bucket = str(hold.get("recovery_bucket") or "")
        if bucket == BUCKET_ALREADY_VERIFIED:
            skipped.append({"file_id": file_id, "reason": "already_applied"})
            continue
        if bucket == BUCKET_EXCLUDED:
            skipped.append(
                {
                    "file_id": file_id,
                    "reason": str(hold.get("recovery_bucket_reason") or "excluded_candidate"),
                }
            )
            continue
        if bucket not in (BUCKET_UPGRADE, BUCKET_CORRECTION):
            held.append(
                {"file_id": file_id, "reason": "no_recovery_available_since_approval", "planned_key": key}
            )
            continue
        if key not in CAMELOT_KEYS:
            held.append({"file_id": file_id, "reason": "invalid_camelot_value", "planned_key": key})
            continue

        confidence = _confidence(reusable.get("confidence"))
        level = "HIGH" if confidence == "HIGH" else "MEDIUM"
        decision_state = "HIGH_LOCKED" if level == "HIGH" else "MEDIUM_PROVISIONAL"
        try:
            with db._get_connection() as conn:
                existing = conn.execute(
                    "SELECT state, level, value FROM field_decisions "
                    "WHERE file_id = ? AND field_name = 'key'",
                    (file_id,),
                ).fetchone()
                if existing and str(existing["state"] or "").upper() == "USER_LOCKED":
                    skipped.append({"file_id": file_id, "reason": "existing_user_locked_decision"})
                    continue
                if existing and str(existing["value"] or "") == key:
                    # Never rewrite an authority level the write would lower; never write twice.
                    if _durable_rank(
                        str(existing["state"] or ""), str(existing["level"] or "")
                    ) >= _LEVEL_RANK.get(level, 1):
                        skipped.append({"file_id": file_id, "reason": "already_applied"})
                        continue
                conn.execute(
                    "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                    "VALUES (?, 'key', ?, ?, ?, ?, ?) "
                    "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                    "value=excluded.value, level=excluded.level, state=excluded.state, "
                    "reason=excluded.reason, updated_utc=excluded.updated_utc",
                    (
                        file_id,
                        key,
                        level,
                        decision_state,
                        f"key_only_recovery:{reusable.get('provenance')}"[:300],
                        now,
                    ),
                )
        except Exception as exc:  # a local write failure is reported, never retried blind
            errors.append({"file_id": file_id, "reason": "local_write_failed", "detail": str(exc)[:300]})
            continue

        record = {
            "file_id": file_id,
            "key": key,
            "musical_key": camelot_to_musical(key),
            "level": level,
            "confidence": confidence,
            "state": decision_state,
            "source": reusable.get("source"),
            "provenance": reusable.get("provenance"),
            "previous_key": hold.get("current_key"),
            "hold_category": hold.get("category"),
        }
        applied.append(record)
        if hold.get("acoustic", {}).get("bpm") is not None:
            bpm_preserved += 1
        try:
            db.save_key_research_work(
                run_id,
                file_id,
                "engine",
                "applied",
                value=key,
                confidence=level,
                provenance=str(reusable.get("provenance") or ""),
                detail={
                    "decision_state": decision_state,
                    "hold_category": hold.get("category"),
                    "source": reusable.get("source"),
                },
                now_utc=now_utc,
            )
        except Exception:
            pass
        _write_journal(
            journal_path,
            {"event": "apply_key_only_recovery", "utc": now, "plan_sha256": expected, **record},
        )

    status = "applied" if applied and not (held or errors) else "partial" if applied else "noop"
    if not applied and (held or errors):
        status = "failed"
    summary = {
        "version": KEY_AUDIT_VERSION,
        "mode": KEY_ONLY_PLAN_MODE,
        "status": status,
        "plan_sha256": expected,
        "applied": len(applied),
        "held": len(held),
        "skipped": len(skipped),
        "errors": len(errors),
        "bpm_values_preserved": bpm_preserved,
        "bpm_values_written": 0,
        "journal": str(journal_path),
        "run_id": run_id,
    }
    try:
        db.finish_key_research_run(run_id, status=status, summary=summary, now_utc=now_utc)
    except Exception:
        pass
    _write_journal(journal_path, {"event": "summary", "utc": now, **summary})
    return {
        **summary,
        "applied_items": applied,
        "held_items": held,
        "skipped_items": skipped,
        "error_items": errors,
    }


def key_hold_report_lines(report: Mapping[str, Any], limit: int = 10) -> List[str]:
    """Short operator lines for the CLI: one line per non-empty category plus a recovery line."""
    counts = report.get("counts") or {}
    buckets = report.get("recovery_buckets") or {}
    lines = [
        f"Tracks evaluated: {report.get('total_tracks', 0)}",
        f"Cached evidence available: {report.get('recoverable_without_new_analysis', 0)}",
        f"  already verified, no change required: "
        f"{buckets.get(BUCKET_ALREADY_VERIFIED, 0)}",
        f"  confidence/authority upgrade available: {buckets.get(BUCKET_UPGRADE, 0)}",
        f"  actual key correction available: {buckets.get(BUCKET_CORRECTION, 0)}",
        f"  excluded candidates: {buckets.get(BUCKET_EXCLUDED, 0)}",
    ]
    for reason, count in sorted((report.get("excluded_candidate_reasons") or {}).items()):
        lines.append(f"    excluded ({reason}): {count}")
    lines.append(f"Targeted key re-analysis needed: {report.get('requires_targeted_reanalysis', 0)}")
    durable = report.get("durable_authority") or {}
    lines.append(
        f"  keys stored in the durable authority: {durable.get('keys_stored', 0)}"
        f" (resolver-verified but not stored: {durable.get('resolver_verified_not_stored', 0)})"
    )
    for category in KEY_HOLD_CATEGORIES:
        if counts.get(category):
            lines.append(f"  {category}: {counts[category]}")
    examples = [
        hold
        for hold in report.get("holds") or []
        if hold.get("recovery_bucket") in (BUCKET_UPGRADE, BUCKET_CORRECTION)
    ][:limit]
    for hold in examples:
        reusable = hold["reusable"]
        lines.append(
            f"  recover {hold.get('name') or hold['file_id']}: "
            f"{hold.get('current_key') or '-'} -> {reusable['key']} ({reusable['confidence']}, "
            f"{reusable['source']})"
        )
    return lines
