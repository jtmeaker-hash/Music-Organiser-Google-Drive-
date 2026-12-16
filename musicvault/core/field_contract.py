"""One shared field eligibility contract for completion, tempo audit, key audit and Sheet writes.

Production finding (v2.2.3): a whole-library Sheet preview proposed 712 BPM writes, six of which
contradicted the completion dashboard's decision state, and 706 of which repeated a value the database
had already resolved. The write planner only looked at the *sheet row* (locks, existing cells), so a
durable database decision and a recorded conflict were invisible to it.

This module is the single read-only gate every writer and every report uses:

* :func:`load_field_authority` reads, in bulk and without a write, the durable decisions
  (``field_decisions``), manual locks (``manual_field_locks``), unresolved conflicts
  (``metadata_conflicts``) and the stored acoustic analysis for exact file IDs.
* :func:`evaluate_change` returns ``write`` or ``hold`` with one canonical code, and classifies an
  allowed write as ``existing_transferred``, ``newly_resolved``, ``confidence_upgrade`` or
  ``correction``.

Rules (all conservative -- a hold never writes and never destroys an existing value):

1. A manual lock or a stronger durable decision with a different value holds the change.
2. Any durable decision with a different non-empty value holds the change for review (this is the
   six-conflict case: a previously resolved BPM decides the field, not new evidence).
3. An unresolved ``metadata_conflicts`` row for the field holds the change.
4. A MEDIUM-confidence ``local_acoustic`` BPM/key may not bypass an unresolved recording identity,
   and a MEDIUM acoustic BPM may not bypass an unresolved tempo conflict (a tempo-audit action other
   than ``keep``, or a recommendation that differs from the proposed integer).
5. Integer BPM is preserved: comparisons and outputs are integers.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .acoustic_retirement import (
    HOLD_ACOUSTIC_MIXED,
    HOLD_ACOUSTIC_RETIRED,
    HOLD_UNKNOWN_PROVENANCE,
    KNOWN_INDEPENDENT_FAMILIES,
    META_FAMILIES,
    classify_durable_decision,
    classify_provenance,
    is_acoustic_evidence_token,
    provenance_hold,
)
from .genre import canonical_subgenre
from .rules import (
    canonical_genre,
    format_display_bpm,
    is_genre_placeholder,
    is_subgenre_placeholder,
    is_valid_bpm,
    normalize_key_to_camelot,
)

FIELD_CONTRACT_VERSION = "v2.2.4_field_contract"

OUTCOME_WRITE = "write"
OUTCOME_HOLD = "hold"

# Hold codes. These are the operator-facing reasons; each one is also counted per field.
HOLD_MANUAL_LOCK = "manual_lock"
HOLD_DURABLE_CONFLICT = "durable_conflict"
HOLD_METADATA_CONFLICT = "unresolved_metadata_conflict"
HOLD_RECORDING_IDENTITY = "unresolved_recording_identity"
HOLD_TEMPO_CONFLICT = "tempo_conflict"
HOLD_STALE_ACOUSTIC = "stale_acoustic_evidence"
HOLD_KEY_RECOVERY_CONFLICT = "key_recovery_conflict"
# v2.2.4: a failed authority lookup is never read as "no locks, no conflicts". The write stops
# with this explicit reason until the lookup succeeds.
HOLD_AUTHORITY_LOOKUP_FAILED = "authority_lookup_failed"
HOLD_PROVENANCE_EMPTY = "empty_structured_provenance"
HOLD_ACOUSTIC_RETIRED = HOLD_ACOUSTIC_RETIRED
HOLD_ACOUSTIC_MIXED = HOLD_ACOUSTIC_MIXED
HOLD_UNKNOWN_PROVENANCE = HOLD_UNKNOWN_PROVENANCE

HOLD_CODES = (
    HOLD_MANUAL_LOCK,
    HOLD_DURABLE_CONFLICT,
    HOLD_METADATA_CONFLICT,
    HOLD_RECORDING_IDENTITY,
    HOLD_TEMPO_CONFLICT,
    HOLD_STALE_ACOUSTIC,
    HOLD_KEY_RECOVERY_CONFLICT,
    HOLD_AUTHORITY_LOOKUP_FAILED,
    HOLD_PROVENANCE_EMPTY,
    HOLD_ACOUSTIC_RETIRED,
    HOLD_ACOUSTIC_MIXED,
    HOLD_UNKNOWN_PROVENANCE,
)

# Provenance classes. A write must state which class of evidence produced it; an acoustic reading and
# a catalogue value are different claims and are never merged into one anonymous "evidence" label.
PROVENANCE_ACOUSTIC = "acoustic"
PROVENANCE_CATALOGUE = "catalogue"
PROVENANCE_EMBEDDED = "embedded"
PROVENANCE_ARTIST_RULE = "artist_rule"
PROVENANCE_NONE = "none"
PROVENANCE_MIXED = "mixed"
PROVENANCE_UNKNOWN = "unknown"

_ACOUSTIC_FAMILIES = frozenset({"local_acoustic"})
_EMBEDDED_FAMILIES = frozenset({"embedded", "embedded_tag", "local_tag"})
_ARTIST_RULE_FAMILIES = frozenset({"artist_rule", "user", "manual"})
_CATALOGUE_FAMILIES = frozenset(
    {
        "musicbrainz",
        "discogs",
        "audiometa",
        "sonovault",
        "getsongbpm",
        "acousticbrainz",
        "hdrr",
        "hdrr_corroborated",
        "beatport",
        "deezer",
        "spotify",
        "lastfm",
        "itunes",
        "wikidata",
    }
)

# v2.2.4 recovery classes. Every cached-evidence proposal lands in exactly one class, so a safe
# transfer can proceed without approving a questionable correction.
RECOVERY_READY_EXISTING = "existing_ready"
RECOVERY_NEWLY_RESOLVED = "newly_resolved"
RECOVERY_UPGRADE = "confidence_upgrade"
RECOVERY_CORRECTION = "value_correction"
RECOVERY_ALREADY_PERSISTED = "already_persisted"
RECOVERY_CONFLICT_REVIEW = "conflict_review"
RECOVERY_PROVIDER_RESTRICTED = "provider_restricted"

RECOVERY_CLASSES = (
    RECOVERY_READY_EXISTING,
    RECOVERY_NEWLY_RESOLVED,
    RECOVERY_UPGRADE,
    RECOVERY_CORRECTION,
    RECOVERY_ALREADY_PERSISTED,
    RECOVERY_CONFLICT_REVIEW,
    RECOVERY_PROVIDER_RESTRICTED,
)

# Classes that may be approved on their own without a review of any other class. A value correction
# is deliberately absent: it changes a stored value and needs its own decision.
SAFE_RECOVERY_CLASSES = (
    RECOVERY_READY_EXISTING,
    RECOVERY_NEWLY_RESOLVED,
    RECOVERY_UPGRADE,
)
REVIEW_RECOVERY_CLASSES = (
    RECOVERY_CORRECTION,
    RECOVERY_CONFLICT_REVIEW,
    RECOVERY_PROVIDER_RESTRICTED,
    RECOVERY_ALREADY_PERSISTED,
)

# Write categories reported separately, so "metadata recovered" is never one anonymous total.
CATEGORY_EXISTING_TRANSFERRED = "existing_transferred"
CATEGORY_NEWLY_RESOLVED = "newly_resolved"
CATEGORY_CONFIDENCE_UPGRADE = "confidence_upgrade"
CATEGORY_CORRECTION = "correction"

CATEGORIES = (
    CATEGORY_EXISTING_TRANSFERRED,
    CATEGORY_NEWLY_RESOLVED,
    CATEGORY_CONFIDENCE_UPGRADE,
    CATEGORY_CORRECTION,
)

# Durable states that own a field outright. A different proposed value never overwrites them.
MANUAL_STATES = frozenset({"USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"})
RESOLVED_STATES = frozenset({"HIGH_LOCKED", "ACCEPTED", "RECOVERED", "MEDIUM_PROVISIONAL", "PROVISIONAL"})
_UNRESOLVED_STATES = frozenset({"", "REVIEW", "REVIEW_HOLD", "CONFLICT", "CONFLICT_REVIEW", "EXISTING_CONFLICT_REVIEW"})

_LEVEL_RANK = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}


def _chunks(items: Sequence[str], size: int = 400) -> Iterable[List[str]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def _norm_value(field: str, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if field == "bpm":
        try:
            return str(int(round(float(text))))
        except (TypeError, ValueError):
            return text
    if field == "key":
        return normalize_key_to_camelot(text) or text.upper()
    if field == "genre":
        return canonical_genre(text) or text
    if field == "subgenre":
        # v2.2.7 (F-03): normalise subgenres strictly with canonical_subgenre, NEVER canonical_genre!
        # Mapping subgenres to their parent genre collapsed Euphoric == Rawstyle and bypassed manual locks.
        return canonical_subgenre(text) or " ".join(text.split()).casefold()
    return text


def values_agree(field: str, left: Any, right: Any) -> bool:
    """Field-aware equality: integer BPM, Camelot key, canonical genre text."""
    a = _norm_value(field, left)
    b = _norm_value(field, right)
    return bool(a) and a == b


def is_placeholder(field: str, value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    if field == "genre":
        return is_genre_placeholder(text)
    if field == "subgenre":
        return is_subgenre_placeholder(text)
    return False


def _family_set(provenance: Iterable[Any]) -> set:
    return {str(item or "").strip().lower() for item in provenance or [] if str(item or "").strip()}


def provenance_classes(provenance: Iterable[Any]) -> List[str]:
    """Every evidence class present in a provenance list, sorted and de-duplicated.

    Acoustic evidence (including old analyzer versions and AcousticBrainz) is classified as
    ``acoustic`` and retired. Persistence-only labels (``durable_decision``) never make a value
    independent. An unrecognised token is classified as ``unknown`` instead of being silently
    assumed catalogue evidence.
    """
    families = _family_set(provenance)
    if not families:
        return []
    # ``durable_decision`` marks persistence provenance, not an independent catalogue provider;
    # when paired with ``local_acoustic`` (e.g. a durable acoustic transfer), keep the true class.
    non_meta = families - META_FAMILIES
    active = non_meta if non_meta else families
    out = set()
    for family in active:
        if is_acoustic_evidence_token(family) or family in _ACOUSTIC_FAMILIES:
            out.add(PROVENANCE_ACOUSTIC)
        elif family in META_FAMILIES:
            out.add(PROVENANCE_UNKNOWN)
        elif family in _EMBEDDED_FAMILIES:
            out.add(PROVENANCE_EMBEDDED)
        elif family in _ARTIST_RULE_FAMILIES:
            out.add(PROVENANCE_ARTIST_RULE)
        elif family in _CATALOGUE_FAMILIES or family in KNOWN_INDEPENDENT_FAMILIES:
            out.add(PROVENANCE_CATALOGUE)
        else:
            out.add(PROVENANCE_UNKNOWN)
    return sorted(out)


def provenance_class(provenance: Iterable[Any]) -> str:
    """One dominant class for a provenance list (``mixed`` when classes disagree)."""
    classes = provenance_classes(provenance)
    if not classes:
        return PROVENANCE_NONE
    if len(classes) > 1:
        return PROVENANCE_MIXED
    return classes[0]


def is_acoustic_only(provenance: Iterable[Any]) -> bool:
    """True when the only evidence behind a value is acoustic (all acoustic is retired)."""
    classes = provenance_classes(provenance)
    return classes == [PROVENANCE_ACOUSTIC]


def classify_recovery(
    field: str,
    *,
    evidence_value: Any,
    resolved_value: Any = "",
    sheet_value: Any = "",
    decision: Optional[Mapping[str, Any]] = None,
    level: str = "",
    conflicts: Sequence[Mapping[str, Any]] = (),
    provider_allowed: bool = True,
    identity_known: bool = True,
) -> Dict[str, Any]:
    """Place one cached-evidence proposal in exactly one recovery class.

    ``resolved_value`` is the value the resolver already holds for this file (a track column or a
    durable decision), ``sheet_value`` is what the Sheet cell shows now. A value that repeats an
    already resolved or already persisted value is never reported as a new discovery.
    """
    field = str(field or "").strip().lower()
    proposed = str(evidence_value or "").strip()
    resolved = str(resolved_value or "").strip()
    sheet = str(sheet_value or "").strip()
    proposed_level = str(level or "").upper()
    prior_decision = dict(decision or {})
    decision_value = str(prior_decision.get("value") or "").strip()
    decision_level = str(prior_decision.get("level") or "").upper()

    def record(name: str, detail: str) -> Dict[str, Any]:
        return {
            "field": field,
            "recovery_class": name,
            "safe_to_approve": name in SAFE_RECOVERY_CLASSES,
            "detail": detail,
            "proposed": proposed,
            "resolved_value": resolved,
            "sheet_value": sheet,
            "already_persisted": name == RECOVERY_ALREADY_PERSISTED,
        }

    if not proposed:
        return record(RECOVERY_CONFLICT_REVIEW, "no proposed value")
    if conflicts:
        return record(RECOVERY_CONFLICT_REVIEW, "unresolved stored conflict for this field")
    if not provider_allowed:
        return record(RECOVERY_PROVIDER_RESTRICTED, "provider retention terms do not allow this field")
    prior = resolved or decision_value
    if prior and values_agree(field, prior, proposed):
        if sheet and values_agree(field, sheet, proposed):
            return record(RECOVERY_ALREADY_PERSISTED, "the value is already in the resolution and the Sheet")
        if sheet and not values_agree(field, sheet, proposed):
            return record(
                RECOVERY_CONFLICT_REVIEW,
                f"the Sheet holds '{sheet}' and the resolved value is '{prior}'",
            )
        if proposed_level and decision_level and _LEVEL_RANK.get(proposed_level, 0) > _LEVEL_RANK.get(
            decision_level, 0
        ):
            return record(
                RECOVERY_UPGRADE,
                f"the same value now has {proposed_level} evidence instead of {decision_level}",
            )
        return record(RECOVERY_READY_EXISTING, "the resolved value is ready for persistence")
    if prior and not values_agree(field, prior, proposed):
        return record(
            RECOVERY_CORRECTION,
            f"the proposal '{proposed}' differs from the resolved value '{prior}' and needs review",
        )
    if sheet and values_agree(field, sheet, proposed):
        return record(RECOVERY_ALREADY_PERSISTED, "the value is already in the Sheet")
    if sheet and not values_agree(field, sheet, proposed):
        return record(
            RECOVERY_CONFLICT_REVIEW,
            f"the Sheet already holds a different value '{sheet}'",
        )
    if not identity_known:
        return record(RECOVERY_CONFLICT_REVIEW, "the recording identity is unresolved")
    return record(RECOVERY_NEWLY_RESOLVED, "new evidence, no stored value for this field")


def summarize_recovery(records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Count recovery classes, and state how many are safe to approve on their own."""
    counts = {name: 0 for name in RECOVERY_CLASSES}
    for item in records:
        name = str(item.get("recovery_class") or "")
        if name in counts:
            counts[name] += 1
    return {
        "version": FIELD_CONTRACT_VERSION,
        "classes": counts,
        "safe_total": sum(counts[name] for name in SAFE_RECOVERY_CLASSES),
        "review_total": sum(counts[name] for name in REVIEW_RECOVERY_CLASSES),
        "total": sum(counts.values()),
    }


