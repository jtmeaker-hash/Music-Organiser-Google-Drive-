"""v2.1.5 P0: honest parent hints, edition tolerance and provisional-parent safety.

Every fixture reconstructs a reported production case from stored-evidence shape. Nothing here is a
ground-truth label, an accuracy measurement or a live provider call. Hints are suggestions only and
never authorize a move.
"""
from __future__ import annotations

import pytest

from musicvault.core.genre_hints import (
    build_parent_hints,
    duration_matches_within_tolerance,
)
from musicvault.core.rules import build_track_proposal, canonical_evidence, evaluate_hdrr_subgenre_policy

from tests.test_v213_metadata_quality import (
    ALAGUAN,
    HIGHER,
    IGNITE,
    _discogs,
    _hdrr,
    _meta,
    _sonovault,
)
from tests.test_v214_hdrr_policy import _exact_artist_derived


def _propose(meta, candidates, **kwargs):
    return build_track_proposal(meta, candidates, artist_rules=[], **kwargs)


# ---------------------------------------------------------------------------------------------
# Drop That Low: a provisional/embedded parent must not look accepted
# ---------------------------------------------------------------------------------------------

DROP_META = _meta("Dr. Rude", "Drop That Low", 216.83)
DROP_META.embedded_genre = "Hardcore"


def test_provisional_embedded_parent_is_not_accepted_and_does_not_authorize_hdrr():
    conflicted = _discogs("Drop That Low", ["Dr. Rude"], 271.0, ["Hardstyle"])[0]
    conflicted.verification = "Duration conflict"
    candidates = [conflicted, _exact_artist_derived("Rawstyle", artists=("Dr. Rude",))]
    proposal = _propose(DROP_META, candidates, hdrr_policy={"mode": "suggest"})

    # The embedded "Hardcore" tag stays a proposal/hint; it is not an accepted parent.
    assert proposal["genre_resolution"]["state"] == "no_recording_specific_genre"
    assert proposal["accepted_parent"] == ""
    assert proposal["accepted_parent_trusted"] is False
    policy = proposal["hdrr_subgenre_policy"]
    assert policy["parent_trusted"] is False
    assert policy["selected"] is False
    assert policy["subgenre"] == ""
    assert "no accepted parent" in policy["reason"]
    assert "provisional value" in policy["reason"]
    # The useful HDRR signal is still exposed, unselected.
    assert policy["suggested_subgenre"] == "Rawstyle"
    assert policy["suggested_parent"] == "Hardstyle"
    hdrr_hints = proposal["parent_hints"]["hdrr_suggestions"]
    assert any(h["subgenre"] == "Rawstyle" and h["selected"] is False for h in hdrr_hints)


def test_duration_conflict_beyond_tolerance_contributes_no_edition_hint():
    candidate = _discogs("Drop That Low", ["Dr. Rude"], 271.0, ["Hardstyle"])[0]
    candidate.verification = "Duration conflict"
    hints = build_parent_hints([candidate], {"artist": "Dr. Rude", "title": "Drop That Low", "duration": "216.83"})
    assert hints["edition_hints"] == []
    assert all(
        not s["recording_specific_families"] for s in hints["suggested_parents"]
    )


def test_small_duration_rounding_is_an_edition_hint_only_and_borrows_no_bpm_or_key():
    candidate = _discogs("Track", ["Artist"], 92.0, ["Hardstyle"])[0]
    candidate.verification = "Duration conflict"
    candidate.bpm = 999.0
    candidate.key = "12B"
    meta = _meta("Artist", "Track", 90.0)
    proposal = _propose(meta, [candidate])

    hints = proposal["parent_hints"]
    assert hints["edition_hints"]
    assert hints["edition_hints"][0]["borrows_bpm_or_key"] is False
    assert proposal["accepted_parent"] == ""
    assert proposal["bpm"] != 999
    assert proposal["key"] != "12B"
    assert duration_matches_within_tolerance(90.0, 92.0) is True
    assert duration_matches_within_tolerance(166.09, 191.0) is False


# ---------------------------------------------------------------------------------------------
# Broad vs specific release labels and independent families
# ---------------------------------------------------------------------------------------------

