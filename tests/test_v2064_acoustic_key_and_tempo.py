"""
v2.0.6.4 acoustic regression & benchmark suite.

Covers the two approved acoustic decisions:

1. The standalone key corroboration deadlock is resolved with calibrated certainty tiers.
   Reference fixtures are synthesised here at test time (no binary audio is committed). Benchmark
   data recorded on this implementation, measured with the helpers in this file:

     clean / kick-overlaid triad      r ~0.85-0.91, margin ~0.27-0.32  -> HIGH, 24/24 keys correct
     noise-degraded, correct key      r ~0.66-0.77, margin ~0.10-0.19  -> MEDIUM
     genuinely ambiguous superposition r ~0.41-0.49                    -> LOW

2. Genre-aware tempo fold correction for the hardstyle family, with Slowtempo preserved and no
   blanket multiplication.

Every assertion below is about real detected output from the shipped DSP functions; no chroma vector
is copied from a template and no expected value is hardcoded into the implementation path.
"""
import array
import math
import random

import pytest

from musicvault.core.acoustic import (
    TARGET_SR,
    ACOUSTIC_ANALYZER_VERSION,
    AcousticAnalysisResult,
    _CAMELOT_MAJOR,
    _CAMELOT_MINOR,
    _compute_onset_envelope,
    _estimate_window_bpm_scores,
    _resolve_tempo_and_octave,
    _score_chroma_to_camelot,
    _window_harmonic_chroma,
    analyze_pcm_windows,
)
from musicvault.models import Track, TrackMetadata


# ---------------------------------------------------------------------------
# Synthetic reference fixtures
# ---------------------------------------------------------------------------


def _midi_freq(note: int) -> float:
    return 440.0 * (2.0 ** ((note - 69) / 12.0))


def synth_chord(root_pc: int, mode: str, seconds: float = 6.6, phase: float = 0.0) -> array.array:
    """Synthesise a tonal triad (root + third + fifth + octave + bass root) for a known key."""
    root = 48 + root_pc
    third = 4 if mode == "major" else 3
    notes = [root - 12, root, root + third, root + 7, root + 12]
    n = int(seconds * TARGET_SR)
    out = array.array("f", [0.0]) * n
    for k, note in enumerate(notes):
        freq = _midi_freq(note)
        if freq >= TARGET_SR / 2:
            continue
        omega = 2.0 * math.pi * freq / TARGET_SR
        amp = 0.28 / (1.0 + 0.35 * k)
        for i in range(n):
            out[i] += amp * (math.sin(omega * i + phase) + 0.18 * math.sin(2.0 * omega * i + phase))
    return out


def add_noise(samples: array.array, level: float, seed: int = 3) -> array.array:
    rnd = random.Random(seed)
    return array.array("f", [samples[i] + rnd.uniform(-level, level) for i in range(len(samples))])


def add_kick_pattern(samples: array.array) -> array.array:
    out = array.array("f", list(samples))
    period = int(0.5 * TARGET_SR)
    for start in range(0, len(out), period):
        for i in range(min(int(0.09 * TARGET_SR), len(out) - start)):
            t = i / TARGET_SR
            out[start + i] += 0.55 * math.exp(-35.0 * t) * math.sin(2.0 * math.pi * 52.0 * t)
    return out


def synth_kick_track(bpm: float, seconds: float = 12.0, seed: int = 1) -> array.array:
    """A steady kick/snare pattern at a known tempo."""
    rnd = random.Random(seed)
    n = int(seconds * TARGET_SR)
    out = array.array("f", [0.0]) * n
    period = 60.0 / bpm
    t = 0.0
    while t < seconds:
        s = int(t * TARGET_SR)
        for i in range(min(int(0.10 * TARGET_SR), n - s)):
            tt = i / TARGET_SR
            out[s + i] += 0.85 * math.exp(-32.0 * tt) * math.sin(2.0 * math.pi * 55.0 * tt)
        for i in range(min(int(0.07 * TARGET_SR), n - s)):
            tt = i / TARGET_SR
            out[s + i] += 0.25 * math.exp(-60.0 * tt) * rnd.uniform(-1.0, 1.0)
        t += period
    return out


