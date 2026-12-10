"""v2.2.8 tests: trust benchmark, Wilson calibration, leakage guard, acceptance gates,
recording identity, parent genre disputed/unresolved separation, tempo 10ms-tag & octave
resolution, HDRR ISRC conflict rejection, and enharmonic key normalization."""
from __future__ import annotations

import socket
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.eligibility import field_level_parent_eligibility
from musicvault.core.key_benchmark import (
    RELATION_ADJACENT,
    RELATION_EXACT,
    RELATION_OTHER,
    RELATION_PARALLEL,
    RELATION_RELATIVE,
    key_relation,
)
from musicvault.core.library_authority import filter_eligible_candidates
from musicvault.core.matcher import (
    extract_version_tokens,
    normalize_key_to_camelot,
    versions_compatible,
)
from musicvault.core.progress import DisplayField, STATE_CONFLICT, STATE_MISSING, display_fields_from_proposal
from musicvault.core.rules import (
    build_track_proposal,
    candidate_field_values,
    candidate_identity_rejected,
    evaluate_hdrr_subgenre_policy,
)
from musicvault.core.tempo_resolution import (
    AMBIGUITY_HALF_DOUBLE,
    AMBIGUITY_NONE,
    AMBIGUITY_ROUNDING,
    AMBIGUITY_SOURCE_DISAGREEMENT,
    resolve_tempo,
)
from musicvault.core.trust_benchmark import (
    AMBIGUITY_UNAMBIGUOUS,
    SPLIT_HELD_OUT,
    compare_trust_benchmarks,
    evaluate_acceptance_gates,
    key_relation_extended,
    load_reference_dataset,
    score_trust_benchmark,
    wilson_interval,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


# ---------------------------------------------------------------------------
# 1. Trust Benchmark, Calibration, Leakage Guard & Acceptance Gates
# ---------------------------------------------------------------------------


def test_wilson_interval_and_extended_key_relations():
    assert wilson_interval(0, 0) == (None, None)
    lo, hi = wilson_interval(10, 10)
    assert lo is not None and hi is not None
    assert 0.70 < lo < 0.75 and hi == 1.0
    lo5, hi5 = wilson_interval(5, 10)
    assert round(lo5 + hi5, 3) == 1.0

    # Strict Camelot separation: relative, parallel, and adjacent are NEVER correct
    assert key_relation("8A", "8A") == RELATION_EXACT
    assert key_relation("8A", "8B") == RELATION_RELATIVE
    assert key_relation("8A", "11B") == RELATION_PARALLEL
    assert key_relation("8A", "9A") == RELATION_ADJACENT
    assert key_relation("12A", "1A") == RELATION_ADJACENT
    assert key_relation("1B", "12B") == RELATION_ADJACENT
    assert key_relation("8A", "5B") == RELATION_OTHER
    assert key_relation_extended("9A", "10A") == RELATION_ADJACENT


def test_frozen_v228_reference_dataset_integrity():
    repo_root = Path(__file__).resolve().parents[1]
    csv_path = repo_root / "docs" / "benchmark_v228_reference.csv"
    json_path = repo_root / "docs" / "benchmark_v228_reference.json"
    assert csv_path.is_file()
    assert json_path.is_file()

    csv_rows = load_reference_dataset(csv_path)
    json_rows = load_reference_dataset(json_path)
    assert len(csv_rows) == len(json_rows) >= 100
    assert len({r["file_id"] for r in csv_rows}) == len(csv_rows)

    splits = {r["split"] for r in csv_rows}
    for required_split in (
        "held_out_acceptance",
        "dev_calibration",
        "diagnostic_adversarial",
        "routing_regression",
        "provisional_user_crosscheck",
        "stratified_library_sample",
    ):
        assert required_split in splits

    # Provisional user crosscheck and Gate 4 routing regression MUST NOT be marked independent
    for r in csv_rows:
        if r["split"] in ("routing_regression", "provisional_user_crosscheck", "stratified_library_sample"):
            assert r["reference_independent"] is False


def test_acceptance_gate_blocks_small_perfect_sample_and_forbids_unattended_non_bpm():
    # Even a 100% perfect 30-track BPM sample MUST be BLOCKED (<100 independent labels)
    perfect_small = {
        "bpm": {
            "labelled_unambiguous": 30,
            "resolved_count": 30,
            "exact_accuracy_resolved": 1.0,
            "bpm_diagnostics": {"half_double_error_count": 0},
        },
        "key": {"labelled_unambiguous": 150, "resolved_count": 150, "exact_accuracy_resolved": 1.0},
        "genre": {"labelled_unambiguous": 150, "resolved_count": 150, "exact_accuracy_resolved": 1.0},
        "subgenre": {"labelled_unambiguous": 150, "resolved_count": 150, "exact_accuracy_resolved": 1.0},
    }
    gates = evaluate_acceptance_gates(perfect_small)
    assert gates["bpm_unattended_fills"]["status"] == "BLOCKED"
    assert any("insufficient_independent_labels" in r for r in gates["bpm_unattended_fills"]["reasons"])
    assert gates["key_unattended_writes"]["status"] == "BLOCKED"
    assert gates["key_unattended_writes"]["mode"] == "SUPERVISED_ONLY"
    assert gates["genre_unattended_writes_or_moves"]["status"] == "BLOCKED"
    assert gates["subgenre_unattended_writes"]["status"] == "BLOCKED"

    # Meeting >=100 independent BPM labels, >=98% exact, 0 half/double still requires owner signoff
    large_clean = {
        **perfect_small,
        "bpm": {
            "labelled_unambiguous": 105,
            "resolved_count": 100,
            "exact_accuracy_resolved": 0.99,
            "bpm_diagnostics": {"half_double_error_count": 0},
        },
    }
    gates_ok = evaluate_acceptance_gates(large_clean)
    assert gates_ok["bpm_unattended_fills"]["status"] == "ELIGIBLE_PENDING_OWNER_SIGNOFF"
    # Even with 150 perfect key/genre/subgenre labels, non-BPM remains BLOCKED / SUPERVISED_ONLY
    assert gates_ok["key_unattended_writes"]["status"] == "BLOCKED"

    # Any unresolved half/double error blocks BPM even at >=100 labels
    large_hd = {
        **perfect_small,
        "bpm": {
            "labelled_unambiguous": 110,
            "resolved_count": 105,
            "exact_accuracy_resolved": 0.99,
            "bpm_diagnostics": {"half_double_error_count": 1},
        },
    }
    assert evaluate_acceptance_gates(large_hd)["bpm_unattended_fills"]["status"] == "BLOCKED"


def test_leakage_guard_excludes_same_family_predictor_and_truth():
    ref = [
        {
            "file_id": "FID_LEAK",
            "track_name": "Self Check.wav",
            "split": SPLIT_HELD_OUT,
            "ref_bpm": 155,
            "ref_key": "",
            "ref_key_raw": "",
            "ref_parent_genre": "Hardstyle",
            "allowed_parent_genres": [],
            "ref_subgenre": "",
            "allowed_hybrid_subgenres": [],
            "expected_conflict_fields": set(),
            "ambiguity_label": AMBIGUITY_UNAMBIGUOUS,
            "evidence_family": "discogs",
            "reference_independent": True,
        }
    ]
    records = [
        {
            "file_id": "FID_LEAK",
            "identity_verified": True,
            "provider_block_reason": {},
            "fields": {
                "bpm": {"resolved_value": "155", "confidence": "MEDIUM", "provenance": ["local_acoustic"]},
                "key": {"resolved_value": "", "confidence": "", "provenance": []},
                "genre": {"resolved_value": "Hardstyle", "confidence": "HIGH", "provenance": ["discogs"]},
                "subgenre": {"resolved_value": "", "confidence": "", "provenance": []},
            },
        }
    ]
    report = score_trust_benchmark(ref, records, label="leak_test")
    # BPM predicted by local_acoustic against discogs ref -> scored (no overlap)
    assert report["independent_metrics"]["bpm"]["resolved_count"] == 1
    assert report["independent_metrics"]["bpm"]["leakage_excluded"] == 0
    # Genre predicted by discogs against discogs ref -> excluded by leakage guard!
    assert report["independent_metrics"]["genre"]["resolved_count"] == 0
    assert report["independent_metrics"]["genre"]["leakage_excluded"] == 1


def test_benchmark_replay_performs_zero_network_calls(monkeypatch):
    def _forbid_network(*args, **kwargs):
        raise AssertionError("Network call attempted during cached benchmark replay!")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    repo_root = Path(__file__).resolve().parents[1]
    refs = load_reference_dataset(repo_root / "docs" / "benchmark_v228_reference.csv")
    rep = score_trust_benchmark(refs, [], label="zero_net")
    assert rep["reference_counts"]["total_tracks"] == len(refs)


# ---------------------------------------------------------------------------
# 2. Recording Identity, HDRR ISRC Rejection, Parent Disputed vs Unresolved
# ---------------------------------------------------------------------------


def test_local_acoustic_non_stale_self_identity_not_rejected_but_stale_still_rejected():
    cand_ok = Candidate(
        provider="Local Acoustic DSP",
        source_family="local_acoustic",
        title="Coone - DUM.wav",
        artists=[],
        bpm=155.0,
        verification="Identity mismatch",
        is_stale=False,
    )
    assert candidate_identity_rejected(cand_ok) is False
    vals = candidate_field_values([cand_ok], "bpm")
    assert len(vals) == 1 and vals[0][0] == 155.0

    cand_stale = Candidate(
        provider="Local Acoustic DSP",
        source_family="local_acoustic",
        title="Coone - DUM.wav",
        artists=[],
        bpm=155.0,
        verification="Identity mismatch",
        is_stale=True,
    )
    assert candidate_identity_rejected(cand_stale) is True

    cand_external = Candidate(
        provider="Discogs release",
        source_family="discogs",
        title="Wrong Song",
        artists=["Other"],
        genre=["Hardstyle"],
        verification="Identity mismatch",
        is_stale=False,
    )
    assert candidate_identity_rejected(cand_external) is True


def test_hdrr_isrc_conflict_never_promotes_subgenre():
    meta = TrackMetadata(
        artist="Hyperverb",
        title="Is This A Dream",
        isrc="QT-65Z-26-44524",
        duration=180.0,
    )
    discogs = Candidate(
        provider="Discogs release",
        source_family="discogs",
        title="Is This A Dream",
        artists=["Hyperverb"],
        genre=["Hardcore", "Electronic"],
        verification="Duration supported",
        match_confidence="exact",
    )
    hdrr_bad = Candidate(
        provider="HDRR",
        source_family="hdrr",
        title="Is This A Dream",
        artists=["Hyperverb"],
        isrc="TCAJZ2539053",
        genre=["Hardcore", "Mainstream Hardcore"],
        verification="ISRC conflict",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
        source_metadata={"genre_provenance_status": "track_level_catalogue_genre"},
    )
    assert candidate_field_values([discogs, hdrr_bad], "subgenre", parent_genre="Hardcore") == []
    policy = evaluate_hdrr_subgenre_policy(
        meta=meta,
        candidates=[discogs, hdrr_bad],
        parent_genre="Hardcore",
        proposed_subgenre="",
        parent_trusted=True,
    )
    assert policy["selected"] is False
    assert policy["identity_provenance"] == "identity_rejected"

    prop = build_track_proposal(meta, [discogs, hdrr_bad])
    assert prop["genre"] == "Hardcore"
    assert prop["subgenre"] == ""


def test_cleared_musicbrainz_isrc_cross_corroborates_hdrr_without_using_disabled_providers():
    track = Track(
        file_id="FID_CROSS",
        name="01 Piece of Me.wav",
        metadata=TrackMetadata(artist="Artist", title="Piece of Me", duration=234.0, isrc=""),
    )
    mb = Candidate(
        provider="MusicBrainz",
        source_family="musicbrainz",
        title="Piece of Me",
        artists=["Artist"],
        duration=234.0,
        isrc="BEB682300153",
        verification="Duration supported",
    )
    hdrr = Candidate(
        provider="HDRR",
        source_family="hdrr",
        title="Piece of Me",
        artists=["Artist"],
        isrc="BEB682300153",
        genre=["Hardstyle"],
        verification="Text only",
    )
    sv_disabled = Candidate(
        provider="SonoVault",
        source_family="sonovault",
        title="Piece of Me",
        artists=["Artist"],
        isrc="DISABLED9999",
        genre=["Techno"],
        verification="Duration supported",
    )
    eligible, excluded = filter_eligible_candidates(
        track,
        [mb, hdrr, sv_disabled],
        cleared_families={"musicbrainz", "hdrr", "discogs", "local_acoustic"},
        disabled_families={"sonovault"},
    )
    hdrr_out = [c for c in eligible if c.provider == "HDRR"]
    assert len(hdrr_out) == 1
    assert hdrr_out[0].verification == "ISRC supported"
    assert (hdrr_out[0].source_metadata or {}).get("isrc_cross_verified_via") == "musicbrainz"
    assert all(c.provider != "SonoVault" for c in eligible)
    assert any(e["reason"] == "provider_disabled_by_policy" for e in excluded["genre"])

    # Disabled SonoVault ISRC alone MUST NEVER cross-verify HDRR!
    eligible2, _ = filter_eligible_candidates(
        track,
        [
            Candidate(
                provider="HDRR",
                source_family="hdrr",
                title="Piece of Me",
                artists=["Artist"],
                isrc="DISABLED9999",
                genre=["Hardstyle"],
                verification="Text only",
            ),
            sv_disabled,
        ],
        cleared_families={"musicbrainz", "hdrr"},
        disabled_families={"sonovault"},
    )
    assert eligible2[0].verification == "Text only"


def test_broad_embedded_tag_missing_genre_is_unresolved_not_disputed_while_multi_parent_is_disputed():
    # Case A: Broad tag 'DJ Library' with zero recording genre -> MUST be parent_genre_unresolved
    meta_broad = TrackMetadata(
        artist="Artist", title="Alien", duration=200.0, embedded_genre="DJ Library"
    )
    cands_broad = [
        Candidate(
            provider="Local Acoustic DSP",
            source_family="local_acoustic",
            title="Alien",
            artists=["Artist"],
            bpm=150.0,
            verification="Duration supported",
        )
    ]
    prop_broad = build_track_proposal(meta_broad, cands_broad)
    df_broad = display_fields_from_proposal(prop_broad)
    assert "conflict" not in df_broad["genre"].reason.lower()
    el_broad = field_level_parent_eligibility(
        Track(file_id="FID_BROAD", name="01 Alien.wav", metadata=meta_broad),
        df_broad,
        cands_broad,
        "",
        "complete",
    )
    assert el_broad["eligible"] is False
    assert el_broad["reason"] == "parent_genre_unresolved"

    # Case B: Single Discogs release naming Happy Hardcore + Hardcore -> MUST be parent_genre_disputed
    meta_multi = TrackMetadata(
        artist="Artist", title="Come Set Me Free", duration=210.0, embedded_genre="Dance"
    )
    cands_multi = [
        Candidate(
            provider="Discogs release",
            source_family="discogs",
            title="Come Set Me Free",
            artists=["Artist"],
            genre=["Happy Hardcore", "Hardcore", "Electronic"],
            verification="Duration supported",
            match_confidence="exact",
        )
    ]
    prop_multi = build_track_proposal(meta_multi, cands_multi)
    df_multi = display_fields_from_proposal(prop_multi)
    el_multi = field_level_parent_eligibility(
        Track(file_id="FID_MULTI", name="Come Set Me Free.wav", metadata=meta_multi),
        df_multi,
        cands_multi,
        "",
        "complete",
    )
    assert el_multi["eligible"] is False
    assert el_multi["reason"] == "parent_genre_disputed"


# ---------------------------------------------------------------------------
# 3. Tempo 10ms-Quantized Tag Agreement, Octave Guards, Enharmonics & Versions
# ---------------------------------------------------------------------------


def test_tempo_10ms_quantized_embedded_tag_agrees_without_relaxing_real_conflicts():
    # 60000 / 390ms = 153.8 BPM for 155 BPM track -> agrees for embedded_tag
    res_155 = resolve_tempo(
        155,
        evidence={
            "genre": "Hardstyle",
            "confidence": "MEDIUM",
            "prominence": 0.5,
            "window_spread": 0.5,
            "raw_bpm": 155.0,
            "embedded_bpm": 153.8,
        },
    )
    assert res_155["action"] == "keep"
    assert res_155["ambiguity_class"] == AMBIGUITY_NONE

    # 60000 / 350ms = 171.4 BPM for 170 BPM track -> agrees for embedded_tag
    res_170 = resolve_tempo(
        170,
        evidence={
            "genre": "Happy Hardcore",
            "confidence": "MEDIUM",
            "prominence": 0.5,
            "window_spread": 0.5,
            "raw_bpm": 170.25,
            "embedded_bpm": 171.4,
        },
    )
    assert res_170["action"] == "keep"
    assert res_170["ambiguity_class"] == AMBIGUITY_NONE

    # Real disagreement (146.3 vs 150, or 153.0 vs 155, or catalogue 153.8 vs 155) MUST still hold!
    res_real = resolve_tempo(
        155,
        evidence={
            "genre": "Hardstyle",
            "confidence": "MEDIUM",
            "prominence": 0.5,
            "window_spread": 0.5,
            "raw_bpm": 155.0,
            "embedded_bpm": 153.0,
        },
    )
    assert res_real["action"] == "review"
    assert res_real["ambiguity_class"] == AMBIGUITY_SOURCE_DISAGREEMENT

    res_cat = resolve_tempo(
        155,
        evidence={
            "genre": "Hardstyle",
            "confidence": "MEDIUM",
            "prominence": 0.5,
            "window_spread": 0.5,
            "raw_bpm": 155.0,
            "candidate_values": [{"family": "beatport", "bpm": 153.8}],
        },
    )
    assert res_cat["action"] == "review"
    assert res_cat["ambiguity_class"] == AMBIGUITY_SOURCE_DISAGREEMENT


def test_uncorroborated_pop_country_octave_jump_held_as_half_double_not_rounding():
    # Country false doubling: raw=77.0 -> bpm=154 with octave_corrected=True -> AMBIGUITY_HALF_DOUBLE (held!)
    res_country = resolve_tempo(
        154,
        evidence={
            "genre": "Country",
            "confidence": "MEDIUM",
            "prominence": 0.5,
            "window_spread": 0.5,
            "raw_bpm": 77.0,
            "octave_corrected": True,
        },
    )
    assert res_country["action"] == "review"
    assert res_country["ambiguity_class"] == AMBIGUITY_HALF_DOUBLE

    # Pop false doubling: raw=80.0 -> bpm=160 with octave_corrected=True -> AMBIGUITY_HALF_DOUBLE (held!)
    res_pop = resolve_tempo(
        160,
        evidence={
            "genre": "Pop",
            "confidence": "MEDIUM",
            "prominence": 0.5,
            "window_spread": 0.5,
            "raw_bpm": 80.0,
            "octave_corrected": True,
        },
    )
    assert res_pop["action"] == "review"
    assert res_pop["ambiguity_class"] == AMBIGUITY_HALF_DOUBLE

    # Genuine rounding mismatch without octave_corrected stays AMBIGUITY_ROUNDING
    res_round = resolve_tempo(
        151,
        evidence={
            "genre": "Hardstyle",
            "confidence": "MEDIUM",
            "prominence": 0.5,
            "window_spread": 0.5,
            "raw_bpm": 155.4,
            "octave_corrected": False,
        },
    )
    assert res_round["action"] == "review"
    assert res_round["ambiguity_class"] == AMBIGUITY_ROUNDING


def test_enharmonic_keys_and_version_compatibility():
    assert normalize_key_to_camelot("C sharp minor") == "12A"
    assert normalize_key_to_camelot("Db minor") == "12A"
    assert normalize_key_to_camelot("F-sharp major") == "2B"
    assert normalize_key_to_camelot("Gb major") == "2B"
    assert normalize_key_to_camelot("Cb major") == "1B"
    assert normalize_key_to_camelot("1m") == "8A"
    assert normalize_key_to_camelot("1d") == "8B"

    # Extended Club Mix matches itself (regression guard!) while Radio Mix != Extended Mix
    assert versions_compatible(
        "Without The Sun (Extended Club Mix)", "Without The Sun (Extended Club Mix)"
    )
    assert not versions_compatible("Come Set Me Free - Radio Mix", "Come Set Me Free (Extended Mix)")
    assert versions_compatible("Saving Light - Hixxy Remix", "Saving Light (Hixxy Remix)")
    assert not versions_compatible("Saving Light", "Saving Light (Hixxy Remix)")
