"""Dedicated key recovery engine (v2.2.0).

The engine answers one question per track: *is this recording's musical key known well enough to use,
and if not, which licensed source can establish it?* It never fabricates a key and never lets a
missing key block parent-genre routing.

State model
-----------
``locked``      an explicit manual override or user lock; authoritative, preserved across runs
``verified``    HIGH-confidence evidence for this recording with no material conflict
``provisional`` MEDIUM/LOW evidence, or a catalogue value whose identity is text-level only
``conflict``    two independent sources disagree (including an embedded tag); held for review
``missing``     no usable key evidence at all

Every state carries provenance, confidence and the exact conflict (if any). A plan selects work by
*missing field* and provider *capability/licence*, not by a fixed provider order. Research already
completed at the current content version is not repeated unless explicitly requested.

Persistence
-----------
``plan_key_recovery`` is read-only. ``apply_key_recovery`` needs the exact plan digest, a journal,
``DRY_RUN=false`` and ``KEY_RECOVERY_APPLY_ENABLED=true``, and writes only ``field_decisions`` rows
for keys the stored evidence already supports. It never writes a Sheet cell, moves a file or changes
an acoustic analysis.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..models import Candidate
from ..providers.base import canonical_provider_family
from .acoustic_evidence import ACOUSTIC_FIELD_MIN_VERSIONS, analyzer_version_supports_field
from .camelot import (
    CAMELOT_DROPDOWN_VALUES,
    CONFIDENCE_RANK,
    camelot_relation,
    camelot_to_musical,
    canonical_camelot,
    keys_conflict,
    stronger_confidence,
)
from .library_scope import (
    SCOPE_ALL,
    SCOPE_SOURCE,
    SCOPE_VAULT,
    membership_sql_literal,
    normalize_scope,
)
from .provider_registry import (
    FIELD_BPM,
    FIELD_KEY,
    available_providers,
    get_provider,
    key_providers,
    providers_for_missing_fields,
)

KEY_RECOVERY_VERSION = "v2.2.1"
KEY_APPLY_ENABLED = "KEY_RECOVERY_APPLY_ENABLED"
KEY_FIELD = "key"
KEY_STATES = ("locked", "verified", "provisional", "conflict", "missing")
_ACCEPTED_CONFIDENCES = ("HIGH", "MEDIUM")
_STRONG_VERIFICATIONS = ("ISRC supported", "Duration supported")
_VERIFICATION_RANK = {
    "ISRC supported": 3,
    "Duration supported": 2,
    "Text only": 1,
    "Title-only review": 0,
    "Review only (inferred)": 0,
}


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _confidence(value: Any, default: str = "LOW") -> str:
    text = str(value or "").strip().upper()
    return text if text in CONFIDENCE_RANK else default


def _scope_clause(scope: str) -> str:
    """Use the shared root-membership contract (Vault role is ``destination``)."""
    return membership_sql_literal(scope, table_alias="t", file_column="file_id")


# ------------------------------------------------------------------------------------------------
# Evidence attribution (v2.2.4)
# ------------------------------------------------------------------------------------------------
# Production finding: 75 durable key decisions were attributed to "Local Acoustic DSP" while being
# treated as recording-verified catalogue evidence. The cause was the verification label itself: the
# local acoustic candidate is created with ``verification="ISRC supported"`` (or "Duration
# supported") because the *file* carries an ISRC or a duration. That label says the file's identity is
# usable; it never says an independent catalogue corroborated the recording. Counting it as
# ``identity_verified`` let a first-party measurement pose as catalogue evidence.
#
# ``evidence_attribution`` is the one place that decides which class a value belongs to.
EVIDENCE_CLASS_ACOUSTIC = "acoustic"
EVIDENCE_CLASS_CATALOGUE = "catalogue"
EVIDENCE_CLASS_MIXED = "acoustic+catalogue"
EVIDENCE_CLASS_EMBEDDED = "embedded_tag"
EVIDENCE_CLASS_MANUAL = "manual_lock"
EVIDENCE_CLASS_NONE = "none"


def is_first_party_evidence(family: Any = "", provider: Any = "") -> bool:
    """True for a local acoustic measurement (a first-party reading of the owner's own file)."""
    return canonical_provider_family(str(family or provider or "")) == "local_acoustic"


def evidence_attribution(
    *,
    family: Any = "",
    provider: Any = "",
    verification: Any = "",
    confidence: Any = "",
    stale_for_key: bool = False,
    analyzer_version: Any = "",
) -> Dict[str, Any]:
    """Describe one piece of key evidence: its class, family, verification and confidence.

    ``recording_verified`` is true only for an independent catalogue family with recording-level
    corroboration. A first-party acoustic measurement is ``own_file`` evidence even when the file
    carries an ISRC or a duration.
    """
    canonical_family = canonical_provider_family(str(family or provider or "")) or str(family or "")
    first_party = is_first_party_evidence(canonical_family, provider)
    label_verification = str(verification or "")
    recording_verified = bool(
        label_verification in _STRONG_VERIFICATIONS and not first_party
    )
    return {
        "evidence_class": EVIDENCE_CLASS_ACOUSTIC if first_party else EVIDENCE_CLASS_CATALOGUE,
        "first_party": first_party,
        "family": canonical_family,
        "provider": str(provider or ""),
        "verification": label_verification,
        "recording_verified": recording_verified,
        "confidence": str(confidence or "").upper(),
        "stale_for_key": bool(stale_for_key),
        "analyzer_version": str(analyzer_version or ""),
    }


def format_evidence_label(attribution: Dict[str, Any]) -> str:
    """Stable, parseable provenance text: ``class:family:verification:confidence[:flags]``."""
    verification = (
        "own_file"
        if attribution.get("first_party")
        else str(attribution.get("verification") or "") or "own_file"
    )
    confident = str(attribution.get("confidence") or "").upper() or "UNKNOWN"
    parts = [
        str(attribution.get("evidence_class") or EVIDENCE_CLASS_CATALOGUE),
        str(attribution.get("family") or "unknown"),
        verification,
        confident,
    ]
    label = ":".join(parts)
    if attribution.get("stale_for_key"):
        label += ":stale_analyzer"
    return label


def merge_evidence_attributions(
    acoustic: Dict[str, Any], catalogue: Dict[str, Any]
) -> Dict[str, Any]:
    """Combine agreeing acoustic and catalogue evidence into one mixed attribution."""
    family = str(acoustic.get("family") or "local_acoustic")
    catalogue_family = str(catalogue.get("family") or "catalogue")
    return {
        "evidence_class": EVIDENCE_CLASS_MIXED,
        "first_party": False,
        "family": f"{family}+{catalogue_family}",
        "provider": str(catalogue.get("provider") or ""),
        "verification": str(catalogue.get("verification") or ""),
        "recording_verified": bool(catalogue.get("recording_verified")),
        "confidence": str(
            catalogue.get("confidence") or acoustic.get("confidence") or ""
        ).upper(),
        "stale_for_key": bool(acoustic.get("stale_for_key")),
        "analyzer_version": str(acoustic.get("analyzer_version") or ""),
        "components": {
            "acoustic": dict(acoustic),
            "catalogue": dict(catalogue),
        },
    }


@dataclass
class KeyState:
    """One track's current key knowledge and what would resolve it."""

    file_id: str
    name: str = ""
    artist: str = ""
    title: str = ""
    in_source: bool = False
    in_vault: bool = False
    content_version: str = ""
    isrc: str = ""
    duration: float = 0.0
    provider_calls_json: str = ""
    research_version: str = ""
    status: str = "missing"
    current_key: str = ""
    confidence: str = "LOW"
    provenance: str = ""
    provenance_detail: Dict[str, Any] = field(default_factory=dict)
    accepted: bool = False
    acoustic_key: str = ""
    acoustic_confidence: str = ""
    acoustic_status: str = ""
    acoustic_key_current: bool = False
    key_reanalysis_eligible: bool = False
    embedded_key: str = ""
    manual_locked: bool = False
    candidate_keys: List[Dict[str, Any]] = field(default_factory=list)
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    acceptance_reason: str = ""
    rejection_reason: str = ""
    missing_fields: List[str] = field(default_factory=list)
    providers: List[str] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    routing_blocker: bool = False
    parent_routing_allowed: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file_id": self.file_id,
            "name": self.name,
            "artist": self.artist,
            "title": self.title,
            "in_source": self.in_source,
            "in_vault": self.in_vault,
            "content_version": self.content_version,
            "status": self.status,
            "current_key": self.current_key,
            "musical_key": camelot_to_musical(self.current_key),
            "confidence": self.confidence,
            "provenance": self.provenance,
            "provenance_detail": dict(self.provenance_detail),
            "evidence_class": str(self.provenance_detail.get("evidence_class") or ""),
            "recording_verified": bool(self.provenance_detail.get("recording_verified")),
            "accepted": self.accepted,
            "acoustic_key": self.acoustic_key,
            "acoustic_confidence": self.acoustic_confidence,
            "acoustic_status": self.acoustic_status,
            "acoustic_key_current": self.acoustic_key_current,
            "key_reanalysis_eligible": self.key_reanalysis_eligible,
            "embedded_key": self.embedded_key,
            "manual_locked": self.manual_locked,
            "candidate_keys": list(self.candidate_keys),
            "conflicts": list(self.conflicts),
            "acceptance_reason": self.acceptance_reason,
            "rejection_reason": self.rejection_reason,
            "missing_fields": list(self.missing_fields),
            "providers": list(self.providers),
            "reasons": list(self.reasons),
            # Explicit, contract-level statement: a missing key never blocks parent routing.
            "routing_blocker": False,
            "parent_routing_allowed": True,
        }


