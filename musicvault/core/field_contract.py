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

from .rules import (
    canonical_genre,
    format_display_bpm,
    is_genre_placeholder,
    is_subgenre_placeholder,
    is_valid_bpm,
    normalize_key_to_camelot,
)

FIELD_CONTRACT_VERSION = "v2.2.3.1_field_contract"

OUTCOME_WRITE = "write"
OUTCOME_HOLD = "hold"

# Hold codes. These are the operator-facing reasons; each one is also counted per field.
HOLD_MANUAL_LOCK = "manual_lock"
HOLD_DURABLE_CONFLICT = "durable_conflict"
HOLD_METADATA_CONFLICT = "unresolved_metadata_conflict"
HOLD_RECORDING_IDENTITY = "unresolved_recording_identity"
HOLD_TEMPO_CONFLICT = "tempo_conflict"
HOLD_STALE_ACOUSTIC = "stale_acoustic_evidence"

HOLD_CODES = (
    HOLD_MANUAL_LOCK,
    HOLD_DURABLE_CONFLICT,
    HOLD_METADATA_CONFLICT,
    HOLD_RECORDING_IDENTITY,
    HOLD_TEMPO_CONFLICT,
    HOLD_STALE_ACOUSTIC,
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
        return canonical_genre(text) or text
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
    if not ids:
        return {
            "version": FIELD_CONTRACT_VERSION,
            "decisions": decisions,
            "locks": locks,
            "conflicts": conflicts,
            "acoustic": acoustic,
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
                    decisions.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = {
                        "value": str(row["value"] or ""),
                        "level": str(row["level"] or "").upper(),
                        "state": str(row["state"] or "").upper(),
                        "reason": str(row["reason"] or ""),
                    }
            except Exception:
                pass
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
            except Exception:
                pass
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
            except Exception:
                pass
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
                except Exception:
                    pass

    return {
        "version": FIELD_CONTRACT_VERSION,
        "decisions": decisions,
        "locks": locks,
        "conflicts": conflicts,
        "acoustic": acoustic,
    }


def _category(
    field: str,
    after: str,
    before: str,
    level: str,
    decision: Optional[Mapping[str, Any]],
) -> str:
    prior_value = str((decision or {}).get("value") or "")
    if prior_value and values_agree(field, prior_value, after):
        prior_level = str((decision or {}).get("level") or "").upper()
        if _LEVEL_RANK.get(level.upper(), 0) > _LEVEL_RANK.get(prior_level, 0):
            return CATEGORY_CONFIDENCE_UPGRADE
        return CATEGORY_EXISTING_TRANSFERRED
    if not prior_value and before and is_placeholder(field, before):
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
) -> Dict[str, Any]:
    """Decide one proposed field write against the shared contract.

    ``identity_known`` is true when the file itself carries an embedded artist and title (or another
    verified identity). A MEDIUM acoustic value on a file with no identity at all is held, because no
    recording decision can be reconciled against it.
    """
    field = str(field or "").strip().lower()
    before_text = format_display_bpm(before) if field == "bpm" else str(before or "")
    after_text = format_display_bpm(after) if field == "bpm" else str(after or "")
    level = str(level or "").upper()
    provenance = [str(p) for p in provenance or []]
    acoustic_only = "local_acoustic" in provenance and not any(
        p in provenance for p in ("musicbrainz", "discogs", "audiometa", "sonovault", "embedded", "hdrr")
    )
    authority: Dict[str, Any] = {
        "durable_value": str((decision or {}).get("value") or ""),
        "durable_state": str((decision or {}).get("state") or ""),
        "durable_level": str((decision or {}).get("level") or ""),
        "manual_lock": bool(lock),
        "unresolved_conflicts": len(conflicts or []),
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

    if lock and str(lock.get("value") or "").strip():
        if not values_agree(field, lock.get("value"), after_text):
            return hold(
                HOLD_MANUAL_LOCK,
                f"manual lock keeps '{lock.get('value')}'",
            )

    prior_value = str((decision or {}).get("value") or "").strip()
    prior_state = str((decision or {}).get("state") or "").upper()
    if prior_value:
        if not values_agree(field, prior_value, after_text):
            if prior_state in MANUAL_STATES:
                return hold(
                    HOLD_MANUAL_LOCK,
                    f"durable {prior_state} decision keeps '{prior_value}'",
                )
            return hold(
                HOLD_DURABLE_CONFLICT,
                f"durable {prior_state or 'resolved'} decision holds '{prior_value}'; "
                f"proposed '{after_text}' needs review",
            )

    if conflicts:
        sample = conflicts[0]
        return hold(
            HOLD_METADATA_CONFLICT,
            f"unresolved conflict '{sample.get('existing')}' vs '{sample.get('incoming')}'",
        )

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
            field, after_text, before_text, level, decision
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
    }
