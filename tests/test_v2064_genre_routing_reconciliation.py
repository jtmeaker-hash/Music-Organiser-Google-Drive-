"""
v2.0.6.4 regression tests for the approved product decisions.

Covers HDRR track-level vs artist-derived genre provenance, configurable artist rules with
track-specific precedence, standalone acoustic key acceptance, routing eligibility for validated
MEDIUM classifications, and ISRC/edition conflict guards.
"""
from dataclasses import replace

from musicvault.core.artist_rules import DEFAULT_PEYGAN_RULE
from musicvault.core.coverage import _genre_routing_eligible
from musicvault.core.matcher import verify_recording_candidate
from musicvault.core.rules import build_track_proposal, classify_candidate_genre_provenance, field_decision
from musicvault.models import Candidate, TrackMetadata
from musicvault.providers.hdrr import HDRRProvider


def _hdrr_item(genre_slug="euphoric-hardstyle", genre_label="Euphoric Hardstyle"):
    return {
        "track_slug": "famous-9",
        "title": "Famous",
        "artists": ["PEYGAN", "Firelite"],
        "raw_genre_slug": genre_slug,
        "raw_genre_label": genre_label,
        "release_year": 2026,
        "release_date": "2026-03-01",
    }


def _hdrr():
    return HDRRProvider(db=None, offline_only=True, fetch_track_details_for_isrc=False)


# --- HDRR provenance separation ----------------------------------------------------------------


def test_hdrr_exact_track_level_genre_is_recording_specific():
    cand = _hdrr()._build_candidate(_hdrr_item(), "exact")
    assert cand.genre_evidence_kind == "recording_specific"
    assert cand.source_metadata["genre_provenance_status"] == "track_level_catalogue_genre"
    assert classify_candidate_genre_provenance(cand) == "recording_specific"


def test_hdrr_fuzzy_track_level_genre_stays_artist_derived():
    # A track-level label on a merely fuzzy match must not promote.
    cand = _hdrr()._build_candidate(_hdrr_item(), "fuzzy_conservative")
    assert cand.genre_evidence_kind == "artist_derived"
    assert cand.source_metadata["genre_provenance_status"] == "track_level_fuzzy_match_hold"
    assert classify_candidate_genre_provenance(cand) == "artist_derived"


def test_hdrr_artist_only_genre_stays_artist_derived():
    # No per-track genre on the catalogue item: only artist-profile inference remains.
    cand = _hdrr()._build_candidate(_hdrr_item("", ""), "exact")
    assert cand.genre_evidence_kind == "artist_derived"
    assert cand.source_metadata["genre_provenance_status"] == "artist_level_genre_only"
    assert classify_candidate_genre_provenance(cand) == "artist_derived"


def test_hdrr_exact_track_level_genre_promotes_to_medium():
    meta = TrackMetadata(artist="Firelite & PEYGAN", title="Famous", duration=168.0, isrc="BEB682600029")
    cand = _hdrr()._build_candidate(_hdrr_item(), "exact")
    prop = build_track_proposal(meta, [cand], artist_rules=[])
    level, reason = field_decision([cand], "genre", prop)
    assert prop["genre"] == "Hardstyle"
    assert level == "MEDIUM"
    assert "catalogue genre" in reason
    # HDRR must never invent BPM/key/duration.
    assert prop["bpm"] == ""
    assert prop["key"] == ""


def test_hdrr_artist_derived_genre_stays_low():
    meta = TrackMetadata(artist="Firelite", title="Famous", duration=168.0)
    base = _hdrr()._build_candidate(_hdrr_item(), "exact")
    cand = replace(base, genre_evidence_kind="artist_derived")
    prop = build_track_proposal(meta, [cand], artist_rules=[])
    level, reason = field_decision([cand], "genre", prop)
    assert prop["genre"] == ""
    assert level == "LOW"
    assert "artist-derived" in reason


# --- Configurable artist rules with track-specific precedence -----------------------------------


def test_track_level_evidence_outranks_discouraged_artist_hint():
    # A parent-genre artist hint must not hold track-level evidence at LOW: it is proposed for
    # review at MEDIUM instead of being forced to the artist's preference.
    meta = TrackMetadata(artist="PEYGAN", title="Famous", duration=168.0)
    cand = _hdrr()._build_candidate(_hdrr_item(), "exact")
    rule = replace(DEFAULT_PEYGAN_RULE, discouraged=["Hardstyle"])
    prop = build_track_proposal(meta, [cand], artist_rules=[rule])
    level, reason = field_decision([cand], "genre", prop)
    assert prop["genre"] == "Hardstyle"
    assert level == "MEDIUM"
    assert "discouraged artist hint" in reason


def test_peygan_subgenre_hint_is_flagged_without_demoting_track_level_genre():
    # The shipped Peygan default discourages the Euphoric subgenre. That holds the subgenre for
    # review while the track-level parent genre is still proposed.
    meta = TrackMetadata(artist="PEYGAN", title="Famous", duration=168.0)
    cand = _hdrr()._build_candidate(_hdrr_item(), "exact")
    prop = build_track_proposal(meta, [cand], artist_rules=[DEFAULT_PEYGAN_RULE])
    assert prop["genre"] == "Hardstyle"
    assert field_decision([cand], "genre", prop)[0] == "MEDIUM"
    assert field_decision([cand], "subgenre", prop)[0] == "LOW"