def _load_rows(
    db: Any,
    scope: str,
    file_ids: Optional[Sequence[str]] = None,
    limit: int = 0,
) -> List[Dict[str, Any]]:
    clauses = [_scope_clause(scope), "COALESCE(t.quarantined, 0) = 0"]
    params: List[Any] = []
    ids = [str(f).strip() for f in (file_ids or []) if str(f).strip()]
    if ids:
        clauses.append(f"t.file_id IN ({','.join('?' for _ in ids)})")
        params.extend(ids)
    sql = f"""
        SELECT t.file_id, t.name, t.artist, t.title, t.embedded_key, t.raw_key, t.version,
               t.isrc, t.duration,
               t.research_status, t.research_version, t.provider_calls_json, t.content_stale,
               EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.role = 'source') AS in_source,
               EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.role = 'destination') AS in_vault,
               aa.status AS acoustic_status, aa.key AS acoustic_key,
               aa.key_confidence AS acoustic_confidence, aa.analyzer_version,
               aa.content_version AS acoustic_content_version, aa.key_reason AS acoustic_reason
        FROM tracks t
        LEFT JOIN acoustic_analyses aa ON aa.file_id = t.file_id
        WHERE {' AND '.join(clauses)}
        ORDER BY t.file_id
    """
    if limit and int(limit) > 0:
        sql += f" LIMIT {int(limit)}"
    with db._get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def evaluate_key_state(
    row: Dict[str, Any],
    candidates: Sequence[Candidate],
    manual_lock: Optional[Dict[str, Any]] = None,
    *,
    config: Any = None,
    now_utc: Optional[datetime] = None,
) -> KeyState:
    """Resolve one track's key state from stored evidence. Pure and side-effect free."""
    state = KeyState(
        file_id=str(row.get("file_id") or ""),
        name=str(row.get("name") or ""),
        artist=str(row.get("artist") or ""),
        title=str(row.get("title") or ""),
        in_source=bool(row.get("in_source")),
        in_vault=bool(row.get("in_vault")),
        content_version=str(row.get("version") or ""),
        isrc=str(row.get("isrc") or ""),
        duration=float(row.get("duration") or 0.0),
        provider_calls_json=str(row.get("provider_calls_json") or ""),
        research_version=str(row.get("research_version") or ""),
        embedded_key=canonical_camelot(row.get("embedded_key") or row.get("raw_key")),
    )

    acoustic_key = canonical_camelot(row.get("acoustic_key"))
    acoustic_status = str(row.get("acoustic_status") or "")
    acoustic_conf = _confidence(row.get("acoustic_confidence")) if acoustic_key else ""
    if acoustic_key and acoustic_status and acoustic_status != "completed":
        acoustic_key = ""
        acoustic_conf = ""
    acoustic_version = str(row.get("analyzer_version") or "").strip()
    state.acoustic_key_current = bool(
        acoustic_key and analyzer_version_supports_field(acoustic_version, "key")
    )
    if acoustic_key and acoustic_version and not state.acoustic_key_current:
        # The 2.2.0 key path changed (tuning correction), but an already accepted 2.0.7 key is still
        # historical evidence: it is retained with its confidence and provenance, not deleted or
        # downgraded. Improved key analysis is a separate, operator-visible opportunity; it is not a
        # reason to forget what was accepted before. Its BPM is unaffected in either case.
        state.key_reanalysis_eligible = True
        state.reasons.append(
            "acoustic_key_older_analyzer_reanalysis_available:"
            f"{acoustic_version}->{ACOUSTIC_FIELD_MIN_VERSIONS['key']}"
        )
    state.acoustic_key = acoustic_key
    state.acoustic_confidence = acoustic_conf
    state.acoustic_status = acoustic_status

    def _persistence_allowed(capability: Any, family: str) -> bool:
        if capability is None or capability.persistence != "terms_gated":
            return True
        if config is None:
            return False
        if bool(getattr(config, "provider_terms_cleared", False)):
            return True
        try:
            from .licensing import resolve_cleared_families

            cleared, _audit = resolve_cleared_families(config)
            return family in cleared
        except Exception:
            return False

    def _recording_id(meta: Dict[str, Any]) -> str:
        for field_name in ("mbid", "recording_id", "musicbrainz_recording_id", "recording_mbid"):
            value = str(meta.get(field_name) or "").strip()
            if value:
                return value
        return ""

    active: List[Dict[str, Any]] = []
    for cand in candidates:
        if getattr(cand, "is_stale", False):
            continue
        key = canonical_camelot(getattr(cand, "key", None))
        if not key:
            continue
        family = str(getattr(cand, "source_family", "") or getattr(cand, "provider", ""))
        provider = str(getattr(cand, "provider", "") or "")
        capability = get_provider(family) or get_provider(provider)
        meta = getattr(cand, "source_metadata", {}) or {}
        verification = str(getattr(cand, "verification", "") or "")
        content_version = str(getattr(cand, "content_version", "") or "")
        version_compatible = not (content_version and state.content_version) or content_version == state.content_version
        attribution = evidence_attribution(
            family=family,
            provider=provider,
            verification=verification,
            confidence="",
            stale_for_key=not analyzer_version_supports_field(
                str(meta.get("analyzer_version") or ""), "key"
            )
            if is_first_party_evidence(family, provider)
            else False,
            analyzer_version=meta.get("analyzer_version"),
        )
        # A first-party acoustic candidate is exact-file evidence, never catalogue corroboration. Its
        # "ISRC supported"/"Duration supported" label describes the file's identity, not an
        # independent recording match.
        identity_verified = bool(attribution["recording_verified"] and version_compatible)
        exact_file = bool(
            attribution["first_party"]
            and version_compatible
            and not attribution["stale_for_key"]
        )
        confidence = _confidence(meta.get("key_confidence") or (capability.key_confidence_ceiling if capability else "MEDIUM"))
        persistence_allowed = _persistence_allowed(capability, family)
        accepted = (
            (identity_verified or exact_file)
            and persistence_allowed
            and confidence in _ACCEPTED_CONFIDENCES
        )
        active.append(
            {
                "provider": provider,
                "source_family": family,
                "key": key,
                "verification": verification,
                "confidence": confidence,
                "content_version": content_version,
                "version_compatible": version_compatible,
                "identity_verified": identity_verified,
                "exact_file": exact_file,
                "evidence_class": attribution["evidence_class"],
                "recording_verified": bool(attribution["recording_verified"]),
                "persistence": (capability.persistence if capability else ""),
                "persistence_allowed": persistence_allowed,
                "attribution": (capability.attribution if capability else ""),
                "licence": (capability.licence if capability else ""),
                "recording_id": _recording_id(meta),
                "analyzer_version": str(meta.get("analyzer_version") or ""),
                "candidate_title": str(getattr(cand, "title", "") or ""),
                "candidate_artists": list(getattr(cand, "artists", []) or []),
                "accepted": accepted,
                "decision": (
                    "accepted"
                    if accepted
                    else "stale_first_party_evidence"
                    if attribution["first_party"]
                    else "identity_not_verified"
                    if not identity_verified
                    else "content_version_changed"
                    if not version_compatible
                    else "terms_gated_not_cleared"
                    if not persistence_allowed
                    else f"confidence_{confidence}_below_gate"
                ),
            }
        )
    state.candidate_keys = active

    lock_value = canonical_camelot((manual_lock or {}).get("value"))
    if lock_value:
        state.manual_locked = True
        state.status = "locked"
        state.current_key = lock_value
        state.confidence = "HIGH"
        state.provenance = f"manual_lock:{(manual_lock or {}).get('source', 'manual')}"
        state.provenance_detail = {
            "evidence_class": EVIDENCE_CLASS_MANUAL,
            "first_party": False,
            "family": "manual_lock",
            "provider": str((manual_lock or {}).get("source") or "manual"),
            "verification": "manual",
            "recording_verified": False,
            "confidence": "HIGH",
            "stale_for_key": False,
        }
        state.accepted = True
        for item in active:
            if keys_conflict(item["key"], lock_value):
                state.conflicts.append(
                    {
                        "kind": "manual_vs_provider",
                        "provider": item["provider"],
                        "their_key": item["key"],
                        "chosen": lock_value,
                        "relation": camelot_relation(item["key"], lock_value),
                        "evidence": item,
                        "reason": "manual lock is authoritative; provider value is retained for review",
                    }
                )
        if acoustic_key and keys_conflict(acoustic_key, lock_value):
                            state.conflicts.append(
                    {
                        "kind": "manual_vs_acoustic",
                        "their_key": acoustic_key,
                        "chosen": lock_value,
                        "relation": camelot_relation(acoustic_key, lock_value),
                        "evidence": {
                            "provider": "Local Acoustic DSP",
                            "key": acoustic_key,
                            "confidence": acoustic_conf,
                            "content_version": str(row.get("acoustic_content_version") or ""),
                            "analyzer_version": acoustic_version,
                            "acoustic_key_current": state.acoustic_key_current,
                        },
                        "reason": "manual lock is authoritative; acoustic value is retained for review",
                    }
                )
        state.reasons.append("manual override is authoritative and is never overwritten by a run")
        return state

    provider_keys = {item["key"] for item in active}

    # Choose the best-supported value. Acoustic HIGH/MEDIUM measures the exact file; a catalogue
    # value is only usable with a recording-level identity.
    acoustic_attribution = evidence_attribution(
        family="local_acoustic",
        provider="Local Acoustic DSP",
        verification="own_file",
        confidence=acoustic_conf,
        stale_for_key=bool(acoustic_key and not state.acoustic_key_current),
        analyzer_version=acoustic_version,
    )
    acoustic_usable = bool(acoustic_key and acoustic_conf in _ACCEPTED_CONFIDENCES)
    best_key = acoustic_key if acoustic_usable else ""
    best_conf = acoustic_conf if acoustic_usable else ""
    best_source = format_evidence_label(acoustic_attribution) if acoustic_usable else ""
    best_attribution: Dict[str, Any] = dict(acoustic_attribution) if acoustic_usable else {}
    top: Dict[str, Any] = {}

    if not best_key and active:
        ranked = sorted(
            active,
            key=lambda item: (
                1 if item.get("identity_verified") else 0,
                1 if item.get("exact_file") else 0,
                1 if item.get("persistence_allowed") else 0,
                _VERIFICATION_RANK.get(item["verification"], 0),
                CONFIDENCE_RANK.get(item["confidence"], 1),
            ),
            reverse=True,
        )
        top = ranked[0]
        best_key = top["key"]
        best_conf = (
            top["confidence"]
            if (top.get("identity_verified") or top.get("exact_file"))
            else "LOW"
        )
        best_attribution = evidence_attribution(
            family=top.get("source_family"),
            provider=top.get("provider"),
            verification=top.get("verification"),
            confidence=best_conf,
            stale_for_key=bool(top.get("evidence_class") == EVIDENCE_CLASS_ACOUSTIC and not top.get("exact_file")),
            analyzer_version=top.get("analyzer_version") or "",
        )
        best_source = format_evidence_label(best_attribution)
        state.acceptance_reason = str(top.get("decision") or "")

    # Agreement between the exact file measurement and an independent catalogue value is reported as
    # mixed evidence, never as catalogue-only or acoustic-only.
    if acoustic_usable and best_key:
        agreeing = [
            item
            for item in active
            if item.get("identity_verified")
            and item.get("persistence_allowed")
            and not keys_conflict(item["key"], best_key)
        ]
        if agreeing:
            catalogue_attribution = evidence_attribution(
                family=agreeing[0].get("source_family"),
                provider=agreeing[0].get("provider"),
                verification=agreeing[0].get("verification"),
                confidence=agreeing[0].get("confidence") or best_conf,
            )
            best_attribution = merge_evidence_attributions(
                acoustic_attribution, catalogue_attribution
            )
            best_source = format_evidence_label(best_attribution)

    if not best_key:
        if state.embedded_key:
            state.status = "provisional"
            state.current_key = state.embedded_key
            state.confidence = "LOW"
            state.provenance = "embedded_tag:reference_only"
            state.provenance_detail = {
                "evidence_class": EVIDENCE_CLASS_EMBEDDED,
                "first_party": False,
                "family": "embedded_tag",
                "provider": "embedded tag",
                "verification": "local_tag",
                "recording_verified": False,
                "confidence": "LOW",
                "stale_for_key": False,
            }
            state.accepted = False
            state.rejection_reason = "embedded_tag_reference_only"
            state.reasons.append("embedded tag is a reference hint, never sufficient on its own")
        else:
            state.status = "missing"
            state.rejection_reason = "no_recording_level_key_evidence"
        state.missing_fields = [FIELD_KEY]
        state.reasons.append("no recording-level key evidence")
    else:
        state.current_key = best_key
        state.confidence = best_conf or "LOW"
        state.provenance = best_source
        state.provenance_detail = dict(best_attribution)
        # Align with the library resolver: HIGH *and* MEDIUM are usable when recording identity is
        # verified (or the measurement is the exact file) and no conflict exists. Confidence is
        # never inflated; a MEDIUM value stays MEDIUM while being accepted. Weak/text-only identity
        # and terms-gated persistence remain provisional, and conflicts remain conflicts.
        state.accepted = bool(
            state.confidence in _ACCEPTED_CONFIDENCES
            and (
                acoustic_usable
                or (
                    active
                    and best_key == top.get("key")
                    and (top.get("identity_verified") or top.get("exact_file"))
                    and top.get("persistence_allowed")
                )
            )
        )
        state.status = "verified" if state.accepted else "provisional"
        if state.accepted:
            if acoustic_usable and best_key == acoustic_key:
                state.acceptance_reason = f"acoustic_{acoustic_conf}_exact_file"
            elif state.acceptance_reason == "accepted" and top.get("exact_file"):
                # A first-party measurement is exact-file evidence, not a recording-verified catalogue
                # match, even when the file carries an ISRC.
                state.acceptance_reason = f"first_party_acoustic_{state.confidence}_exact_file"
            elif state.acceptance_reason == "accepted" and top:
                state.acceptance_reason = f"provider_{top['verification']}_{state.confidence}_identity_verified"
        elif not state.acceptance_reason:
            state.acceptance_reason = "provisional_identity_or_persistence_gate"

    # Material disagreement is always reported; it is never tie-broken silently.
    competing = [item for item in active if keys_conflict(item["key"], best_key)]
    disagreeing = sorted({item["key"] for item in competing})
    if disagreeing:
        state.conflicts.append(
            {
                "kind": "provider_disagreement",
                "keys": disagreeing,
                "chosen": best_key,
                "chosen_confidence": state.confidence,
                "relation": camelot_relation(disagreeing[0], best_key),
                "competing": competing,
                "reason": "independent recording evidence disagrees; held for review, not auto-applied",
            }
        )
    if acoustic_key and best_key and keys_conflict(acoustic_key, best_key):
        state.conflicts.append(
            {
                "kind": "acoustic_vs_chosen",
                "acoustic": acoustic_key,
                "chosen": best_key,
                "relation": camelot_relation(acoustic_key, best_key),
                "evidence": {
                    "provider": "Local Acoustic DSP",
                    "key": acoustic_key,
                    "confidence": acoustic_conf,
                    "content_version": str(row.get("acoustic_content_version") or ""),
                    "analyzer_version": acoustic_version,
                    "acoustic_key_current": state.acoustic_key_current,
                },
                "reason": "acoustic measurement and catalogue value disagree; neither is auto-applied",
            }
        )
    if state.embedded_key and best_key and keys_conflict(state.embedded_key, best_key):
        state.conflicts.append(
            {
                "kind": "embedded_disagreement",
                "embedded": state.embedded_key,
                "chosen": best_key,
                "relation": camelot_relation(state.embedded_key, best_key),
                "evidence": {
                    "provider": "embedded tag",
                    "key": state.embedded_key,
                    "confidence": "LOW",
                    "content_version": state.content_version,
                    "accepted": False,
                },
                "reason": "embedded tag is a reference hint, never authoritative",
            }
        )

    if state.conflicts:
        hard_conflict = any(
            c.get("kind") in ("provider_disagreement", "acoustic_vs_chosen", "manual_vs_acoustic", "manual_vs_provider")
            for c in state.conflicts
        )
        if hard_conflict:
            state.status = "conflict"
            state.accepted = False
            state.rejection_reason = "independent_sources_disagree"
            state.reasons.append("independent sources disagree; held for review, not auto-applied")

    # Plan providers only for work that is still missing or unverified.
    if state.status in ("missing", "provisional", "conflict"):
        selection = providers_for_missing_fields([FIELD_KEY], config)
        state.providers = [item["provider"] for item in selection.get(FIELD_KEY, [])]
        if FIELD_KEY not in state.missing_fields:
            state.missing_fields = [FIELD_KEY]
        if not state.providers:
            state.reasons.append(
                "no licensed key provider is configured; run local acoustic analysis or configure an available catalogue provider (GetSongBPM is optional and may remain unconfigured)"
            )
    return state


