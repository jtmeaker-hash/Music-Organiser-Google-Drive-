"""
v2.0.7 acoustic reliability and stale-evidence regression tests.

Closes the regression left by the v2.0.6.4 ambiguity guard and makes analyzer provenance explicit:

* noise-degraded material that still reproduces the correct key must remain promotable, not merely
  correct at LOW;
* a relative major/minor pair is one Camelot position but two modes, so it is capped at MEDIUM with
  an explicit mode-ambiguity reason instead of claiming a confident exact key;
* extended chords, power chords and percussion stay out of accepted metadata;
* an unresolved halftime reading never reaches the Tracks field;
* stored acoustic evidence carries an analyzer version, and older evidence is detectable and blocked
  from live writes.

All fixtures are synthetic DSP. They prove the guard behaviour, not real-world accuracy.
"""
import array

import pytest

from musicvault.core.acoustic import (
    ACOUSTIC_ANALYZER_VERSION,
    TARGET_SR,
    AcousticAnalysisResult,
    _MODE_AMBIGUOUS_MARKER,
    _score_chroma_to_camelot,
    _window_harmonic_chroma,
    analyze_pcm_windows,
)
from musicvault.core.acoustic_audit import audit_acoustic_evidence
from musicvault.core.sheets_sync import _acoustic_evidence_is_current
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from tests.test_v2064_acoustic_key_and_tempo import (
    add_noise,
    chromas_for_pcs,
    synth_chord,
    synth_kick_track,
    synth_pcs,
)

CMAJ7 = [0, 4, 7, 11]
AM7_C6 = [0, 4, 7, 9]
EMIN7 = [4, 7, 11, 2]


def _score(chromas):
    return _score_chroma_to_camelot(chromas, corroborating_keys=[])


# --- Noise-degraded reliability ------------------------------------------------------------------


@pytest.mark.parametrize("level", [0.08, 0.10])
def test_noise_degraded_correct_key_still_reaches_medium(level):
    """The v2.0.6.4 guard demoted these to LOW; they must stay promotable while they are right."""
    chroma = _window_harmonic_chroma(add_noise(synth_chord(9, "minor"), level, seed=1))
    assert chroma is not None
    _musical, cam, conf, reason, r, margin, _dis = _score([chroma, list(chroma)])
    assert cam == "8A", reason
    assert conf in ("MEDIUM", "HIGH"), f"correct key at noise {level} was held at {conf}: {reason}"
    assert r >= 0.66


def test_heavy_noise_may_abstain_but_never_claims_a_wrong_key():
    chroma = _window_harmonic_chroma(add_noise(synth_chord(9, "minor"), 0.15, seed=1))
    if chroma is None:
        return
    _musical, cam, conf, reason, *_ = _score([chroma, list(chroma)])
    if conf in ("MEDIUM", "HIGH"):
        assert cam == "8A", f"heavy noise promoted a different key: {reason}"
    else:
        assert cam == "8A"


def test_clean_triad_still_reaches_high():
    """The guard must not cost clean material its existing certainty."""
    _musical, cam, conf, reason, r, margin, _dis = _score(chromas_for_pcs([9, 0, 4]))
    assert cam == "8A"
    assert conf == "HIGH", reason
    assert r >= 0.80 and margin >= 0.22


# --- Relative major/minor mode ambiguity ---------------------------------------------------------


@pytest.mark.parametrize("pcs,number", [(AM7_C6, 8), (EMIN7, 9)])
def test_relative_seventh_is_medium_with_visible_mode_ambiguity(pcs, number):
    chromas = chromas_for_pcs(pcs)
    _musical, cam, conf, reason, *_ = _score(chromas)
    assert int(cam[:-1]) == number
    assert conf == "MEDIUM", f"relative pair should not claim HIGH: {reason}"
    assert _MODE_AMBIGUOUS_MARKER in reason
    assert "mode unconfirmed" in reason


def test_relative_mode_flag_is_carried_on_the_analysis_result():
    windows = [synth_pcs(AM7_C6, phase=0.7 * i) for i in range(3)]
    result = analyze_pcm_windows(windows, file_id="mode_amb")
    assert result.key_confidence == "MEDIUM"
    assert result.key_mode_ambiguous is True
    assert _MODE_AMBIGUOUS_MARKER in result.key_reason
    assert result.to_dict()["key_mode_ambiguous"] is True


def test_extended_chords_are_still_held_low():
    for pcs in (CMAJ7, [0, 4, 7, 11, 2], [5, 9, 0, 4]):
        _musical, _cam, conf, reason, *_ = _score(chromas_for_pcs(pcs))
        assert conf == "LOW", f"{pcs} promoted: {reason}"


def test_power_chord_is_still_held_low():
    _musical, _cam, conf, reason, *_ = _score(chromas_for_pcs([0, 7]))
    assert conf == "LOW"
    assert "no complete triad" in reason


# --- Halftime readings never reach the field -----------------------------------------------------


