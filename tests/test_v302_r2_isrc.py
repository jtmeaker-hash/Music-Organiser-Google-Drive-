"""Synthetic-only tests for ISRC-first recording identity analysis (no live/network data)."""
from __future__ import annotations

from musicvault.v3.isrc_identity import (
    AVAIL_AMBIGUOUS_MULTIPLE,
    AVAIL_BLOCKED_ONLY,
    AVAIL_MISSING,
    AVAIL_TRUSTED_CATALOGUE,
    AVAIL_UNKNOWN_NOT_CAPTURED,
    AVAIL_WEAK_ONLY,
    SOURCE_BLOCKED,
    ST_DIFF_ARTIST,
    ST_EXACT_MD5_BYTE,
    ST_HOLD_ISRC_ARTIST,
    ST_HOLD_ISRC_AMBIGUOUS,
    ST_HOLD_ISRC_DURATION,
    ST_HOLD_ISRC_VERSION,
    ST_HOLD_RECORDING_ARTIST,
    ST_RECORDING_ID_CANDIDATE,
    ST_TRUSTED_ISRC_DUPLICATE,
    classify_isrc_pair,
    coverage_counts,
    extract_file_isrc_profile,
    historical_pair_reconciliation,
    incoming_profile_from_existing_capture,
    index_trusted_isrc,
    is_valid_isrc_structure,
    normalize_isrc,
    pair_key,
    trust_decision_for_catalogue,
)


def _profile(fid, *, raw="USABC1234567", artist="Example Artist", title="Example Song", version="",
             md5="aaaa", size=100, duration=200.0, recording_id="", cohort="active",
             catalogue=(), is_incoming=False, isrc_not_captured=False):
    rec = {
        "file_id": fid, "file_name": f"{title}.flac", "embedded_isrc": raw,
        "embedded_artist": artist, "embedded_title": title, "embedded_version": version,
        "md5": md5, "size": size, "duration": duration, "recording_id": recording_id,
        "cohort": cohort, "is_incoming": is_incoming, "isrc_not_captured": isrc_not_captured,
    }
    return extract_file_isrc_profile(rec, catalogue_evidence=catalogue)


def test_normalize_structure_case_separators_and_raw_preservation():
    p = normalize_isrc("qt-65z-26-44524")
    assert p["status"] == "valid"
    assert p["normalized"] == "QT65Z2644524"
    assert p["raw"] == "qt-65z-26-44524"
    assert p["values"][0]["raw"] == "qt-65z-26-44524"
    assert is_valid_isrc_structure("USABC1234567")
    assert not is_valid_isrc_structure("USABC123456")   # 11 chars
    assert not is_valid_isrc_structure("1SABC1234567")  # prefix must be 2 letters
    assert not is_valid_isrc_structure("USABC123456A")  # last 7 must be digits
    invalid = normalize_isrc("-")
    assert invalid["status"] == "invalid" and invalid["raw"] == "-"
    assert normalize_isrc("")["status"] == "missing"


def test_multiple_isrcs_preserved_but_ambiguous_for_automatic_matching():
    p = normalize_isrc("USABC1234567; GBXYZ7654321")
    assert p["status"] == "multiple_valid"
    assert p["normalized_values"] == ["GBXYZ7654321", "USABC1234567"]
    assert p["multiple_distinct_valid"]
    prof = _profile("a1", raw="USABC1234567; GBXYZ7654321")
    assert prof["raw_values_preserved"] == ["USABC1234567; GBXYZ7654321"]
    assert prof["isrc_availability"] == AVAIL_AMBIGUOUS_MULTIPLE
    assert prof["trusted_isrcs"] == []
    assert sorted(prof["ambiguous_isrcs"]) == ["GBXYZ7654321", "USABC1234567"]
    other = _profile("a2", raw="USABC1234567", md5="bbbb")
    pair = classify_isrc_pair(prof, other)
    assert pair["status"] == ST_HOLD_ISRC_AMBIGUOUS
    assert pair["auto_action"].startswith("none_")


def test_same_trusted_isrc_across_formats_is_recording_candidate_not_identical_file():
    a = _profile("a1", raw="USABC1234567", title="Example Song", md5="aaaa", duration=200.0)
    b = _profile("a2", raw="us-abc-12-34567", title="Example Song", md5="bbbb", duration=201.0)
    idx = index_trusted_isrc([a, b])
    assert idx["index"]["USABC1234567"] == ["a1", "a2"]
    assert idx["unique_unordered_pair_count"] == 1
    pair = classify_isrc_pair(a, b)
    assert pair["status"] == ST_TRUSTED_ISRC_DUPLICATE
    assert pair["confidence"] == "HIGH"
    assert pair["evidence_class"] == "strong_recording_duplicate_candidate"
    assert pair["evidence"]["md5_equal"] is False
    assert pair["evidence"]["identical_file"] is False
    assert pair["auto_delete_permitted"] is False


