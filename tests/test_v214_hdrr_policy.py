"""v2.1.4 P1: HDRR-first subgenre policy for configured harder dance styles.

The library owner reports HDRR agreement around 9/10 in their own listening/classification checks.
That is user feedback, not an independently measured benchmark, so the policy is deliberately
narrow: only inside the configured hard-dance parents, only from an exact HDRR track page, only
with an accepted and compatible parent, only for a specific configured subgenre, and never through
a material conflict or a per-artist advisory exception.

These tests use offline candidates only. No provider is contacted and no accuracy is claimed.
"""
from __future__ import annotations

import pytest

from musicvault.core.genre import HARD_DANCE_PARENT_GENRES
from musicvault.core.rules import (
    build_track_proposal,
    evaluate_hdrr_subgenre_policy,
    field_decision,
    recording_specific_parents,
)
from musicvault.models import Candidate, TrackMetadata

from tests.test_v213_metadata_quality import (
    ALAGUAN,
    _discogs,
    _hdrr,
    _meta,
    _sonovault,
)

HARDSTYLE_PARENT = _sonovault("Escape", ["Da Tweekaz"], 182.0, ["Hardstyle"])


def _exact_artist_derived(subgenre: str = "Euphoric", *, artists=("Da Tweekaz",)) -> Candidate:
    return _hdrr(
        "Escape",
        list(artists),
        [subgenre],
        verification="Text only",
        match_confidence="exact",
        provenance_status="artist_level_genre_only",
    )


def _exact_recording_specific(subgenre: str = "Euphoric", *, artists=("Da Tweekaz",)) -> Candidate:
    candidate = _exact_artist_derived(subgenre, artists=artists)
    candidate.genre_evidence_kind = "recording_specific"
    candidate.source_metadata = {
        **candidate.source_metadata,
        "genre_provenance_status": "track_level_catalogue_genre",
    }
    return candidate


def _propose(candidates, *, meta=None, **kwargs):
    return build_track_proposal(
        meta or _meta("Da Tweekaz", "Escape", 182.35),
        candidates,
        artist_rules=[],
        **kwargs,
    )


# ---------------------------------------------------------------------------------------------
# Eligible: exact page + accepted hard-dance parent + specific subgenre
# ---------------------------------------------------------------------------------------------

def test_exact_artist_derived_page_is_a_medium_preferred_subgenre():
    proposal = _propose([HARDSTYLE_PARENT, _exact_artist_derived("Euphoric")])
    assert proposal["genre"] == "Hardstyle"
    assert proposal["subgenre"] == "Euphoric"
    policy = proposal["hdrr_subgenre_policy"]
    assert policy["selected"] is True
    assert policy["provenance"] == "artist_derived"
    assert policy["identity_provenance"] == "exact_track_page"
    assert policy["confidence_policy"] == "MEDIUM"
    level, reason = field_decision(
        [HARDSTYLE_PARENT, _exact_artist_derived("Euphoric")], "subgenre", proposal
    )
    assert level == "MEDIUM"
    assert "HDRR preferred subgenre policy" in reason
    assert "artist-derived" in reason


def test_recording_specific_page_keeps_its_own_provenance():
    candidates = [HARDSTYLE_PARENT, _exact_recording_specific("Euphoric")]
    proposal = _propose(candidates)
    assert proposal["subgenre"] == "Euphoric"
    # A recording-specific HDRR page is admitted by the normal recording-evidence path, not by the
    # preferred-subgenre policy, and its provenance is never relabelled as artist-derived.
    policy = proposal["hdrr_subgenre_policy"]
    assert policy["provenance"] == "recording_specific"
    level, reason = field_decision(candidates, "subgenre", proposal)
    assert level == "MEDIUM"
    assert "recording-supported catalogue subgenre" in reason


def test_hdrr_artist_derived_candidate_never_casts_a_parent_vote():
    candidates = [HARDSTYLE_PARENT, _exact_artist_derived("Euphoric")]
    parents = recording_specific_parents(candidates)
    assert set(parents) == {"Hardstyle"}
    assert parents["Hardstyle"] == {"sonovault"}


def test_hdrr_suggestion_can_be_disabled_and_held():
    off = _propose([HARDSTYLE_PARENT, _exact_artist_derived()], hdrr_policy={"mode": "off"})
    assert off["subgenre"] == ""
    assert off["hdrr_subgenre_policy"]["selected"] is False

    hold = _propose([HARDSTYLE_PARENT, _exact_artist_derived()], hdrr_policy={"mode": "hold"})
    assert hold["subgenre"] == ""
    assert hold["hdrr_subgenre_policy"]["eligible"] is True
    assert hold["hdrr_subgenre_policy"]["confidence_policy"] == "LOW"