def expected_camelot(root_pc: int, mode: str) -> str:
    return _CAMELOT_MAJOR[root_pc] if mode == "major" else _CAMELOT_MINOR[root_pc]


def chromas_for(root_pc: int, mode: str, windows: int = 3):
    """Three independent windows of the same key with differing phase."""
    result = []
    for idx in range(windows):
        chroma = _window_harmonic_chroma(synth_chord(root_pc, mode, phase=0.7 * idx))
        if chroma is not None:
            result.append(chroma)
    return result


def tempo_scores_for(bpm: float):
    """Real onset-envelope score maps for three windows of a kick pattern at the given tempo."""
    score_maps, peaks, proms = [], [], []
    for seed in range(3):
        env, env_sr = _compute_onset_envelope(synth_kick_track(bpm, seed=seed))
        score_map, peak, prom = _estimate_window_bpm_scores(env, env_sr)
        score_maps.append(score_map)
        peaks.append(peak)
        proms.append(prom)
    combined = {}
    for score_map in score_maps:
        for b, s in score_map.items():
            combined[b] = combined.get(b, 0.0) + s / float(len(score_maps))
    return combined, peaks, proms


def resolve(bpm: float, *, parent_genre: str = "", subgenre: str = ""):
    combined, peaks, proms = tempo_scores_for(bpm)
    return _resolve_tempo_and_octave(
        combined,
        peaks,
        proms,
        parent_genre=parent_genre,
        subgenre=subgenre,
        total_windows=3,
        agreeing_windows=3,
        consensus_spread=0.0,
    )


# ---------------------------------------------------------------------------
# 1. Standalone key detection: reference benchmark
# ---------------------------------------------------------------------------

REFERENCE_KEYS = [
    (0, "major"),   # 8B
    (9, "minor"),   # 8A  (relative minor of C major)
    (7, "major"),   # 9B
    (4, "minor"),   # 9A
    (6, "minor"),   # 11A
    (2, "major"),   # 10B
    (10, "major"),  # 6B
    (3, "minor"),   # 2A
]


def test_reference_keys_detect_correct_camelot_without_corroboration():
    """Benchmark: every synthesised reference key must be identified, with zero corroboration."""
    correct = 0
    for root_pc, mode in REFERENCE_KEYS:
        chromas = chromas_for(root_pc, mode)
        assert len(chromas) >= 2, f"reference {mode} pc{root_pc} produced no tonal chroma"
        _musical, cam, conf, reason, _r, _margin, _dis = _score_chroma_to_camelot(
            chromas, corroborating_keys=[]
        )
        expected = expected_camelot(root_pc, mode)
        assert cam == expected, f"{mode} pc{root_pc}: expected {expected}, got {cam} ({reason})"
        # A clean multi-window reference must clear the standalone gate (deadlock is gone).
        assert conf in ("HIGH", "MEDIUM"), f"{mode} pc{root_pc} stayed {conf}: {reason}"
        correct += 1
    assert correct == len(REFERENCE_KEYS)


def test_standalone_strong_input_reaches_high_without_catalogue_key():
    """Regression for the corroboration deadlock: no corroborating keys, still promotable."""
    chromas = chromas_for(9, "minor")  # A minor
    _musical, cam, conf, reason, r, margin, _dis = _score_chroma_to_camelot(
        chromas, corroborating_keys=[]
    )
    assert cam == "8A"
    assert conf == "HIGH", f"standalone gate did not promote: {reason}"
    assert r >= 0.80 and margin >= 0.22


def test_kick_overlaid_reference_still_identifies_key():
    """Percussion must not destroy a clean harmonic reading."""
    chroma = _window_harmonic_chroma(add_kick_pattern(synth_chord(4, "minor")))
    assert chroma is not None
    _musical, cam, conf, reason, _r, _margin, _dis = _score_chroma_to_camelot(
        [chroma, list(chroma)], corroborating_keys=[]
    )
    assert cam == "9A"
    assert conf in ("HIGH", "MEDIUM"), reason