def collect_key_states(
    config: Any,
    db: Any,
    *,
    scope: str = SCOPE_ALL,
    file_ids: Optional[Sequence[str]] = None,
    limit: int = 0,
    now_utc: Optional[datetime] = None,
) -> List[KeyState]:
    """Read stored evidence only (no network, no writes) and resolve every in-scope track."""
    canonical_scope = normalize_scope(scope, default=SCOPE_ALL)
    rows = _load_rows(db, canonical_scope, file_ids=file_ids, limit=limit)
    ids = [row["file_id"] for row in rows]
    locks = db.get_manual_field_locks(file_ids=ids, field_name=KEY_FIELD) if ids else {}
    candidates = db.get_candidates_map(ids) if ids else {}
    states: List[KeyState] = []
    for row in rows:
        state = evaluate_key_state(
            row,
            candidates.get(row["file_id"], []),
            (locks.get(row["file_id"], {}) or {}).get(KEY_FIELD),
            config=config,
            now_utc=now_utc,
        )
        if not state.in_source and not state.in_vault and row.get("file_id"):
            # A legacy record with no membership row is still counted, but labelled honestly.
            state.reasons.append("record has no source/vault membership row")
        states.append(state)
    return states


def key_coverage(states: Sequence[KeyState]) -> Dict[str, Any]:
    """Coverage counted separately from accuracy: usable, provisional, conflicting and absent."""
    total = len(states)
    usable = sum(1 for s in states if s.status in ("verified", "locked"))
    provisional = sum(1 for s in states if s.status == "provisional")
    conflict = sum(1 for s in states if s.status == "conflict")
    missing = sum(1 for s in states if s.status == "missing")
    locked = sum(1 for s in states if s.status == "locked")

    def _pct(numerator: int, denominator: int) -> Optional[float]:
        return round(100.0 * numerator / denominator, 2) if denominator else None

    accepted_by_confidence = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for state in states:
        if state.status in ("verified", "locked"):
            accepted_by_confidence[state.confidence if state.confidence in accepted_by_confidence else "LOW"] += 1
    return {
        "total": total,
        "usable_total": usable,
        "accepted_by_confidence": accepted_by_confidence,
        "verified": usable - locked,
        "locked": locked,
        "provisional": provisional,
        "conflict": conflict,
        "missing": missing,
        "usable_percent": _pct(usable, total),
        "evidence_percent": _pct(usable + provisional + conflict, total),
        "missing_percent": _pct(missing, total),
        "accuracy_note": (
            "Usable is a coverage count, not an accuracy claim. Accuracy needs independently labelled "
            "reference tracks (musicvault benchmark-key)."
        ),
    }


