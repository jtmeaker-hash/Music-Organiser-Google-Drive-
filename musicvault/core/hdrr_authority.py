"""HDRR specialist subgenre authority (v2.2.5, Workstream D).

Production finding (v2.2.4): HDRR produced 497 subgenre suggestions, of which 330 were HDRR-backed,
76 were recording-specific HIGH, 253 were artist-derived MEDIUM and one was a LOW self-corroboration.
254 were compatible with the accepted parent and 229 had no resolved parent. Six incompatible
suggestions were manually confirmed correct by the operator, which means an incompatible suggestion
must trigger a parent reassessment, not a silent discard.

This module keeps HDRR as a *preferred specialist source* for hard dance without letting it become an
authority it does not have:

* artist-derived evidence stays MEDIUM and is labelled artist-derived, never recording-specific;
* self-corroboration is never promoted into independent corroboration;
* a LOW suggestion is never persisted as accepted metadata;
* a user subgenre and a manual lock always win;
* a broad catalogue label is context, not an override of a specific specialist classification;
* an incompatible suggestion produces ``parent_reassessment_required`` with the taxonomy-compatible
  parent named, so the operator can confirm parent and subgenre together;
* HDRR's configured parent-genre restriction is respected: a parent hint is never authorised parent
  metadata on its own.

The module is pure: no database read, no network call, no write.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .genre import (
    HARD_DANCE_PARENT_GENRES,
    SUBGENRE_PARENT,
    canonical_genre,
    canonical_subgenre,
)

HDRR_AUTHORITY_VERSION = "v2.2.5_hdrr_authority"

BASIS_RECORDING = "recording_specific"
BASIS_ARTIST = "artist_derived"
BASIS_SELF = "self_corroborated"

STATE_ACCEPTED = "accepted"
STATE_ADVISORY = "advisory"
STATE_PARENT_REASSESSMENT = "parent_reassessment_required"
STATE_REJECTED_LOW = "rejected_low_confidence"
STATE_PRESERVED_MANUAL = "preserved_manual"
STATE_OUT_OF_DOMAIN = "out_of_domain"
STATE_UNKNOWN_SUBGENRE = "unknown_subgenre"

_LEVEL_RANK = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}


def classify_basis(suggestion: Mapping[str, Any]) -> str:
    """Classify the evidence basis of one suggestion.

    A recording identifier (recording MBID, ISRC or a release-specific match) makes it
    recording-specific. Otherwise an artist-derived hint stays artist-derived. A suggestion that only
    agrees with itself is self-corroborated, which is not independent evidence.
    """
    if suggestion.get("self_corroborated") and not suggestion.get("independent_sources"):
        return BASIS_SELF
    if suggestion.get("recording_id") or suggestion.get("isrc") or suggestion.get("recording_specific"):
        return BASIS_RECORDING
    return BASIS_ARTIST


def _level(suggestion: Mapping[str, Any]) -> str:
    return str(suggestion.get("confidence") or "").strip().upper()


def _taxonomy_parent(subgenre: str) -> str:
    canonical = canonical_subgenre(subgenre)
    return SUBGENRE_PARENT.get(canonical, "") if canonical else ""


def evaluate(
    suggestion: Mapping[str, Any],
    *,
    accepted_parent: Any = "",
    user_subgenre: Any = "",
    manual_lock: bool = False,
    parent_hint_authorised: bool = False,
) -> Dict[str, Any]:
    """Evaluate one HDRR suggestion against the accepted parent and manual authority.

    Returns a record with one ``state``, the taxonomy-compatible parent, and whether the suggestion
    may be persisted as accepted metadata. Only a recording-specific HIGH suggestion that is
    taxonomy-compatible may be persisted automatically.
    """
    raw_subgenre = str(suggestion.get("subgenre") or "").strip()
    canonical = canonical_subgenre(raw_subgenre)
    level = _level(suggestion)
    basis = classify_basis(suggestion)
    parent = canonical_genre(accepted_parent) or str(accepted_parent or "").strip()
    compatible_parent = _taxonomy_parent(canonical) if canonical else ""
    parent_hint = str(suggestion.get("parent_hint") or "").strip()

    def result(state: str, detail: str, *, persist: bool = False) -> Dict[str, Any]:
        return {
            "file_id": str(suggestion.get("file_id") or ""),
            "artist": str(suggestion.get("artist") or ""),
            "title": str(suggestion.get("title") or ""),
            "suggested_subgenre": canonical or raw_subgenre,
            "confidence": level,
            "basis": basis,
            "accepted_parent": parent,
            "taxonomy_parent": compatible_parent,
            "state": state,
            "persist_as_accepted": bool(persist),
            "parent_hint": parent_hint,
            "parent_hint_authorised": bool(parent_hint_authorised),
            "detail": detail,
        }

    if manual_lock or str(user_subgenre or "").strip():
        return result(
            STATE_PRESERVED_MANUAL,
            "a user subgenre or manual lock is present and is never replaced by a suggestion",
        )
    if not canonical:
        return result(STATE_UNKNOWN_SUBGENRE, f"{raw_subgenre or 'the suggestion'} is outside the taxonomy")
    if level == "LOW":
        return result(STATE_REJECTED_LOW, "a LOW-confidence suggestion is never persisted as accepted metadata")
    if compatible_parent and compatible_parent not in HARD_DANCE_PARENT_GENRES:
        return result(
            STATE_OUT_OF_DOMAIN,
            f"{canonical} belongs to {compatible_parent}, which is outside the HDRR hard-dance domain",
        )
    if parent and compatible_parent and parent != compatible_parent:
        # An incompatible suggestion is a parent question, not a subgenre error. The six
        # operator-confirmed cases all had this shape.
        return result(
            STATE_PARENT_REASSESSMENT,
            f"{canonical} is taxonomy-compatible with {compatible_parent}, not the accepted parent {parent}",
        )
    if basis == BASIS_ARTIST:
        return result(
            STATE_ADVISORY,
            "artist-derived MEDIUM evidence is advisory only and is not recording-specific",
        )
    if basis == BASIS_SELF:
        return result(
            STATE_ADVISORY,
            "self-corroboration is not independent corroboration",
        )
    if level == "HIGH" and basis == BASIS_RECORDING:
        return result(STATE_ACCEPTED, "recording-specific HIGH evidence is compatible with the accepted parent", persist=True)
    return result(STATE_ADVISORY, "the suggestion is compatible but does not meet the acceptance floor")


def evaluate_all(
    suggestions: Iterable[Mapping[str, Any]],
    *,
    parents: Optional[Mapping[str, Any]] = None,
    user_subgenres: Optional[Mapping[str, Any]] = None,
    manual_locks: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Evaluate many suggestions and count one state per suggestion."""
    parent_map = dict(parents or {})
    user_map = dict(user_subgenres or {})
    locked = {str(item) for item in (manual_locks or [])}
    records: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}
    for suggestion in suggestions or []:
        fid = str(suggestion.get("file_id") or "")
        record = evaluate(
            suggestion,
            accepted_parent=parent_map.get(fid, suggestion.get("accepted_parent") or ""),
            user_subgenre=user_map.get(fid, suggestion.get("user_subgenre") or ""),
            manual_lock=fid in locked,
        )
        records.append(record)
        counts[record["state"]] = counts.get(record["state"], 0) + 1
    return {
        "version": HDRR_AUTHORITY_VERSION,
        "total": len(records),
        "counts": dict(sorted(counts.items())),
        "persistable": sum(1 for record in records if record["persist_as_accepted"]),
        "parent_reassessment": [
            record for record in records if record["state"] == STATE_PARENT_REASSESSMENT
        ],
        "records": records,
        "note": (
            "HDRR is a preferred specialist source, not a parent-genre authority. Counts describe "
            "this batch only and are not a library-wide accuracy percentage."
        ),
    }


