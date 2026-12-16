"""
Field-level decision engine, spreadsheet lock/provenance checks (including columns L/M/P and Q:AA),
credible BPM clustering with corroborated octave reconciliation, granular subgenre verification,
and conservative spreadsheet row planning.
"""
import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ..models import Candidate, TrackMetadata
from ..providers.base import canonical_provider_family
from .acoustic_retirement import candidate_provenance_status, classify_durable_decision
from .artist_rules import (
    ArtistRule,
    DEFAULT_PEYGAN_RULE,
    _classification_matches_list,
    evaluate_artist_rules,
)
from .genre import (
    DEFAULT_HDRR_SUBGENRE_MODE,
    GENERIC_TAGS,
    HARD_DANCE_PARENT_GENRES,
    HDRR_SUBGENRE_MODES,
    SUBGENRE_PARENT,
    canonical_genre,
    canonical_subgenre,
    classify_track_genres,
    is_genre_placeholder,
    is_subgenre_placeholder,
    is_umbrella_club_genre,
    validate_effective_pair,
)
from .matcher import (
    extract_version_tokens,
    format_display_bpm,
    is_valid_bpm,
    is_valid_camelot,
    match_track,
    norm,
    normalize_key_to_camelot,
    parse_artists,
    versions_compatible,
)

# Explicit owner/manual durable states (mirrors field_contract.MANUAL_STATES; kept local to avoid a
# circular import between field_contract and rules).
MANUAL_STATES = frozenset({"USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"})

FIELDS = ["bpm", "key", "genre", "subgenre"]
COL = {"bpm": 4, "key": 5, "genre": 2, "subgenre": 3}
STATE_COL = {"bpm": 18, "key": 19, "genre": 20, "subgenre": 21}
SHEET_STATUS_COL = 11
SHEET_ANALYSIS_CONF_COL = 12
SHEET_NOTES_COL = 15

EXTRA_HEADERS = [
    "Review Star", "Review Reasons", "BPM State", "Key State",
    "Genre State", "Subgenre State", "Metadata Lock JSON",
    "Metadata Evidence Summary", "Last Review UTC", "Review Status", "Secondary Influence",
]

_IMMUTABLE_STATES = ("HIGH_LOCKED", "USER_LOCKED")
_HOLD_STATES = ("REVIEW_HOLD",)
_CONFLICT_STATES = ("CONFLICT", "LOW_CONFLICT", "REJECTED")
_OPEN_FAMILIES = frozenset({"musicbrainz", "embedded", "manual", "artist_rule", "hdrr"})
_ARTIST_DERIVED_GENRE_FAMILIES = frozenset({"wikidata", "hdrr"})
_CREDIBLE_RECORDING_GENRE_FAMILIES = frozenset({"musicbrainz", "discogs", "sonovault"})
_SPOTIFY_CORRELATED_FAMILIES = frozenset({"sonovault", "audiometa", "hdrr"})
_FUZZY_OR_UNVERIFIED_MATCH_KINDS = frozenset({
    "fuzzy",
    "fuzzy_conservative",
    "title_only_unverified",
    "inferred_knowledge_graph",
})


def is_fuzzy_or_unverified_match(candidate: Candidate) -> bool:
    """Return True when candidate match confidence is fuzzy, title-only, or knowledge-graph inferred."""
    mk = (getattr(candidate, "match_confidence", "") or "").strip().lower()
    return bool(mk.startswith("fuzzy") or mk in _FUZZY_OR_UNVERIFIED_MATCH_KINDS)


RECORDING_IDENTITY_ACCEPTED = frozenset({"ISRC supported", "Duration supported"})


def candidate_identity_rejected(candidate: Candidate) -> bool:
    """True when a stored candidate's recording identity is rejected or unverified.

    This is the single identity gate shared by the parent-genre vote, per-field evidence and the
    read-only evidence description. A stored candidate carrying ``Duration conflict`` / ``ISRC
    conflict`` / ``Identity mismatch`` / text-only verification must stay *visible* but may never
    cast an accepted vote: that is what previously let a duration-conflicted Discogs entry resolve
    a parent genre while the same entry was reported as rejected evidence.

    HDRR never supplies ISRC or duration, so an exact track-page match whose genre is HDRR's own
    track-level catalogue genre is treated as recording identity evidence here. Its artist profile
    and fuzzy pages are not.
    """
    status = str(getattr(candidate, "verification", "") or "").strip()
    low = status.casefold()
    fam = candidate.source_family or canonical_provider_family(candidate.provider)
    # Local Acoustic DSP is derived directly from the local file's own audio stream (bound to
    # file_id and content_version), so a legacy filename-in-title 'Identity mismatch' tag on a
    # non-stale local acoustic row is not an external-recording mismatch.
    if fam == "local_acoustic" and not bool(getattr(candidate, "is_stale", False)):
        if low == "identity mismatch":
            return False
    if not status:
        return True
    if "conflict" in low or "mismatch" in low or "review" in low:
        return True
    metadata = candidate.source_metadata or {}
    # HDRR never supplies ISRC or duration. An exact track page whose genre is HDRR's own
    # track-level catalogue genre is recording identity evidence even though the stored
    # verification says "Text only"; its artist profile / fuzzy page is not.
    # Track-page *identity* and *genre provenance* are separate dimensions. An exact HDRR track page
    # verifies identity even when its genre is artist-derived; a fuzzy page or artist-only lookup
    # does not. Rejecting the candidate here would also hide honest evidence.
    if (
        fam == "hdrr"
        and str(candidate.match_confidence or "") == "exact"
        and str(metadata.get("genre_provenance_status") or "") != "track_level_fuzzy_match_hold"
    ):
        return False
    if "text only" in low or "title-only" in low or "inferred" in low:
        return True
    if status in RECORDING_IDENTITY_ACCEPTED:
        return False
    return True


def candidate_identity_accepted(candidate: Candidate) -> bool:
    """Inverse of :func:`candidate_identity_rejected` (named for readability at call sites)."""
    return not candidate_identity_rejected(candidate)


def classify_candidate_genre_provenance(candidate: Candidate) -> str:
    """
    Classify genre provenance of a candidate distinctly from recording identity confidence:
    - `'artist_derived'`: HDRR automated artist radar, Wikidata knowledge graph, or explicit `'artist_derived'`.
    - `'unknown_provenance'`: Explicit `'unknown_provenance'` or unrecognized source family without verified origin.
    - `'recording_specific'`: Demonstrably recording/tracklist-assigned catalogue metadata (`MusicBrainz`, `Discogs`, `SonoVault`, or explicit `'recording_specific'`).
    """
    fam = candidate.source_family or canonical_provider_family(candidate.provider)
    raw_kind = (getattr(candidate, "genre_evidence_kind", "") or "").strip().lower()
    if raw_kind in ("artist_derived", "inferred_knowledge_graph") or fam == "wikidata":
        return "artist_derived"
    if fam == "hdrr" and raw_kind != "recording_specific":
        return "artist_derived"
    if raw_kind == "unknown_provenance":
        return "unknown_provenance"
    if raw_kind == "recording_specific":
        return "recording_specific"
    if fam in _CREDIBLE_RECORDING_GENRE_FAMILIES:
        return "recording_specific"
    return "unknown_provenance"


# v2.1.3 recording-specific parent-genre resolution policy.
#
# A release entry can carry several style tags (Happy Hardcore + Hardcore + Electronic). The old
# resolver collapsed this to a single parent by lexicographic tie-break, which produced an arbitrary
# "Hardcore" proposal for a track whose accepted recording evidence named two different parents.
# This policy never invents an order: one recording-supported parent resolves, several distinct
# parents stay unresolved with the conflict named, and no hint (HDRR artist profile, label, embedded
# tag) can veto or manufacture a recording-supported parent.
GENRE_POLICY_VERSION = "v2.1.3"
GENRE_POLICY_LEGACY = "legacy_v212"
GENRE_RESOLVED = "resolved"
GENRE_PARENT_CONFLICT = "parent_conflict"
GENRE_NO_RECORDING_EVIDENCE = "no_recording_specific_genre"


def recording_specific_parents(
    candidates: List[Candidate], query_meta: Optional[Dict[str, str]] = None
) -> Dict[str, Set[str]]:
    """Map each recording-supported parent genre to the independent source families asserting it.

    Only recording-specific provenance counts. Artist-derived (HDRR artist profile, Wikidata),
    unknown-provenance, fuzzy/unverified and version-incompatible candidates are excluded here and
    reported separately as hints, so a weak hint can neither veto nor create a parent proposal.
    """
    parents: Dict[str, Set[str]] = {}
    for c in candidates:
        if classify_candidate_genre_provenance(c) != "recording_specific":
            continue
        if candidate_identity_rejected(c):
            # Identity-rejected candidates stay visible in the evidence description but never
            # cast a parent-genre vote.
            continue
        if is_fuzzy_or_unverified_match(c):
            continue
        if not _candidate_version_compatible(query_meta, c):
            continue
        fam = c.source_family or canonical_provider_family(c.provider)
        for g in c.genre or []:
            if not isinstance(g, str):
                continue
            parent = canonical_genre(g)
            if parent:
                parents.setdefault(parent, set()).add(fam)
    return parents


def resolve_recording_parent_genre(
    candidates: List[Candidate],
    query_meta: Optional[Dict[str, str]] = None,
    *,
    legacy: bool = False,
) -> Dict[str, Any]:
    """Resolve one parent genre from recording-specific evidence, or report why it is unresolved.

    Returns a JSON-serializable decision record:
      * ``state == resolved``: exactly one parent is supported by recording evidence;
      * ``state == parent_conflict``: several distinct parents are supported (genuine cross-parent
        disagreement, e.g. Happy Hardcore vs Hardcore, or House vs Electro); the parent is left blank
        rather than tie-broken;
      * ``state == no_recording_specific_genre``: nothing recording-specific supports a parent.

    ``legacy=True`` reproduces the v2.1.2 behaviour (weighted votes with a lexical tie-break) so an
    offline preview can show before/after decisions without rewriting history.
    """
    parents = recording_specific_parents(candidates, query_meta)
    detail = {name: sorted(fams) for name, fams in sorted(parents.items())}
    if legacy:
        return {
            "policy": GENRE_POLICY_LEGACY,
            "state": "legacy_weighted",
            "genre": "",
            "parents": detail,
            "families": sorted({f for fams in parents.values() for f in fams}),
            "reason": "legacy weighted resolver (lexical tie-break; retained for before/after preview only)",
        }
    if len(parents) == 1:
        genre = next(iter(parents))
        return {
            "policy": GENRE_POLICY_VERSION,
            "state": GENRE_RESOLVED,
            "genre": genre,
            "parents": detail,
            "families": sorted(parents[genre]),
            "reason": f"recording-specific catalogue evidence supports parent genre {genre}",
        }
    if len(parents) > 1:
        names = sorted(parents)
        return {
            "policy": GENRE_POLICY_VERSION,
            "state": GENRE_PARENT_CONFLICT,
            "genre": "",
            "parents": detail,
            "families": sorted({f for fams in parents.values() for f in fams}),
            "reason": (
                "recording-specific evidence names multiple parent genres ("
                + ", ".join(names)
                + "); parent unresolved, release-level multi-genre tags are not independent confirmation"
            ),
        }
    return {
        "policy": GENRE_POLICY_VERSION,
        "state": GENRE_NO_RECORDING_EVIDENCE,
        "genre": "",
        "parents": {},
        "families": [],
        "reason": "no recording-specific genre evidence",
    }


def _candidate_version_compatible(query_meta: Optional[Dict[str, str]], candidate: Candidate) -> bool:
    """Verify exact version/edition compatibility between track identity and candidate title."""
    if not query_meta:
        return True
    q_title = str(query_meta.get("title") or "").strip()
    q_artist = str(query_meta.get("artist") or "").strip()
    c_title = str(candidate.title or "").strip()
    if not q_title or not c_title:
        return True
    if q_artist and match_track(q_artist, q_title, c_title, candidate.artists or []):
        return True
    id_conf = str(query_meta.get("identity_confidence") or "")
    id_orig = str(query_meta.get("identity_origin") or "")
    if q_artist and (id_conf == "filename_ambiguous" or id_orig in ("filename fallback", "filename_hint")):
        if match_track(q_title, q_artist, c_title, candidate.artists or []):
            return True
    return versions_compatible(q_title, c_title)