# ---------------------------------------------------------------------------------------------
# Not eligible: identity, domain, conflict, artist exception, missing response
# ---------------------------------------------------------------------------------------------

def test_artist_only_lookup_is_review_only():
    artist_only = _hdrr(
        "Escape",
        ["Da Tweekaz"],
        ["Euphoric"],
        verification="Text only",
        match_confidence="artist_only",
        provenance_status="artist_level_genre_only",
    )
    proposal = _propose([HARDSTYLE_PARENT, artist_only])
    assert proposal["subgenre"] == ""
    policy = proposal["hdrr_subgenre_policy"]
    assert policy["selected"] is False
    assert policy["identity_provenance"] in ("artist_only", "ambiguous_or_no_match")
    assert field_decision([HARDSTYLE_PARENT, artist_only], "subgenre", proposal)[0] == "LOW"


def test_fuzzy_track_page_is_never_promoted():
    fuzzy = _hdrr(
        "Escape",
        ["Da Tweekaz"],
        ["Euphoric"],
        match_confidence="fuzzy_conservative",
        provenance_status="track_level_fuzzy_match_hold",
    )
    proposal = _propose([HARDSTYLE_PARENT, fuzzy])
    assert proposal["subgenre"] == ""
    assert proposal["hdrr_subgenre_policy"]["selected"] is False


def test_house_is_outside_the_configured_hard_dance_domain():
    house_parent = _sonovault("Higher", ["Third Party"], 288.0, ["House"])
    hdrr = _hdrr(
        "Higher",
        ["Third Party"],
        ["Progressive House"],
        match_confidence="exact",
        provenance_status="artist_level_genre_only",
    )
    proposal = build_track_proposal(
        _meta("Third Party", "Higher", 288.0), [house_parent, hdrr], artist_rules=[]
    )
    assert proposal["genre"] == "House"
    assert proposal["subgenre"] == ""
    assert "outside the configured hard-dance" in proposal["hdrr_subgenre_policy"]["reason"]
    assert HARD_DANCE_PARENT_GENRES == frozenset({"Hardstyle", "Hardcore", "Happy Hardcore"})


def test_artist_advisory_exception_blocks_automatic_promotion():
    proposal = _propose(
        [HARDSTYLE_PARENT, _exact_artist_derived("Euphoric")],
        hdrr_policy={"mode": "suggest", "artist_exceptions": ["Da Tweekaz"]},
    )
    assert proposal["subgenre"] == ""
    policy = proposal["hdrr_subgenre_policy"]
    assert policy["selected"] is False
    assert policy["artist_exception"] == "Da Tweekaz"


def test_recording_subgenre_conflict_is_not_arbitrated_by_hdrr():
    conflicting = _discogs("Escape", ["Da Tweekaz"], 182.0, ["Rawstyle"]) + _discogs(
        "Escape", ["Da Tweekaz"], 182.0, ["Euphoric"]
    )
    proposal = _propose([HARDSTYLE_PARENT] + conflicting + [_exact_artist_derived("Euphoric")])
    assert proposal["subgenre"] == "CONFLICT"
    policy = proposal["hdrr_subgenre_policy"]
    assert policy["selected"] is False
    assert "disagrees" in policy["conflict_reason"]


def test_parent_conflict_keeps_hdrr_subgenre_unresolved():
    meta, candidates = ALAGUAN
    proposal = build_track_proposal(meta, candidates, artist_rules=[])
    assert proposal["genre_resolution"]["state"] == "parent_conflict"
    assert proposal["subgenre"] == ""
    assert proposal["hdrr_subgenre_policy"]["selected"] is False


def test_missing_hdrr_response_is_never_guessed_into_a_subgenre():
    proposal = _propose([HARDSTYLE_PARENT])
    assert proposal["subgenre"] == ""
    policy = proposal["hdrr_subgenre_policy"]
    assert policy["identity_provenance"] == "no_stored_match"
    assert policy["selected"] is False
    assert "never converted into a genre" in policy["reason"]


def test_policy_reports_cache_and_fresh_provenance_separately():
    cand = _exact_artist_derived("Euphoric")
    cand.source_metadata = {
        **cand.source_metadata,
        "lookup_provenance": "cache",
        "from_cache": True,
        "request_made": False,
    }
    policy = evaluate_hdrr_subgenre_policy(
        meta=_meta("Da Tweekaz", "Escape", 182.35),
        candidates=[HARDSTYLE_PARENT, cand],
        parent_genre="Hardstyle",
        proposed_subgenre="",
    )
    assert policy["lookup_provenance"] == "cache"
    assert policy["from_cache"] is True
    assert policy["request_made"] is False
    assert policy["source_url"] == ""