def operator_confirmed_fixtures() -> List[Dict[str, Any]]:
    """The six operator-confirmed suggestions, as regression fixtures."""
    return [
        {
            "artist": "Act of Rage",
            "title": "Living Fast",
            "previous_parent": "Techno",
            "subgenre": "Rawstyle",
            "taxonomy_parent": "Hardstyle",
            "confidence": "HIGH",
            "recording_specific": True,
        },
        {
            "artist": "Warface",
            "title": "This Is Vengeance",
            "previous_parent": "Hardcore",
            "subgenre": "Rawstyle",
            "taxonomy_parent": "Hardstyle",
            "confidence": "HIGH",
            "recording_specific": True,
        },
        {
            "artist": "Sickmode & Odium",
            "title": "Make Me Feel",
            "previous_parent": "Hardcore",
            "subgenre": "Rawstyle",
            "taxonomy_parent": "Hardstyle",
            "confidence": "HIGH",
            "recording_specific": True,
        },
        {
            "artist": "Radera",
            "title": "On and On and On (Uptempo Remix)",
            "previous_parent": "Hardstyle",
            "subgenre": "Uptempo",
            "taxonomy_parent": "Hardcore",
            "confidence": "HIGH",
            "recording_specific": True,
        },
        {
            "artist": "STVW & Tatsunoshin",
            "title": "Burning",
            "previous_parent": "Hardcore",
            "subgenre": "UK Hardcore",
            "taxonomy_parent": "Happy Hardcore",
            "confidence": "HIGH",
            "recording_specific": True,
        },
        {
            "artist": "The Big Bad Wolf",
            "title": "The Big Bad Wolf (Uncaged Remix)",
            "previous_parent": "Techno",
            "subgenre": "Rawstyle",
            "taxonomy_parent": "Hardstyle",
            "confidence": "HIGH",
            "recording_specific": True,
        },
    ]


def confirm_parent_and_subgenre(
    suggestion: Mapping[str, Any],
    *,
    operator_confirmed: bool = False,
    independent_parent_evidence: bool = False,
) -> Dict[str, Any]:
    """Authorise a parent correction together with its subgenre.

    A parent correction needs independently permitted evidence or an explicit operator confirmation.
    An HDRR parent hint alone never authorises parent metadata.
    """
    record = evaluate(suggestion, accepted_parent=suggestion.get("accepted_parent") or "")
    compatible = record["taxonomy_parent"]
    authorised = bool(operator_confirmed or independent_parent_evidence)
    return {
        "file_id": record["file_id"],
        "subgenre": record["suggested_subgenre"],
        "proposed_parent": compatible,
        "parent_authorised": authorised,
        "authority": (
            "operator_confirmation"
            if operator_confirmed
            else ("independent_evidence" if independent_parent_evidence else "none")
        ),
        "subgenre_authorised": bool(authorised and record["persist_as_accepted"]),
        "state": record["state"],
        "detail": (
            "the parent hint alone is not authorised parent metadata"
            if not authorised
            else "parent and subgenre may be confirmed together"
        ),
    }