def _scope_breakdown(states: Sequence[KeyState]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for role, predicate in (
        ("source", lambda s: s.in_source),
        ("vault", lambda s: s.in_vault),
    ):
        subset = [s for s in states if predicate(s)]
        out[role] = key_coverage(subset)
    return out


def plan_key_recovery(
    config: Any,
    db: Any,
    *,
    scope: str = SCOPE_ALL,
    file_ids: Optional[Sequence[str]] = None,
    limit: int = 0,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a read-only key recovery plan (zero network, zero writes)."""
    canonical_scope = normalize_scope(scope, default=SCOPE_ALL)
    states = collect_key_states(
        config, db, scope=canonical_scope, file_ids=file_ids, limit=limit, now_utc=now_utc
    )
    work = [
        s.to_dict()
        for s in states
        if s.status in ("missing", "provisional", "conflict") or s.missing_fields
    ]
    provider_plan = providers_for_missing_fields([FIELD_KEY, FIELD_BPM], config)
    capability_order = [p.key for p in key_providers(config)]
    payload = {
        "version": KEY_RECOVERY_VERSION,
        "scope": canonical_scope,
        "generated_utc": _utc_iso(now_utc),
        "read_only": True,
        "camelot_values": CAMELOT_DROPDOWN_VALUES,
        "capability_order": capability_order,
        "provider_plan": provider_plan,
        "work": [
            {
                "file_id": item["file_id"],
                "name": item["name"],
                "status": item["status"],
                "current_key": item["current_key"],
                "confidence": item["confidence"],
                "providers": item["providers"],
                "missing_fields": item["missing_fields"],
            }
            for item in work
        ],
        "coverage": key_coverage(states),
        "by_scope": _scope_breakdown(states),
        "routing_policy": {
            "missing_key_blocks_parent_routing": False,
            "missing_bpm_blocks_parent_routing": False,
            "missing_subgenre_blocks_parent_routing": False,
            "note": "A verified parent may route even when key/BPM/subgenre are unresolved.",
        },
    }
    payload["counts"] = {
        "tracks": len(states),
        "work": len(work),
        "missing": sum(1 for s in states if s.status == "missing"),
        "provisional": sum(1 for s in states if s.status == "provisional"),
        "conflict": sum(1 for s in states if s.status == "conflict"),
        "locked": sum(1 for s in states if s.status == "locked"),
        "verified": sum(1 for s in states if s.status == "verified"),
    }
    payload["preview_hash"] = _digest(payload)
    payload["preview_hash_basis"] = "version+scope+work+coverage+provider_plan"
    return payload


def _provider_registry_for_research(config: Any, providers_override: Optional[Dict[str, Any]] = None):
    """Build only the key-capable clients that are licensed, configured and selected for key work."""
    if providers_override is not None:
        return providers_override
    clients: Dict[str, Any] = {}
    raw_disabled = ""
    try:
        raw_disabled = str(config.get("DISABLED_RESEARCH_PROVIDERS", "") or "")
    except Exception:
        raw_disabled = ""
    disabled = {
        str(token).strip().lower() for token in raw_disabled.split(",") if str(token).strip()
    }
    for provider in available_providers(config, field_name=FIELD_KEY):
        if provider.key in disabled:
            continue
        if provider.key == "sonovault":
            from ..providers.sonovault import SonoVaultProvider

            clients["sonovault"] = SonoVaultProvider(
                api_key=getattr(config, "sonovault_api_key", None),
                contact=getattr(config, "contact", ""),
                max_requests=30,
                provider_terms_cleared=bool(getattr(config, "provider_terms_cleared", False)),
            )
        elif provider.key == "getsongbpm":
            from ..providers.getsongbpm import GetSongBPMProvider

            clients["getsongbpm"] = GetSongBPMProvider(
                api_key=getattr(config, "getsongbpm_api_key", None),
                contact=getattr(config, "contact", ""),
                max_requests=30,
            )
        elif provider.key == "audiometa":
            from ..providers.audiometa import AudioMetaProvider

            clients["audiometa"] = AudioMetaProvider(
                api_key=getattr(config, "audiometa_api_key", None),
                contact=getattr(config, "contact", ""),
                max_requests=30,
                provider_terms_cleared=bool(getattr(config, "provider_terms_cleared", False)),
            )
        elif provider.key == "acousticbrainz":
            if bool(getattr(config, "acousticbrainz_enabled", False)):
                from ..providers.acousticbrainz import AcousticBrainzProvider

                clients["acousticbrainz"] = AcousticBrainzProvider(
                    contact=getattr(config, "contact", ""), max_requests=30
                )
    return clients


_PROVIDER_AUDIT_NAMES = {
    "getsongbpm": "GetSongBPM",
    "sonovault": "SonoVault",
    "audiometa": "AudioMeta",
    "acousticbrainz": "AcousticBrainz",
    "musicbrainz": "MusicBrainz",
}
_COMPLETED_PROVIDER_STATUSES = {"ok", "empty", "no_match", "not_found", "success"}


def _provider_history_completed(state: KeyState, family: str) -> bool:
    """True when general research already completed this provider at this content version."""
    if not state.research_version or state.research_version != state.content_version:
        return False
    try:
        payload = json.loads(state.provider_calls_json or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    audit = payload.get(_PROVIDER_AUDIT_NAMES.get(family, family)) or payload.get(family)
    if not isinstance(audit, dict):
        return False
    status = str(audit.get("status") or "").strip().lower()
    return status in _COMPLETED_PROVIDER_STATUSES or bool(audit.get("lookup_completed"))


def _recording_mbid(
    candidates: Sequence[Candidate],
    content_version: str,
    *,
    local_isrc: str = "",
    local_duration: float = 0.0,
) -> str:
    """Return only an identity-verified MusicBrainz recording ID (never a text-only guess)."""
    for cand in candidates:
        if getattr(cand, "is_stale", False):
            continue
        family = str(getattr(cand, "source_family", "") or getattr(cand, "provider", ""))
        if family.lower() not in ("musicbrainz", "musicbrainz_recording"):
            continue
        verification = str(getattr(cand, "verification", "") or "")
        cand_isrc = str(getattr(cand, "isrc", "") or "").strip()
        isrc_match = bool(local_isrc and cand_isrc and local_isrc.strip().upper() == cand_isrc.upper())
        duration_match = bool(
            local_duration > 0
            and getattr(cand, "duration", None)
            and abs(float(cand.duration) - float(local_duration)) <= 2.0
        )
        if verification not in _STRONG_VERIFICATIONS and not (isrc_match or duration_match):
            continue
        stored_version = str(getattr(cand, "content_version", "") or "")
        if stored_version and content_version and stored_version != content_version:
            continue
        meta = getattr(cand, "source_metadata", {}) or {}
        for field_name in ("mbid", "recording_id", "musicbrainz_recording_id", "recording_mbid"):
            value = str(meta.get(field_name) or "").strip()
            if value:
                return value
    return ""


def research_key_candidates(
    config: Any,
    db: Any,
    *,
    file_ids: Optional[Sequence[str]] = None,
    scope: str = SCOPE_ALL,
    limit: int = 0,
    providers_override: Optional[Dict[str, Any]] = None,
    musicbrainz_override: Optional[Any] = None,
    now_utc: Optional[datetime] = None,
    dry_run: bool = True,
    execute_research: bool = False,
) -> Dict[str, Any]:
    """Query the selected key providers for genuinely unresolved tracks, then re-plan.

    Research is opt-in (``dry_run=False``) and bounded by ``limit``. A provider is contacted only
    when it supplies the missing field and its licence permits persisting the result. Results are
    saved as candidates at the current content version, so a rerun at that version does not repeat
    the lookup; previously stored candidates are preserved.
    """
    # Read the whole in-scope set first. Applying LIMIT here selected the same first file IDs on
    # every run; bounded research must advance through eligible unfinished work instead.
    states = collect_key_states(config, db, scope=scope, file_ids=file_ids, now_utc=now_utc)
    targets = [
        s for s in states if s.status in ("missing", "provisional", "conflict") and not s.manual_locked
    ]
    clients = _provider_registry_for_research(config, providers_override)
    selected = [key for key in clients if key]
    mb_client = musicbrainz_override
    if mb_client is None and "acousticbrainz" in clients and providers_override is None:
        from ..providers.musicbrainz import MusicBrainzProvider

        mb_client = MusicBrainzProvider(
            db=db,
            contact=str(getattr(config, "contact", "") or ""),
            default_delay=float(getattr(config, "musicbrainz_delay_seconds", 1.5) or 1.5),
        )
    attempts: List[Dict[str, Any]] = []
    if dry_run and not execute_research:
        return {
            "version": KEY_RECOVERY_VERSION,
            "dry_run": True,
            "targets": [s.file_id for s in targets[: int(limit)]] if int(limit) > 0 else [s.file_id for s in targets],
            "providers": selected,
            "attempts": [],
            "network_requests": 0,
            "writes": 0,
            "research_only": bool(execute_research),
        }
    if not selected:
        return {
            "version": KEY_RECOVERY_VERSION,
            "dry_run": False,
            "targets": [s.file_id for s in targets[: int(limit)]] if int(limit) > 0 else [s.file_id for s in targets],
            "providers": [],
            "attempts": [],
            "network_requests": 0,
            "writes": 0,
            "blocked_reason": "no_licensed_key_provider_configured",
        }

    prior_work = db.get_key_research_work_for_files([s.file_id for s in targets])

    def _last_attempt(state: KeyState) -> str:
        stamps = [
            str(row.get("updated_utc") or "")
            for (fid, _provider), row in prior_work.items()
            if fid == state.file_id
        ]
        return max(stamps) if stamps else ""

    def _prior_completed(prior: Optional[Dict[str, Any]], state: KeyState) -> bool:
        if not prior:
            return False
        if str(prior.get("status") or "").lower() not in _COMPLETED_PROVIDER_STATUSES:
            return False
        try:
            detail = json.loads(prior.get("detail_json") or "{}")
        except (TypeError, ValueError):
            detail = {}
        return str((detail or {}).get("content_version") or "") == state.content_version

    def _eligible(state: KeyState) -> bool:
        # Every selected provider already completed at this content version (general research or a
        # previous dedicated run): nothing to repeat for this file.
        if selected and all(
            _provider_history_completed(state, name)
            or _prior_completed(prior_work.get((state.file_id, name)), state)
            for name in selected
        ):
            return False
        return True

    targets = [state for state in targets if _eligible(state)]
    # Never-attempted files first, then the least recently attempted. This is stable and ensures a
    # bounded run advances instead of re-selecting the same 25 IDs. Failed/budget-exhausted work is
    # not "completed", so it remains eligible on a later run.
    targets.sort(key=lambda state: (_last_attempt(state), state.file_id))
    if int(limit) > 0:
        targets = targets[: int(limit)]
    # A completed provider attempt at the same content version is never repeated, but a provider
    # that has never attempted this file (a newly integrated source) is still queried exactly once.
    completed_statuses = {"ok", "empty", "not_found", "no_match"}
    run_id = db.start_key_research_run(
        "key_recovery",
        scope=scope,
        selection={"file_ids": [s.file_id for s in targets], "providers": selected},
        now_utc=now_utc,
    )

    def _content_version_of(prior: Optional[Dict[str, Any]]) -> str:
        if not prior:
            return ""
        try:
            return str((json.loads(prior.get("detail_json") or "{}") or {}).get("content_version") or "")
        except (TypeError, ValueError):
            return ""

    for state in targets:
        existing = db.get_candidates(state.file_id)
        merged: List[Candidate] = [c for c in existing if getattr(c, "is_stale", False) is False]
        before_ids = {(c.provider, c.key, c.bpm) for c in merged}
        identity_added = False
        per_track: List[Dict[str, Any]] = []

        def _record(
            provider_name: str,
            status: str,
            *,
            found_candidates: Sequence[Candidate] = (),
            extra: Optional[Dict[str, Any]] = None,
        ) -> None:
            usable_key = next(
                (c for c in found_candidates if canonical_camelot(getattr(c, "key", None))), None
            )
            meta = (getattr(usable_key, "source_metadata", {}) or {}) if usable_key else {}
            db.save_key_research_work(
                run_id,
                state.file_id,
                provider_name,
                status,
                value=canonical_camelot(getattr(usable_key, "key", None)) if usable_key else "",
                confidence=str(meta.get("key_confidence") or ""),
                provenance=str(getattr(usable_key, "provider", "") or "") if usable_key else "",
                detail={"content_version": state.content_version, **(extra or {})},
                now_utc=now_utc,
            )

        for name, client in clients.items():
            prior = prior_work.get((state.file_id, name))
            prior_status = str((prior or {}).get("status") or "").strip().lower()
            if _provider_history_completed(state, name) or (
                prior
                and prior_status in completed_statuses
                and _content_version_of(prior) == state.content_version
            ):
                per_track.append(
                    {
                        "provider": name,
                        "status": "skipped_completed_provider_history",
                        "request_made": False,
                    }
                )
                continue
            if name == "acousticbrainz":
                mbid = _recording_mbid(
                    merged, state.content_version, local_isrc=state.isrc, local_duration=state.duration
                )
                mb_prior = prior_work.get((state.file_id, "musicbrainz"))
                if (
                    not mbid
                    and mb_client is not None
                    and not _prior_completed(mb_prior, state)
                    and state.artist
                    and state.title
                ):
                    try:
                        mb_found, mb_outcome = mb_client.search_detailed(state.artist, state.title)
                    except Exception as exc:
                        per_track.append(
                            {"provider": "musicbrainz", "status": "error", "error": type(exc).__name__}
                        )
                        _record("musicbrainz", "error", extra={"error": type(exc).__name__})
                    else:
                        mb_found = [
                            c
                            for c in mb_found
                            if str(getattr(c, "source_family", "") or "") == "musicbrainz"
                        ]
                        if mb_found:
                            merged.extend(mb_found)
                            identity_added = True
                        mbid = _recording_mbid(
                            mb_found,
                            state.content_version,
                            local_isrc=state.isrc,
                            local_duration=state.duration,
                        )
                        mb_status = (
                            getattr(mb_outcome, "status", "").value
                            if hasattr(getattr(mb_outcome, "status", None), "value")
                            else str(getattr(mb_outcome, "status", ""))
                        )
                        _record(
                            "musicbrainz",
                            str(mb_status or "unknown").lower(),
                            found_candidates=mb_found,
                            extra={
                                "candidates": len(mb_found),
                                "recording_id_found": bool(mbid),
                                "request_made": bool(getattr(mb_outcome, "request_made", False)),
                            },
                        )
                        per_track.append(
                            {
                                "provider": "musicbrainz",
                                "status": mb_status,
                                "candidates": len(mb_found),
                                "recording_id_found": bool(mbid),
                                "request_made": bool(getattr(mb_outcome, "request_made", False)),
                            }
                        )
                if not mbid:
                    per_track.append({"provider": name, "status": "skipped_no_verified_mbid"})
                    _record(
                        name,
                        "skipped_no_verified_mbid",
                        extra={"reason": "no_identity_verified_musicbrainz_recording_id"},
                    )
                    continue
                try:
                    found, outcome = client.lookup_mbid(mbid)
                except Exception as exc:  # transport failure is reported, never guessed
                    per_track.append({"provider": name, "status": "error", "error": type(exc).__name__})
                    _record(name, "error", extra={"error": type(exc).__name__})
                    continue
            else:
                if not state.artist or not state.title:
                    per_track.append({"provider": name, "status": "skipped_missing_identity"})
                    _record(name, "skipped_missing_identity", extra={"reason": "artist_or_title_missing"})
                    continue
                try:
                    found, outcome = client.search_detailed(state.artist, state.title)
                except Exception as exc:
                    per_track.append({"provider": name, "status": "error", "error": type(exc).__name__})
                    _record(name, "error", extra={"error": type(exc).__name__})
                    continue
            usable = [c for c in found if canonical_camelot(getattr(c, "key", None))]
            merged.extend(usable)
            outcome_status = (
                getattr(outcome, "status", "").value
                if hasattr(getattr(outcome, "status", None), "value")
                else str(getattr(outcome, "status", ""))
            )
            normalized_status = str(outcome_status or "").strip().lower() or "unknown"
            _record(
                name,
                normalized_status,
                found_candidates=usable,
                extra={
                    "candidates": len(found),
                    "key_candidates": len(usable),
                    "from_cache": bool(getattr(outcome, "from_cache", False)),
                    "request_made": bool(getattr(outcome, "request_made", False)),
                },
            )
            per_track.append(
                {
                    "provider": name,
                    "status": outcome_status,
                    "candidates": len(found),
                    "key_candidates": len(usable),
                    "from_cache": bool(getattr(outcome, "from_cache", False)),
                    "request_made": bool(getattr(outcome, "request_made", False)),
                }
            )
        added = [
            c
            for c in merged
            if (c.provider, c.key, c.bpm) not in before_ids and canonical_camelot(getattr(c, "key", None))
        ]
        if added or identity_added:
            db.save_candidates(state.file_id, merged)
        attempts.append(
            {
                "file_id": state.file_id,
                "providers": per_track,
                "stored_candidates": len(added),
                "repeated": not bool(added),
            }
        )
    # The post-run plan is the full-library coverage report, not just the bounded research batch.
    plan = plan_key_recovery(config, db, scope=scope, file_ids=file_ids, now_utc=now_utc)
    summary = {
        "targets": len(targets),
        "providers": selected,
        "stored_candidates": sum(1 for attempt in attempts if attempt["stored_candidates"]),
        "repeated_targets": sum(1 for attempt in attempts if attempt["repeated"]),
    }
    db.finish_key_research_run(run_id, status="completed", summary=summary, now_utc=now_utc)
    return {
        "version": KEY_RECOVERY_VERSION,
        "dry_run": False,
        "run_id": run_id,
        "providers": selected,
        "targets": [state.file_id for state in targets],
        "attempts": attempts,
        "network_requests": sum(
            1
            for attempt in attempts
            for p in attempt["providers"]
            if p.get("request_made")
        ),
        "writes": sum(1 for attempt in attempts if attempt["stored_candidates"]),
        "research_only": bool(execute_research),
        "summary": summary,
        "plan": plan,
    }


def _bpm_snapshot(db: Any, file_ids: Sequence[str]) -> Dict[str, str]:
    """BPM state for exact file IDs, used to prove a key-only operation preserved it."""
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return {}
    snapshot: Dict[str, str] = {fid: "" for fid in ids}
    with db._get_connection() as conn:
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                "SELECT file_id, value, level, state FROM field_decisions "
                f"WHERE field_name = 'bpm' AND file_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall():
                snapshot[str(row["file_id"])] = (
                    f"decision:{row['value']}:{row['level']}:{row['state']}"
                )
            for row in conn.execute(
                "SELECT file_id, bpm, raw_bpm, bpm_confidence, analyzer_version FROM acoustic_analyses "
                f"WHERE file_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall():
                fid = str(row["file_id"])
                snapshot[fid] = (
                    snapshot.get(fid, "")
                    + f"|acoustic:{row['bpm']}:{row['raw_bpm']}:{row['bpm_confidence']}:{row['analyzer_version']}"
                )
    return snapshot


def _apply_gate(config: Any) -> bool:
    if bool(getattr(config, "dry_run", True)):
        return False
    if bool(getattr(config, "key_recovery_apply_enabled", False)):
        return True
    try:
        return bool(config.get_bool(KEY_APPLY_ENABLED, False))
    except Exception:
        return False


def apply_key_recovery(
    config: Any,
    db: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Persist supported key decisions after an exact, switch-gated approval."""
    if str(approval_hash or "").strip() != str(plan.get("preview_hash") or ""):
        return {
            "version": KEY_RECOVERY_VERSION,
            "status": "refused",
            "applied": False,
            "reason": "approval hash does not match this plan",
        }
    if journal_path is None:
        return {
            "version": KEY_RECOVERY_VERSION,
            "status": "refused",
            "applied": False,
            "reason": "a journal path is required",
        }
    if not _apply_gate(config):
        return {
            "version": KEY_RECOVERY_VERSION,
            "status": "refused",
            "applied": False,
            "reason": "DRY_RUN must be false and KEY_RECOVERY_APPLY_ENABLED=true",
        }

    states = collect_key_states(
        config,
        db,
        scope=plan.get("scope", SCOPE_ALL),
        file_ids=None,
        now_utc=now_utc,
    )
    by_id = {s.file_id: s for s in states}
    plan_file_ids = [str(item.get("file_id") or "") for item in plan.get("work", []) if item.get("file_id")]
    bpm_before = _bpm_snapshot(db, plan_file_ids)
    now = _utc_iso(now_utc)
    run_id = db.start_key_research_run(
        "apply", scope=plan.get("scope", SCOPE_ALL), selection={"approval_hash": approval_hash}, now_utc=now_utc
    )
    journal_path = Path(journal_path)
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    applied: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for item in plan.get("work", []):
        file_id = str(item.get("file_id") or "")
        item_field = str(item.get("field") or item.get("field_name") or KEY_FIELD).strip().lower()
        if item_field and item_field != KEY_FIELD:
            # A key-only operation never persists any other field, whatever a hand-edited plan says.
            skipped.append({"file_id": file_id, "reason": f"not_a_key_field:{item_field}"})
            continue
        state = by_id.get(file_id)
        if state is None:
            skipped.append({"file_id": file_id, "reason": "no longer in scope"})
            continue
        if state.manual_locked or state.status == "locked":
            skipped.append({"file_id": file_id, "reason": "manual lock preserved"})
            continue
        if item.get("status") == "conflict" or state.status == "conflict" or state.conflicts:
            held.append({"file_id": file_id, "reason": "conflicting evidence needs review"})
            db.save_key_research_work(
                run_id,
                file_id,
                "engine",
                "held_conflict",
                value=state.current_key,
                confidence=state.confidence,
                provenance=state.provenance,
                detail={"conflicts": state.conflicts},
                now_utc=now_utc,
            )
            continue
        key = canonical_camelot(state.current_key)
        if not key or state.status not in ("verified", "provisional"):
            held.append({"file_id": file_id, "reason": "no acceptable key evidence"})
            continue
        level = "HIGH" if state.status == "verified" else "MEDIUM"
        decision_state = "HIGH_LOCKED" if level == "HIGH" else "MEDIUM_PROVISIONAL"
        with db._get_connection() as conn:
            existing = conn.execute(
                "SELECT state, value FROM field_decisions WHERE file_id = ? AND field_name = 'key'",
                (file_id,),
            ).fetchone()
            if existing and str(existing["state"] or "").upper() == "USER_LOCKED":
                skipped.append({"file_id": file_id, "reason": "existing user-locked decision preserved"})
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
                    f"key_recovery:{state.provenance}"[:300],
                    now,
                ),
            )
        record = {
            "file_id": file_id,
            "key": key,
            "level": level,
            "status": state.status,
            "provenance": state.provenance,
            "evidence_class": str(state.provenance_detail.get("evidence_class") or ""),
            "evidence_families": [
                str(state.provenance_detail.get("family") or "").split("+")[0]
            ]
            if state.provenance_detail.get("family")
            else [],
            "verification": str(state.provenance_detail.get("verification") or ""),
            "recording_verified": bool(state.provenance_detail.get("recording_verified")),
            "decision_reason": f"key_recovery:{state.provenance}"[:300],
        }
        applied.append(record)
        db.save_key_research_work(
            run_id,
            file_id,
            "engine",
            "applied",
            value=key,
            confidence=level,
            provenance=state.provenance,
            detail={"decision_state": decision_state},
            now_utc=now_utc,
        )
        with journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "apply_key_decision", "utc": now, **record}, sort_keys=True) + "\n")

    bpm_after = _bpm_snapshot(db, plan_file_ids)
    bpm_changed = [fid for fid in plan_file_ids if bpm_before.get(fid) != bpm_after.get(fid)]
    summary = {
        "version": KEY_RECOVERY_VERSION,
        "status": "completed" if not held else "partial",
        "applied": len(applied),
        "held": len(held),
        "skipped": len(skipped),
        "approval_hash": approval_hash,
        "journal": str(journal_path),
        "routing_blocker": False,
        "bpm_values_preserved": len([fid for fid in plan_file_ids if fid not in bpm_changed]),
        "bpm_values_written": 0,
        "bpm_values_changed": bpm_changed,
    }
    db.finish_key_research_run(run_id, status=summary["status"], summary=summary, now_utc=now_utc)
    with journal_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "apply_key_summary", "utc": now, **summary}, sort_keys=True) + "\n")
    return {
        "version": KEY_RECOVERY_VERSION,
        **summary,
        "applied_items": applied,
        "held_items": held,
        "skipped_items": skipped,
    }