def enrich_candidate_evidence_metadata(
    candidate: Candidate,
    query_meta: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Extract structured, JSON-serializable provenance and taxonomy metadata for a candidate,
    preserving raw labels, normalized taxonomy, source URL, source family, version/remixer,
    identity verification, genre provenance, and evidence origin distinctly.
    """
    fam = candidate.source_family or canonical_provider_family(candidate.provider)
    raw_labels = list(dict.fromkeys(str(g).strip() for g in (candidate.raw_source_genre or candidate.genre or []) if str(g).strip()))
    norm_parents = list(dict.fromkeys(cg for g in (candidate.genre or []) if isinstance(g, str) and (cg := canonical_genre(g))))
    norm_subs = list(dict.fromkeys(cs for g in (candidate.genre or []) if isinstance(g, str) and (cs := canonical_subgenre(g))))
    _, v_tokens, remixer = extract_version_tokens(candidate.title or "")
    smeta = dict(candidate.source_metadata or {})
    origin_defaults = {
        "musicbrainz": "musicbrainz_recording",
        "discogs": "discogs_release_tracklist",
        "sonovault": "sonovault_track_catalogue",
        "audiometa": "audiometa_audio_features",
        "hdrr": "hdrr_automated_artist_radar",
        "wikidata": "wikidata_knowledge_graph",
        "local_acoustic": "first_party_local_acoustic_dsp",
    }
    ev_origin = str(smeta.get("evidence_origin") or origin_defaults.get(fam, f"{fam}_catalogue"))
    m_conf = (candidate.match_confidence or "").strip() or (
        "exact" if (candidate.verification or "") in ("ISRC supported", "Duration supported") else "text_only"
    )
    return {
        "provider": candidate.provider,
        "source_family": fam,
        "url": candidate.url or "",
        "identity_verification": candidate.verification or "Text only",
        "match_confidence": m_conf,
        "version_compatible": _candidate_version_compatible(query_meta, candidate),
        "version_tokens": sorted(v_tokens),
        "remixer_norm": remixer or "",
        "genre_provenance": classify_candidate_genre_provenance(candidate),
        "raw_labels": raw_labels,
        "normalized_taxonomy": {
            "genres": norm_parents,
            "subgenres": norm_subs,
        },
        "evidence_origin": ev_origin,
        "isrc": candidate.isrc or "",
        "title": candidate.title or "",
        "artists": list(candidate.artists or []),
        "identity_accepted": candidate_identity_accepted(candidate),
        "identity_reasons": (["identity_rejected"] if candidate_identity_rejected(candidate) else [])
        + (
            [f"match_{m_conf}"]
            if is_fuzzy_or_unverified_match(candidate)
            else []
        )
        + ([] if _candidate_version_compatible(query_meta, candidate) else ["edition_incompatible"]),
    }


DEFAULT_HDRR_SUBGENRE_POLICY: Dict[str, Any] = {
    "mode": DEFAULT_HDRR_SUBGENRE_MODE,
    "artist_exceptions": (),
}


def hdrr_policy_from_config(config: Any) -> Dict[str, Any]:
    """Read the configurable HDRR subgenre policy once, so every surface resolves it identically."""
    mode = str(config.get("HDRR_SUBGENRE_MODE", DEFAULT_HDRR_SUBGENRE_MODE) or "").strip().lower()
    if mode not in HDRR_SUBGENRE_MODES:
        mode = DEFAULT_HDRR_SUBGENRE_MODE
    raw_exceptions = str(config.get("HDRR_ARTIST_EXCEPTIONS", "") or "")
    return {
        "mode": mode,
        "artist_exceptions": [x.strip() for x in raw_exceptions.split(",") if x.strip()],
    }


def evaluate_hdrr_subgenre_policy(
    *,
    meta: TrackMetadata,
    candidates: List[Candidate],
    parent_genre: str,
    proposed_subgenre: str,
    query_meta: Optional[Dict[str, str]] = None,
    policy: Optional[Dict[str, Any]] = None,
    parent_trusted: bool = True,
) -> Dict[str, Any]:
    """Apply the configurable HDRR-first subgenre policy for harder dance styles.

    HDRR is preferred only inside :data:`HARD_DANCE_PARENT_GENRES`. A MEDIUM preferred-subgenre
    promotion needs **all** of: an exact HDRR track page, a configured specific subgenre whose
    taxonomy parent equals the accepted parent, an accepted parent, no material subgenre conflict
    from recording evidence, and no per-artist advisory exception. Artist-derived provenance is
    reported honestly and allowed under this policy, but never silently relabelled as
    recording-specific; recording-specific evidence keeps its normal, stronger path.

    Artist-only lookups, fuzzy/ambiguous pages, absent responses and conflicts stay LOW/review.
    A missing HDRR response is never converted into a guessed genre.
    """
    cfg = dict(DEFAULT_HDRR_SUBGENRE_POLICY)
    if isinstance(policy, dict):
        cfg.update(policy)
    mode = str(cfg.get("mode") or DEFAULT_HDRR_SUBGENRE_MODE).strip().lower()
    if mode not in HDRR_SUBGENRE_MODES:
        mode = DEFAULT_HDRR_SUBGENRE_MODE
    exceptions = [str(x).strip() for x in (cfg.get("artist_exceptions") or []) if str(x).strip()]

    result: Dict[str, Any] = {
        "mode": mode,
        "enabled": mode != "off",
        "eligible": False,
        "selected": False,
        "subgenre": "",
        "parent": parent_genre,
        "provenance": "",
        "identity_provenance": "not_invoked",
        "genre_provenance_status": "",
        "identity_reasons": [],
        "confidence_policy": "",
        "raw_labels": [],
        "source_url": "",
        "reason": "",
        "conflict_reason": "",
        "artist_exception": "",
        "lookup_provenance": "",
        "from_cache": False,
        "request_made": False,
        "suggested_subgenre": "",
        "suggested_parent": "",
        "suggested_provenance": "",
        "suggested_source_url": "",
        "suggested_raw_labels": [],
        "parent_trusted": bool(parent_trusted),
    }
    if mode == "off":
        result["reason"] = "HDRR subgenre policy disabled (HDRR_SUBGENRE_MODE=off)"
        return result

    hdrr = [
        c
        for c in candidates
        if (c.source_family or canonical_provider_family(c.provider)) == "hdrr"
    ]
    if not hdrr:
        result["identity_provenance"] = "no_stored_match"
        result["reason"] = (
            "no stored HDRR evidence; a missing response is never converted into a genre"
        )
        return result

    exact = [c for c in hdrr if str(c.match_confidence or "") == "exact"]
    if not exact:
        result["identity_provenance"] = (
            "ambiguous_or_no_match"
            if any(str(c.match_confidence or "").startswith("fuzzy") for c in hdrr)
            else "artist_only"
        )
        result["reason"] = "HDRR identity is not an exact track page; suggestion held for review"
        return result

    chosen: Optional[Candidate] = None
    chosen_sub = ""
    suggestion_sub = ""
    suggestion_candidate: Optional[Candidate] = None
    identity_rejected_count = 0
    for candidate in exact:
        metadata = candidate.source_metadata or {}
        if str(metadata.get("genre_provenance_status") or "") == "track_level_fuzzy_match_hold":
            continue
        if candidate_identity_rejected(candidate):
            identity_rejected_count += 1
            continue
        if not _candidate_version_compatible(query_meta, candidate):
            continue
        for raw in list(candidate.genre or []) + list(candidate.raw_source_genre or []):
            sub = canonical_subgenre(str(raw))
            if not sub:
                continue
            # Keep the first specific classification as a review suggestion even when the
            # accepted parent is blank or different, so a real HDRR signal is never hidden.
            if not suggestion_sub:
                suggestion_sub, suggestion_candidate = sub, candidate
            if SUBGENRE_PARENT.get(sub) == parent_genre:
                chosen, chosen_sub = candidate, sub
                break
        if chosen is not None:
            break
    result["suggested_subgenre"] = suggestion_sub
    result["suggested_parent"] = SUBGENRE_PARENT.get(suggestion_sub, "")
    if suggestion_candidate is not None:
        s_meta = suggestion_candidate.source_metadata or {}
        result["suggested_provenance"] = classify_candidate_genre_provenance(suggestion_candidate)
        result["suggested_source_url"] = suggestion_candidate.url or ""
        result["suggested_raw_labels"] = list(
            dict.fromkeys(
                str(g).strip()
                for g in list(suggestion_candidate.raw_source_genre or [])
                + list(suggestion_candidate.genre or [])
                if str(g).strip()
            )
        )
        result["lookup_provenance"] = str(s_meta.get("lookup_provenance") or "")
    if not parent_trusted:
        # A provisional/legacy cell (or an embedded tag) is not an accepted parent. It may be named
        # in the explanation, but it must never make HDRR eligibility look satisfied.
        result["identity_provenance"] = "exact_track_page"
        result["reason"] = (
            "no accepted parent genre; "
            + (f"the provisional value {parent_genre!r} is not recording evidence" if parent_genre else "none is available")
            + "; HDRR cannot authorize a subgenre on its own"
        )
        return result
    if chosen is None:
        if not suggestion_sub and identity_rejected_count > 0:
            result["identity_provenance"] = "identity_rejected"
            result["reason"] = (
                "HDRR candidate rejected due to recording identity/ISRC conflict; held for review"
            )
            return result
        result["identity_provenance"] = "exact_track_page"
        if suggestion_sub:
            result["provenance"] = result["suggested_provenance"]
            result["source_url"] = result["suggested_source_url"]
            result["raw_labels"] = result["suggested_raw_labels"]
            if not parent_genre:
                result["reason"] = (
                    f"exact HDRR track page suggests the specific subgenre {suggestion_sub}, but no "
                    "accepted parent genre authorizes promotion; suggestion is shown for review only"
                )
            else:
                result["reason"] = (
                    f"exact HDRR track page suggests {suggestion_sub}, whose taxonomy parent "
                    f"{result['suggested_parent'] or 'unknown'} does not match accepted parent {parent_genre}"
                )
        else:
            result["reason"] = (
                "exact HDRR track page carries no configured specific subgenre under the accepted parent"
            )
        return result

    metadata = chosen.source_metadata or {}
    result["provenance"] = classify_candidate_genre_provenance(chosen)
    result["identity_provenance"] = "exact_track_page"
    result["genre_provenance_status"] = str(metadata.get("genre_provenance_status") or "")
    result["identity_reasons"] = ["exact_track_page", result["provenance"]]
    result["raw_labels"] = list(
        dict.fromkeys(
            str(g).strip()
            for g in list(chosen.raw_source_genre or []) + list(chosen.genre or [])
            if str(g).strip()
        )
    )
    result["source_url"] = chosen.url or ""
    result["lookup_provenance"] = str(metadata.get("lookup_provenance") or "")
    result["from_cache"] = bool(metadata.get("from_cache"))
    result["request_made"] = bool(metadata.get("request_made"))
    result["subgenre"] = chosen_sub

    if not parent_genre:
        result["reason"] = "no accepted parent genre; HDRR cannot authorize a subgenre on its own"
        return result
    if canonical_genre(parent_genre) not in HARD_DANCE_PARENT_GENRES:
        result["reason"] = (
            f"parent {parent_genre} is outside the configured hard-dance HDRR domain"
        )
        return result
    if proposed_subgenre == "CONFLICT":
        result["conflict_reason"] = (
            "recording evidence disagrees on subgenre; HDRR does not arbitrate a conflict"
        )
        result["reason"] = result["conflict_reason"]
        return result
    if proposed_subgenre:
        result["reason"] = "recording-supported subgenre already accepted; HDRR suggestion not needed"
        return result

    parsed = set(parse_artists(meta.artist or ""))
    exception_by_norm = {norm(x): x for x in exceptions}
    for artist in parsed:
        if artist in exception_by_norm:
            name = exception_by_norm[artist]
            result["artist_exception"] = name
            result["reason"] = (
                f"artist advisory exception '{name}' prevents an automatic HDRR subgenre"
            )
            return result

    competing = sorted(
        {
            value
            for value, _family, _verification in candidate_field_values(
                candidates, "subgenre", parent_genre=parent_genre, query_meta=query_meta
            )
            if value != chosen_sub
        }
    )
    if competing:
        result["conflict_reason"] = (
            "recording-supported subgenre disagrees (" + ", ".join(competing) + ")"
        )
        result["reason"] = result["conflict_reason"]
        return result

    result["eligible"] = True
    if mode == "hold":
        result["confidence_policy"] = "LOW"
        result["reason"] = "HDRR preferred subgenre held for review (HDRR_SUBGENRE_MODE=hold)"
        return result
    result["selected"] = True
    result["confidence_policy"] = "MEDIUM"
    provenance_label = (
        "recording-specific" if result["provenance"] == "recording_specific" else "artist-derived"
    )
    result["reason"] = (
        "HDRR preferred subgenre policy: exact track page, "
        f"{provenance_label} classification, parent {parent_genre} accepted, no material conflict"
    )
    return result


def canonical_evidence(
    candidates: List[Candidate],
    proposal: Dict[str, Any],
) -> Dict[str, List[Dict[str, Any]]]:
    """Describe accepted vs rejected evidence from the authoritative proposal.

    Every read-only surface (``resolve-preview``, ``diagnose``, coverage exports and sheet previews)
    must describe the same stored candidates the same way. Deriving this list ad hoc in each command
    is what produced "resolved from Discogs" alongside an empty ``evidence_used`` list.

    Accepted entries are candidates whose recording identity is accepted, whose edition is
    compatible, that carry recording-specific provenance and that supplied a value the proposal
    actually used. Rejected entries keep identity-rejected, fuzzy, edition-incompatible,
    artist-derived and unknown-provenance candidates visible with the reason they could not vote.
    """
    records = proposal.get("candidate_evidence")
    if not isinstance(records, list):
        records = [
            enrich_candidate_evidence_metadata(c, query_meta=proposal.get("_query_meta"))
            for c in candidates
        ]
    resolution = proposal.get("genre_resolution") or {}
    accepted_parents = set((resolution.get("parents") or {}).keys())
    resolved_parent = str(proposal.get("genre") or "")
    accepted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, str]] = set()
    for ev in records:
        taxonomy = ev.get("normalized_taxonomy") or {}
        parents = [p for p in (taxonomy.get("genres") or []) if p]
        subgenres = [s for s in (taxonomy.get("subgenres") or []) if s]
        base = {
            "provider": ev.get("provider", ""),
            "source_family": ev.get("source_family", ""),
            "title": ev.get("title", ""),
            "artists": list(ev.get("artists") or []),
            "url": ev.get("url", ""),
            "raw_labels": list(ev.get("raw_labels") or []),
            "normalized_parents": parents,
            "normalized_subgenres": subgenres,
            "identity_verification": ev.get("identity_verification", ""),
            "identity_accepted": bool(ev.get("identity_accepted")),
            "identity_reasons": list(ev.get("identity_reasons") or []),
            "match_confidence": ev.get("match_confidence", ""),
            "genre_provenance": ev.get("genre_provenance", ""),
            "version_compatible": bool(ev.get("version_compatible", True)),
            "evidence_origin": ev.get("evidence_origin", ""),
        }
        reason = ""
        if not base["identity_accepted"]:
            reason = "identity_rejected"
        elif not base["version_compatible"]:
            reason = "edition_incompatible"
        elif is_fuzzy_or_unverified_match_for_record(ev):
            reason = "fuzzy_or_unverified_match_hint_only"
        elif base["genre_provenance"] == "artist_derived":
            reason = "artist_derived_provenance_hint_only"
        elif base["genre_provenance"] == "unknown_provenance":
            reason = "unknown_genre_provenance_hint_only"
        elif not parents and not subgenres:
            reason = "no_taxonomy_value"
        policy = proposal.get("hdrr_subgenre_policy") or {}
        policy_sub = str(policy.get("subgenre") or "")
        policy_applies = bool(
            policy.get("selected") and base["source_family"] == "hdrr" and policy_sub in subgenres
        )
        if policy_applies:
            # Accepted under the explicit HDRR preferred-subgenre policy, not as a parent vote.
            reason = ""
        if reason:
            key = (base["source_family"], base["title"], reason)
            if key not in seen:
                seen.add(key)
                rejected.append({**base, "reason": reason})
            continue
        contributed_parents = sorted(p for p in parents if p in accepted_parents)
        accepted.append(
            {
                **base,
                "contributed_parents": contributed_parents,
                "contributed_parent": bool(contributed_parents),
                "contributed_subgenre": policy_sub if policy_applies else "",
                "accepted_via": "hdrr_preferred_subgenre" if policy_applies else "recording_specific",
                "resolved_parent": resolved_parent,
            }
        )
    return {"used": accepted, "rejected": rejected}


def is_fuzzy_or_unverified_match_for_record(record: Dict[str, Any]) -> bool:
    """Match-confidence gate for an already-enriched evidence record (no Candidate needed)."""
    mk = str(record.get("match_confidence") or "").strip().lower()
    return bool(mk.startswith("fuzzy") or mk in _FUZZY_OR_UNVERIFIED_MATCH_KINDS)


def independent_genre_family_count(families: Set[str]) -> int:
    """
    Count genuinely independent catalogue source families for genre/subgenre confirmation.
    Collapses correlated Spotify-ecosystem families (`sonovault`, `audiometa`, `hdrr`) into at most
    one confirmation bucket so correlated upstream metadata never masquerades as independent agreement.
    """
    buckets: Set[str] = set()
    for fam in families:
        if fam in _SPOTIFY_CORRELATED_FAMILIES:
            buckets.add("spotify_ecosystem")
        elif fam and fam != "wikidata":
            buckets.add(fam)
    return len(buckets)
UPTEMPO_OCTAVE_GENRES = frozenset({
    "Hardstyle", "Hardcore", "Happy Hardcore", "Techno", "Drum & Bass", "Jungle",
    "House", "Trance", "UK Garage", "Hard Bounce", "Bassline", "Breakbeat",
    "Electro", "Dubstep", "Trap",
})


def strip_automated_vault_audit_notes(notes_text: Any) -> str:
    """Strip automated '[Vault audit ...]' footers so human override notes in Col P are isolated cleanly."""
    if not notes_text:
        return ""
    lines = [
        ln.strip()
        for ln in str(notes_text).splitlines()
        if ln.strip() and not re.match(r"^\[vault\s+audit\b", ln.strip(), flags=re.IGNORECASE)
    ]
    return "\n".join(lines)


def inspect_sheet_row_semantics(row: List[Any]) -> Dict[str, Any]:
    """
    Inspect existing Tracks columns L (Processing Status), M (Analysis Confidence), and P (Notes / Override)
    to extract human verification locks, deliberate review holds, and row-level double-check flags.
    """
    padded = [str(x or "").strip() for x in row] + [""] * max(0, 16 - len(row))
    raw_genre, raw_sub, raw_bpm, raw_key = padded[2], padded[3], padded[4], padded[5]
    proc_status = padded[SHEET_STATUS_COL].upper()
    anal_conf = padded[SHEET_ANALYSIS_CONF_COL]
    human_notes = strip_automated_vault_audit_notes(padded[SHEET_NOTES_COL])

    m_low = anal_conf.casefold()
    p_low = human_notes.casefold()
    combined_mp = f"{m_low}\n{p_low}"

    field_locks: Dict[str, Dict[str, str]] = {}
    field_holds: Dict[str, Dict[str, str]] = {}
    row_flags: List[str] = []

    # 1. Processing Status == MOVED / ANALYSED locks verified populated fields
    if proc_status in ("MOVED", "ANALYSED"):
        if raw_genre and not is_genre_placeholder(raw_genre):
            field_locks["genre"] = {"state": "USER_LOCKED", "reason": f"sheet status {proc_status}", "source": "sheet_human"}
        if raw_sub and not is_subgenre_placeholder(raw_sub) and "(provisional)" not in raw_sub.casefold():
            field_locks["subgenre"] = {"state": "USER_LOCKED", "reason": f"sheet status {proc_status}", "source": "sheet_human"}
        if is_valid_bpm(raw_bpm):
            field_locks["bpm"] = {"state": "USER_LOCKED", "reason": f"sheet status {proc_status}", "source": "sheet_human"}
        if is_valid_camelot(normalize_key_to_camelot(raw_key)):
            field_locks["key"] = {"state": "USER_LOCKED", "reason": f"sheet status {proc_status}", "source": "sheet_human"}

    # 2. Analysis Confidence / Notes explicit human BPM & Key verification locks
    if is_valid_bpm(raw_bpm) and any(
        kw in combined_mp for kw in ("bpm high", "bpm/key high", "source bpm verified", "verified bpm")
    ):
        field_locks.setdefault(
            "bpm",
            {"state": "USER_LOCKED", "reason": "human verified BPM in Analysis Confidence/Notes", "source": "sheet_human"},
        )

    if is_valid_camelot(normalize_key_to_camelot(raw_key)) and any(
        kw in combined_mp for kw in ("bpm/key high", "key high", "existing key retained", "verified key")
    ):
        field_locks.setdefault(
            "key",
            {"state": "USER_LOCKED", "reason": "human verified key in Analysis Confidence/Notes", "source": "sheet_human"},
        )

    # 3. Deliberate human withholds & unresolved conflicts in Col M / Col P
    if not raw_key and (
        any(
            kw in combined_mp
            for kw in (
                "key withheld",
                "omit key",
                "key conflict",
                "key conflicts",
                "key conflicting",
                "key unconfirmed",
                "key not confirmed",
                "no reliable key",
            )
        )
        or (proc_status == "REVIEW" and "key pending" in combined_mp)
    ):
        field_holds["key"] = {
            "state": "REVIEW_HOLD",
            "reason": "human note withheld/conflicting key",
            "source": "sheet_human",
        }
        row_flags.append("human_key_withheld_or_conflicting")

    if ("genre " in p_low and "inconsistent" in p_low) or any(
        kw in combined_mp for kw in ("genre conflict", "genre/key conflict", "key/genre conflict")
    ):
        field_holds["genre"] = {
            "state": "REVIEW_HOLD",
            "reason": "human note genre conflict hold",
            "source": "sheet_human",
        }
        row_flags.append("human_genre_conflict_hold")

    if any(
        kw in combined_mp
        for kw in (
            "potential duplicate",
            "suspected duplicate",
            "possible duplicate",
            "exact duplicate",
            "duplicate-release",
            "duplicate encoding",
            "duplicate unresolved",
        )
    ):
        row_flags.append("potential_duplicate_hold")
    if any(kw in combined_mp for kw in ("keep source in import", "do not rename or move")):
        row_flags.append("keep_in_source_hold")
    if proc_status == "REVIEW":
        row_flags.append("sheet_status_review_hold")

    return {
        "field_locks": field_locks,
        "field_holds": field_holds,
        "row_flags": row_flags,
        "human_notes": human_notes,
        "processing_status": proc_status,
        "analysis_confidence": anal_conf,
    }


def candidate_field_values(
    candidates: List[Candidate],
    field: str,
    parent_genre: str = "",
    query_meta: Optional[Dict[str, str]] = None,
) -> List[Tuple[Any, str, str]]:
    """
    Extract validated candidate values supported by exact version-compatible ISRC or duration recording matching.
    - Separates recording identity confidence from genre provenance (`recording_specific` vs `artist_derived` / `unknown_provenance`).
    - Excludes fuzzy matches, version-incompatible matches, inferred knowledge-graph hints, and text-only hits.
    - Never infers BPM, key, or duration from HDRR where unavailable.
    Returns: list of (normalized_value, independent_source_family, verification_status)
    """
    out: List[Tuple[Any, str, str]] = []
    for c in candidates:
        v_status = c.verification or ""
        family = c.source_family or canonical_provider_family(c.provider)
        if candidate_identity_rejected(c):
            continue
        # HDRR publishes a per-track catalogue genre. Where that item is an exact recording match
        # without an ISRC/version/identity conflict, it is admissible for genre/subgenre only.
        track_level_hdrr_genre = (
            family == "hdrr"
            and field in ("genre", "subgenre")
            and classify_candidate_genre_provenance(c) == "recording_specific"
            and (c.source_metadata or {}).get("genre_provenance_status") == "track_level_catalogue_genre"
            and (c.match_confidence or "") == "exact"
        )
        local_acoustic_self = (
            family == "local_acoustic"
            and field in ("bpm", "key")
            and not bool(getattr(c, "is_stale", False))
            and v_status.casefold() == "identity mismatch"
        )
        if (
            v_status not in ("ISRC supported", "Duration supported")
            and not track_level_hdrr_genre
            and not local_acoustic_self
        ):
            continue
        if family == "wikidata":
            continue
        if is_fuzzy_or_unverified_match(c):
            continue
        if not _candidate_version_compatible(query_meta, c):
            continue
        if family == "hdrr" and field in ("bpm", "key", "duration"):
            continue

        if field == "bpm":
            val = getattr(c, "bpm", None)
            try:
                v_num = round(float(val), 2)
            except (ValueError, TypeError):
                continue
            if not is_valid_bpm(v_num):
                continue
            out.append((v_num, family, v_status))
        elif field == "key":
            raw_k = getattr(c, "key", None)
            norm_k = normalize_key_to_camelot(raw_k)
            if not is_valid_camelot(norm_k):
                continue
            out.append((norm_k, family, v_status))
        elif field == "genre":
            if classify_candidate_genre_provenance(c) != "recording_specific":
                continue
            cand_genres = {
                canonical_genre(g)
                for g in (c.genre or [])
                if isinstance(g, str) and norm(g) not in GENERIC_TAGS
            } - {""}
            if len(cand_genres) == 1:
                out.append((next(iter(cand_genres)), family, v_status))
        elif field == "subgenre":
            if classify_candidate_genre_provenance(c) != "recording_specific":
                continue
            cand_subs = {
                sub
                for g in (c.genre or [])
                if isinstance(g, str)
                and (sub := canonical_subgenre(g))
                and (not parent_genre or SUBGENRE_PARENT.get(sub) == parent_genre)
            }
            if len(cand_subs) == 1:
                out.append((next(iter(cand_subs)), family, v_status))
    return out


#: Canonical shape of one stored BPM measurement (the ``raw_measurements`` output contract).
#: Every consumer reads ``raw_bpm``; a measurement entry is never a bare number.
BPM_MEASUREMENT_FAMILY_KEY = "family"
BPM_MEASUREMENT_VALUE_KEY = "raw_bpm"
BPM_MEASUREMENT_VERIFICATION_KEY = "verification"


def bpm_measurement_value(measurement: Any) -> Optional[float]:
    """Return the numeric BPM carried by one stored ``raw_measurements`` entry, else ``None``.

    ``cluster_bpm_candidates`` stores structured measurements
    (``{"family": ..., "raw_bpm": ..., "verification": ...}``), not bare floats, so consumers must
    read ``raw_bpm`` instead of coercing the entry itself. A bare number or a numeric string is
    still accepted for evidence serialised by an older release. Anything else -- a mapping without
    ``raw_bpm``, ``None``, a non-numeric string, NaN or infinity -- returns ``None`` so the caller
    can report the entry as excluded evidence instead of inventing a value.
    """
    if isinstance(measurement, Mapping):
        measurement = measurement.get(BPM_MEASUREMENT_VALUE_KEY)
    if isinstance(measurement, bool) or not isinstance(measurement, (int, float, str)):
        return None
    try:
        value = float(measurement)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value


def cluster_bpm_candidates(
    candidates: List[Candidate],
    meta: Optional[TrackMetadata] = None,
    parent_genre: str = "",
    subgenre: str = "",
    query_meta: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Cluster recording-verified BPM measurements and resolve half/double tempo ONLY when
    corroborated by track-specific evidence on uptempo DJ genres:
    - Direct cluster: values rounding to the SAME integer BPM (`int(round(v))`) with spread <= 0.5 BPM.
      (e.g. 151.9 + 152.0 -> 152 HIGH; 150.0 vs 151.0 -> 2 distinct clusters -> CONFLICT).
    - Octave corroboration: ONLY when `parent_genre` is in `UPTEMPO_OCTAVE_GENRES` and `subgenre != 'Slowtempo'`,
      if a slow cluster (60..107.5 BPM) co-occurs on the SAME track with a full-time DJ tempo cluster
      (118..215 BPM) where |slow * 2 - fast| <= 1.0 (or with this track's own embedded 2x BPM tag),
      resolves to the full-time integer BPM with `octave_adjusted=True` while preserving all raw float
      measurements and provenance.
    - Never auto-doubles uncorroborated slow tempos or non-DJ genres (Pop, Rock, Country, etc.);
      keeps genuine slow-tempo Hardstyle intact.

    Contract: every entry of ``raw_measurements`` is a structured measurement
    ``{"family", "raw_bpm", "verification"}``. Consumers read the number through
    :func:`bpm_measurement_value`; they must never call ``float()`` on the entry itself.
    """
    q_meta = query_meta
    if q_meta is None and meta is not None:
        q_meta = {
            "artist": meta.artist,
            "title": meta.title,
            "identity_origin": meta.identity_origin,
            "identity_confidence": meta.identity_confidence,
        }
    matched = candidate_field_values(candidates, "bpm", query_meta=q_meta)
    raw_measurements = [
        {"family": fam, "raw_bpm": v_num, "verification": v_st}
        for v_num, fam, v_st in matched
    ]
    if not matched:
        return {
            "status": "missing",
            "display_int": None,
            "families": set(),
            "direct_families": set(),
            "octave_adjusted": False,
            "raw_measurements": [],
        }

    by_int: Dict[int, List[Tuple[float, str, str]]] = {}
    for v_num, fam, v_st in matched:
        by_int.setdefault(int(round(v_num)), []).append((v_num, fam, v_st))

    clusters: List[Dict[str, Any]] = []
    for int_bpm, items in sorted(by_int.items()):
        vals = [x[0] for x in items]
        if max(vals) - min(vals) > 0.5:
            # Spread within integer bucket exceeds 0.5 BPM -> split conflicting raw values
            for v_num, fam, v_st in items:
                clusters.append({
                    "int_bpm": int_bpm,
                    "mean": v_num,
                    "vals": [v_num],
                    "families": {fam},
                    "direct_families": {fam},
                })
        else:
            clusters.append({
                "int_bpm": int_bpm,
                "mean": sum(vals) / len(vals),
                "vals": vals,
                "families": {x[1] for x in items},
                "direct_families": {x[1] for x in items},
            })

    allow_octave = bool(parent_genre in UPTEMPO_OCTAVE_GENRES and subgenre != "Slowtempo")

    # Case 1: Exactly 2 candidate clusters that form a corroborated 0.5x <-> 2x octave pair
    if len(clusters) == 2 and allow_octave:
        c_slow, c_fast = sorted(clusters, key=lambda c: c["mean"])
        if (
            60.0 <= c_slow["mean"] <= 107.5
            and 118.0 <= c_fast["mean"] <= 215.0
            and abs(c_slow["mean"] * 2.0 - c_fast["mean"]) <= 1.0
        ):
            combined_fams = c_fast["families"] | c_slow["families"]
            return {
                "status": "resolved",
                "display_int": int(round(c_fast["mean"])),
                "families": combined_fams,
                "direct_families": set(c_fast["direct_families"]),
                "octave_adjusted": True,
                "raw_measurements": raw_measurements,
            }

    if len(clusters) > 1:
        return {
            "status": "conflict",
            "display_int": None,
            "families": {fam for _, fam, _ in matched},
            "direct_families": set(),
            "octave_adjusted": False,
            "raw_measurements": raw_measurements,
        }

    # Single unanimous candidate cluster
    only = clusters[0]
    if allow_octave and meta is not None and meta.embedded_bpm and 65.0 <= only["mean"] <= 107.5:
        try:
            emb_val = float(meta.embedded_bpm)
        except ValueError:
            emb_val = 0.0
        if 130.0 <= emb_val <= 215.0 and abs(only["mean"] * 2.0 - emb_val) <= 1.0:
            raw_with_emb = raw_measurements + [{"family": "embedded", "raw_bpm": round(emb_val, 2), "verification": "local_tag"}]
            return {
                "status": "resolved",
                "display_int": int(round(emb_val)),
                "families": set(only["families"]),
                "direct_families": set(),  # Keep MEDIUM (provisional + star) since 2x came from local tag corroboration
                "octave_adjusted": True,
                "raw_measurements": raw_with_emb,
            }

    return {
        "status": "resolved",
        "display_int": int(round(only["mean"])),
        "families": set(only["families"]),
        "direct_families": set(only["direct_families"]),
        "octave_adjusted": False,
        "raw_measurements": raw_measurements,
    }


def build_track_proposal(
    meta: TrackMetadata,
    candidates: List[Candidate],
    artist_rules: Optional[List[ArtistRule]] = None,
    file_id: str = "",
    genre_policy: str = GENRE_POLICY_VERSION,
    hdrr_policy: Optional[Dict[str, Any]] = None,
    user_overrides: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Build unified metadata proposal from recording-supported provider candidates, HDRR artist-derived
    catalogue provenance, configurable `Artist_Rules`, and local metadata.
    - Normalizes verified/proposed BPM to integer display while retaining raw float measurements & provenance.
    - Resolves recording-supported granular subgenres within the approved SUBGENRE_PARENT taxonomy.
    - Preserves original HDRR classifications (`hdrr_raw_genres`) separately from normalized MusicVault
      classifications and NEVER lets HDRR or `Artist_Rules` preferences independently elevate to MEDIUM/HIGH.
    """
    active_rules = list(artist_rules) if artist_rules is not None else [DEFAULT_PEYGAN_RULE]
    # Hard retirement of acoustic evidence (v2.2.10): acoustic candidates and candidates with
    # unknown provenance are removed centrally before any resolution. They are recorded as retired
    # hints, never deleted from storage.
    retired_evidence_records: List[Dict[str, Any]] = []
    _kept_candidates: List[Candidate] = []
    for _cand in candidates or []:
        _status = candidate_provenance_status(_cand)
        if _status.get("hold"):
            retired_evidence_records.append({
                "provider": str(getattr(_cand, "provider", "") or ""),
                "source_family": str(getattr(_cand, "source_family", "") or ""),
                "reason": str(_status.get("code") or ""),
                "classification": str(_status.get("status") or ""),
                "value_bpm": getattr(_cand, "bpm", None),
                "value_key": getattr(_cand, "key", None),
                "retired": True,
            })
        else:
            _kept_candidates.append(_cand)
    candidates = _kept_candidates
    query_meta = {
        "artist": meta.artist or "",
        "title": meta.title or "",
        "identity_origin": meta.identity_origin or "",
        "identity_confidence": meta.identity_confidence or "",
        # Used only for the documented edition-hint duration tolerance; never for acceptance.
        "duration": str(meta.duration or ""),
    }

    # Exclude artist-derived, unknown-provenance, fuzzy, and version-incompatible candidates from
    # weighted track-level genre promotion while retaining full structured provenance & hints
    recording_specific_cands = [
        c
        for c in candidates
        if classify_candidate_genre_provenance(c) == "recording_specific"
        and not candidate_identity_rejected(c)
        and not is_fuzzy_or_unverified_match(c)
        and _candidate_version_compatible(query_meta, c)
    ]
    g_info = classify_track_genres(meta, recording_specific_cands, enable_subgenres=True)
    genre_resolution = resolve_recording_parent_genre(
        recording_specific_cands,
        query_meta,
        legacy=(genre_policy == GENRE_POLICY_LEGACY),
    )
    if genre_resolution["state"] == GENRE_RESOLVED:
        prop_genre = str(genre_resolution.get("genre") or "")
    elif genre_resolution["state"] == GENRE_PARENT_CONFLICT:
        # Several distinct parents are genuinely asserted by recording evidence: keep the field
        # unresolved instead of letting a lexical tie-break pick one.
        prop_genre = ""
    else:
        prop_genre = g_info["genre"]

    hdrr_raw_genres: List[str] = []
    hdrr_normalized: List[Dict[str, str]] = []
    non_promotion_hints: List[Dict[str, Any]] = []
    candidate_evidence_records: List[Dict[str, Any]] = []

    for c in candidates:
        ev_rec = enrich_candidate_evidence_metadata(c, query_meta=query_meta)
        candidate_evidence_records.append(ev_rec)
        fam = ev_rec["source_family"]
        g_prov = ev_rec["genre_provenance"]
        cg = next((g for g in ev_rec["normalized_taxonomy"]["genres"] if g), "")
        cs = next((s for s in ev_rec["normalized_taxonomy"]["subgenres"] if s), "")
        if fam == "hdrr":
            for rg in (c.raw_source_genre or []):
                if rg and rg not in hdrr_raw_genres:
                    hdrr_raw_genres.append(rg)
            if cg or cs:
                entry = {"genre": cg, "subgenre": cs, "raw": ", ".join(c.raw_source_genre or c.genre or [])}
                if entry not in hdrr_normalized:
                    hdrr_normalized.append(entry)
        if cg or cs:
            if not ev_rec["version_compatible"]:
                non_promotion_hints.append({
                    "source_family": fam, "genre": cg, "subgenre": cs, "raw": ev_rec["raw_labels"],
                    "reason": "version_mismatch_excluded",
                })
            elif is_fuzzy_or_unverified_match(c):
                non_promotion_hints.append({
                    "source_family": fam, "genre": cg, "subgenre": cs, "raw": ev_rec["raw_labels"],
                    "reason": "fuzzy_or_unverified_match_hint_only",
                })
            elif g_prov == "artist_derived":
                non_promotion_hints.append({
                    "source_family": fam, "genre": cg, "subgenre": cs, "raw": ev_rec["raw_labels"],
                    "reason": "artist_derived_provenance_hint_only",
                })
            elif g_prov == "unknown_provenance":
                non_promotion_hints.append({
                    "source_family": fam, "genre": cg, "subgenre": cs, "raw": ev_rec["raw_labels"],
                    "reason": "unknown_genre_provenance_hint_only",
                })
            elif (c.verification or "") not in ("ISRC supported", "Duration supported"):
                non_promotion_hints.append({
                    "source_family": fam, "genre": cg, "subgenre": cs, "raw": ev_rec["raw_labels"],
                    "reason": f"identity_unverified_{c.verification or 'text_only'}",
                })

    # Recording-verified subgenre resolution (artist/label/HDRR/unknown/fuzzy hints never populate verified/provisional subgenre)
    matched_subs = (
        candidate_field_values(candidates, "subgenre", parent_genre=prop_genre, query_meta=query_meta)
        if prop_genre
        else []
    )
    sub_vals = {x[0] for x in matched_subs}
    sub_fams = {x[1] for x in matched_subs}
    if len(sub_vals) > 1:
        prop_sub = "CONFLICT"
        sub_conf = "conflicting recording-supported subgenres"
    elif len(sub_vals) == 1:
        prop_sub = next(iter(sub_vals))
        sub_conf = (
            "independent recording-supported subgenre agreement"
            if independent_genre_family_count(sub_fams) >= 2
            else "single recording-supported subgenre"
        )
    else:
        prop_sub = ""
        if genre_resolution["state"] == GENRE_PARENT_CONFLICT:
            sub_conf = (
                "subgenre requires a resolved parent genre; recording evidence disagrees at parent level"
            )
            genre_resolution["subgenre_reason"] = sub_conf
        elif hdrr_normalized:
            sub_conf = "HDRR artist-derived hint only (requires independent confirmation)"
        elif any(h["reason"] == "unknown_genre_provenance_hint_only" and h["subgenre"] for h in non_promotion_hints):
            sub_conf = "unknown-provenance subgenre hint only (requires verified recording source)"
        elif any(h["reason"] == "fuzzy_or_unverified_match_hint_only" and h["subgenre"] for h in non_promotion_hints):
            sub_conf = "fuzzy match subgenre hint only (requires exact recording verification)"
        elif g_info["subgenre"]:
            sub_conf = "artist/label hint only (unverified)"
        else:
            sub_conf = "missing"

    rule_eval = evaluate_artist_rules(
        meta=meta,
        candidates=candidates,
        rules=active_rules,
        proposed_genre=prop_genre,
        proposed_subgenre=prop_sub if prop_sub != "CONFLICT" else "",
        file_id=file_id,
    )

    override_fields: Set[str] = set()
    rec_genre_fams = independent_genre_family_count(
        {x[1] for x in candidate_field_values(candidates, "genre", query_meta=query_meta)}
    )
    if rule_eval["explicit_override_genre"]:
        ov_g = rule_eval["explicit_override_genre"]
        g_scope = rule_eval.get("override_genre_scope") or "artist_rule"
        if not prop_genre:
            prop_genre = ov_g
            override_fields.add("genre")
        elif prop_genre != ov_g and g_scope == "track_exception" and rec_genre_fams < 2:
            # Explicit track-specific exception overrides a single catalogue match
            prop_genre = ov_g
            override_fields.add("genre")
        elif prop_genre != ov_g and g_scope == "track_exception":
            prop_genre = "CONFLICT"
        # When g_scope == 'artist_rule' and rec_genre_fams >= 1, track-specific recording evidence takes precedence!

    rec_sub_fams = independent_genre_family_count(
        {
            x[1]
            for x in candidate_field_values(
                candidates,
                "subgenre",
                parent_genre=prop_genre if prop_genre != "CONFLICT" else "",
                query_meta=query_meta,
            )
        }
    )
    if rule_eval["explicit_override_subgenre"]:
        ov_s = rule_eval["explicit_override_subgenre"]
        ov_p = SUBGENRE_PARENT.get(ov_s, "")
        s_scope = rule_eval.get("override_subgenre_scope") or "artist_rule"
        if not prop_genre and ov_p:
            prop_genre = ov_p
            override_fields.add("genre")
        if prop_genre == ov_p:
            if prop_sub == "" or (prop_sub == "CONFLICT" and s_scope == "track_exception"):
                prop_sub = ov_s
                sub_conf = (
                    "explicit track exception"
                    if s_scope == "track_exception"
                    else "explicit approved artist rule default"
                )
                override_fields.add("subgenre")
            elif prop_sub != ov_s and s_scope == "track_exception" and rec_sub_fams < 2:
                prop_sub = ov_s
                sub_conf = "explicit track exception"
                override_fields.add("subgenre")
            elif prop_sub != ov_s and s_scope == "track_exception":
                prop_sub = "CONFLICT"
                sub_conf = "explicit track exception conflicts with >=2 independent recording-verified sources"
            # When s_scope == 'artist_rule' and rec_sub_fams >= 1, track-specific subgenre evidence takes precedence!

    if override_fields:
        rule_eval = evaluate_artist_rules(
            meta=meta,
            candidates=candidates,
            rules=active_rules,
            proposed_genre=prop_genre if prop_genre != "CONFLICT" else "",
            proposed_subgenre=prop_sub if prop_sub != "CONFLICT" else "",
            file_id=file_id,
        )

    # User-confirmed sheet selections are authoritative locks. They supersede automatic suggestions
    # (including HDRR) but carry explicit manual provenance rather than invented provider consensus.
    user_confirmed_fields: Set[str] = set()
    user_override_conflicts: List[str] = []
    overrides = user_overrides if isinstance(user_overrides, dict) else {}
    if overrides:
        ov_genre = canonical_genre(str(overrides.get("genre") or ""))
        if ov_genre:
            prop_genre = ov_genre
            genre_conf = "user confirmed override (locked sheet selection)"
            user_confirmed_fields.add("genre")
            override_fields.add("genre")
        ov_sub = canonical_subgenre(str(overrides.get("subgenre") or ""))
        if ov_sub:
            implied_parent = SUBGENRE_PARENT.get(ov_sub, "")
            accepted_parent = canonical_genre(str(prop_genre))
            if not accepted_parent and implied_parent:
                prop_genre = implied_parent
                accepted_parent = implied_parent
                genre_conf = "user confirmed override (parent implied by locked subgenre)"
                user_confirmed_fields.add("genre")
                override_fields.add("genre")
            if implied_parent and accepted_parent and accepted_parent != implied_parent:
                user_override_conflicts.append(
                    f"locked subgenre {ov_sub} belongs to {implied_parent}, not accepted parent {prop_genre}"
                )
            else:
                prop_sub = ov_sub
                sub_conf = "user confirmed override (locked sheet selection)"
                user_confirmed_fields.add("subgenre")
                override_fields.add("subgenre")

    # A parent is *trusted* only when recording-specific evidence resolved it or an explicit rule /
    # user lock supplied it. A provisional value carried over from an embedded tag or a legacy cell
    # must not be reported or used as an accepted parent.
    parent_trusted = bool(prop_genre) and (
        genre_resolution.get("state") == GENRE_RESOLVED or "genre" in override_fields
    )

    # HDRR-first subgenre policy for the configured hard-dance domain. Evaluated after explicit
    # artist/track overrides (those stay authoritative) and before field confidence, so exactly one
    # decision object carries the suggestion and its provenance.
    hdrr_subgenre_policy = evaluate_hdrr_subgenre_policy(
        meta=meta,
        candidates=candidates,
        parent_genre=prop_genre,
        proposed_subgenre=prop_sub,
        query_meta=query_meta,
        policy=hdrr_policy,
        parent_trusted=parent_trusted,
    )
    if (
        hdrr_subgenre_policy.get("selected")
        and not prop_sub
        and "subgenre" not in override_fields
    ):
        prop_sub = str(hdrr_subgenre_policy.get("subgenre") or "")
        sub_conf = str(hdrr_subgenre_policy.get("reason") or "")

    bpm_info = cluster_bpm_candidates(
        candidates, meta=meta, parent_genre=prop_genre, subgenre=prop_sub, query_meta=query_meta
    )
    if bpm_info["status"] == "conflict":
        prop_bpm: Any = "CONFLICT"
        bpm_conf = "contradictory recording-supported candidates"
    elif bpm_info["status"] == "resolved" and bpm_info["display_int"] is not None:
        prop_bpm = bpm_info["display_int"]
        if bpm_info["octave_adjusted"]:
            bpm_conf = "corroborated 2x full-time tempo from half-time candidate"
        elif len(bpm_info["direct_families"]) >= 2:
            bpm_conf = "independent recording-supported agreement"
        else:
            bpm_conf = "single recording-supported candidate"
    else:
        prop_bpm = ""
        bpm_conf = "missing"
        if meta.embedded_bpm:
            try:
                b_val = round(float(meta.embedded_bpm), 1)
                if is_valid_bpm(b_val):
                    prop_bpm = int(round(b_val)) if b_val == int(b_val) else b_val
                    bpm_conf = "embedded tag only (unverified)"
            except ValueError:
                pass

    # Key proposal
    matched_keys = candidate_field_values(candidates, "key", query_meta=query_meta)
    if matched_keys:
        k_vals = {x[0] for x in matched_keys}
        k_fams = {x[1] for x in matched_keys}
        if len(k_vals) > 1:
            prop_key = "CONFLICT"
            key_conf = "contradictory recording-supported candidates"
        else:
            prop_key = next(iter(k_vals))
            emb_cam_chk = normalize_key_to_camelot(meta.embedded_key) if meta.embedded_key else ""
            if is_valid_camelot(emb_cam_chk) and emb_cam_chk != prop_key and len(k_fams) < 2:
                prop_key = "CONFLICT"
                key_conf = f"disagrees with embedded key tag ({emb_cam_chk} vs {next(iter(k_vals))})"
            else:
                key_conf = (
                    "independent recording-supported agreement"
                    if len(k_fams) >= 2
                    else "single recording-supported candidate"
                )
    else:
        prop_key = ""
        key_conf = "missing"
        if meta.embedded_key:
            k_val = normalize_key_to_camelot(meta.embedded_key)
            if is_valid_camelot(k_val):
                prop_key = k_val
                key_conf = "embedded tag only (unverified)"

    ov_bpm_raw = str(overrides.get("bpm") or "").strip()
    if ov_bpm_raw:
        try:
            ov_bpm_float: Optional[float] = float(ov_bpm_raw)
        except ValueError:
            ov_bpm_float = None
        if ov_bpm_float is not None and is_valid_bpm(ov_bpm_float):
            prop_bpm = (
                int(round(ov_bpm_float))
                if ov_bpm_float == int(ov_bpm_float)
                else ov_bpm_float
            )
            bpm_conf = "user confirmed override (locked sheet selection)"
            user_confirmed_fields.add("bpm")
    ov_key_raw = str(overrides.get("key") or "").strip()
    if ov_key_raw:
        ov_key = normalize_key_to_camelot(ov_key_raw)
        if is_valid_camelot(ov_key):
            prop_key = ov_key
            key_conf = "user confirmed override (locked sheet selection)"
            user_confirmed_fields.add("key")

    tempo_hint = ""
    if (
        isinstance(prop_bpm, (int, float))
        and prop_sub != "Slowtempo"
        and not bpm_info["octave_adjusted"]
    ):
        if prop_genre in ("Hardstyle", "Hardcore", "Happy Hardcore", "Techno") and 65 <= prop_bpm <= 115:
            tempo_hint = f"Check half/double-time ({prop_bpm * 2:g} BPM)"
        elif prop_genre == "Drum & Bass" and 75 <= prop_bpm <= 98:
            tempo_hint = f"Check half/double-time ({prop_bpm * 2:g} BPM)"

    # Labelled parent hints (never accepted values, never move authorization).
    from .genre_hints import build_parent_hints

    parent_hints = build_parent_hints(candidates, query_meta, genre_resolution)

    hint_genre = ""
    if not prop_genre and not rule_eval["hdrr_rule_conflict"]:
        hint_genre = str((parent_hints.get("primary_suggestion") or {}).get("parent") or "")
    if not hint_genre and not prop_genre and not rule_eval["hdrr_rule_conflict"]:
        hint_genre = next((h["genre"] for h in non_promotion_hints if h["genre"]), "")
    hint_sub = g_info["subgenre"] if not prop_sub else ""
    if not hint_sub and not prop_sub and not rule_eval["hdrr_rule_conflict"]:
        hint_sub = str(hdrr_subgenre_policy.get("suggested_subgenre") or "")
    if not hint_sub and not prop_sub and not rule_eval["hdrr_rule_conflict"]:
        if hdrr_normalized and hdrr_normalized[0].get("subgenre"):
            hint_sub = hdrr_normalized[0]["subgenre"]
        else:
            hint_sub = next((h["subgenre"] for h in non_promotion_hints if h["subgenre"]), "")

    # Recording identity confidence evaluated separately from genre provenance
    rec_verified_ev = [
        ev for ev in candidate_evidence_records
        if ev["identity_verification"] in ("ISRC supported", "Duration supported")
        and ev["source_family"] != "wikidata"
        and ev["version_compatible"]
        and ev["match_confidence"] not in _FUZZY_OR_UNVERIFIED_MATCH_KINDS
    ]
    if any(ev["identity_verification"] == "ISRC supported" for ev in rec_verified_ev) or len({ev["source_family"] for ev in rec_verified_ev}) >= 2:
        rec_id_conf = "HIGH"
    elif len(rec_verified_ev) == 1 or (meta.artist and meta.title and meta.identity_origin == "embedded"):
        rec_id_conf = "MEDIUM"
    else:
        rec_id_conf = "LOW"

    acoustic_emb_bpm_corroborated = False
    if (
        isinstance(prop_bpm, (int, float))
        and "local_acoustic" in bpm_info.get("direct_families", set())
        and meta.embedded_bpm
    ):
        try:
            if abs(float(prop_bpm) - float(meta.embedded_bpm)) <= 1.0:
                acoustic_emb_bpm_corroborated = True
        except ValueError:
            pass

    acoustic_emb_key_corroborated = False
    if (
        prop_key
        and prop_key != "CONFLICT"
        and meta.embedded_key
        and normalize_key_to_camelot(meta.embedded_key) == prop_key
        and any(x[1] == "local_acoustic" for x in candidate_field_values(candidates, "key", query_meta=query_meta))
    ):
        acoustic_emb_key_corroborated = True

    proposal_out: Dict[str, Any] = {
        "bpm": prop_bpm,
        "bpm_display": format_display_bpm(prop_bpm),
        "bpm_raw_measurements": bpm_info["raw_measurements"],
        "bpm_octave_adjusted": bpm_info["octave_adjusted"],
        "bpm_acoustic_embedded_corroborated": acoustic_emb_bpm_corroborated,
        "key": prop_key,
        "key_acoustic_embedded_corroborated": acoustic_emb_key_corroborated,
        "genre": prop_genre,
        "genre_hint": hint_genre,
        "subgenre": prop_sub,
        "subgenre_hint": hint_sub,
        "accepted_parent": prop_genre if parent_trusted else "",
        "accepted_parent_trusted": bool(parent_trusted),
        "parent_hints": parent_hints,
        "genre_resolution": genre_resolution,
        "genre_policy_version": genre_resolution.get("policy", ""),
        "bpm_confidence": bpm_conf,
        "key_confidence": key_conf,
        "genre_confidence": g_info["genre_confidence"],
        "subgenre_confidence": sub_conf,
        "genre_scores": g_info["genre_scores"],
        "unmapped_tags": g_info["unmapped_tags"],
        "tempo_hint": tempo_hint,
        "hdrr_raw_genres": hdrr_raw_genres,
        "hdrr_normalized": hdrr_normalized,
        "hdrr_subgenre_policy": hdrr_subgenre_policy,
        "non_promotion_hints": non_promotion_hints,
        "retired_evidence": retired_evidence_records,
        "recording_identity_confidence": rec_id_conf,
        "recording_identity_sources": sorted({ev["source_family"] for ev in rec_verified_ev}),
        "candidate_evidence": candidate_evidence_records,
        "artist_rule_eval": rule_eval,
        "artist_rule_override_fields": sorted(override_fields),
        "user_confirmed_fields": sorted(user_confirmed_fields),
        "user_override_conflicts": user_override_conflicts,
        "_query_meta": query_meta,
    }
    proposal_out["field_evidence"] = {
        f: {
            "value": proposal_out.get(f, ""),
            "confidence": field_decision(candidates, f, proposal_out)[0],
            "decision_reason": field_decision(candidates, f, proposal_out)[1],
            "hint": hint_genre if f == "genre" else (hint_sub if f == "subgenre" else ""),
        }
        for f in ("genre", "subgenre", "bpm", "key")
    }
    return proposal_out


def _non_promoted_genre_reason(
    candidates: List[Candidate],
    query_meta: Optional[Dict[str, str]],
    policy: str = GENRE_POLICY_VERSION,
) -> str:
    """Explain why non-empty candidate genre/subgenre evidence remained LOW instead of promoting."""
    parents = recording_specific_parents(candidates, query_meta)
    if policy != GENRE_POLICY_LEGACY and len(parents) > 1:
        return (
            "recording-specific evidence names multiple parent genres ("
            + ", ".join(sorted(parents))
            + "); parent unresolved, release-level multi-genre tags are not independent confirmation"
        )
    has_hdrr = False
    has_track_level_fuzzy = False
    has_artist_derived = False
    has_unknown_prov = False
    has_fuzzy = False
    has_version_mismatch = False
    for c in candidates:
        if not (c.genre or c.raw_source_genre):
            continue
        fam = c.source_family or canonical_provider_family(c.provider)
        if not _candidate_version_compatible(query_meta, c):
            has_version_mismatch = True
            continue
        if is_fuzzy_or_unverified_match(c) and fam != "wikidata":
            has_fuzzy = True
        g_prov = classify_candidate_genre_provenance(c)
        if fam == "hdrr":
            if (c.source_metadata or {}).get("genre_provenance_status") == "track_level_fuzzy_match_hold":
                has_track_level_fuzzy = True
            else:
                has_hdrr = True
        elif g_prov == "artist_derived":
            has_artist_derived = True
        elif g_prov == "unknown_provenance":
            has_unknown_prov = True
    if has_track_level_fuzzy:
        return "HDRR track-level genre requires an exact recording match before promotion"
    if has_hdrr:
        return "HDRR artist-derived classification requires independent track-level confirmation"
    if has_unknown_prov:
        return "unknown-provenance genre evidence requires verified recording-specific source"
    if has_fuzzy:
        return "fuzzy recording match requires exact version-verified confirmation"
    if has_version_mismatch:
        return "version/edition mismatch excluded from genre promotion"
    if has_artist_derived:
        return "artist-derived classification requires independent recording-level confirmation"
    return ""


def _proposal_policy(proposed_value: Any) -> str:
    """Policy version recorded on a proposal, so previews can reproduce the legacy decision path."""
    if isinstance(proposed_value, dict):
        policy = str(proposed_value.get("genre_policy_version") or "").strip()
        if policy:
            return policy
    return GENRE_POLICY_VERSION


def field_decision(candidates: List[Candidate], field: str, proposed_value: Any) -> Tuple[str, str]:
    """
    Decide confidence level (HIGH / MEDIUM / LOW) and reason for a specific field.
    Enforces independent source families, recording-level verification gates, credible BPM
    clustering, and taxonomy-validated subgenre corroboration.
    """
    val = proposed_value.get(field, "") if isinstance(proposed_value, dict) else proposed_value
    rule_eval = proposed_value.get("artist_rule_eval", {}) if isinstance(proposed_value, dict) else {}
    override_fields = set(proposed_value.get("artist_rule_override_fields", [])) if isinstance(proposed_value, dict) else set()
    query_meta = proposed_value.get("_query_meta") if isinstance(proposed_value, dict) else None
    user_fields = set(proposed_value.get("user_confirmed_fields", [])) if isinstance(proposed_value, dict) else set()

    if field in user_fields and val not in ("", "CONFLICT", None):
        return ("MEDIUM", "user confirmed override (locked sheet selection; not a provider consensus)")

    if field in ("genre", "subgenre") and rule_eval.get("hdrr_rule_conflict") and val in ("", "CONFLICT", None):
        return ("LOW", "; ".join(rule_eval.get("conflict_reasons") or ["HDRR artist-rule conflict; review required"]))

    if val in ("", "CONFLICT", None):
        if val == "CONFLICT":
            return ("LOW", "conflicting evidence")
        if field in ("genre", "subgenre"):
            resolution = (
                proposed_value.get("genre_resolution") if isinstance(proposed_value, dict) else None
            )
            if isinstance(resolution, dict) and resolution.get("state") == GENRE_PARENT_CONFLICT:
                # Name the real recording-evidence conflict; a weak hint must never be reported as
                # the reason an accepted catalogue candidate did not promote.
                reason = resolution.get("reason" if field == "genre" else "subgenre_reason")
                if reason:
                    return ("LOW", str(reason))
            np_rsn = _non_promoted_genre_reason(candidates, query_meta)
            if np_rsn:
                return ("LOW", np_rsn)
        return ("LOW", "no recording-supported evidence")

    if field == "bpm":
        parent_g_bpm = canonical_genre(str(proposed_value.get("genre", ""))) if isinstance(proposed_value, dict) else ""
        sub = proposed_value.get("subgenre", "") if isinstance(proposed_value, dict) else ""
        bpm_info = cluster_bpm_candidates(
            candidates,
            meta=None,
            parent_genre=parent_g_bpm,
            subgenre=sub if sub != "CONFLICT" else "",
            query_meta=query_meta,
        )
        if bpm_info["status"] == "missing":
            # Check if embedded-corroborated octave resolution occurred in build_track_proposal
            if isinstance(proposed_value, dict) and proposed_value.get("bpm_octave_adjusted") and bpm_info["raw_measurements"]:
                return ("MEDIUM", "corroborated 2x full-time tempo with local tag")
            return ("LOW", "no recording-supported evidence")
        if bpm_info["status"] == "conflict":
            return ("LOW", "contradictory candidate values")
        try:
            target_int = int(round(float(val)))
        except (ValueError, TypeError):
            return ("LOW", "invalid BPM value")
        if bpm_info["display_int"] != target_int:
            if isinstance(proposed_value, dict) and proposed_value.get("bpm_octave_adjusted"):
                return ("MEDIUM", "corroborated 2x full-time tempo: " + ", ".join(sorted(bpm_info["families"])))
            return ("LOW", "contradictory candidate values")
        if bpm_info["octave_adjusted"]:
            if len(bpm_info["direct_families"]) >= 2:
                return ("HIGH", "independent recording-supported agreement (with octave corroboration): " + ", ".join(sorted(bpm_info["families"])))
            return ("MEDIUM", "corroborated 2x full-time tempo: " + ", ".join(sorted(bpm_info["families"])))
        if len(bpm_info["direct_families"]) >= 2:
            return ("HIGH", "independent recording-supported agreement: " + ", ".join(sorted(bpm_info["direct_families"])))
        return ("MEDIUM", "single matched provider: " + ", ".join(sorted(bpm_info["families"])))

    if field == "key":
        matched = candidate_field_values(candidates, "key", query_meta=query_meta)
        if not matched:
            return ("LOW", "no recording-supported evidence")
        norm_val = normalize_key_to_camelot(val)
        vals = {x[0] for x in matched}
        if len(vals) != 1 or norm_val not in vals:
            return ("LOW", "contradictory candidate values")
        families = {x[1] for x in matched}
        if families == {"local_acoustic"}:
            # Confidence recorded by the acoustic analyzer for the matching candidate itself.
            ac_confs = {
                str((c.source_metadata or {}).get("key_confidence") or "")
                for c in candidates
                if (c.source_family or canonical_provider_family(c.provider)) == "local_acoustic"
                and normalize_key_to_camelot(c.key or "") == norm_val
            }
            if "HIGH" in ac_confs:
                return ("HIGH", "local acoustic key corroborated by independent reliable metadata")
            if "MEDIUM" in ac_confs:
                # v2.0.6.4: a standalone acoustic key above the calibrated certainty gate may be
                # proposed at MEDIUM for review. Without catalogue corroboration it is never HIGH.
                return ("MEDIUM", "standalone local acoustic key above standalone certainty gate (no catalogue corroboration)")
            return ("LOW", "standalone or embedded-only acoustic key held awaiting independent reliable corroboration")
        if len(families) >= 2 and all(x[2] in ("ISRC supported", "Duration supported") for x in matched):
            return ("HIGH", "independent recording-supported agreement: " + ", ".join(sorted(families)))
        return ("MEDIUM", "single matched provider: " + ", ".join(sorted(families)))

    if field == "genre":
        canon_val = canonical_genre(str(val))
        if not canon_val:
            return ("LOW", "unknown or novel unmapped genre; review required")
        if rule_eval.get("genre_blocked_conflict"):
            return ("LOW", "; ".join(rule_eval.get("conflict_reasons") or ["blocked by artist rule"]))
        matched_genres = candidate_field_values(candidates, "genre", query_meta=query_meta)
        if "genre" in override_fields and (not matched_genres or canon_val not in {x[0] for x in matched_genres}):
            return ("MEDIUM", "explicit approved artist rule / track exception")
        if not matched_genres:
            if rule_eval.get("hdrr_rule_conflict"):
                return ("LOW", "; ".join(rule_eval["conflict_reasons"]))
            np_rsn = _non_promoted_genre_reason(candidates, query_meta, policy=_proposal_policy(proposed_value))
            if np_rsn:
                return ("LOW", np_rsn)
            return ("LOW", "genre weighted inference; review required")
        vals = {x[0] for x in matched_genres}
        if len(vals) != 1 or canon_val not in vals:
            return ("LOW", "conflicting catalogue genre evidence; review required")
        families = {x[1] for x in matched_genres}
        indep_count = independent_genre_family_count(families)
        for c in candidates:
            v_low = (c.verification or "").lower()
            fam = c.source_family or canonical_provider_family(c.provider)
            if (
                "conflict" in v_low
                or "mismatch" in v_low
                or "inferred" in v_low
                or "title-only" in v_low
                or fam == "wikidata"
                or not _candidate_version_compatible(query_meta, c)
            ):
                continue
            g_prov = classify_candidate_genre_provenance(c)
            # Hints (HDRR artist profile, Wikidata, unknown provenance) and fuzzy matches are not
            # independent track-level opposition: only another recording-specific source can veto
            # accepted recording evidence (v2.1.3). This is what previously turned a weak HDRR
            # artist hint into a "cross-source disagreement" against a valid SonoVault parent.
            # The legacy path keeps the old rule so `resolve-preview` can show the real before/after.
            if g_prov != "recording_specific" or is_fuzzy_or_unverified_match(c):
                if _proposal_policy(proposed_value) != GENRE_POLICY_LEGACY:
                    continue
                if indep_count >= 2 or rule_eval.get("hdrr_rule_conflict") or g_prov == "unknown_provenance":
                    continue
                if is_fuzzy_or_unverified_match(c) and v_low not in ("isrc supported", "duration supported"):
                    continue
            for g in (c.genre or []):
                cg = canonical_genre(g)
                if cg and cg != canon_val:
                    return ("LOW", "cross-source genre disagreement; review required")
        if rule_eval.get("genre_discouraged_conflict"):
            if indep_count >= 2 and int(rule_eval.get("confidence_delta", -1)) >= -1:
                return ("MEDIUM", "catalogue genre conflicts with discouraged artist rule; double-check: " + ", ".join(sorted(families)))
            if matched_genres:
                # Track-level recording evidence outranks an artist-level preference (for example a
                # Peygan default of Rawstyle against a track-level Euphoric classification). It is
                # proposed at MEDIUM for review rather than held at LOW, but never raised to HIGH.
                return ("MEDIUM", "track-level catalogue genre overrides discouraged artist hint; double-check: " + ", ".join(sorted(families)))
            return ("LOW", "; ".join(rule_eval.get("conflict_reasons") or ["discouraged by artist rule; review required"]))
        if indep_count >= 2:
            return ("HIGH", "independent recording-supported genre agreement: " + ", ".join(sorted(families)))
        return ("MEDIUM", "single recording-supported catalogue genre: " + ", ".join(sorted(families)))

    if field == "subgenre":
        canon_sub = canonical_subgenre(str(val))
        if not canon_sub:
            return ("LOW", "unknown or unmapped subgenre; review required")
        if rule_eval.get("subgenre_blocked_conflict") or rule_eval.get("genre_blocked_conflict"):
            return ("LOW", "; ".join(rule_eval.get("conflict_reasons") or ["blocked by artist rule"]))
        parent_g = (
            canonical_genre(str(proposed_value.get("genre", "")))
            if isinstance(proposed_value, dict)
            else SUBGENRE_PARENT.get(canon_sub, "")
        ) or SUBGENRE_PARENT.get(canon_sub, "")
        if SUBGENRE_PARENT.get(canon_sub) != parent_g:
            return ("LOW", "subgenre incompatible with parent genre")
        if isinstance(proposed_value, dict):
            g_lvl, _ = field_decision(candidates, "genre", proposed_value)
            if g_lvl == "LOW":
                return ("LOW", "parent genre unresolved; subgenre held for review")
            hdrr_policy = proposed_value.get("hdrr_subgenre_policy") or {}
            if (
                hdrr_policy.get("selected")
                and canonical_subgenre(str(val)) == hdrr_policy.get("subgenre")
            ):
                # Eligible only under the explicit policy gates (exact page, accepted parent,
                # specific classification, no material conflict, no artist exception).
                return (
                    "MEDIUM",
                    str(hdrr_policy.get("reason") or "HDRR preferred subgenre policy"),
                )
        matched_subs = candidate_field_values(candidates, "subgenre", parent_genre=parent_g, query_meta=query_meta)
        if "subgenre" in override_fields and (not matched_subs or canon_sub not in {x[0] for x in matched_subs}):
            return ("MEDIUM", "explicit approved artist rule / track exception")
        if not matched_subs:
            if rule_eval.get("hdrr_rule_conflict"):
                return ("LOW", "; ".join(rule_eval["conflict_reasons"]))
            np_rsn = _non_promoted_genre_reason(candidates, query_meta, policy=_proposal_policy(proposed_value))
            if np_rsn:
                return ("LOW", np_rsn.replace("classification", "subgenre"))
            return ("LOW", "subgenre artist/label inference; review required")
        vals = {x[0] for x in matched_subs}
        if len(vals) != 1 or canon_sub not in vals:
            return ("LOW", "conflicting recording-supported subgenre evidence; review required")
        families = {x[1] for x in matched_subs}
        indep_count = independent_genre_family_count(families)
        # Also block promotion if any recording-verified candidate carries a contradictory subgenre under parent_g
        for c in candidates:
            if (c.verification or "") not in ("ISRC supported", "Duration supported"):
                continue
            if not _candidate_version_compatible(query_meta, c):
                continue
            g_prov = classify_candidate_genre_provenance(c)
            if g_prov != "recording_specific" or is_fuzzy_or_unverified_match(c):
                if _proposal_policy(proposed_value) != GENRE_POLICY_LEGACY:
                    continue
                if indep_count >= 2 or rule_eval.get("hdrr_rule_conflict") or g_prov == "unknown_provenance" or is_fuzzy_or_unverified_match(c):
                    continue
            for g in (c.genre or []):
                cs = canonical_subgenre(g)
                if cs and SUBGENRE_PARENT.get(cs) == parent_g and cs != canon_sub:
                    return ("LOW", "cross-source subgenre disagreement; review required")
        if rule_eval.get("subgenre_discouraged_conflict") or rule_eval.get("genre_discouraged_conflict"):
            if indep_count >= 2 and int(rule_eval.get("confidence_delta", -1)) >= -1:
                return ("MEDIUM", "catalogue subgenre conflicts with discouraged artist rule; double-check: " + ", ".join(sorted(families)))
            return ("LOW", "; ".join(rule_eval.get("conflict_reasons") or ["discouraged by artist rule; review required"]))
        parent_high = (
            field_decision(candidates, "genre", proposed_value)[0] == "HIGH"
            if isinstance(proposed_value, dict)
            else indep_count >= 2
        )
        hdrr_corroborates = any(
            (c.source_family or canonical_provider_family(c.provider)) == "hdrr"
            and _candidate_version_compatible(query_meta, c)
            and any(canonical_subgenre(g) == canon_sub for g in (c.genre or []))
            for c in candidates
        )
        pref_suffix = " (+preferred artist rule)" if int(rule_eval.get("confidence_delta", 0)) > 0 else ""
        suffix = (" (+hdrr corroborated)" if hdrr_corroborates else "") + pref_suffix
        if indep_count >= 2 and parent_high:
            return ("HIGH", "independent recording-supported subgenre agreement: " + ", ".join(sorted(families)) + suffix)
        return ("MEDIUM", "recording-supported catalogue subgenre: " + ", ".join(sorted(families)) + suffix)

    return ("LOW", "review required")


def parse_lock_states(row: List[Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    """
    Parse metadata lock JSON from column W (index 22), cross-check state columns S:V (18:21),
    and incorporate human provenance locks & holds from columns L (11), M (12), and P (15).
    Fails closed ('MALFORMED_LOCK_JSON') if column W is non-empty and invalid/corrupt.
    """
    states: Dict[str, Any] = {}
    if len(row) > 22 and str(row[22] or "").strip():
        raw_lock = str(row[22]).strip()
        try:
            parsed = json.loads(raw_lock)
        except (ValueError, TypeError):
            return {}, "MALFORMED_LOCK_JSON"
        if not isinstance(parsed, dict):
            return {}, "MALFORMED_LOCK_JSON"
        for k, v in parsed.items():
            if not isinstance(v, dict):
                return {}, "MALFORMED_LOCK_JSON"
            states[str(k)] = dict(v)

    for f_name, col_idx in STATE_COL.items():
        if len(row) > col_idx and str(row[col_idx] or "").strip():
            col_state = str(row[col_idx]).strip()
            existing_entry = states.get(f_name)
            if not existing_entry:
                states[f_name] = {"state": col_state}
            elif col_state in _IMMUTABLE_STATES and existing_entry.get("state") not in _IMMUTABLE_STATES:
                states[f_name]["state"] = col_state

    # Incorporate human locks & review holds from Columns L, M, and P without overriding explicit Q:AA locks
    sem = inspect_sheet_row_semantics(row)
    for f_name, lock_info in sem["field_locks"].items():
        if f_name not in states or states[f_name].get("state") not in _IMMUTABLE_STATES:
            states[f_name] = dict(lock_info)
    for f_name, hold_info in sem["field_holds"].items():
        if f_name not in states:
            states[f_name] = dict(hold_info)

    return states, None


def load_existing_states(row: List[Any]) -> Dict[str, Any]:
    """Load metadata lock JSON from column W (backward-compatible helper)."""
    states, err = parse_lock_states(row)
    if err is not None:
        return {f: {"state": "CONFLICT", "reason": err} for f in FIELDS}
    return states


def _is_open_provenance_only(
    candidates: List[Candidate],
    field: str,
    parent_genre: str = "",
    query_meta: Optional[Dict[str, str]] = None,
    cleared_families: Optional[Set[str]] = None,
) -> bool:
    """Return True when all recording-verified candidate families for `field` belong to cleared/open provenance."""
    allowed = set(cleared_families) if cleared_families is not None else set(_OPEN_FAMILIES)
    matched = candidate_field_values(candidates, field, parent_genre=parent_genre, query_meta=query_meta)
    if not matched:
        return False
    return {x[1] for x in matched} <= allowed


def evaluate_cleared_field_sufficiency(
    candidates: List[Candidate],
    field: str,
    effective_proposal: Dict[str, Any],
    *,
    save_medium: bool = True,
    provider_terms_cleared: bool = False,
    cleared_families: Optional[Set[str]] = None,
) -> Tuple[bool, str, str]:
    """
    Determine whether `field` can legitimately be written under per-provider licensing &
    independent CC0/first-party evidence sufficiency:
    - If all contributing providers are cleared (`provider_terms_cleared=True` or subset of `cleared_families`),
      returns `(True, full_level, full_why)`.
    - Otherwise, evaluates `field_decision` strictly over `cleared_cands`: if cleared/CC0/first-party
      sources independently achieve `HIGH` (or `MEDIUM` when `save_medium=True`) for the same value while
      the full candidate set has zero cross-source conflict, returns `(True, cleared_level, cleared_why)`
      citing ONLY the cleared provenance!
    """
    full_level, full_why = field_decision(candidates, field, effective_proposal)
    if full_level not in ("HIGH", "MEDIUM"):
        return False, full_level, full_why
    if full_level == "MEDIUM" and not save_medium:
        return False, full_level, full_why
    if provider_terms_cleared:
        return True, full_level, full_why

    from .licensing import is_provider_field_permitted

    allowed = {
        fam
        for fam in (set(cleared_families) if cleared_families is not None else set(_OPEN_FAMILIES))
        if is_provider_field_permitted(fam, field)
    }
    parent_g = canonical_genre(str(effective_proposal.get("genre", "")))
    q_meta = effective_proposal.get("_query_meta")
    if _is_open_provenance_only(
        candidates, field, parent_genre=parent_g, query_meta=q_meta, cleared_families=allowed
    ):
        return True, full_level, full_why

    # Independent CC0 / first-party sufficiency check over cleared & field-permitted candidates alone
    cleared_cands = [
        c
        for c in candidates
        if (c.source_family or canonical_provider_family(c.provider)) in allowed
    ]
    if not cleared_cands:
        return False, full_level, full_why

    c_level, c_why = field_decision(cleared_cands, field, effective_proposal)
    if c_level == "HIGH" or (c_level == "MEDIUM" and save_medium):
        return True, c_level, c_why
    return False, full_level, full_why


_AUTHORITY_LEVEL_RANK = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
_AUTHORITY_UNUSABLE_STATES = frozenset(
    {"REVIEW", "REVIEW_HOLD", "CONFLICT", "CONFLICT_REVIEW", "EXISTING_CONFLICT_REVIEW", "REJECTED"}
)


def _authority_agrees(field: str, left: Any, right: Any) -> bool:
    """Field-aware equality for a durable decision and a proposal (no field_contract import)."""
    a = str(left if left is not None else "").strip()
    b = str(right if right is not None else "").strip()
    if not a or not b:
        return False
    if field == "bpm":
        try:
            return int(round(float(a))) == int(round(float(b)))
        except (TypeError, ValueError):
            return False
    if field == "key":
        return normalize_key_to_camelot(a) == normalize_key_to_camelot(b) and bool(
            normalize_key_to_camelot(a)
        )
    if field == "genre":
        return (canonical_genre(a) or a.casefold()) == (canonical_genre(b) or b.casefold())
    if field == "subgenre":
        return (canonical_subgenre(a) or a.casefold()) == (canonical_subgenre(b) or b.casefold())
    return a == b


def usable_authority_decisions(
    decisions: Optional[Mapping[str, Mapping[str, Any]]]
) -> Dict[str, Dict[str, Any]]:
    """Filter a durable decision map to fields a planner may consume as authority.

    A decision is usable when it carries a value, a HIGH/MEDIUM level and a state that is not an
    unresolved review/conflict. Anything else stays untouched and is left to the review pipeline.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for field, entry in (decisions or {}).items():
        if field not in FIELDS:
            continue
        value = str((entry or {}).get("value") or "").strip()
        level = str((entry or {}).get("level") or "").upper()
        state = str((entry or {}).get("state") or "").upper()
        if not value or level not in ("HIGH", "MEDIUM") or state in _AUTHORITY_UNUSABLE_STATES:
            continue
        # v2.2.10 hard acoustic retirement: a durable decision derived from acoustic evidence or
        # carrying unknown provenance is never consumed as authority. Explicit manual states are
        # preserved.
        if state not in MANUAL_STATES and classify_durable_decision(entry).get("hold"):
            continue
        out[field] = dict(entry)
    return out


def planned_row(
    candidates: List[Candidate],
    proposal_row: Dict[str, Any],
    old_row: List[Any],
    save_medium: bool = True,
    provider_terms_cleared: bool = False,
    overrides: Optional[Dict[str, str]] = None,
    artist_rules: Optional[List[ArtistRule]] = None,
    cleared_families: Optional[Set[str]] = None,
    writable_fields: Optional[Set[str]] = None,
    field_authority: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Tuple[List[str], Dict[str, str], List[str]]:
    """
    Compute proposed row updates while strictly preserving human locks (L/M/P & Q:AA),
    existing concrete values, review-column content, and provenance.
    - Treats 'Unclassified' / 'Needs Review' / '*Subgenre pending' as placeholders (preserving
      their text when evidence is LOW/MISSING/TERMS_HOLD, upgrading only on HIGH/MEDIUM).
    - Upgrades umbrella 'Dance / Club' & 'Dance & Club' to 'Hardstyle' ONLY on recording-supported
      HIGH/MEDIUM Hardstyle evidence without conflict or locks.
    - Formats proposed BPM as rounded integer display string.
    """
    out = list(old_row) + [""] * max(0, 27 - len(old_row))
    out = [str(x) if x is not None else "" for x in out[:27]]
    old_values = {f: out[COL[f]].strip() for f in FIELDS}

    states, lock_err = parse_lock_states(old_row)
    if lock_err is not None:
        decisions = {f: "LOCK_ERROR_HOLD" for f in FIELDS}
        out[16] = "★"
        return out, decisions, []
    old_states = {f: dict(states[f]) for f in FIELDS if isinstance(states.get(f), dict)}

    sem = inspect_sheet_row_semantics(old_row)
    reasons: List[str] = []
    decisions: Dict[str, str] = {}
    changes: List[str] = []

    effective_proposal = dict(proposal_row)
    if overrides:
        for field, value in overrides.items():
            if field in FIELDS:
                effective_proposal[field] = value

    now_iso = datetime.now(timezone.utc).isoformat()
    parent_g = canonical_genre(str(effective_proposal.get("genre", "")))

    for field in FIELDS:
        val = effective_proposal.get(field, "")
        level, why = field_decision(candidates, field, effective_proposal)
        manual_override = bool(overrides and field in overrides)
        if manual_override:
            level = "HIGH"
            why = "manual override"

        # A durable decision (v2.2.4) is authority, not evidence: when it holds the same value as the
        # proposal it keeps its own level and reason, so a resolved key with no fresh candidate is
        # still transferred instead of being reported as missing evidence.
        auth_entry = (field_authority or {}).get(field) or {}
        authority_applied = False
        authority_state = ""
        if auth_entry and not manual_override:
            auth_value = str(auth_entry.get("value") or "").strip()
            auth_level = str(auth_entry.get("level") or "").upper()
            if (
                auth_value
                and _authority_agrees(field, auth_value, val)
                and auth_level in ("HIGH", "MEDIUM")
                and _AUTHORITY_LEVEL_RANK.get(auth_level, 0)
                >= _AUTHORITY_LEVEL_RANK.get(str(level or "").upper(), 0)
            ):
                level = auth_level
                authority_state = str(auth_entry.get("state") or "").upper()
                why = (
                    f"durable {authority_state.lower() or 'resolved'} decision "
                    f"({auth_level}) "
                    f"{str(auth_entry.get('reason') or '').strip()}"
                ).strip()
                authority_applied = True

        existing = out[COL[field]].strip()
        prior = states.get(field, {}) if isinstance(states.get(field, {}), dict) else {}
        prior_status = prior.get("state", "")

        if prior_status in _IMMUTABLE_STATES and not manual_override:
            decisions[field] = "LOCKED"
            continue

        if prior_status in _HOLD_STATES and not manual_override:
            decisions[field] = "REVIEW_HOLD"
            reasons.append(f"{field}: {prior.get('reason', 'human review hold')}")
            continue

        is_placeholder = (
            (field == "genre" and is_genre_placeholder(existing))
            or (field == "subgenre" and is_subgenre_placeholder(existing))
        )
        is_umbrella_upgrade = (
            field == "genre"
            and is_umbrella_club_genre(existing)
            and "sheet_status_review_hold" not in sem["row_flags"]
            and str(val) == "Hardstyle"
            and (level == "HIGH" or (level == "MEDIUM" and save_medium))
        )

        # Concrete existing value that is neither empty, placeholder, nor an evidence-backed Dance/Club->Hardstyle upgrade:
        if existing != "" and not is_placeholder and not is_umbrella_upgrade:
            # Check if strong new evidence contradicts an unlocked existing concrete value -> flag without overwriting!
            contradicts_existing = False
            if level in ("HIGH", "MEDIUM") and val not in ("", "CONFLICT", None):
                if field == "genre":
                    ex_cg = canonical_genre(existing)
                    contradicts_existing = bool(
                        (ex_cg and ex_cg != canonical_genre(str(val)))
                        or (is_umbrella_club_genre(existing) and canonical_genre(str(val)) == "Hardstyle")
                    )
                elif field == "bpm" and is_valid_bpm(existing):
                    contradicts_existing = abs(int(round(float(existing))) - int(round(float(val)))) >= 2
                elif field == "key":
                    ex_k = normalize_key_to_camelot(existing)
                    contradicts_existing = bool(ex_k and ex_k != normalize_key_to_camelot(val))
            if contradicts_existing:
                decisions[field] = "EXISTING_CONFLICT_REVIEW"
                reasons.append(f"{field}: existing '{existing}' differs from {level} catalogue '{val}'; preserved for review")
                continue

            # Check whether an active approved Artist_Rule flags this existing unlocked genre/subgenre for review
            active_r_list = list(artist_rules) if artist_rules is not None else [DEFAULT_PEYGAN_RULE]
            rule_ev_cur = effective_proposal.get("artist_rule_eval") or {}
            if field in ("genre", "subgenre") and rule_ev_cur.get("matched_rules"):
                matched_ids = set(rule_ev_cur["matched_rules"])
                for ar in active_r_list:
                    if ar.rule_id not in matched_ids or not ar.is_active:
                        continue
                    g_chk = existing if field == "genre" else out[COL["genre"]].strip()
                    s_chk = existing if field == "subgenre" else ""
                    hit_blk = _classification_matches_list(g_chk if field == "genre" else "", s_chk, ar.blocked)
                    hit_dsc = _classification_matches_list(g_chk if field == "genre" else "", s_chk, ar.discouraged)
                    if hit_blk or hit_dsc:
                        decisions[field] = "EXISTING_CONFLICT_REVIEW"
                        reasons.append(
                            f"{field}: existing '{existing}' conflicts with approved Artist_Rule {ar.rule_id} "
                            f"({ar.artist_name}); preserved for review"
                        )
                        break
                if decisions.get(field) == "EXISTING_CONFLICT_REVIEW":
                    continue

            decisions[field] = (
                "EXISTING_UNVERIFIED"
                if prior_status not in ("MEDIUM_PROVISIONAL", "HIGH_LOCKED", "USER_LOCKED")
                else prior_status
            )
            if decisions[field] == "EXISTING_UNVERIFIED":
                reasons.append(f"{field}: existing value preserved; verification unknown")
            continue

        # Blank, placeholder, or eligible Dance/Club -> Hardstyle upgrade:
        if (
            field == "bpm"
            and effective_proposal.get("bpm_octave_adjusted")
            and canonical_subgenre(out[COL["subgenre"]]) == "Slowtempo"
            and not manual_override
        ):
            decisions[field] = "REVIEW"
            reasons.append("bpm: sheet subgenre Slowtempo blocks 2x octave promotion")
            continue

        if level == "HIGH" or (level == "MEDIUM" and save_medium):
            if writable_fields is not None and field not in writable_fields:
                decisions[field] = "SCOPED_FIELD_EXCLUDED"
                reasons.append(f"{field}: outside the scoped pilot field list; preserved")
                continue
            ov_set = set(effective_proposal.get("artist_rule_override_fields") or [])
            is_rule_override = field in ov_set
            implied_by_sub_override = (
                field == "genre"
                and "subgenre" in ov_set
                and SUBGENRE_PARENT.get(str(effective_proposal.get("subgenre", ""))) == str(val)
            )
            write_level = level
            write_why = why
            if manual_override or is_rule_override or implied_by_sub_override:
                terms_ok_field = True
            elif authority_applied:
                # The decision was already persisted under the provider terms that applied then; new
                # evidence is not required to re-clear them for a transfer of the same value.
                terms_ok_field = True
            else:
                terms_ok_field, write_level, write_why = evaluate_cleared_field_sufficiency(
                    candidates,
                    field,
                    effective_proposal,
                    save_medium=save_medium,
                    provider_terms_cleared=provider_terms_cleared,
                    cleared_families=cleared_families,
                )
            if not terms_ok_field:
                decisions[field] = "TERMS_HOLD"
                reasons.append(f"{field}: provider retention not cleared")
                continue
            if (
                field == "subgenre"
                and not manual_override
                and (not out[COL["genre"]].strip() or is_genre_placeholder(out[COL["genre"]].strip()))
            ):
                decisions[field] = "TERMS_HOLD" if decisions.get("genre") == "TERMS_HOLD" else "REVIEW"
                reasons.append("subgenre: deferred because parent genre remains held")
                continue

            display_val = format_display_bpm(val) if field == "bpm" else str(val)
            if not display_val:
                decisions[field] = "REVIEW"
                reasons.append(f"{field}: {write_why}")
                continue

            if out[COL[field]] != display_val:
                out[COL[field]] = display_val
                changes.append(field)
            octave_adj = bool(field == "bpm" and effective_proposal.get("bpm_octave_adjusted"))
            state = "HIGH_LOCKED" if (write_level == "HIGH" and not is_umbrella_upgrade and not octave_adj) else "MEDIUM_PROVISIONAL"
            if authority_applied and authority_state in (
                "USER_LOCKED",
                "HIGH_LOCKED",
                "VERIFIED",
                "MANUAL",
            ):
                state = "HIGH_LOCKED"
            if write_level == "HIGH" and is_umbrella_upgrade:
                state = "HIGH_LOCKED"
                reasons.append("genre: upgraded Dance/Club -> Hardstyle (HIGH recording agreement)")
            elif is_umbrella_upgrade:
                reasons.append("genre: provisional Dance/Club -> Hardstyle upgrade; double-check")
            elif octave_adj:
                reasons.append(f"bpm: {write_why}; double-check octave adjustment")
            elif write_level == "MEDIUM":
                reasons.append(f"{field}: provisional")

            is_acoustic_only = (
                not manual_override
                and not is_rule_override
                and "local_acoustic" in write_why
                and all(p not in write_why for p in ("musicbrainz", "discogs", "audiometa", "sonovault"))
            )
            states[field] = {
                "state": state,
                "reason": write_why,
                "source": (
                    "manual"
                    if manual_override
                    else (
                        "artist_rule"
                        if is_rule_override
                        else (
                            "durable_decision"
                            if authority_applied
                            else ("local_acoustic" if is_acoustic_only else "catalogue")
                        )
                    )
                ),
                "reviewed_utc": now_iso,
            }
            decisions[field] = state
        else:
            # Preserve existing placeholder text intact when evidence is LOW / MISSING / CONFLICT!
            decisions[field] = "REVIEW"
            reasons.append(f"{field}: {why}")

    # Final-pair consistency: a genre change and a subgenre change must not combine into a
    # contradictory or unknown pair. Holding both changed halves is safer than writing either one.
    pair_changed = [f for f in changes if f in ("genre", "subgenre")]
    if pair_changed:
        pair_ok, pair_reason = validate_effective_pair(out[COL["genre"]], out[COL["subgenre"]])
        if not pair_ok:
            for f in pair_changed:
                out[COL[f]] = old_values[f]
                if f in old_states:
                    states[f] = old_states[f]
                else:
                    states.pop(f, None)
                decisions[f] = "PAIR_INCOMPATIBLE_HOLD"
                reasons.append(
                    f"{f}: held for review; effective genre/subgenre pair is incompatible ({pair_reason})"
                )
            changes = [f for f in changes if f not in pair_changed]

    rule_eval = effective_proposal.get("artist_rule_eval") or {}
    for c_rsn in (rule_eval.get("conflict_reasons") or []):
        reasons.append(c_rsn)
    if rule_eval.get("investigation_cues") and decisions.get("subgenre") in ("REVIEW", "REVIEW_HOLD", "EXISTING_CONFLICT_REVIEW"):
        reasons.append("investigate_subgenres: " + ", ".join(rule_eval["investigation_cues"]))
    for flag in sem["row_flags"]:
        reasons.append(f"row_hold: {flag}")

    for field in FIELDS:
        s_val = states.get(field, {}).get("state", "")
        if s_val:
            out[STATE_COL[field]] = s_val

    if states:
        out[22] = json.dumps(states, sort_keys=True, separators=(",", ":"))
    out[23] = "; ".join(f"{k}={v}" for k, v in decisions.items())
    out[24] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    star = any(
        decisions.get(f) in ("REVIEW", "REVIEW_HOLD", "TERMS_HOLD", "MEDIUM_PROVISIONAL", "EXISTING_CONFLICT_REVIEW", "EXISTING", "PAIR_INCOMPATIBLE_HOLD")
        and (not out[COL[f]] or decisions.get(f) != "EXISTING")
        for f in FIELDS
    )
    star = star or any(states.get(f, {}).get("state") == "MEDIUM_PROVISIONAL" for f in FIELDS)
    star = star or any(decisions.get(f) == "EXISTING_UNVERIFIED" for f in FIELDS)
    star = star or bool(sem["row_flags"])

    out[16] = "★" if star or (len(old_row) > 16 and old_row[16] == "★") else ""
    out[17] = "; ".join(dict.fromkeys(reasons)) if reasons else out[17]
    out[25] = "STARRED" if out[16] else "COMPLETE"
    if len(old_row) > 26 and old_row[26] and not out[26]:
        out[26] = str(old_row[26])

    return out, decisions, changes
