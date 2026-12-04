"""Parent-genre hints that never become move authorization.

The resolver deliberately refuses to choose a parent when recording-specific evidence names
several distinct parents, or when it names none at all. That refusal is correct, but it left the
owner with an empty cell and no explanation even when HDRR, a release tag or an edition-compatible
catalogue entry carried a useful, clearly-labelled hint. This module turns those stored signals into
*explanations and suggestions only*:

* a hint never becomes an accepted value, never raises a field confidence and never authorizes a
  move; ``move_authorized`` is always ``False``;
* several labels on one release are one source family, not independent votes;
* a broad release tag (``Hardcore``) alongside a specific tag (``Happy Hardcore``) on the same
  source is reported as a compatible umbrella label instead of an artificial conflict. The separate
  parent folders are **not** changed or merged;
* an edition-compatible catalogue entry may contribute a genre hint when the recording identity is
  otherwise strong and the duration difference is within the documented tolerance. BPM/key are
  never borrowed from such an entry;
* every suggestion says why it is shown, and whether it is held because no parent is accepted.

No network call or write of any kind happens here.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .matcher import match_track, norm, versions_compatible
from .rules import (
    candidate_identity_accepted,
    classify_candidate_genre_provenance,
    is_fuzzy_or_unverified_match,
)

PARENT_HINTS_VERSION = "v2.1.5"

# Real-world release tagging uses a broad umbrella label next to a narrower one. These relations are
# *presentation only*: they explain why two labels on one release are not two independent votes, and
# they never rewrite the configured taxonomy or the owner's folder structure.
UMBRELLA_PARENTS: Dict[str, Set[str]] = {
    "Hardcore": {"Happy Hardcore"},
    "House": {"Electro", "UK Garage", "Bassline"},
    "Drum & Bass": {"Jungle"},
}

# Documented tolerance for a benign duration rounding difference. It is deliberately small: it can
# recognise 90 s vs 92 s, but never a radio edit vs an extended mix (e.g. 166 s vs 191 s).
DURATION_TOLERANCE_SECONDS = 2.0
DURATION_TOLERANCE_RATIO = 0.02


def duration_tolerance(seconds: float) -> float:
    """Allowed absolute duration difference for an otherwise identical work."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return DURATION_TOLERANCE_SECONDS
    return max(DURATION_TOLERANCE_SECONDS, abs(value) * DURATION_TOLERANCE_RATIO)


def duration_matches_within_tolerance(local_seconds: Any, candidate_seconds: Any) -> bool:
    """True when both durations exist and differ only by the documented benign tolerance."""
    try:
        local = float(local_seconds)
        candidate = float(candidate_seconds)
    except (TypeError, ValueError):
        return False
    if local <= 0 or candidate <= 0:
        return False
    return abs(local - candidate) <= duration_tolerance(local)


def same_work_identity(query_meta: Optional[Dict[str, str]], candidate: Any) -> bool:
    """Same artist/work identity with no incompatible remix, artist or edition token.

    This is weaker than recording identity: it is only ever used to show an edition-compatible genre
    hint. It requires a matching artist/title pair and :func:`versions_compatible`, so an explicit
    remix of the same work is not silently treated as the local edition.
    """
    if not query_meta:
        return False
    q_artist = str(query_meta.get("artist") or "").strip()
    q_title = str(query_meta.get("title") or "").strip()
    c_title = str(getattr(candidate, "title", "") or "").strip()
    if not q_artist or not q_title or not c_title:
        return False
    artists = [str(a) for a in (getattr(candidate, "artists", None) or [])]
    if not match_track(q_artist, q_title, c_title, artists):
        return False
    return versions_compatible(q_title, c_title)


def _umbrella_relation(parent: str, other: str) -> str:
    """Return ``broad``/``specific`` when one parent is the broad umbrella of the other."""
    if other in UMBRELLA_PARENTS.get(parent, set()):
        return "broad"
    if parent in UMBRELLA_PARENTS.get(other, set()):
        return "specific"
    return ""