def test_same_code_conflicting_version_or_edit_is_held():
    orig = _profile("a1", raw="USABC1234567", title="Example Song")
    ext = _profile("a2", raw="USABC1234567", title="Example Song (Extended Mix)", md5="bbbb")
    pair = classify_isrc_pair(orig, ext)
    assert pair["status"] == ST_HOLD_ISRC_VERSION
    assert "trusted_isrc_match_version_or_edit_conflict" in pair["hold_reasons"]
    remix = _profile("a3", raw="USABC1234567", title="Example Song (Example Remixer Remix)", md5="cccc")
    pair2 = classify_isrc_pair(orig, remix)
    assert pair2["status"] == ST_HOLD_ISRC_VERSION
    assert pair2["review_required"] is True


def test_same_code_artist_or_material_duration_conflict_is_held():
    a = _profile("a1", raw="USABC1234567", artist="Artist One", title="Same Song")
    b = _profile("a2", raw="USABC1234567", artist="Artist Two", title="Same Song", md5="bbbb")
    assert classify_isrc_pair(a, b)["status"] == ST_HOLD_ISRC_ARTIST
    c = _profile("a3", raw="USABC1234567", artist="Artist One", title="Same Song", md5="cccc", duration=260.0)
    pair = classify_isrc_pair(a, c)
    assert pair["status"] == ST_HOLD_ISRC_DURATION
    assert "trusted_isrc_match_material_duration_divergence" in pair["hold_reasons"]


def test_different_codes_identical_bytes_is_byte_duplicate_with_isrc_conflict_hold():
    a = _profile("a1", raw="USABC1234567", md5="samehash", title="Song A")
    b = _profile("a2", raw="GBXYZ7654321", md5="samehash", title="Song B")
    pair = classify_isrc_pair(a, b)
    assert pair["status"] == ST_EXACT_MD5_BYTE
    assert pair["evidence_class"] == "confirmed_byte_duplicate"
    assert pair["evidence"]["isrc_conflict_on_byte_identical_files"] is True
    assert pair["review_required"] is True
    assert "conflicting_or_ambiguous_isrc_on_byte_identical_files_hold_review" in pair["hold_reasons"]


def test_missing_code_with_strong_recording_id_is_strong_candidate_not_nonduplicate():
    a = _profile("a1", raw="", md5="aaaa", recording_id="rec-1", title="Different Filename One", artist="Artist")
    b = _profile("a2", raw="", md5="bbbb", recording_id="rec-1", title="Different Filename Two", artist="Artist")
    assert a["isrc_availability"] == AVAIL_MISSING
    pair = classify_isrc_pair(a, b)
    assert pair["status"] == ST_RECORDING_ID_CANDIDATE
    assert pair["evidence_class"] == "strong_recording_id_candidate"
    assert pair["evidence"]["missing_isrc_is_unknown_not_nonduplicate"] is True
    assert pair["auto_action"].startswith("none_")


def test_same_title_different_artist_metadata_only_not_strong_duplicate():
    a = _profile("a1", raw="", artist="Artist One", title="Same Title", md5="aaaa")
    b = _profile("a2", raw="", artist="Artist Two", title="Same Title", md5="bbbb")
    pair = classify_isrc_pair(a, b)
    assert pair["status"] == ST_DIFF_ARTIST
    assert pair["evidence_class"] == "metadata_only_no_duplicate_evidence"
    assert pair["evidence"]["missing_isrc_is_unknown_not_nonduplicate"] is True


def test_recording_id_with_artist_conflict_is_held():
    a = _profile("a1", raw="", recording_id="rec-2", artist="Artist One", title="One")
    b = _profile("a2", raw="", recording_id="rec-2", artist="Artist Two", title="Two", md5="bbbb")
    pair = classify_isrc_pair(a, b)
    assert pair["status"] == ST_HOLD_RECORDING_ARTIST
    assert pair["review_required"] is True


