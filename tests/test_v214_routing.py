"""v2.1.4 P2: parent-genre routing and taxonomy normalization invariants.

Parent genre is required for an automated parent move; subgenre is optional and must never stall an
otherwise eligible parent route. These tests pin the normalization boundaries the brief calls out:
Electro House / Progressive House map to House, genuine standalone Electro stays distinguishable,
and Happy Hardcore vs Hardcore remains an explicit conflict rather than a lexical tie-break.
"""
from __future__ import annotations

from musicvault.core.genre import canonical_genre, validate_effective_pair
from musicvault.core.progress import STATE_CONFLICT, STATE_MISSING, STATE_RESOLVED, DisplayField
from musicvault.core.validation import parent_route_eligibility
from musicvault.models import Candidate, TrackMetadata


def _fields(genre="Hardstyle", subgenre="", *, genre_state=STATE_RESOLVED, sub_state=STATE_MISSING):
    return {
        "genre": DisplayField("genre", genre, "MEDIUM", genre_state, "single recording-supported catalogue genre"),
        "subgenre": DisplayField("subgenre", subgenre, "MEDIUM" if subgenre else "", sub_state, ""),
        "bpm": DisplayField("bpm", "150", "MEDIUM", STATE_RESOLVED, ""),
        "key": DisplayField("key", "4A", "MEDIUM", STATE_RESOLVED, ""),
    }


def _verified(genre="Hardstyle"):
    return [
        Candidate(
            provider="SonoVault",
            title="Escape",
            artists=["Da Tweekaz"],
            duration=182.0,
            genre=[genre],
            verification="Duration supported",
            match_confidence="exact",
            source_family="sonovault",
            genre_evidence_kind="recording_specific",
        )
    ]


def test_house_aliases_collapse_but_electro_stays_distinct():
    assert canonical_genre("Electro House") == "House"
    assert canonical_genre("Progressive House") == "House"
    assert canonical_genre("House") == "House"
    # Genuine standalone Electro is a different configured parent, not collapsed into House.
    assert canonical_genre("Electro") == "Electro"
    assert canonical_genre("Electro") != canonical_genre("House")


def test_happy_hardcore_and_hardcore_remain_distinct_parents():
    assert canonical_genre("Happy Hardcore") == "Happy Hardcore"
    assert canonical_genre("UK Hardcore") == "Happy Hardcore"
    assert canonical_genre("Hardcore") == "Hardcore"
    assert canonical_genre("Happy Hardcore") != canonical_genre("Hardcore")


def test_subgenre_pair_validation_uses_the_configured_parent():
    ok, reason = validate_effective_pair("Hardstyle", "Euphoric")
    assert ok is True and reason == ""
    ok, reason = validate_effective_pair("Hardcore", "Euphoric")
    assert ok is False and reason.startswith("subgenre_parent_mismatch")


def test_missing_subgenre_does_not_block_parent_routing():
    ok, reason = parent_route_eligibility(_fields("Hardstyle", ""), _verified(), "v1", "complete")
    assert ok is True
    assert reason == "parent_genre_ready_subgenre_review"


def test_missing_bpm_or_key_does_not_block_parent_routing():
    fields = _fields("Hardcore", "")
    fields["bpm"] = DisplayField("bpm", "", "", STATE_MISSING, "")
    fields["key"] = DisplayField("key", "", "", STATE_MISSING, "")
    ok, reason = parent_route_eligibility(fields, _verified("Hardcore"), "v1", "complete")
    assert ok is True
    assert reason == "parent_genre_ready_subgenre_review"


def test_conflicting_parent_genre_holds_the_route():
    fields = _fields("", "", genre_state=STATE_CONFLICT)
    ok, reason = parent_route_eligibility(fields, _verified(), "v1", "complete")
    assert ok is False
    assert reason == "parent_genre_disputed"


def test_cross_parent_evidence_holds_even_with_a_value():
    candidates = _verified("Hardstyle") + [
        Candidate(
            provider="Discogs release",
            title="Escape",
            artists=["Da Tweekaz"],
            duration=182.0,
            genre=["Hardcore"],
            verification="Duration supported",
            match_confidence="exact",
            source_family="discogs",
            genre_evidence_kind="recording_specific",
        )
    ]
    ok, reason = parent_route_eligibility(_fields("Hardstyle", ""), candidates, "v1", "complete")
    assert ok is False
    assert reason == "parent_genre_disputed"


def test_unknown_parent_text_is_never_routed():
    ok, reason = parent_route_eligibility(_fields("Quantum Polka", ""), _verified(), "v1", "complete")
    assert ok is False
    assert reason == "parent_genre_not_supported"


def test_unverified_identity_holds_the_route():
    unverified = [
        Candidate(
            provider="SonoVault",
            title="Escape",
            artists=["Da Tweekaz"],
            genre=["Hardstyle"],
            verification="Text only",
            source_family="sonovault",
            genre_evidence_kind="recording_specific",
        )
    ]
    ok, reason = parent_route_eligibility(_fields(), unverified, "v1", "complete")
    assert ok is False
    assert reason == "recording_identity_not_verified"