def test_unresolved_halftime_reading_is_not_promoted_to_bpm():
    windows = [synth_kick_track(74, seconds=8.0, seed=k) for k in range(3)]
    result = analyze_pcm_windows(windows, file_id="hs74", parent_genre="Hardstyle")
    assert result.bpm == 74
    assert result.bpm_confidence == "LOW"
    assert result.octave_corrected is False
    assert "fold unresolved" in result.bpm_reason
    track = Track("hs74", "Artist - Track.flac", metadata=TrackMetadata(artist="Artist", title="Track"))
    candidate = result.to_candidate(track)
    assert candidate is None or candidate.bpm is None


def test_supported_halftime_reading_is_promoted_as_integer_bpm():
    windows = [synth_kick_track(74, seconds=8.0, seed=k) for k in range(3)]
    result = analyze_pcm_windows(
        windows,
        file_id="hs74ref",
        parent_genre="Hardstyle",
        corroborating_bpms=[148.0],
    )
    assert result.bpm == 148
    assert result.octave_corrected is True
    assert result.bpm_confidence in ("MEDIUM", "HIGH")
    track = Track("hs74ref", "Artist - Track.flac", metadata=TrackMetadata(artist="Artist", title="Track"))
    candidate = result.to_candidate(track)
    assert candidate is not None and float(candidate.bpm).is_integer()


# --- Analyzer provenance and stale evidence ------------------------------------------------------


def _result(**kwargs) -> AcousticAnalysisResult:
    defaults = dict(file_id="fid", content_version="v1", status="completed")
    defaults.update(kwargs)
    return AcousticAnalysisResult(**defaults)


def test_candidate_records_analyzer_version():
    candidate = _result(bpm=150, bpm_confidence="MEDIUM").to_candidate(
        Track("fid", "x.flac", metadata=TrackMetadata(artist="A", title="T"))
    )
    assert candidate is not None
    assert candidate.source_metadata["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION


def test_stale_acoustic_candidate_is_recognised_for_write_blocking():
    track = Track("fid", "x.flac", metadata=TrackMetadata(artist="A", title="T"))
    fresh = _result(bpm=150, bpm_confidence="MEDIUM").to_candidate(track)
    assert fresh is not None and _acoustic_evidence_is_current(fresh) is True

    old = Candidate(
        provider="Local Acoustic DSP",
        title="T",
        key="8A",
        verification="Duration supported",
        source_family="local_acoustic",
        source_metadata={"analyzer_version": "2.0.6.4", "key_confidence": "MEDIUM"},
    )
    assert _acoustic_evidence_is_current(old) is False

    missing = Candidate(
        provider="Local Acoustic DSP",
        title="T",
        key="8A",
        verification="Duration supported",
        source_family="local_acoustic",
        source_metadata={},
    )
    assert _acoustic_evidence_is_current(missing) is False

    catalogue = Candidate(
        provider="MusicBrainz",
        title="T",
        genre=["Hardstyle"],
        verification="Duration supported",
        source_family="musicbrainz",
    )
    assert _acoustic_evidence_is_current(catalogue) is True


def test_audit_counts_stale_analyses_and_candidates(tmp_path):
    db = Database(tmp_path / "library.db")
    db.save_acoustic_analysis(_result(bpm=150, bpm_confidence="MEDIUM", analyzer_version="2.0.6.4").to_dict())
    db.save_acoustic_analysis(
        _result(file_id="fresh", bpm=150, bpm_confidence="MEDIUM").to_dict()
    )
    for fid in ("old_cand", "fresh_cand"):
        db.save_track(Track(fid, f"{fid}.flac", is_live_source=True, metadata=TrackMetadata(version="v1", artist="A", title="T")))
    db.update_research_result(
        "old_cand",
        "success",
        "v1",
        candidates=[
            Candidate(
                "Local Acoustic DSP",
                "T",
                ["A"],
                key="8A",
                verification="Duration supported",
                source_family="local_acoustic",
                source_metadata={"analyzer_version": "2.0.6.4", "key_confidence": "MEDIUM"},
            )
        ],
        provider_calls={"_meta": {"lookup_complete": True}},
    )
    db.update_research_result(
        "fresh_cand",
        "success",
        "v1",
        candidates=[
            Candidate(
                "Local Acoustic DSP",
                "T",
                ["A"],
                key="8A",
                verification="Duration supported",
                source_family="local_acoustic",
                source_metadata={"analyzer_version": ACOUSTIC_ANALYZER_VERSION, "key_confidence": "MEDIUM"},
            )
        ],
        provider_calls={"_meta": {"lookup_complete": True}},
    )

    with db._get_connection() as conn:
        payload = audit_acoustic_evidence(conn)

    assert payload["analyses"]["total"] == 2
    assert payload["analyses"]["stale_analyzer_version"] == 1
    assert payload["candidates"]["total"] == 2
    assert payload["candidates"]["stale_or_missing_version"] == 1
    assert payload["candidates"]["blocked_from_live_writes"] is True
    assert payload["reanalysis"]["files_requiring_targeted_reanalysis"] >= 1
    assert "old_cand" in payload["candidates"]["stale_sample_file_ids"]