def load_field_authority(
    db: Any, file_ids: Sequence[str], *, include_acoustic: bool = True
) -> Dict[str, Any]:
    """Bulk, read-only load of durable authority for exact file IDs.

    Returns ``{"decisions", "locks", "conflicts", "acoustic", "version"}`` keyed by file ID. Every
    lookup is chunked and every failure degrades to "no authority", never to a write.
    """
    ids = sorted({str(fid) for fid in file_ids if str(fid).strip()})
    decisions: Dict[str, Dict[str, Dict[str, Any]]] = {}
    locks: Dict[str, Dict[str, Dict[str, Any]]] = {}
    conflicts: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    acoustic: Dict[str, Dict[str, Any]] = {}
    # v2.2.4: a lookup that failed is not an absence of authority. Each table reports its own state so
    # a consumer can fail closed on that table instead of silently writing through a failed read.
    errors: List[Dict[str, str]] = []
    tables: Dict[str, str] = {
        "field_decisions": "not_queried",
        "manual_field_locks": "not_queried",
        "metadata_conflicts": "not_queried",
        "acoustic_analyses": "not_queried" if include_acoustic else "not_requested",
    }
    if not ids:
        return {
            "version": FIELD_CONTRACT_VERSION,
            "decisions": decisions,
            "locks": locks,
            "conflicts": conflicts,
            "acoustic": acoustic,
            "errors": errors,
            "tables": tables,
            "complete": True,
        }

    with db._get_connection() as conn:
        for chunk in _chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            try:
                for row in conn.execute(
                    "SELECT file_id, field_name, value, level, state, reason "
                    f"FROM field_decisions WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    decision_entry = {
                        "value": str(row["value"] or ""),
                        "level": str(row["level"] or "").upper(),
                        "state": str(row["state"] or "").upper(),
                        "reason": str(row["reason"] or ""),
                    }
                    decision_entry["acoustic_retirement"] = classify_durable_decision(decision_entry)["status"]
                    decisions.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = decision_entry
                tables["field_decisions"] = "ok"
            except Exception as exc:  # noqa: BLE001 - recorded, never ignored
                tables["field_decisions"] = "failed"
                errors.append({"table": "field_decisions", "error": f"{type(exc).__name__}: {exc}"})
            try:
                for row in conn.execute(
                    "SELECT file_id, field_name, value, source, note "
                    f"FROM manual_field_locks WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    locks.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = {
                        "value": str(row["value"] or ""),
                        "source": str(row["source"] or ""),
                        "note": str(row["note"] or ""),
                    }
                tables["manual_field_locks"] = "ok"
            except Exception as exc:  # noqa: BLE001
                tables["manual_field_locks"] = "failed"
                errors.append({"table": "manual_field_locks", "error": f"{type(exc).__name__}: {exc}"})
            try:
                for row in conn.execute(
                    "SELECT file_id, field_name, existing_value, incoming_value, "
                    "existing_source, incoming_source, resolved "
                    f"FROM metadata_conflicts WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    if int(row["resolved"] or 0):
                        continue
                    conflicts.setdefault(str(row["file_id"]), {}).setdefault(
                        str(row["field_name"]), []
                    ).append(
                        {
                            "existing": str(row["existing_value"] or ""),
                            "incoming": str(row["incoming_value"] or ""),
                            "existing_source": str(row["existing_source"] or ""),
                            "incoming_source": str(row["incoming_source"] or ""),
                        }
                    )
                tables["metadata_conflicts"] = "ok"
            except Exception as exc:  # noqa: BLE001
                tables["metadata_conflicts"] = "failed"
                errors.append({"table": "metadata_conflicts", "error": f"{type(exc).__name__}: {exc}"})
            if include_acoustic:
                try:
                    for row in conn.execute(
                        "SELECT file_id, status, bpm, raw_bpm, bpm_confidence, bpm_prominence, "
                        "bpm_window_spread, bpm_disagreement, embedded_bpm_ref, analyzer_version, "
                        "key, key_confidence, content_version "
                        f"FROM acoustic_analyses WHERE file_id IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall():
                        acoustic[str(row["file_id"])] = {
                            "acoustic_retired": True,
                            "acoustic_eligible": False,
                            "status": str(row["status"] or ""),
                            "bpm": row["bpm"],
                            "raw_bpm": row["raw_bpm"],
                            "confidence": str(row["bpm_confidence"] or "").upper(),
                            "prominence": row["bpm_prominence"],
                            "window_spread": row["bpm_window_spread"],
                            "disagreement": row["bpm_disagreement"],
                            "embedded_bpm": row["embedded_bpm_ref"],
                            "analyzer_version": str(row["analyzer_version"] or ""),
                            "key": str(row["key"] or ""),
                            "key_confidence": str(row["key_confidence"] or "").upper(),
                            "content_version": str(row["content_version"] or ""),
                        }
                    tables["acoustic_analyses"] = "ok"
                except Exception as exc:  # noqa: BLE001
                    tables["acoustic_analyses"] = "failed"
                    errors.append(
                        {"table": "acoustic_analyses", "error": f"{type(exc).__name__}: {exc}"}
                    )

    return {
        "version": FIELD_CONTRACT_VERSION,
        "decisions": decisions,
        "locks": locks,
        "conflicts": conflicts,
        "acoustic": acoustic,
        "errors": errors,
        "tables": tables,
        "complete": not errors,
    }


def _category(
    field: str,
    after: str,
    before: str,
    level: str,
    decision: Optional[Mapping[str, Any]],
    resolved_value: Any = "",
) -> str:
    prior_value = str((decision or {}).get("value") or "")
    resolved = str(resolved_value or "").strip()
    # A value the resolver already holds is a transfer of existing metadata, not a discovery, even
    # when no durable decision row was written for it yet.
    if not prior_value and resolved and values_agree(field, resolved, after):
        return CATEGORY_EXISTING_TRANSFERRED
    if prior_value and values_agree(field, prior_value, after):
        prior_level = str((decision or {}).get("level") or "").upper()
        if _LEVEL_RANK.get(level.upper(), 0) > _LEVEL_RANK.get(prior_level, 0):
            return CATEGORY_CONFIDENCE_UPGRADE
        return CATEGORY_EXISTING_TRANSFERRED
    if not prior_value and not (resolved and values_agree(field, resolved, after)) and before and is_placeholder(field, before):
        return CATEGORY_CORRECTION
    if resolved and not values_agree(field, resolved, after):
        return CATEGORY_CORRECTION
    return CATEGORY_NEWLY_RESOLVED


def _tempo_conflict(
    after: str,
    proposal: Mapping[str, Any],
    acoustic_row: Optional[Mapping[str, Any]],
    candidate_bpms: Optional[Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """Audit a MEDIUM acoustic BPM against the same rules the tempo audit uses."""
    from .tempo_audit import recommend_integer_bpm

    evidence = {
        "genre": proposal.get("genre"),
        "subgenre": proposal.get("subgenre"),
        "primary_family": "local_acoustic",
        "confidence": (acoustic_row or {}).get("confidence")
        or str(proposal.get("bpm_confidence") or ""),
        "prominence": (acoustic_row or {}).get("prominence"),
        "window_spread": (acoustic_row or {}).get("window_spread"),
        "raw_bpm": (acoustic_row or {}).get("raw_bpm"),
        "embedded_bpm": (acoustic_row or {}).get("embedded_bpm")
        or proposal.get("embedded_bpm"),
        "candidate_values": list(candidate_bpms or []),
    }
    measurement = (acoustic_row or {}).get("bpm")
    if measurement is None:
        try:
            measurement = float(after)
        except (TypeError, ValueError):
            measurement = None
    recommendation = recommend_integer_bpm(measurement, evidence=evidence)
    recommended = recommendation.get("bpm")
    action = str(recommendation.get("action") or "")
    proposed_int = int(round(float(after))) if is_valid_bpm(after) else None
    if action != "keep" or (recommended is not None and proposed_int is not None and int(recommended) != proposed_int):
        return {
            "conflict": True,
            "action": action,
            "recommended_bpm": recommended,
            "explanation": str(recommendation.get("explanation") or ""),
        }
    # An independent catalogue BPM that disagrees with the acoustic reading is an unresolved tempo
    # conflict, even when the acoustic measurement itself is internally consistent. Agreement within
    # 1 BPM (or a 2x/0.5x relation the audit would explain) is not a conflict; a bare disagreement is.
    if proposed_int is not None:
        independent = [
            (str(item.get("family") or "catalogue"), float(item.get("bpm")))
            for item in (candidate_bpms or [])
            if item.get("bpm") is not None and str(item.get("family") or "") != "local_acoustic"
        ]
        if independent:
            agrees = [
                (family, value)
                for family, value in independent
                if abs(int(round(value)) - proposed_int) <= 1
            ]
            explains = [
                (family, value)
                for family, value in independent
                if abs(value * 2.0 - proposed_int) <= 1.5
                or abs(value / 2.0 - proposed_int) <= 1.5
            ]
            if not agrees and not explains:
                sample = ", ".join(f"{family} {value:g}" for family, value in independent[:3])
                return {
                    "conflict": True,
                    "action": "source_disagreement",
                    "recommended_bpm": None,
                    "explanation": f"independent BPM evidence disagrees ({sample})",
                }
    return {"conflict": False, "action": action, "recommended_bpm": recommended, "explanation": ""}


def evaluate_stored_candidate_conflicts(
    track: Any,
    stored_candidates: Sequence[Any],
    *,
    artist_rules: Optional[Iterable[Any]] = None,
    hdrr_policy: Optional[Mapping[str, Any]] = None,
    sheet_genre: str = "",
    sheet_subgenre: str = "",
    key_recovery_state: Optional[Any] = None,
) -> Dict[str, Dict[str, Any]]:
    """Detect material unresolved conflicts across ALL non-stale stored evidence and key recovery.

    Policy-disabled or licensing-restricted providers (such as SonoVault) must NEVER be promoted
    or written to Google Sheets. However, stripping them *before* conflict detection blinds the
    Sheet planner to genuine recording-supported contradictions (e.g., 175 BPM DnB catalogue vs
    117 BPM acoustic, or 100 BPM Pop catalogue vs 200 BPM acoustic). This read-only check inspects
    all non-stale, content-version-matching stored candidates strictly to *veto/hold* contradictory
    writes — never to promote or persist a restricted provider's value.

    Likewise, a dedicated key-recovery ``conflict`` (such as relative major/minor disagreement
    between standalone acoustic DSP and an independent catalogue record) holds ``key`` even when a
    stale provisional ``field_decisions`` row exists. Authoritative manual locks still win in
    :func:`evaluate_change`.
    """
    from dataclasses import replace

    from ..providers.base import canonical_provider_family
    from .acoustic_evidence import candidate_field_compatibility
    from .rules import build_track_proposal, cluster_bpm_candidates

    track_meta = getattr(track, "metadata", None)
    track_ver = str(getattr(track_meta, "version", "") or "").strip()
    fid = str(getattr(track, "file_id", "") or "")

    current_cands: List[Any] = []
    for cand in stored_candidates or ():
        if bool(getattr(cand, "is_stale", False)):
            continue
        cver = str(getattr(cand, "content_version", "") or "").strip()
        if cver and track_ver and cver != track_ver:
            continue
        fam = canonical_provider_family(getattr(cand, "source_family", "") or getattr(cand, "provider", ""))
        if fam == "local_acoustic":
            meta = getattr(cand, "source_metadata", None) or {}
            compat = candidate_field_compatibility(meta)
            if compat["bpm"] and compat["key"]:
                current_cands.append(cand)
            elif compat["bpm"] and getattr(cand, "bpm", None) is not None:
                scoped_meta = dict(meta)
                scoped_meta["key_confidence"] = ""
                current_cands.append(replace(cand, key=None, source_metadata=scoped_meta))
            continue
        current_cands.append(cand)

    holds: Dict[str, Dict[str, Any]] = {}
    if track_meta is not None and current_cands:
        full_prop = build_track_proposal(
            track_meta,
            current_cands,
            artist_rules=list(artist_rules) if artist_rules is not None else None,
            file_id=fid,
            hdrr_policy=dict(hdrr_policy) if hdrr_policy is not None else None,
        )
        eff_genre = canonical_genre(str(full_prop.get("genre") or "")) or canonical_genre(str(sheet_genre or ""))
        eff_sub = canonical_subgenre(str(full_prop.get("subgenre") or "")) or canonical_subgenre(str(sheet_subgenre or ""))
        bpm_info = cluster_bpm_candidates(
            current_cands,
            meta=track_meta,
            parent_genre=eff_genre,
            subgenre=eff_sub,
            query_meta=full_prop.get("_query_meta"),
        )
        if bpm_info.get("status") == "conflict":
            meas = [
                f"{m.get('family')}:{m.get('raw_bpm')}"
                for m in (bpm_info.get("raw_measurements") or [])
            ]
            detail = "contradictory recording-supported BPM candidates across stored evidence"
            if meas:
                detail = f"{detail} ({', '.join(meas[:6])})"
            holds["bpm"] = {
                "code": HOLD_TEMPO_CONFLICT,
                "reason": detail,
                "measurements": list(bpm_info.get("raw_measurements") or []),
            }
        elif bpm_info.get("status") == "resolved" and bpm_info.get("display_int") is not None:
            holds["_bpm_full_resolved"] = {
                "value": int(bpm_info["display_int"]),
                "measurements": list(bpm_info.get("raw_measurements") or []),
            }

        if str(full_prop.get("key") or "").upper() == "CONFLICT":
            holds["key"] = {
                "code": HOLD_KEY_RECOVERY_CONFLICT,
                "reason": str(full_prop.get("key_confidence") or "contradictory recording-supported key candidates"),
            }

    if key_recovery_state is not None:
        kr_status = str(getattr(key_recovery_state, "status", "") or "").strip().lower()
        if kr_status == "conflict":
            kr_conflicts = list(getattr(key_recovery_state, "conflicts", None) or [])
            kr_reasons = list(getattr(key_recovery_state, "reasons", None) or [])
            detail_parts: List[str] = []
            for item in kr_conflicts[:2]:
                kind = str(item.get("kind") or "conflict")
                chosen = str(item.get("chosen") or "")
                competing = item.get("keys") or ([item.get("acoustic")] if item.get("acoustic") else [])
                rel = str(item.get("relation") or "")
                part = f"{kind}: {chosen} vs {','.join(str(k) for k in competing if k)}"
                if rel:
                    part = f"{part} ({rel})"
                detail_parts.append(part)
            reason = (
                "dedicated key recovery conflict (" + "; ".join(detail_parts) + ")"
                if detail_parts
                else (kr_reasons[0] if kr_reasons else "dedicated key recovery reports unresolved conflict")
            )
            holds["key"] = {
                "code": HOLD_KEY_RECOVERY_CONFLICT,
                "reason": reason,
                "key_recovery_status": kr_status,
                "conflicts": kr_conflicts,
            }
    return holds


def evaluate_change(
    field: str,
    *,
    before: Any,
    after: Any,
    level: str,
    provenance: Sequence[str],
    proposal: Mapping[str, Any],
    decision: Optional[Mapping[str, Any]] = None,
    lock: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Sequence[Mapping[str, Any]]] = None,
    acoustic_row: Optional[Mapping[str, Any]] = None,
    candidate_bpms: Optional[Sequence[Mapping[str, Any]]] = None,
    identity_known: bool = True,
    resolved_value: Any = "",
    provider_allowed: bool = True,
    authority_lookup_failed: bool = False,
    stored_conflict: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Decide one proposed field write against the shared contract.

    ``identity_known`` is true when the file itself carries an embedded artist and title (or another
    verified identity). A MEDIUM acoustic value on a file with no identity at all is held, because no
    recording decision can be reconciled against it.

    ``authority_lookup_failed`` makes the decision fail closed: a lookup that did not complete can
    never be read as "no locks and no conflicts". ``resolved_value`` is the value the resolver already
    holds, so a transfer of existing metadata is not counted as a new discovery.
    """
    field = str(field or "").strip().lower()
    before_text = format_display_bpm(before) if field == "bpm" else str(before or "")
    after_text = format_display_bpm(after) if field == "bpm" else str(after or "")
    level = str(level or "").upper()
    provenance = [str(p) for p in provenance or []]
    acoustic_only = is_acoustic_only(provenance)
    authority: Dict[str, Any] = {
        "durable_value": str((decision or {}).get("value") or ""),
        "durable_state": str((decision or {}).get("state") or ""),
        "durable_level": str((decision or {}).get("level") or ""),
        "manual_lock": bool(lock),
        "unresolved_conflicts": len(conflicts or []),
        "provenance_class": provenance_class(provenance),
        "provenance_classes": provenance_classes(provenance),
        "resolved_value": str(resolved_value or ""),
    }

    def hold(code: str, detail: str) -> Dict[str, Any]:
        return {
            "field": field,
            "outcome": OUTCOME_HOLD,
            "code": code,
            "reason": detail,
            "category": "",
            "authority": authority,
        }

    if authority_lookup_failed:
        return hold(
            HOLD_AUTHORITY_LOOKUP_FAILED,
            "the durable authority lookup did not complete; this field is not written until it does",
        )

    if not provider_allowed:
        return hold(
            HOLD_METADATA_CONFLICT,
            "the provider retention terms do not allow this field to be persisted",
        )

    locked_value = str((lock or {}).get("value") or "").strip()
    prior_value = str((decision or {}).get("value") or "").strip()
    prior_state = str((decision or {}).get("state") or "").upper()
    manual_authority = bool(locked_value) or bool(prior_value and prior_state in MANUAL_STATES)
    if locked_value:
        if not values_agree(field, lock.get("value"), after_text):
            return hold(
                HOLD_MANUAL_LOCK,
                f"manual lock keeps '{lock.get('value')}'",
            )
    if prior_value:
        if not values_agree(field, prior_value, after_text):
            if prior_state in MANUAL_STATES:
                return hold(
                    HOLD_MANUAL_LOCK,
                    f"durable {prior_state} decision keeps '{prior_value}'",
                )
            # A durable value that was itself derived from acoustic evidence is retired; the
            # disagreement is reported as a conflict for review either way.
            if classify_durable_decision(decision).get("hold"):
                return hold(
                    HOLD_DURABLE_CONFLICT,
                    f"durable {prior_state or 'resolved'} decision holds '{prior_value}'; "
                    f"proposed '{after_text}' needs review",
                )
            return hold(
                HOLD_DURABLE_CONFLICT,
                f"durable {prior_state or 'resolved'} decision holds '{prior_value}'; "
                f"proposed '{after_text}' needs review",
            )

    # Hard retirement of all acoustic evidence (v2.2.10). Explicit owner/manual authority is
    # preserved above; every other value must prove independent, non-acoustic provenance. Unknown
    # provenance is held, never silently assumed non-acoustic.
    retirement_hold = provenance_hold(
        provenance,
        manual_authority=manual_authority,
        analyzer_version=proposal.get("analyzer_version") or proposal.get("acoustic_analyzer_version") or "",
    )
    if retirement_hold is not None:
        return hold(str(retirement_hold["code"]), str(retirement_hold["detail"]))

    if conflicts:
        sample = conflicts[0]
        return hold(
            HOLD_METADATA_CONFLICT,
            f"unresolved conflict '{sample.get('existing')}' vs '{sample.get('incoming')}'",
        )

    # A material unresolved conflict across stored recording-supported evidence or dedicated key
    # recovery holds the field even when a stale/provisional durable decision or single-provider
    # MEDIUM/HIGH proposal exists. Explicit manual user locks remain authoritative and protected.
    has_manual_authority = bool(
        (lock and str(lock.get("value") or "").strip())
        or (prior_value and prior_state in MANUAL_STATES)
    )
    if stored_conflict and not has_manual_authority:
        sc_code = str(stored_conflict.get("code") or HOLD_METADATA_CONFLICT)
        sc_reason = str(stored_conflict.get("reason") or "unresolved stored evidence conflict")
        return hold(sc_code, sc_reason)

    if field in ("bpm", "key") and level == "MEDIUM" and acoustic_only:
        identity = str(proposal.get("recording_identity_confidence") or "").upper()
        sources = list(proposal.get("recording_identity_sources") or [])
        override_conflicts = list(proposal.get("user_override_conflicts") or [])
        if override_conflicts:
            return hold(
                HOLD_RECORDING_IDENTITY,
                "an unresolved user override conflict decides this recording: "
                + "; ".join(str(item) for item in override_conflicts[:2]),
            )
        if not identity_known:
            return hold(
                HOLD_RECORDING_IDENTITY,
                "MEDIUM acoustic evidence on a file with no resolved recording identity",
            )
        if field == "bpm":
            tempo = _tempo_conflict(after_text, proposal, acoustic_row, candidate_bpms)
            if tempo["conflict"]:
                detail = (
                    f"tempo audit action '{tempo['action']}' "
                    f"(recommended {tempo['recommended_bpm']}): {tempo['explanation']}"
                )
                return hold(HOLD_TEMPO_CONFLICT, detail.strip())

    if not after_text:
        return hold(HOLD_METADATA_CONFLICT, "no proposed value")

    return {
        "field": field,
        "outcome": OUTCOME_WRITE,
        "code": "",
        "reason": "",
        "category": _category(
            field, after_text, before_text, level, decision, resolved_value
        ),
        "authority": authority,
    }


def summarize_outcomes(records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Count write categories and hold codes from evaluated records."""
    writes = {name: 0 for name in CATEGORIES}
    holds = {name: 0 for name in HOLD_CODES}
    for record in records:
        if str(record.get("outcome") or "") == OUTCOME_WRITE:
            category = str(record.get("category") or "")
            if category in writes:
                writes[category] += 1
        else:
            code = str(record.get("code") or "")
            if code in holds:
                holds[code] += 1
    return {
        "version": FIELD_CONTRACT_VERSION,
        "writes": writes,
        "write_total": sum(writes.values()),
        "holds": holds,
        "hold_total": sum(holds.values()),
        "field_contract_version": FIELD_CONTRACT_VERSION,
    }
