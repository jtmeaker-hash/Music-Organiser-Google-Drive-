"""Genre and HDRR quality diagnostics (v2.2.6, section 5).

Production finding (v2.2.5): the authority report showed 663 resolved genres but only 323 parent
routes, 101 accepted specialist suggestions without an accepted parent, and 468 unknown subgenres.
A count of unknowns is not a diagnosis. An operator cannot tell an absent upstream label from a
label the taxonomy cannot map, from stale evidence, from a label outside the HDRR domain.

This module explains the evidence. It does four things:

* it splits "unknown subgenre" into mutually exclusive, named reasons and keeps the raw payload for
  inspection;
* it recognises the three exact, field-specific Sheet placeholders without treating a substantive
  genre or an unknown token as unfinished metadata;
* it explains why a parent genre was proposed, using the evidence already collected, and flags the
  one situation where a recording-specific specialist label may outrank a generic catalogue label;
* it builds one report with placeholder counts, the unknown breakdown, specialist conflicts, Sheet
  versus authority parent agreement and suggestions that have no parent.

The module invents no genre value, corrects nothing, and writes nothing. It is pure: no database
read, no network call, no file. A recovered label is only the label the configured taxonomy already
contains, never a new taxonomy entry.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional

from .genre import (
    HARD_DANCE_PARENT_GENRES,
    SUBGENRE_PARENT,
    canonical_genre,
    canonical_subgenre,
)
from .matcher import norm

GENRE_DIAGNOSTICS_VERSION = "v2.2.6_genre_diagnostics"

# Mutually exclusive reasons for a subgenre the taxonomy does not resolve.
UNKNOWN_ABSENT_UPSTREAM = "absent_upstream"
UNKNOWN_PRESENT_UNMAPPED = "present_but_unmapped"
UNKNOWN_MALFORMED = "malformed"
UNKNOWN_OUT_OF_DOMAIN = "out_of_domain"
UNKNOWN_STALE = "stale"
UNKNOWN_CONFLICT = "conflict"
UNKNOWN_VALID_RECOVERED = "valid_recovered"

UNKNOWN_REASONS: tuple = (
    UNKNOWN_ABSENT_UPSTREAM,
    UNKNOWN_PRESENT_UNMAPPED,
    UNKNOWN_MALFORMED,
    UNKNOWN_OUT_OF_DOMAIN,
    UNKNOWN_STALE,
    UNKNOWN_CONFLICT,
    UNKNOWN_VALID_RECOVERED,
)

# Decision reasons for one parent genre proposal. One reason per track, so a report cannot double
# count a decision.
REASON_MANUAL_LOCK = "manual_lock"
REASON_DURABLE = "durable_decision"
REASON_HDRR_RECORDING = "hdrr_recording_specific"
REASON_HDRR_ARTIST_TITLE = "hdrr_artist_title"
REASON_HDRR_ARTIST_ONLY = "hdrr_artist_only"
REASON_CATALOGUE = "catalogue_provider"
REASON_ACOUSTIC = "acoustic"
REASON_UNKNOWN = "unknown"
REASON_NONE = "none"

DECISION_REASONS: tuple = (
    REASON_MANUAL_LOCK,
    REASON_DURABLE,
    REASON_HDRR_RECORDING,
    REASON_HDRR_ARTIST_TITLE,
    REASON_HDRR_ARTIST_ONLY,
    REASON_CATALOGUE,
    REASON_ACOUSTIC,
    REASON_UNKNOWN,
    REASON_NONE,
)

# Generic labels that carry no hard-dance information. A recording-specific specialist label may be
# preferred over one of these, and only over one of these.
GENERIC_GENRE_LABELS: frozenset = frozenset(
    {"techno", "house", "dance", "club", "danceclub", "danceandclub", "edm", "electronic"}
)

# The exact field-specific placeholders a Sheet may hold. These are unfinished metadata, not a
# classification, and only these three shapes are recognised.
GENRE_PLACEHOLDERS: frozenset = frozenset({"unclassified"})
SUBGENRE_PLACEHOLDERS: frozenset = frozenset({"needs review", "pending", "subgenre pending"})

_LEVEL_RANK = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")
_OFFICIAL_DECIBEL = re.compile(r"official\s*decibel", re.IGNORECASE)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _normalise_placeholder_text(value: Any) -> str:
    """Casefold, collapse internal whitespace and drop the Decibel alias noise.

    NFKD normalisation keeps non-breaking spaces readable. The result is compared against the exact
    placeholder set, so ``"  NEEDS   REVIEW "`` and ``"Needs\u00a0Review"`` both match while
    ``"Needs Review Punk"`` does not.
    """
    text = _OFFICIAL_DECIBEL.sub("decibel", str(value or ""))
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    text = _CONTROL_CHARS.sub(" ", text)
    text = _WHITESPACE.sub(" ", text).strip().casefold()
    return text


def is_placeholder_value(field: Any, value: Any) -> bool:
    """Whether one Sheet cell holds the exact placeholder for that field.

    Only three shapes are placeholders: Genre ``Unclassified``, Subgenre ``Needs Review`` and
    Subgenre ``pending`` (which also covers the historical ``Subgenre pending`` label). A
    substantive value such as ``Dance``, ``Club``, ``Hardstyle`` or ``Techno`` is never a
    placeholder, and an unknown token is reported as unknown instead of being rewritten.
    """
    name = _text(field).casefold()
    text = _normalise_placeholder_text(value)
    if not text:
        return False
    if name == "genre":
        return text in GENRE_PLACEHOLDERS
    if name == "subgenre":
        return text in SUBGENRE_PLACEHOLDERS
    return False


# ------------------------------------------------------------------------------------------------
# HDRR unknown-subgenre diagnosis
# ------------------------------------------------------------------------------------------------

def _raw_upstream_label(suggestion: Mapping[str, Any]) -> str:
    """The label the upstream provider actually sent, before taxonomy mapping."""
    for key in ("raw_subgenre", "raw_genre_label", "raw_genre_slug", "source_label", "upstream_label"):
        value = _text(suggestion.get(key))
        if value:
            return value
    payload = suggestion.get("raw_payload")
    if isinstance(payload, Mapping):
        for key in ("raw_genre_label", "raw_genre_slug", "genre", "subgenre"):
            value = _text(payload.get(key))
            if value:
                return value
    return ""


def _is_malformed_label(label: str) -> bool:
    """A label with no letters, or with control characters, cannot be a genre name."""
    if not label:
        return False
    if _CONTROL_CHARS.search(label):
        return True
    return not any(char.isalpha() for char in label)


def _has_conflict(suggestion: Mapping[str, Any]) -> bool:
    state = _text(suggestion.get("state")).casefold()
    if state in ("conflict", "held_conflict", "genuine_conflict"):
        return True
    if suggestion.get("conflict") or suggestion.get("conflicts"):
        return True
    return False


def _unknown_reason(suggestion: Mapping[str, Any], raw_label: str) -> str:
    """One mutually exclusive reason, in the order that keeps the diagnosis actionable."""
    if _has_conflict(suggestion):
        return UNKNOWN_CONFLICT
    if _text(suggestion.get("freshness")).casefold() == "stale":
        return UNKNOWN_STALE
    if not raw_label:
        return UNKNOWN_ABSENT_UPSTREAM
    if _is_malformed_label(raw_label):
        return UNKNOWN_MALFORMED
    canonical = canonical_subgenre(raw_label)
    if not canonical:
        return UNKNOWN_PRESENT_UNMAPPED
    parent = SUBGENRE_PARENT.get(canonical, "")
    if parent and parent not in HARD_DANCE_PARENT_GENRES:
        return UNKNOWN_OUT_OF_DOMAIN
    return UNKNOWN_VALID_RECOVERED


def classify_hdrr_unknowns(suggestions: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Split every unknown HDRR subgenre into one named reason.

    A suggestion whose ``subgenre`` already resolves is not unknown and is not counted here. Each
    unknown keeps its raw payload, freshness and match basis so the operator can inspect the exact
    evidence instead of trusting an aggregate.
    """
    counts: Dict[str, int] = {reason: 0 for reason in UNKNOWN_REASONS}
    details: List[Dict[str, Any]] = []
    considered = 0
    for suggestion in suggestions or []:
        if not isinstance(suggestion, Mapping):
            continue
        considered += 1
        stored = _text(suggestion.get("subgenre"))
        if canonical_subgenre(stored):
            continue
        raw_label = _raw_upstream_label(suggestion)
        reason = _unknown_reason(suggestion, raw_label)
        counts[reason] = counts.get(reason, 0) + 1
        details.append(
            {
                "file_id": _text(suggestion.get("file_id")),
                "artist": _text(suggestion.get("artist")),
                "title": _text(suggestion.get("title")),
                "reason": reason,
                "stored_subgenre": stored,
                "raw_upstream_label": raw_label,
                "match": _text(suggestion.get("match")),
                "confidence": _text(suggestion.get("confidence")).upper(),
                "recording_specific": bool(suggestion.get("recording_specific")),
                "freshness": _text(suggestion.get("freshness")),
                "updated_utc": _text(suggestion.get("updated_utc")),
                "raw_payload": suggestion.get("raw_payload"),
            }
        )
    return {
        "version": GENRE_DIAGNOSTICS_VERSION,
        "considered": considered,
        "unknown": len(details),
        "counts": dict(counts),
        "details": details,
        "note": (
            "Each unknown has one reason. A recovered label exists in the configured taxonomy; no "
            "new taxonomy entry is created and no label is promoted."
        ),
    }