def test_one_release_with_happy_hardcore_and_hardcore_is_one_compatible_vote():
    hints = build_parent_hints(ALAGUAN[1], {"artist": ALAGUAN[0].artist, "title": ALAGUAN[0].title})
    happy = next(s for s in hints["suggested_parents"] if s["parent"] == "Happy Hardcore")
    assert happy["broad_compatible_labels"] == ["Hardcore"]
    assert happy["independent_family_count"] == 1
    # The broad label is explained, not reported as a second independent parent.
    assert not any(s["parent"] == "Hardcore" and s["independent_family_count"] for s in hints["suggested_parents"])
    assert hints["state"] == "suggestion"
    assert hints["primary_suggestion"]["move_authorized"] is False


def test_a_second_independent_source_naming_the_broad_parent_is_a_real_conflict():
    hints = build_parent_hints(IGNITE[1], {"artist": IGNITE[0].artist, "title": IGNITE[0].title})
    parents = {s["parent"]: s for s in hints["suggested_parents"]}
    assert set(parents) == {"Happy Hardcore", "Hardcore"}
    assert parents["Hardcore"]["independent_family_count"] == 2
    assert hints["state"] == "conflict"
    assert hints["primary_suggestion"] is not None
    assert all(s["move_authorized"] is False for s in hints["suggested_parents"])


def test_two_release_entries_from_one_provider_are_not_independent_votes():
    hints = build_parent_hints(HIGHER[1], {"artist": HIGHER[0].artist, "title": HIGHER[0].title})
    parents = {s["parent"]: s for s in hints["suggested_parents"]}
    # Electro House + Progressive House from two Discogs rows are one House family; SonoVault's
    # bare Electro is a genuinely different parent. No lexical choice is made.
    assert parents["House"]["independent_family_count"] == 1
    assert parents["Electro"]["independent_family_count"] == 1
    assert hints["state"] == "conflict"
    assert hints["accepted_parent"] == ""


def test_hdrr_artist_derived_parent_is_never_reported_as_recording_specific():
    meta = _meta("Da Tweekaz", "Escape", 182.3)
    candidates = [_exact_artist_derived("Euphoric")]
    hints = build_parent_hints(candidates, {"artist": meta.artist, "title": meta.title})
    hardstyle = next(s for s in hints["suggested_parents"] if s["parent"] == "Hardstyle")
    assert hardstyle["recording_specific_families"] == []
    assert "non-recording hint" in hardstyle["reason"]


# ---------------------------------------------------------------------------------------------
# Positive controls preserved
# ---------------------------------------------------------------------------------------------

def test_da_tweekaz_escape_still_resolves_hardstyle_and_medium_subgenre():
    meta = _meta("Da Tweekaz", "Escape", 182.35)
    candidates = [
        _sonovault("Escape", ["Da Tweekaz"], 182.0, ["Hardstyle"]),
        _exact_artist_derived("Euphoric"),
    ]
    proposal = _propose(meta, candidates)
    assert proposal["genre"] == "Hardstyle"
    assert proposal["accepted_parent_trusted"] is True
    assert proposal["subgenre"] == "Euphoric"
    assert proposal["parent_hints"]["state"] == "resolved"


def test_a_resolved_parent_always_has_accepted_evidence():
    meta = _meta("Da Tweekaz", "Escape", 182.35)
    candidates = [_sonovault("Escape", ["Da Tweekaz"], 182.0, ["Hardstyle"])]
    proposal = _propose(meta, candidates)
    assert proposal["genre"] == "Hardstyle"
    bundle = canonical_evidence(candidates, proposal)
    assert bundle["used"]
    assert bundle["used"][0]["contributed_parent"] is True
    assert bundle["used"][0]["contributed_parents"] == ["Hardstyle"]


def test_parent_only_track_keeps_a_missing_subgenre_without_blocking_the_parent():
    meta = _meta("Darren Styles, Dougal & Jacob Wellfair", "Home", 201.0)
    candidates = [_sonovault("Home", ["Darren Styles", "Dougal", "Jacob Wellfair"], 201.0, ["Happy Hardcore"])]
    proposal = _propose(meta, candidates)
    assert proposal["genre"] == "Happy Hardcore"
    assert proposal["subgenre"] == ""
    assert proposal["accepted_parent"] == "Happy Hardcore"
    hints = proposal["parent_hints"]
    assert hints["state"] == "resolved"
    assert hints["hints"]["Happy Hardcore"]["recording_specific_families"] == ["sonovault"]
    assert hints["move_authorized"] is False