def test_recording_specific_subgenre_beats_explicit_artist_override():
    meta = TrackMetadata(artist="PEYGAN", title="Famous", duration=168.0, isrc="BEB682600029")
    mb = Candidate(
        provider="MusicBrainz",
        title="Famous",
        artists=["PEYGAN"],
        duration=168.0,
        isrc="BEB682600029",
        genre=["Hardstyle", "Rawstyle"],
        verification="ISRC supported",
        match_confidence="exact",
        source_family="musicbrainz",
        genre_evidence_kind="recording_specific",
    )
    # The rule would override to Euphoric, but recording-verified evidence (Rawstyle) wins.
    rule = replace(DEFAULT_PEYGAN_RULE, explicit_override_subgenre="Euphoric")
    prop = build_track_proposal(meta, [mb], artist_rules=[rule])
    assert prop["subgenre"] == "Rawstyle"
    level, _ = field_decision([mb], "subgenre", prop)
    assert level in ("MEDIUM", "HIGH")


# --- Standalone acoustic key acceptance --------------------------------------------------------


def _acoustic_key_candidate(confidence):
    return Candidate(
        provider="Local Acoustic DSP",
        title="Famous",
        artists=["PEYGAN"],
        duration=168.0,
        key="8A",
        verification="Duration supported",
        match_confidence="exact",
        source_family="local_acoustic",
        genre_evidence_kind="unknown_provenance",
        source_metadata={"evidence_origin": "first_party_local_acoustic_dsp", "key_confidence": confidence},
    )


def test_standalone_medium_acoustic_key_is_proposed_for_review():
    meta = TrackMetadata(artist="PEYGAN", title="Famous", duration=168.0)
    cand = _acoustic_key_candidate("MEDIUM")
    prop = build_track_proposal(meta, [cand], artist_rules=[])
    level, reason = field_decision([cand], "key", prop)
    assert prop["key"] == "8A"
    assert level == "MEDIUM"
    assert "standalone" in reason


def test_standalone_low_acoustic_key_stays_low():
    meta = TrackMetadata(artist="PEYGAN", title="Famous", duration=168.0)
    cand = _acoustic_key_candidate("LOW")
    prop = build_track_proposal(meta, [cand], artist_rules=[])
    level, _ = field_decision([cand], "key", prop)
    # build_track_proposal may not surface a LOW key at all; either way it must not promote.
    assert level == "LOW"


def test_corroborated_acoustic_key_is_high():
    meta = TrackMetadata(artist="PEYGAN", title="Famous", duration=168.0)
    cand = _acoustic_key_candidate("HIGH")
    prop = build_track_proposal(meta, [cand], artist_rules=[])
    level, _ = field_decision([cand], "key", prop)
    assert level == "HIGH"


# --- Routing eligibility -----------------------------------------------------------------------

VERIFIED_HIGH = {"state": "verified", "value": "Hardstyle", "confidence": "HIGH", "conflict": False}
MEDIUM_PROPOSAL = {"state": "candidate_only", "value": "Hardstyle", "confidence": "MEDIUM", "conflict": False}
LOW_PROPOSAL = {"state": "candidate_only", "value": "Hardstyle", "confidence": "LOW", "conflict": False}
CONFLICTING = {"state": "conflicting", "value": "", "confidence": "LOW", "conflict": True}
MEDIUM_CONFLICT_FLAG = {"state": "candidate_only", "value": "Hardstyle", "confidence": "MEDIUM", "conflict": True}
MEDIUM_NO_VALUE = {"state": "candidate_only", "value": "", "confidence": "MEDIUM", "conflict": False}


def test_routing_accepts_high_and_validated_medium_only():
    assert _genre_routing_eligible(VERIFIED_HIGH) is True
    assert _genre_routing_eligible(MEDIUM_PROPOSAL) is True
    assert _genre_routing_eligible(LOW_PROPOSAL) is False
    assert _genre_routing_eligible(CONFLICTING) is False
    assert _genre_routing_eligible(MEDIUM_CONFLICT_FLAG) is False
    assert _genre_routing_eligible(MEDIUM_NO_VALUE) is False


# --- ISRC reuse / edition guards ----------------------------------------------------------------


def _verify(query_title, candidate_title, local_isrc="GB1234567890", candidate_isrc="GB1234567890"):
    return verify_recording_candidate(
        query_artist="Sub Zero Project",
        query_title=query_title,
        identity_confidence="verified_embedded",
        local_isrc=local_isrc,
        local_duration=300.0,
        candidate_title=candidate_title,
        candidate_artists=["Sub Zero Project"],
        candidate_isrc=candidate_isrc,
        candidate_duration=300.0,
    )