# ------------------------------------------------------------------------------------------------
# Parent decision explanation
# ------------------------------------------------------------------------------------------------

def _field_entry(record: Mapping[str, Any], name: str) -> Dict[str, Any]:
    fields = record.get("fields")
    if isinstance(fields, Mapping):
        entry = fields.get(name)
        if isinstance(entry, Mapping):
            return dict(entry)
    return {}


def _record_value(record: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = _text(record.get(key))
        if value:
            return value
    return ""


def _generic_label(value: str) -> bool:
    return norm(value) in GENERIC_GENRE_LABELS


def _hdrr_evidence(hdrr: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Read one HDRR suggestion into a comparable evidence shape."""
    if not isinstance(hdrr, Mapping) or not hdrr:
        return {}
    match = _text(hdrr.get("match")).casefold()
    recording_specific = bool(hdrr.get("recording_specific")) or match in ("isrc_exact",)
    return {
        "source": "hdrr",
        "level": _text(hdrr.get("confidence")).upper(),
        "recording_specific": recording_specific,
        "match": match,
        "value": _text(hdrr.get("subgenre")),
        "taxonomy_parent": SUBGENRE_PARENT.get(canonical_subgenre(hdrr.get("subgenre")), ""),
        "fresh": _text(hdrr.get("freshness")).casefold() == "fresh",
        "freshness": _text(hdrr.get("freshness")),
        "basis": _text(hdrr.get("basis")),
    }


def explain_parent_decision(
    record: Mapping[str, Any],
    hdrr: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Explain the proposed parent genre of one track from evidence already collected.

    ``record`` may carry ``file_id``, ``parent_genre``/``genre``, ``parent_confidence``,
    ``parent_provenance``, ``durable``, ``manual_lock``, ``conflicts`` and a ``fields`` mapping in
    the authority-contract shape. ``hdrr`` is one stored HDRR suggestion for the same file ID.

    The returned ``proposed_parent`` is only the value already proposed; this function never picks a
    new genre. ``specialist_outranks_generic`` is True only for recording-specific HIGH HDRR evidence
    that contradicts a generic catalogue label, with no manual lock present.
    """
    genre_entry = _field_entry(record, "genre")
    proposed = _record_value(
        record,
        "parent_genre",
        "genre",
        "proposed_parent",
    ) or _text(genre_entry.get("resolved_value")) or _text(genre_entry.get("durable_value"))

    confidence = (
        _text(record.get("parent_confidence"))
        or _text(genre_entry.get("confidence"))
    ).upper()

    provenance = list(record.get("parent_provenance") or genre_entry.get("provenance") or [])
    provenance = [_text(item) for item in provenance if _text(item)]

    lock = record.get("manual_lock")
    if not lock:
        lock = genre_entry.get("manual_lock")
    lock_value = ""
    if isinstance(lock, Mapping):
        lock_value = _text(lock.get("value"))
    elif lock:
        lock_value = _text(lock)
    manual_locked = bool(lock_value)

    durable = record.get("durable")
    if durable is None:
        durable = genre_entry.get("durable_decision") or genre_entry.get("durable")
    durable_value = ""
    if isinstance(durable, Mapping):
        durable_value = _text(durable.get("value"))
    elif durable:
        durable_value = _text(durable)

    conflict_rows = list(record.get("conflicts") or genre_entry.get("conflicts") or [])
    conflicts = [
        {
            "source": _text(item.get("source") or item.get("provider")) if isinstance(item, Mapping) else "",
            "value": _text(item.get("value")) if isinstance(item, Mapping) else "",
            "detail": _text(item.get("detail") or item.get("reason")) if isinstance(item, Mapping) else "",
        }
        for item in conflict_rows
    ]

    specialist = _hdrr_evidence(hdrr)
    specialist_generic_conflict = bool(
        specialist
        and specialist.get("recording_specific")
        and _LEVEL_RANK.get(specialist.get("level"), 0) >= _LEVEL_RANK["HIGH"]
        and specialist.get("taxonomy_parent")
        and proposed
        and _generic_label(proposed)
        and norm(specialist["taxonomy_parent"]) != norm(proposed)
    )

    evidence: List[Dict[str, Any]] = []
    for item in provenance:
        evidence.append(
            {
                "source": item,
                "level": confidence,
                "recording_specific": False,
                "value": proposed,
                "fresh": True,
            }
        )
    if specialist:
        evidence.append(
            {
                "source": "hdrr",
                "level": specialist.get("level", ""),
                "recording_specific": bool(specialist.get("recording_specific")),
                "value": specialist.get("value", ""),
                "fresh": bool(specialist.get("fresh")),
            }
        )

    if manual_locked:
        reason = REASON_MANUAL_LOCK
    elif durable_value:
        reason = REASON_DURABLE
    elif specialist_generic_conflict:
        reason = REASON_HDRR_RECORDING
    elif specialist and specialist.get("match") == "artist_title_exact":
        reason = REASON_HDRR_ARTIST_TITLE
    elif specialist and specialist.get("match") == "artist_only":
        reason = REASON_HDRR_ARTIST_ONLY
    elif not specialist and any("catalogue" in item.casefold() for item in provenance):
        reason = REASON_CATALOGUE
    elif not specialist and provenance and all("acoustic" in item.casefold() for item in provenance):
        reason = REASON_ACOUSTIC
    elif proposed and provenance:
        reason = REASON_CATALOGUE
    elif proposed:
        reason = REASON_UNKNOWN
    else:
        reason = REASON_NONE

    # A manual lock is reported as the reason and also as a hard veto for any automatic preference.
    specialist_outranks = bool(specialist_generic_conflict and not manual_locked)

    return {
        "version": GENRE_DIAGNOSTICS_VERSION,
        "file_id": _text(record.get("file_id")) or _text(record.get("id")),
        "artist": _text(record.get("artist")),
        "title": _text(record.get("title")),
        "proposed_parent": proposed,
        "confidence": confidence,
        "manual_lock": lock_value or None,
        "durable_value": durable_value or None,
        "evidence": evidence,
        "conflicts": conflicts,
        "decision_reason": reason,
        "specialist_outranks_generic": specialist_outranks,
        "specialist": specialist or None,
        "note": (
            "This explanation names the evidence already collected. It does not authorise a parent "
            "correction and it changes no value."
        ),
    }


# ------------------------------------------------------------------------------------------------
# Whole-batch report
# ------------------------------------------------------------------------------------------------

def _parent_agreement(record: Mapping[str, Any]) -> str:
    """Compare the accepted parent genre with the Sheet genre for one record."""
    genre_entry = _field_entry(record, "genre")
    authority = _record_value(record, "parent_genre", "genre") or _text(
        genre_entry.get("resolved_value")
    )
    sheet = _record_value(record, "sheet_genre") or _text(genre_entry.get("sheet_value"))
    if not authority:
        return "authority_missing"
    if not sheet:
        return "sheet_missing"
    authority_parent = canonical_genre(authority) or authority
    sheet_parent = canonical_genre(sheet) or sheet
    if norm(authority_parent) == norm(sheet_parent):
        return "match"
    return "conflict"


def build_genre_quality_report(
    records: Iterable[Mapping[str, Any]],
    suggestions: Iterable[Mapping[str, Any]],
) -> Dict[str, Any]:
    """One diagnostic report over the loaded records and the stored HDRR suggestions.

    It reports placeholder cells, the HDRR unknown breakdown, the specialist conflicts, the Sheet
    versus authority parent agreement and the accepted suggestions that have no accepted parent.
    Counts describe this input batch only. Nothing here is a write, a quota or a claim that a
    suggestion can be routed automatically.
    """
    record_list = [dict(item) for item in (records or []) if isinstance(item, Mapping)]
    suggestion_list = [dict(item) for item in (suggestions or []) if isinstance(item, Mapping)]

    placeholder_counts: Dict[str, int] = {"genre": 0, "subgenre": 0}
    placeholder_details: List[Dict[str, Any]] = []
    for record in record_list:
        fid = _text(record.get("file_id"))
        for name in ("genre", "subgenre"):
            entry = _field_entry(record, name)
            value = _text(record.get(f"sheet_{name}")) or _text(entry.get("sheet_value"))
            if not value:
                value = _text(record.get(name))
            if is_placeholder_value(name, value):
                placeholder_counts[name] = placeholder_counts.get(name, 0) + 1
                placeholder_details.append(
                    {
                        "file_id": fid,
                        "field": name,
                        "value": value,
                        "manual_lock": bool(entry.get("manual_lock")),
                    }
                )

    by_file = {_text(record.get("file_id")): record for record in record_list}
    suggestions_by_id = {
        _text(item.get("file_id")): item for item in suggestion_list if _text(item.get("file_id"))
    }

    specialist_conflicts: List[Dict[str, Any]] = []
    reason_counts: Dict[str, int] = {reason: 0 for reason in DECISION_REASONS}
    agreement_counts: Dict[str, int] = {
        "match": 0,
        "conflict": 0,
        "sheet_missing": 0,
        "authority_missing": 0,
    }
    for fid, record in by_file.items():
        explanation = explain_parent_decision(record, suggestions_by_id.get(fid))
        reason_counts[explanation["decision_reason"]] = (
            reason_counts.get(explanation["decision_reason"], 0) + 1
        )
        agreement_counts[_parent_agreement(record)] += 1
        if explanation["specialist_outranks_generic"]:
            specialist = explanation["specialist"] or {}
            specialist_conflicts.append(
                {
                    "file_id": fid,
                    "artist": explanation["artist"],
                    "title": explanation["title"],
                    "proposed": explanation["proposed_parent"],
                    "specialist": specialist.get("value", ""),
                    "specialist_parent": specialist.get("taxonomy_parent", ""),
                    "confidence": specialist.get("level", ""),
                    "reason": "recording_specific_specialist_contradicts_generic_label",
                }
            )

    without_parent: List[str] = []
    for fid, suggestion in suggestions_by_id.items():
        record = by_file.get(fid)
        if record is None:
            if not _text(suggestion.get("accepted_parent")):
                without_parent.append(fid)
            continue
        genre_entry = _field_entry(record, "genre")
        parent = _text(record.get("parent_genre")) or _text(genre_entry.get("resolved_value"))
        if not parent:
            without_parent.append(fid)

    return {
        "version": GENRE_DIAGNOSTICS_VERSION,
        "tracks": len(record_list),
        "suggestions": len(suggestion_list),
        "placeholder_counts": placeholder_counts,
        "placeholder_details": placeholder_details,
        "hdrr_unknown_breakdown": classify_hdrr_unknowns(suggestion_list),
        "decision_reason_counts": reason_counts,
        "specialist_conflicts": specialist_conflicts,
        "parent_evidence_agreement": agreement_counts,
        "suggestions_without_parent": {
            "count": len(without_parent),
            "file_ids": sorted(without_parent),
            "note": (
                "A suggestion without an accepted parent is evidence for a review. It is not "
                "authorised routing and it is not auto-routed by this report."
            ),
        },
        "note": (
            "Diagnostics only: these counts describe this input batch, write nothing, and are not a "
            "library-wide accuracy figure. Placeholders and specialist conflicts need a separate "
            "explicitly approved correction before any Sheet or parent change."
        ),
    }