def _hint_provenance(candidate: Any, query_meta: Optional[Dict[str, str]]) -> Tuple[str, str]:
    """Classify one candidate for hint purposes, never for acceptance.

    Returns ``(provenance, reason)`` where provenance is one of ``recording_specific``,
    ``same_work_edition_hint``, ``artist_derived`` or ``hint_only``.
    """
    provenance = classify_candidate_genre_provenance(candidate)
    verification = str(getattr(candidate, "verification", "") or "").casefold()
    if is_fuzzy_or_unverified_match(candidate):
        return "hint_only", "fuzzy_or_unverified_match_hint_only"
    if provenance == "recording_specific" and candidate_identity_accepted(candidate):
        return "recording_specific", "recording_specific_identity_accepted"
    if provenance == "recording_specific" and "duration conflict" in verification:
        # A small rounding difference should not throw away a compatible genre hint, but it may
        # never authorize a value or transfer BPM/key.
        local = (query_meta or {}).get("duration")
        if same_work_identity(query_meta, candidate) and duration_matches_within_tolerance(
            local, getattr(candidate, "duration", None)
        ):
            return "same_work_edition_hint", "duration_within_documented_tolerance"
    if provenance == "artist_derived":
        return "artist_derived", "artist_derived_provenance_hint_only"
    return "hint_only", "identity_or_provenance_not_promotable"


def _candidate_labels(candidate: Any) -> Iterable[str]:
    seen: Set[str] = set()
    for raw in list(getattr(candidate, "raw_source_genre", None) or []) + list(
        getattr(candidate, "genre", None) or []
    ):
        text = str(raw or "").strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            yield text


