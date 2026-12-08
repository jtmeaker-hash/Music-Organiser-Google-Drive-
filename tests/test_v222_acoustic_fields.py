"""v2.2.2 independent acoustic BPM/key acceptance regressions.

Tempo and harmony are separate measurements with separate analyzer-version minima. These tests
pin the contract that one field's failure never discards the other, and that a v2.0.7 BPM remains
usable while its key waits for v2.2.0 reanalysis.
"""
import pytest

from musicvault.core.acoustic import AcousticAnalysisResult, analyze_pcm_windows
from .test_v2064_acoustic_key_and_tempo import synth_kick_track
from musicvault.core.acoustic_evidence import (
    CURRENCY_CURRENT,
    CURRENCY_STALE_ANALYZER,
    assess_acoustic_evidence,
    candidate_analyzer_version_is_current,
    candidate_field_compatibility,
)
from musicvault.core.sheets_sync import _acoustic_candidates_for_write
from musicvault.models import Candidate, Track, TrackMetadata


def _track(file_id: str = "f1") -> Track:
    return Track(
        file_id=file_id,
        name="Hyperverb - Lost In Time.mp3",
        metadata=TrackMetadata(
            artist="Hyperverb",
            title="Lost In Time",
            isrc="NLXX12200001",
            identity_origin="embedded",
            version="v1",
        ),
    )


def _result(**overrides) -> AcousticAnalysisResult:
    data = dict(
        file_id="f1",
        status="completed",
        bpm=174,
        bpm_confidence="HIGH",
        bpm_reason="steady 174 BPM across windows",
        key="8A",
        key_confidence="HIGH",
        key_reason="stable A minor across windows",
        analyzer_version="2.2.0",
    )
    data.update(overrides)
    return AcousticAnalysisResult(**data)


def test_bpm_only_is_promoted_when_key_is_low():
    result = _result(key="8A", key_confidence="LOW", key_reason="ambiguous key")

    candidate = result.to_candidate(_track())

    assert candidate is not None
    assert candidate.bpm == 174.0
    assert candidate.key is None
    assert candidate.source_metadata["bpm_write_eligible"] is True
    assert candidate.source_metadata["key_write_eligible"] is False
    assert "ambiguous key" in candidate.source_metadata["key_dropped_reason"]
    report = candidate.source_metadata["acoustic_field_validation"]
    assert report["bpm"]["eligible_for_promotion"] is True
    assert report["key"]["eligible_for_promotion"] is False


def test_key_only_is_promoted_when_bpm_is_low():
    result = _result(bpm=None, bpm_confidence="LOW", bpm_reason="no stable tempo")

    candidate = result.to_candidate(_track())

    assert candidate is not None
    assert candidate.bpm is None
    assert candidate.key == "8A"
    assert candidate.source_metadata["bpm_write_eligible"] is False
    assert candidate.source_metadata["key_write_eligible"] is True


def test_both_low_produces_no_candidate():
    result = _result(bpm=None, bpm_confidence="LOW", key="", key_confidence="LOW")

    assert result.to_candidate(_track()) is None


def test_medium_values_are_eligible_but_marked_provisional():
    result = _result(bpm_confidence="MEDIUM", key_confidence="MEDIUM")
    report = result.field_validation()

    assert report["bpm"]["eligible_for_promotion"] is True
    assert report["key"]["eligible_for_promotion"] is True
    assert report["bpm"]["provisional"] is True
    assert report["key"]["provisional"] is True


def test_integer_only_bpm():
    candidate = _result(bpm=174.9).to_candidate(_track())

    assert candidate is not None
    assert candidate.bpm == 174.0
    assert isinstance(candidate.bpm, float)
    assert candidate.bpm.is_integer()


def test_incomplete_analysis_cannot_promote_either_field():
    result = _result(status="decode_error", error_text="unsupported codec")
    report = result.field_validation()

    assert report["bpm"]["eligible_for_promotion"] is False
    assert report["key"]["eligible_for_promotion"] is False
    assert result.to_candidate(_track()) is None
    assert "decode_error" in report["bpm"]["reason"]