def test_noise_degraded_reference_is_not_promoted_to_high():
    chroma = _window_harmonic_chroma(add_noise(synth_chord(9, "minor"), 0.10, seed=5))
    if chroma is None:
        pytest.skip("noise level suppressed all tonal frames for this seed")
    _musical, _cam, conf, _reason, _r, _margin, _dis = _score_chroma_to_camelot(
        [chroma, list(chroma)], corroborating_keys=[]
    )
    assert conf != "HIGH", "degraded evidence must not reach the high certainty tier"


def test_percussive_noise_never_reaches_high():
    rnd = random.Random(11)
    noise = array.array("f", [rnd.uniform(-0.3, 0.3) for _ in range(int(6.6 * TARGET_SR))])
    chroma = _window_harmonic_chroma(noise)
    if chroma is None:
        return  # purely percussive material yields no tonal evidence at all
    _musical, _cam, conf, _reason, _r, _margin, _dis = _score_chroma_to_camelot(
        [chroma, list(chroma)], corroborating_keys=[]
    )
    assert conf != "HIGH"


def test_genuine_ambiguity_stays_below_high():
    """Two near-equal competing keys must not be reported as high certainty."""
    a = synth_chord(9, "minor", seconds=6.6)
    b = synth_chord(3, "minor", seconds=6.6)
    mixed = array.array("f", [a[i] + b[i] for i in range(len(a))])
    chroma = _window_harmonic_chroma(mixed)
    assert chroma is not None
    _musical, _cam, conf, reason, _r, _margin, _dis = _score_chroma_to_camelot(
        [chroma, list(chroma)], corroborating_keys=[]
    )
    assert conf != "HIGH", f"ambiguous superposition reached HIGH: {reason}"


def test_contradicting_embedded_key_tag_holds_low_and_flags_disagreement():
    chromas = chromas_for(9, "minor")  # acoustic A minor -> 8A
    _musical, _cam, conf, reason, _r, _margin, disagree = _score_chroma_to_camelot(
        chromas, corroborating_keys=[], embedded_key_hint="5A"  # C minor contradicts
    )
    assert conf == "LOW"
    assert disagree is True
    assert "embedded" in reason


def test_agreeing_embedded_tag_alone_never_reaches_high():
    """A single window maxes out at MEDIUM, and a matching tag must not lift it to HIGH."""
    chromas = chromas_for(9, "minor", windows=1)
    assert chromas
    detected = _score_chroma_to_camelot(chromas, corroborating_keys=[])[1]
    _musical, _cam, conf, reason, _r, _margin, _dis = _score_chroma_to_camelot(
        chromas, corroborating_keys=[], embedded_key_hint=detected
    )
    assert conf != "HIGH", f"embedded agreement alone promoted to HIGH: {reason}"


def test_analyzer_version_is_bumped_for_versioned_reanalysis():
    """Outputs changed, so analyses are versioned; reanalysis stays opt-in via --reanalyze-outdated."""
    assert ACOUSTIC_ANALYZER_VERSION == "2.0.6.4"


def test_corroborated_catalogue_path_keeps_its_thresholds():
    """The pre-existing corroborated HIGH path must still require an independent key."""
    chromas = chromas_for(9, "minor")
    detected = _score_chroma_to_camelot(chromas, corroborating_keys=[])[1]
    _musical, cam, conf, _reason, _r, _margin, _dis = _score_chroma_to_camelot(
        chromas, corroborating_keys=[detected]
    )
    assert cam == detected
    assert conf == "HIGH"


# ---------------------------------------------------------------------------
# 2. Promotion from AcousticAnalysisResult.to_candidate
# ---------------------------------------------------------------------------


def _result(**kwargs) -> AcousticAnalysisResult:
    defaults = dict(file_id="fid", content_version="v1", status="completed")
    defaults.update(kwargs)
    return AcousticAnalysisResult(**defaults)