def set_key_override(
    db: Any,
    file_id: str,
    key: str,
    *,
    note: str = "",
    actor: str = "user",
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Persist an explicit manual key override and lock it against later runs."""
    canonical = canonical_camelot(key)
    if not canonical:
        raise ValueError(f"'{key}' is not a valid key; use one of the 24 Camelot values")
    now = _utc_iso(now_utc)
    lock = db.set_manual_field_lock(
        file_id, KEY_FIELD, canonical, source="manual_override", note=note, actor=actor, now_utc=now_utc
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, 'key', ?, 'USER', 'USER_LOCKED', ?, ?) "
            "ON CONFLICT(file_id, field_name) DO UPDATE SET "
            "value=excluded.value, level=excluded.level, state=excluded.state, "
            "reason=excluded.reason, updated_utc=excluded.updated_utc",
            (str(file_id), canonical, f"manual_key_override:{note or 'user'}"[:300], now),
        )
    return {
        "file_id": str(file_id),
        "key": canonical,
        "musical_key": camelot_to_musical(canonical),
        "locked": True,
        "lock": lock,
        "routing_blocker": False,
    }


def clear_key_override(db: Any, file_id: str) -> Dict[str, Any]:
    """Remove a manual key lock without touching research or acoustic evidence."""
    removed = db.clear_manual_field_lock(file_id, KEY_FIELD)
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT state FROM field_decisions WHERE file_id = ? AND field_name = 'key'", (str(file_id),)
        ).fetchone()
        if row and str(row["state"] or "").upper() == "USER_LOCKED":
            conn.execute(
                "DELETE FROM field_decisions WHERE file_id = ? AND field_name = 'key'", (str(file_id),)
            )
    return {"file_id": str(file_id), "cleared": bool(removed), "research_preserved": True}


def key_override_report(db: Any) -> Dict[str, Any]:
    """List every manual key lock with its provenance, for previews and Sheet sync."""
    locks = db.get_manual_field_locks(field_name=KEY_FIELD)
    items = []
    for file_id, fields in sorted(locks.items()):
        row = fields.get(KEY_FIELD) or {}
        value = canonical_camelot(row.get("value"))
        if not value:
            continue
        items.append(
            {
                "file_id": file_id,
                "key": value,
                "musical_key": camelot_to_musical(value),
                "source": row.get("source", "manual"),
                "note": row.get("note", ""),
                "updated_utc": row.get("updated_utc", ""),
            }
        )
    return {"count": len(items), "items": items, "camelot_values": CAMELOT_DROPDOWN_VALUES}