def build_parent_hints(
    candidates: Sequence[Any],
    query_meta: Optional[Dict[str, str]] = None,
    resolution: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Describe parent-genre suggestions without accepting any of them.

    ``resolution`` is the authoritative alpha/genre resolution record. Its resolved parent is
    reported as ``accepted_parent``; hints never replace it and never fill it in.
    """
    resolution = resolution if isinstance(resolution, dict) else {}
    accepted_parent = canonical_genre(str(resolution.get("genre") or "")) if resolution.get("state") == "resolved" else ""

    parents: Dict[str, Dict[str, Any]] = {}
    edition_hints: List[Dict[str, Any]] = []
    hdrr_suggestions: List[Dict[str, Any]] = []

    for candidate in candidates:
        provenance, reason = _hint_provenance(candidate, query_meta)
        family = str(
            getattr(candidate, "source_family", "")
            or getattr(candidate, "provider", "")
            or "unknown"
        )
        raw_labels = list(_candidate_labels(candidate))
        if not raw_labels:
            continue
        parent_labels: Dict[str, List[str]] = {}
        sub_labels: Dict[str, List[str]] = {}
        for raw in raw_labels:
            parent = canonical_genre(raw)
            sub = canonical_subgenre(raw)
            if parent:
                parent_labels.setdefault(parent, []).append(raw)
            if sub:
                sub_labels.setdefault(sub, []).append(raw)
        if not parent_labels:
            continue
        # HDRR suggestions are exposed separately, so an artist-derived parent never looks like a
        # release-level catalogue vote.
        if family == "hdrr":
            for sub, raws in sorted(sub_labels.items()):
                hdrr_suggestions.append(
                    {
                        "raw_label": raws[0],
                        "subgenre": sub,
                        "parent": SUBGENRE_PARENT.get(sub, ""),
                        "provenance": provenance,
                        "source_family": family,
                        "source_url": str(getattr(candidate, "url", "") or ""),
                        "identity_provenance": "exact_track_page"
                        if str(getattr(candidate, "match_confidence", "") or "") == "exact"
                        else "artist_only_or_other",
                        "selected": False,
                        "review_status": "suggestion_only",
                        "reason": (
                            "HDRR suggests a specific style; it is shown for review and never "
                            "authorizes a move or an accepted value"
                        ),
                    }
                )
        if provenance == "same_work_edition_hint" and parent_labels:
            edition_hints.append(
                {
                    "source_family": family,
                    "title": str(getattr(candidate, "title", "") or ""),
                    "parents": sorted(parent_labels),
                    "subgenres": sorted(sub_labels),
                    "reason": reason,
                    "borrows_bpm_or_key": False,
                    "note": (
                        "edition-compatible catalogue hint only; BPM and key are never taken from a "
                        "different edition"
                    ),
                }
            )
            continue
        buckets = {"recording_specific": [], "artist_derived": [], "hint_only": []}
        if provenance in buckets:
            buckets[provenance].append(family)
        for parent, raws in parent_labels.items():
            entry = parents.setdefault(
                parent,
                {
                    "parent": parent,
                    "raw_labels": set(),
                    "families": set(),
                    "recording_specific_families": set(),
                    "artist_derived_families": set(),
                    "hint_only_families": set(),
                    "subgenres": set(),
                },
            )
            entry["raw_labels"].update(raws)
            entry["subgenres"].update(sub_labels)
            for bucket, families in buckets.items():
                for fam in families:
                    entry["families"].add(fam)
                    entry[f"{bucket}_families"].add(fam)

    # Collapse a broad label into a specific one only when the broad label appears on the *same*
    # source families as the specific label. This is the Alaguan/Captain Curtis case: one Discogs
    # release tagged "Happy Hardcore + Hardcore" is one vote, not two.
    broad_compatible: Dict[str, List[str]] = {}
    for parent, entry in parents.items():
        for other in parents:
            if parent == other:
                continue
            if _umbrella_relation(parent, other) != "broad":
                continue
            if entry["families"] and entry["families"] <= parents[other]["families"]:
                broad_compatible.setdefault(other, []).append(parent)

    effective = [p for p in parents if p not in {b for values in broad_compatible.values() for b in values}]
    suggestions: List[Dict[str, Any]] = []
    for parent in sorted(effective):
        entry = parents[parent]
        rec_families = sorted(entry["recording_specific_families"])
        independent = len(rec_families)
        if accepted_parent and parent != accepted_parent:
            role = "conflicting_accepted_parent"
        elif broad_compatible.get(parent):
            role = "specific_of_broad_label"
        else:
            role = "candidate"
        suggestions.append(
            {
                "parent": parent,
                "role": role,
                "raw_labels": sorted(entry["raw_labels"]),
                "subgenres": sorted(entry["subgenres"]),
                "source_families": sorted(entry["families"]),
                "recording_specific_families": rec_families,
                "independent_family_count": independent,
                "broad_compatible_labels": sorted(broad_compatible.get(parent, [])),
                "confidence": "suggestion_only",
                "move_authorized": False,
                "reason": (
                    f"shown by {independent} independent recording-specific source "
                    f"{'family' if independent == 1 else 'families'}"
                    if independent
                    else "shown only as a non-recording hint; it cannot authorize metadata or a move"
                ),
            }
        )

    if accepted_parent:
        state = "resolved"
    elif len(suggestions) == 1:
        state = "suggestion"
    elif len(suggestions) > 1:
        state = "conflict"
    else:
        state = "none"

    reasons: List[str] = []
    if state == "conflict":
        reasons.append(
            "independent sources name different parent genres ("
            + ", ".join(s["parent"] for s in suggestions)
            + "); no parent is accepted and no hint may authorize a move"
        )
    elif state == "suggestion":
        reasons.append(
            f"no accepted parent; {suggestions[0]['parent']} is a labelled suggestion only"
        )
    elif state == "none":
        reasons.append("no stored genre hint was found")

    return {
        "policy": PARENT_HINTS_VERSION,
        "state": state,
        "accepted_parent": accepted_parent,
        "primary_suggestion": suggestions[0] if state in ("suggestion", "conflict") else None,
        "suggested_parents": suggestions,
        "hints": {
            parent: {
                "raw_labels": sorted(entry["raw_labels"]),
                "subgenres": sorted(entry["subgenres"]),
                "source_families": sorted(entry["families"]),
                "recording_specific_families": sorted(entry["recording_specific_families"]),
                "broad_compatible_labels": sorted(broad_compatible.get(parent, [])),
            }
            for parent, entry in sorted(parents.items())
        },
        "edition_hints": edition_hints,
        "hdrr_suggestions": hdrr_suggestions,
        "reasons": reasons,
        "move_authorized": False,
    }