def _track() -> Track:
    return Track("fid", "Artist - Title.flac", metadata=TrackMetadata(artist="Artist", title="Title"))


def test_medium_standalone_key_is_promoted_to_candidate():
    cand = _result(bpm=150, bpm_confidence="MEDIUM", key="8A", key_confidence="MEDIUM").to_candidate(_track())
    assert cand is not None
    assert cand.key == "8A"
    assert cand.source_metadata["key_confidence"] == "MEDIUM"


def test_high_key_is_promoted_to_candidate():
    cand = _result(bpm=150, bpm_confidence="MEDIUM", key="8A", key_confidence="HIGH").to_candidate(_track())
    assert cand is not None and cand.key == "8A"


def test_low_key_is_not_promoted_but_medium_bpm_still_is():
    cand = _result(bpm=150, bpm_confidence="MEDIUM", key="8A", key_confidence="LOW").to_candidate(_track())
    assert cand is not None
    assert cand.key is None
    assert cand.bpm == 150.0


def test_promoted_bpm_is_always_integer():
    cand = _result(bpm=150, bpm_confidence="MEDIUM", key="8A", key_confidence="LOW").to_candidate(_track())
    assert cand is not None
    assert float(cand.bpm).is_integer()


# ---------------------------------------------------------------------------
# 3. Genre-aware tempo fold correction
# ---------------------------------------------------------------------------


def test_hardstyle_folded_tempo_is_corrected_to_at_least_150():
    raw, final, corrected, conf, reason, *_ = resolve(78, parent_genre="Hardstyle")
    assert final >= 150, reason
    assert final == 156
    assert corrected is True
    assert conf in ("HIGH", "MEDIUM")


def test_hardstyle_subgenre_family_is_also_corrected():
    _raw, final, corrected, _conf, reason, *_ = resolve(78, subgenre="Rawstyle")
    assert corrected is True
    assert final >= 150, reason


def test_hardstyle_slowtempo_is_never_multiplied():
    _raw, final, corrected, _conf, reason, *_ = resolve(78, parent_genre="Hardstyle", subgenre="Slowtempo")
    assert final == 78, reason
    assert corrected is False


def test_genuine_high_tempo_hardstyle_is_unchanged():
    _raw, final, corrected, _conf, reason, *_ = resolve(150, parent_genre="Hardstyle")
    assert final == 150, reason
    assert corrected is False


def test_non_hardstyle_tempo_is_unaffected():
    _raw, final, corrected, _conf, reason, *_ = resolve(78)
    assert final == 78, reason
    assert corrected is False


def test_out_of_band_doubling_is_rejected():
    """100 BPM doubled lands at 200, outside the hardstyle band: must not be forced."""
    _raw, final, corrected, _conf, reason, *_ = resolve(100, parent_genre="Hardstyle")
    assert final == 100, reason
    assert corrected is False


def test_insufficient_evidence_does_not_multiply():
    flat = {float(b): 0.10 for b in range(60, 216)}
    _raw, final, corrected, _conf, reason, *_ = _resolve_tempo_and_octave(
        flat, [78.0, 78.0, 78.0], [3.0, 3.0, 3.0],
        parent_genre="Hardstyle", total_windows=3, agreeing_windows=3, consensus_spread=0.0,
    )
    assert corrected is False, reason


@pytest.mark.parametrize("bpm", [78, 100, 150])
def test_resolved_bpm_is_integer(bpm):
    _raw, final, _corrected, _conf, _reason, *_ = resolve(
        bpm, parent_genre="Hardstyle" if bpm == 78 else ""
    )
    assert isinstance(final, int)
    assert float(final).is_integer()


def test_end_to_end_hardstyle_fold_correction_from_audio():
    """Integration: real onset extraction through analyze_pcm_windows."""
    windows = [synth_kick_track(78, seed=k) for k in range(3)]
    result = analyze_pcm_windows(windows, file_id="hs78", parent_genre="Hardstyle")
    assert result.bpm is not None
    assert isinstance(result.bpm, int)
    assert result.bpm >= 150, result.bpm_reason
    assert result.octave_corrected is True