def test_equal_isrc_does_not_merge_explicitly_different_editions():
    # A provider reusing one ISRC across an original and an extended mix must not merge them.
    assert _verify("The Project", "The Project (Extended Mix)") == "Version conflict"
    assert _verify("The Project (Extended Mix)", "The Project") == "Version conflict"


def test_equal_isrc_with_matching_edition_is_accepted():
    assert _verify("The Project (Extended Mix)", "The Project (Extended Mix)") == "ISRC supported"
    assert _verify("The Project", "The Project") == "ISRC supported"


def test_different_isrc_still_conflicts_before_edition_logic():
    assert _verify("The Project", "The Project", "GB1111111111", "GB2222222222") == "ISRC conflict"


# --- Routing confidence: corroborated vs provisional (never move-enabled) ----------------------

from musicvault.core.coverage import _genre_routing_evidence  # noqa: E402


def _genre_item(**overrides):
    base = {
        "state": "candidate_only",
        "value": "Hardstyle",
        "confidence": "MEDIUM",
        "conflict": False,
        "provenance": ["hdrr"],
        "genre_evidence_kind": "recording_specific",
    }
    base.update(overrides)
    return base


def test_single_source_hdrr_medium_is_provisional_not_corroborated():
    ev = _genre_routing_evidence(_genre_item())
    assert ev["routing_confidence"] == "provisional"
    assert ev["genre_corroborated"] is False
    assert ev["genre_confidence"] == "MEDIUM"
    assert ev["genre_provenance"] == "track_level_catalogue"
    assert ev["genre_source_families"] == ["hdrr"]
    assert ev["genre_independent_family_count"] == 1


def test_two_independent_families_make_a_medium_genre_corroborated():
    ev = _genre_routing_evidence(
        _genre_item(provenance=["hdrr", "musicbrainz"], genre_evidence_kind="recording_specific")
    )
    assert ev["routing_confidence"] == "corroborated"
    assert ev["genre_corroborated"] is True
    assert ev["genre_independent_family_count"] == 2
    assert ev["genre_provenance"] == "track_level_catalogue"


def test_high_classification_is_always_corroborated():
    ev = _genre_routing_evidence(_genre_item(confidence="HIGH", state="verified"))
    assert ev["routing_confidence"] == "corroborated"
    assert ev["genre_corroborated"] is True


def test_syndicated_spotify_ecosystem_sources_do_not_count_as_independent():
    # HDRR / SonoVault / AudioMeta derive from the same upstream catalogue: agreement between them
    # is duplication, not corroboration.
    ev = _genre_routing_evidence(_genre_item(provenance=["hdrr", "sonovault", "audiometa"]))
    assert ev["genre_independent_family_count"] == 1
    assert ev["routing_confidence"] == "provisional"


def test_artist_rule_only_classification_is_provisional_artist_inference():
    ev = _genre_routing_evidence(
        _genre_item(provenance=["artist_rule"], genre_evidence_kind="artist_derived")
    )
    assert ev["genre_source_families"] == []
    assert ev["genre_independent_family_count"] == 0
    assert ev["genre_provenance"] == "artist_derived"
    assert ev["routing_confidence"] == "provisional"


def test_manual_or_embedded_provenance_is_not_catalogue_corroboration():
    for fam in ("manual", "embedded"):
        ev = _genre_routing_evidence(_genre_item(provenance=[fam]))
        assert ev["genre_source_families"] == [], fam
        assert ev["routing_confidence"] == "provisional", fam


def test_unknown_provenance_is_labelled_conservatively():
    ev = _genre_routing_evidence(_genre_item(provenance=[], genre_evidence_kind="unknown_provenance"))
    assert ev["genre_provenance"] == "unknown_provenance"
    assert ev["routing_confidence"] == "provisional"


def test_text_only_hdrr_identity_is_not_recording_verification():
    """
    An HDRR catalogue item matched on artist/title text verifies neither duration nor ISRC. The
    provisional route must say so, so a single-source genre derived from it is never read as if the
    recording had been verified.
    """
    from musicvault.core.coverage import _identity_verification_status
    from musicvault.models import Track

    text_only = Candidate(
        provider="HDRR",
        title="Famous",
        artists=["PEYGAN"],
        genre=["Euphoric Hardstyle"],
        verification="Text only",
        source_family="hdrr",
        match_confidence="exact",
    )
    track = Track("fid", "PEYGAN - Famous.flac", metadata=TrackMetadata(artist="PEYGAN", title="Famous"))
    assert _identity_verification_status(track, [text_only]) == "text_only"

    duration = replace(text_only, verification="Duration supported")
    assert _identity_verification_status(track, [duration]) == "duration_supported"

    isrc = replace(text_only, verification="ISRC supported")
    assert _identity_verification_status(track, [isrc]) == "isrc_supported"

    embedded_isrc = Track(
        "fid", "PEYGAN - Famous.flac",
        metadata=TrackMetadata(artist="PEYGAN", title="Famous", isrc="BEB682600029"),
    )
    assert _identity_verification_status(embedded_isrc, [text_only]) == "isrc_supported"