def test_invalid_abmiguous_and_syntax_valid_alone_are_not_trusted():
    invalid = _profile("a1", raw="-")
    assert invalid["trusted_isrcs"] == []
    assert invalid["invalid_raw_values"] == ["-"]
    assert invalid["isrc_availability"] != AVAIL_TRUSTED_CATALOGUE
    weak_decision = trust_decision_for_catalogue(
        source_family="musicbrainz", provider="MusicBrainz", verification="Duration supported",
        verified_recording_link=True, trusted_catalogue_isrc=True,
    )
    assert weak_decision["trusted"] is False
    # A syntactically valid code in unverified/weak evidence is preserved but not indexed.
    weak = _profile("a2", raw="", catalogue=[{
        "provider": "MusicBrainz", "source_family": "musicbrainz", "verification": "Duration supported",
        "isrc": "USABC1234567", "verified_recording_link": True, "trusted_catalogue_isrc": True,
    }])
    assert weak["isrc_availability"] == AVAIL_WEAK_ONLY
    assert weak["trusted_isrcs"] == []
    assert weak["weak_unverified_isrcs"] == ["USABC1234567"]
    blocked = _profile("a3", raw="", catalogue=[{
        "provider": "SonoVault", "source_family": "sonovault", "verification": "ISRC supported",
        "isrc": "GBXYZ7654321", "verified_recording_link": True, "trusted_catalogue_isrc": True,
    }])
    assert blocked["isrc_availability"] == AVAIL_BLOCKED_ONLY
    assert blocked["trusted_isrcs"] == []
    assert blocked["blocked_evidence"][0]["source_kind"] == SOURCE_BLOCKED


def test_trusted_catalogue_recording_link_requires_permitted_verified_source():
    ok = trust_decision_for_catalogue(
        source_family="hdrr", provider="HDRR", verification="ISRC supported",
        verified_recording_link=True, trusted_catalogue_isrc=True,
    )
    assert ok["trusted"] is True and ok["source_kind"] == "trusted_catalogue_recording_link"
    blocked = trust_decision_for_catalogue(
        source_family="audiometa", provider="Audiometa", verification="ISRC supported",
        verified_recording_link=True, trusted_catalogue_isrc=True,
    )
    assert blocked["trusted"] is False and blocked["source_kind"] == SOURCE_BLOCKED
    weak = trust_decision_for_catalogue(
        source_family="local_acoustic", provider="Local Acoustic DSP", verification="ISRC supported",
        verified_recording_link=True, trusted_catalogue_isrc=True,
    )
    assert weak["trusted"] is False and weak["source_kind"] == "weak_or_unverified_catalogue_candidate"
    prof = _profile("cat1", raw="", catalogue=[{
        "provider": "HDRR", "source_family": "hdrr", "verification": "ISRC supported",
        "isrc": "SE6QE2358094", "verified_recording_link": True, "trusted_catalogue_isrc": True,
        "recording_id": "hdrr-1",
    }])
    assert prof["trusted_isrcs"] == ["SE6QE2358094"]
    assert prof["isrc_availability"] == AVAIL_TRUSTED_CATALOGUE
    assert prof["isrc_evidence"][1]["provenance"]["verification"] == "ISRC supported"


def test_duplicate_unordered_pair_and_historic_group_reconciliation():
    a = _profile("a1", raw="USABC1234567", md5="m1")
    b = _profile("a2", raw="USABC1234567", md5="m2")
    c = _profile("a3", raw="USABC1234567", md5="m3")
    idx = index_trusted_isrc([c, a, b, a])
    assert idx["groups"][0]["file_ids"] == ["a1", "a2", "a3"]
    assert idx["unique_unordered_pair_count"] == 3
    assert pair_key("b", "a") == pair_key("a", "b")
    # Feeding both orientations of the same pair must not double count.
    links = [
        {"file_id": "a1", "duplicate_file_id": "a2", "kind": "exact_md5"},
        {"file_id": "a2", "duplicate_file_id": "a1", "kind": "exact_md5"},
        {"file_id": "a2", "duplicate_file_id": "a3", "kind": "exact_md5"},
        {"file_id": "a3", "duplicate_file_id": "a2", "kind": "exact_md5"},
    ]
    profiles = {"a1": a, "a2": b, "a3": c}
    hist = historical_pair_reconciliation(links, profiles, prior_pairs=[])
    assert hist["historical_directional_rows"] == 4
    assert hist["historical_unique_pairs"] == 2
    assert hist["historical_groups"] == 1
    assert hist["historical_group_file_ids"] == [["a1", "a2", "a3"]]
    assert hist["historical_pairs_status_counts"][ST_TRUSTED_ISRC_DUPLICATE] == 2


def test_incoming_unknown_not_captured_and_coverage_counts():
    inc = incoming_profile_from_existing_capture({
        "file_id": "inc1", "name": "Title - Artist.flac", "parsed_artist": "Artist",
        "parsed_title": "Title", "incoming_md5": "abc", "incoming_size_bytes": 12,
    })
    assert inc["isrc_availability"] == AVAIL_UNKNOWN_NOT_CAPTURED
    assert inc["trusted_isrcs"] == []
    assert inc["raw_values_preserved"] == []
    active = _profile("a1", raw="USABC1234567")
    cov = coverage_counts([active, inc])
    assert cov["availability_counts"][AVAIL_UNKNOWN_NOT_CAPTURED] == 1
    assert cov["files_with_trusted_isrc"] == 1
    assert cov["files_missing_isrc"] == 0
    assert inc["isrc_not_captured"] is True