def test_v207_bpm_is_current_but_key_is_stale():
    analysis = {
        "status": "completed",
        "analyzer_version": "2.0.7",
        "content_version": "v1",
        "bpm_confidence": "HIGH",
        "key_confidence": "HIGH",
    }
    evidence = assess_acoustic_evidence(analysis, "v1")

    assert evidence.bpm_currency == CURRENCY_CURRENT
    assert evidence.key_currency == CURRENCY_STALE_ANALYZER
    assert evidence.bpm_compatible is True
    assert evidence.key_compatible is False


def test_v207_candidate_keeps_bpm_and_drops_only_key():
    metadata = {"analyzer_version": "2.0.7"}
    candidate = Candidate(
        provider="Local Acoustic DSP",
        title="Lost In Time",
        artists=["Hyperverb"],
        bpm=174.0,
        key="8A",
        content_version="v1",
        match_confidence="exact",
        source_family="local_acoustic",
        source_metadata=metadata,
    )

    assert candidate_analyzer_version_is_current(metadata, "bpm") is True
    assert candidate_analyzer_version_is_current(metadata, "key") is False
    assert candidate_field_compatibility(metadata) == {"bpm": True, "key": False}

    kept, dropped, bpm_only = _acoustic_candidates_for_write([candidate])

    assert dropped == 0
    assert bpm_only == 1
    assert len(kept) == 1
    assert kept[0].bpm == 174.0
    assert kept[0].key is None
    assert "analyzer_version_stale_for_key" in kept[0].source_metadata["key_dropped_reason"]


def test_v220_candidate_keeps_both_fields():
    metadata = {"analyzer_version": "2.2.0"}
    candidate = Candidate(
        provider="Local Acoustic DSP",
        title="Lost In Time",
        artists=["Hyperverb"],
        bpm=174.0,
        key="8A",
        content_version="v1",
        match_confidence="exact",
        source_family="local_acoustic",
        source_metadata=metadata,
    )

    kept, dropped, bpm_only = _acoustic_candidates_for_write([candidate])

    assert dropped == 0
    assert bpm_only == 0
    assert kept[0].key == "8A"


def test_unknown_analyzer_version_is_not_promoted():
    result = _result(analyzer_version="")
    report = result.field_validation()

    assert report["bpm"]["analyzer_version_supported"] is False
    assert report["key"]["analyzer_version_supported"] is False
    assert report["bpm"]["eligible_for_promotion"] is False
    assert report["key"]["eligible_for_promotion"] is False
    assert result.to_candidate(_track()) is None


@pytest.mark.parametrize(
    "reference_bpm,parent_genre,subgenre",
    [
        (150, "Hardstyle", ""),
        (180, "Hardcore", ""),
        (200, "Hardcore", "Uptempo"),
        (200, "Hardcore", "Frenchcore"),
        (95, "Hardstyle", "Slowtempo"),
        (128, "Techno", ""),
    ],
)
def test_reference_tempo_is_measured_from_real_pcm(reference_bpm, parent_genre, subgenre):
    """Run the shipped onset/envelope/tempo path over independently known reference tempos.

    Audio is synthesised at test time (no binary fixtures), but every asserted number comes from
    the real detector. A held key must not invalidate an independently measured BPM.
    """
    windows = [synth_kick_track(reference_bpm, seed=seed) for seed in range(3)]
    result = analyze_pcm_windows(
        windows,
        file_id=f"ref-{reference_bpm}",
        content_version="ref-v1",
        parent_genre=parent_genre,
        subgenre=subgenre,
    )
    assert result.status == "completed"
    assert result.bpm == reference_bpm
    assert isinstance(result.bpm, int)
    assert result.bpm_confidence in ("HIGH", "MEDIUM")
    validation = result.field_validation()
    assert validation["bpm"]["eligible_for_promotion"] is True
    assert validation["key"]["field"] == "key"
